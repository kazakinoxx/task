"""Entry point -- launches the experiment on real PsychoPy hardware.

This project (`frontend/`) is the only place that imports `psychopy`.
It depends on `src2` (the pure experiment logic, importable with zero
PsychoPy in the loop) the way any application depends on a library --
`src2` has no knowledge of this project at all, so a different frontend
(or none, e.g. a future signal-processing-focused runtime) could stand
in its place without touching `src2`.

`main()` only does process setup (args, settings, data, window) and then
delegates: the experiment *structure* lives in
`src2/experiment_runner.py::run_experiment`, and the per-phase PsychoPy
wiring lives in `frontend/phase_runners.py::make_phase_runners`.

Usage:
    py -3.10 -m venv .venv310
    .venv310\Scripts\python.exe -m pip install -r src2/requirements.txt
    .venv310\\Scripts\\python -m frontend.main --participant P01
    run cmd : .venv310\Scripts\python.exe -m frontend.main --participant P01_TEST 
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path

from frontend.narration import Narration
from frontend.phase_runners import CONTINUE_HINT, make_phase_runners, resolve_end_message_text
from frontend.runtime import build_clock, build_keyboard_monitor, build_window
import frontend.drawUtils.message as message

from src2.config.settings_loader import load_settings, settings_to_dict
from src2.data.data_writer import DataWriter, RecordingTrialHistory
from src2.experiment_runner import run_experiment
from src2.i18n.translator import Translator
from src2.parts.calibration import CalibrationAbortedError
from src2.parts.validation import ValidationFailedError
from src2.state.experiment_state import ExperimentState
from src2.state.reload import apply_reload_object
from src2.triggers.trigger_device import create_trigger_device
from device_connection import BLEController
import logging

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(name)s: %(message)s',
    handlers=[
        logging.StreamHandler(),   # prints to terminal
    ]
)

REPO_ROOT = Path(__file__).resolve().parent.parent

# All experiment output lives under a single top-level `output/` folder:
#   output/task_data/  -- per-participant session/checkpoint JSON (written here)
#   output/eeg/        -- EEG recordings from the versasens worker (config.ini)
#   output/logs/       -- versasens worker logs (versasens/src/utils/logger.py)
# The versasens paths are wired on that side; DATA_DIR wires the task data.
OUTPUT_DIR = REPO_ROOT / 'output'
DATA_DIR = OUTPUT_DIR / 'task_data'
SETTINGS_PATH = REPO_ROOT / 'src2' / 'settings.json'

# The BLE worker (`src.connect`) is the versasens stack, which targets Python
# 3.13, while the experiment runs on 3.10 -- so it is launched under a separate
# interpreter. `project_root` is the versasens folder, resolved relative to this
# repo. By default the worker runs under the versasens virtualenv interpreter
# (created by `uv sync` -- see README), also resolved relative to the repo so a
# fresh clone works with no per-machine paths. Override with the VERSASENS_PYTHON
# env var (full path to a python.exe) if your setup differs.
VERSASENS_ROOT = REPO_ROOT / 'versasens'
VERSASENS_PYTHON = os.environ.get(
    'VERSASENS_PYTHON', str(VERSASENS_ROOT / '.venv' / 'Scripts' / 'python.exe')
)
# The versasens audio codec needs libopus; defaults to the interpreter's folder.
OPUS_LIBRARY_PATH = os.environ.get('OPUS_LIBRARY_PATH', str(Path(VERSASENS_PYTHON).parent))
# Serial port the marker/trigger board enumerates as (override via BLE_MARKER_PORT).
MARKER_PORT = os.environ.get('BLE_MARKER_PORT', 'COM3')


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument('--participant', required=True)
    parser.add_argument('--trigger', choices=['none', 'parallel', 'serial'], default='none')
    parser.add_argument('--trigger-address', default=None)
    parser.add_argument(
        '--audio-device', default=None,
        help=(
            'Exact PsychToolbox/PortAudio device name to force narration '
            'playback through (e.g. a specific headset). List available '
            "devices with: python -c \"from frontend.narration import "
            'list_audio_devices; [print(d) for d in list_audio_devices()]"'
        ),
    )
    parser.add_argument(
        '--audio-mono', action='store_true',
        help='Force mono playback (useful for Bluetooth headsets that only expose a 1-channel Hands-Free endpoint).',
    )
    args = parser.parse_args()

    settings = load_settings(SETTINGS_PATH)
    print(settings_to_dict(settings))  # for debugging, to see what settings were loaded
    translator = Translator(settings.languageSettings.language)
    trigger_device = create_trigger_device(args.trigger, args.trigger_address)
    narration = Narration(
        enabled=settings.generalSettings.useNarration,
        device=args.audio_device,
        stereo=False if args.audio_mono else None,
    )

    data_writer = DataWriter(args.participant, DATA_DIR, settings)
    reload_object = data_writer.load_reload_object()

    state = ExperimentState(settings)
    if reload_object is not None:
        apply_reload_object(state, reload_object)

    history = RecordingTrialHistory(data_writer, trials=data_writer.trials)

    win = build_window()
    clock = build_clock()
    keyboard_monitor = build_keyboard_monitor(win, clock)

    ble = BLEController.BLEController(
        python313_path=VERSASENS_PYTHON,
        project_root=str(VERSASENS_ROOT),
        opus_lib_path=OPUS_LIBRARY_PATH,
    )
    # Start the BLE worker subprocess (runs throughout the whole experiment).
    # Non-fatal: if the versasens Python env isn't set up (e.g. a fresh clone
    # that hasn't run `uv sync`, so the interpreter is missing), warn and run
    # WITHOUT a device rather than crashing at startup. ble=None makes every
    # phase take its no-device path.
    try:
        ble.start()
    except Exception as e:
        logging.warning(
            "Could not start BLE worker (%s). Running WITHOUT a device. "
            "Set up the versasens env (uv sync) or point VERSASENS_PYTHON at a valid python.exe.",
            e,
        )
        ble = None

    if ble is not None:
        # Open the marker port for sending triggers. Non-fatal: if the port isn't
        # present (no device / wrong COM port), warn and continue -- the experiment
        # can still run (markers become no-ops, see BLEController.send_start/stop).
        try:
            ble.open_marker_port(MARKER_PORT)
        except RuntimeError as e:
            logging.warning("Marker port unavailable, continuing without triggers: %s", e)
        # Tag the recording with the participant id. This also enables the raw->CSV
        # export on disconnect (the worker skips the import when no subject is set),
        # so EEG is written both as raw binary and per-sensor CSVs under output/eeg/.
        ble.set_subject(args.participant)

    try:
        runners = make_phase_runners(
            win, keyboard_monitor, clock, state, history, trigger_device, translator, args.participant, narration, ble
        )
        try:
            run_experiment(state, reload_object, runners)
        except (CalibrationAbortedError, ValidationFailedError):
            # Port of finishExperimentEarly (jspsych/finish.ts): show the
            # same next-step-or-generic message as the normal end page,
            # then fall through to the same cleanup as a normal finish.
            history.add({'task': 'finish_experiment', 'trial_type': 'html-button-response'})
            text = resolve_end_message_text(state, translator, args.participant)
            message.run_message(win, keyboard_monitor, text + CONTINUE_HINT, continue_key='space')
    finally:
        # ble.close() stops (and thereby saves) any recording still in progress
        # before terminating the worker, so a crash or early window-close doesn't
        # lose the EEG data. Guarded so a BLE cleanup failure can't prevent the
        # task-data finalize / window close below.
        try:
            if ble is not None:
                ble.close()
        except Exception:
            logging.exception("Error shutting down BLE worker")
        data_writer.finalize()
        trigger_device.close()
        win.close()


if __name__ == '__main__':
    main()
