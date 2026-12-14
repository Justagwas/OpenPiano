from __future__ import annotations


import sys
import threading
import time
import math
from collections import deque
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QEvent, QObject, QTimer, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QKeyEvent, QMouseEvent
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from .ui.update_dialog import show_update_failure, show_update_notice
from openpiano.core.audio_errors import AUDCLNT_E_DEVICE_INVALIDATED, E_NOTFOUND, AudioOutputError
from openpiano.core.audio_engine import AudioEngineProtocol, FluidSynthAudioEngine, SilentAudioEngine
from openpiano.core.audio_levels import normalize_volume
from openpiano.core.preset_families import default_program_selection
from openpiano.core.config import (
    ANIMATION_PROFILE,
    APP_NAME,
    APP_VERSION,
    DONATE_PAGE_URL,
    NOTE_VELOCITY_MAX,
    NOTE_VELOCITY_MIN,
    KPS_WINDOW_SECONDS,
    OFFICIAL_WEBSITE_URL,
    STATS_ORDER,
    STATS_TICK_MS,
    SUSTAIN_TICK_MS,
    TRANSPOSE_MAX,
    TRANSPOSE_MIN,
    UPDATE_CHECK_MANIFEST_URL,
    normalize_piano_style,
    normalize_ui_scale,
)
from openpiano.core.instrument_registry import (
    InstrumentInfo,
    discover_instruments,
    is_hifi_piano,
    localappdata_fonts_dir,
    select_fallback_instrument,
)
from openpiano.core.keymap import (
    Binding,
    MODE_RANGES,
    PianoMode,
    binding_to_inline_label,
    build_binding_to_notes,
    deserialize_custom_keybind_payload,
    extract_custom_keybind_overrides,
    get_note_labels,
    normalize_mouse_binding,
    binding_reserved_reason,
    normalize_key_event_physical,
    normalize_scan_code,
    is_keypad_scan_code,
    refresh_keyboard_labels,
    serialize_custom_keybind_payload,
)
from openpiano.core.keybind_remap import (
    apply_overrides,
    build_default_keybind_map_full,
)
from openpiano.core.music_logic import clamp_transposed_note
from openpiano.core.midi_input import MidiInputEvent, MidiInputManager
from openpiano.core.midi_recording import MidiRecorder
from openpiano.core.piano_pedal import PedalState
from openpiano.core.object_tree import is_descendant_of
from openpiano.core.program_selection import normalize_available_programs
from openpiano.core.runtime_paths import icon_path_candidates
from openpiano.core.settings_store import (
    AppSettings,
    SettingsSaveError,
    load_settings,
    save_settings,
    sheet_draft_path,
)
from openpiano.core.stats_logic import collect_stats_values, trim_kps_events
from openpiano.core.theme import apply_key_color_overrides, get_theme
from openpiano.services.midi_routing import MidiRoutingService
from openpiano.services.keyboard_layout import KeyboardLayoutMonitor
from openpiano.services.note_lifecycle import NoteLifecycleService
from openpiano.services.audio_session import AudioPreparation, AudioSession
from openpiano.services.piano_download import PianoDownloadService, d274_download_spec
from openpiano.services.recording_export import (
    destination_with_selected_suffix,
    is_wav_destination,
    wav_export_args,
)
from openpiano.services.tutorial_flow import TutorialFlowService, TutorialStep
from openpiano.services.update_check import UpdateCheckService, UpdateEndpoints
from openpiano.services.update_payloads import (
    prepared_update_payload,
    update_notes_text,
    update_result_payload,
)
from openpiano.ui.main_window import MainWindow


OUTPUT_RETRY_SECONDS = 15

AudioFactory = Callable[[], AudioEngineProtocol]
InstrumentProvider = Callable[[], list[InstrumentInfo]]
MidiManagerFactory = Callable[[Callable[[int, int], None], Callable[[int], None]], MidiInputManager]
RecorderFactory = Callable[[], MidiRecorder]


class PianoAppController(QObject):
    _midiEventReady = Signal(object)
    _updateResultReady = Signal(bool, object)
    _updateInstallReady = Signal(object)
    _updateInstallProgressReady = Signal(int, str)
    _updateInstallHandoffRequested = Signal(object)
    _midiNoteOnReady = Signal(int, int, int, float)
    _midiNoteOffReady = Signal(int, int, float)
    _midiPedalReady = Signal(int, int, float)
    _midiDisconnectedReady = Signal(int, int)
    _midiDropdownRefreshReady = Signal(object)
    _recordingSaveReady = Signal(object)
    _pianoDownloadProgressReady = Signal(int, int)
    _pianoDownloadReady = Signal(object)

    def __init__(
        self,
        app: QApplication,
        audio_factory: AudioFactory | None = None,
        instrument_provider: InstrumentProvider | None = None,
        midi_manager_factory: MidiManagerFactory | None = None,
        recorder_factory: RecorderFactory | None = None,
        settings_path: Path | None = None,
        icon_path: Path | None = None,
        startup_status: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__()
        report_startup = startup_status or (lambda _message: None)
        self._app = app
        self._audio_factory = audio_factory or FluidSynthAudioEngine
        self._unavailable_instruments: set[str] = set()
        self._instrument_provider = instrument_provider or (
            lambda: discover_instruments(unavailable=self._unavailable_instruments)
        )
        self._unavailable_preference: tuple[str, int, int] | None = None
        self._midi_manager_factory = midi_manager_factory or MidiInputManager
        self._recorder_factory = recorder_factory or MidiRecorder
        self._settings_path = settings_path
        self._is_shutdown = False
        self._piano_download_spec = d274_download_spec()
        self._piano_download_thread: threading.Thread | None = None
        self._piano_download_stop = threading.Event()
        self._piano_download_active = False
        self._piano_download_installed = False
        self._pianoDownloadProgressReady.connect(self._on_piano_download_progress, Qt.ConnectionType.QueuedConnection)
        self._pianoDownloadReady.connect(self._finish_piano_download, Qt.ConnectionType.QueuedConnection)
        self._settings_save_error_shown = False

        report_startup("Loading saved preferences...")
        settings = load_settings(self._settings_path)
        self._mode: PianoMode = settings.mode
        self._volume = float(settings.volume)
        self._velocity = max(NOTE_VELOCITY_MIN, min(NOTE_VELOCITY_MAX, int(settings.velocity)))
        self._instrument_id = settings.instrument_id
        self._instrument_bank = int(settings.instrument_bank)
        self._instrument_preset = int(settings.instrument_preset)
        self._show_stats = bool(settings.show_stats)
        self._controls_open = bool(settings.controls_open)
        self._settings_open = False
        self._transpose = int(settings.transpose)
        self._sustain_percent = int(settings.sustain_percent)
        self._sustain_fade = max(0, min(100, int(settings.sustain_fade)))
        self._hold_space_for_sustain = bool(settings.hold_space_for_sustain)
        self._show_key_labels = bool(settings.show_key_labels)
        self._show_note_labels = bool(settings.show_note_labels)
        self._theme_mode = settings.theme_mode
        self._ui_scale = normalize_ui_scale(settings.ui_scale)
        self._piano_style = normalize_piano_style(settings.piano_style)
        self._animation_speed = (
            settings.animation_speed if settings.animation_speed in ANIMATION_PROFILE else "instant"
        )
        self._auto_check_updates = bool(settings.auto_check_updates)
        self._midi_input_device = str(settings.midi_input_device).strip()
        self._white_key_color = settings.white_key_color
        self._white_key_pressed_color = settings.white_key_pressed_color
        self._black_key_color = settings.black_key_color
        self._black_key_pressed_color = settings.black_key_pressed_color
        self._window_x = settings.window_x
        self._window_y = settings.window_y
        refresh_keyboard_labels()
        self._space_override_off = False
        self._pedal_state = PedalState()
        self._midi_input_epoch = 0
        self._midi_sequence_cutoff = 0
        self._midi_pedal_values: dict[int, int] = {}
        self._audio_handoff = False
        self._mouse_button_bindings: dict[int, Binding] = {}
        self._ignore_mouse_until_release = False
        self._sustain_gate_percent = 0.0 if self._is_sustain_temporarily_off() else 100.0
        self._default_keybind_map_full = build_default_keybind_map_full()
        self._custom_keybind_overrides = deserialize_custom_keybind_payload(settings.custom_keybinds)
        self._retained_legacy_keybinds = {
            note: value for note, value in settings.custom_keybinds.items()
            if value is not None and (
                int(note) not in self._custom_keybind_overrides
                or (self._custom_keybind_overrides[int(note)][0] == "keyboard"
                    and not self._custom_keybind_overrides[int(note)][1].startswith("scan:"))
            )
        }
        self._keybind_committed_map_full = apply_overrides(
            self._default_keybind_map_full,
            self._custom_keybind_overrides,
        )
        self._keybind_staging_map_full: dict[int, Binding | None] = dict(self._keybind_committed_map_full)
        self._keybind_edit_active = False
        self._keybind_selected_note: int | None = None
        self._keybind_edit_undo_stack: list[dict[int, Binding | None]] = []

        self._mapping: dict[int, Binding | None] = {}
        self._binding_to_notes: dict[Binding, tuple[int, ...]] = {}
        self._note_labels: dict[int, str] = {}
        self._keys: list[int] = []
        self._mode_min = 36
        self._mode_max = 96

        self._active_bindings: set[Binding] = set()
        self._active_binding_sources: dict[Binding, tuple[str, ...]] = {}
        self._keycode_to_binding: dict[int, Binding] = {}
        self._binding_to_keycodes: dict[Binding, set[int]] = {}
        self._note_sources: dict[int, set[str]] = {}
        self._source_to_sounding_note: dict[str, int] = {}
        self._sustained_notes: dict[int, float | None] = {}
        self._note_velocities: dict[int, int] = {}
        self._note_lifecycle = NoteLifecycleService(self._note_sources, self._sustained_notes)
        self._current_mouse_base_note: int | None = None
        self._kps_events: deque[float] = deque()
        self._stats_dirty = False

        self._instruments: list[InstrumentInfo] = []
        self._instrument_by_id: dict[str, InstrumentInfo] = {}
        self._available_programs: dict[int, list[int]] = {}
        self._available_program_names: dict[int, dict[int, str]] = {}
        self._tutorial_active = False
        self._tutorial_steps: list[TutorialStep] = []
        self._tutorial_index = 0
        self._tutorial_prev_mode: PianoMode = self._mode
        self._tutorial_flow = TutorialFlowService()

        self.audio_engine: AudioEngineProtocol = SilentAudioEngine()
        self.audio_available = False
        self._audio_startup_error = ""
        self._audio_error_reported = False
        self._audio_failure_count = 0
        self._output_recovery_attempts = 0
        self._output_retry_at = 0.0
        self._audio_request = None
        self._reset_request_serial = None
        self._startup_fallback_attempted = False
        self._update_lock = threading.Lock()
        self._update_stop_event = threading.Event()
        self._update_check_active = False
        self._update_install_active = False
        self._update_handoff_event = threading.Event()
        self._update_handoff_continue = False
        self._update_handoff_restart = True
        self._updateResultReady.connect(self._finish_update_check)
        self._updateInstallReady.connect(self._finish_update_install)
        self._updateInstallProgressReady.connect(self._on_background_progress)
        self._updateInstallHandoffRequested.connect(self._on_update_install_handoff_requested)
        self._midiNoteOnReady.connect(self._on_midi_note_on)
        self._midiEventReady.connect(self._on_midi_event, Qt.ConnectionType.QueuedConnection)
        self._midiNoteOffReady.connect(self._on_midi_note_off)
        self._midiPedalReady.connect(self._on_midi_pedal)
        self._midiDisconnectedReady.connect(self._on_midi_disconnected)
        self._midiDropdownRefreshReady.connect(self._finish_midi_dropdown_refresh)
        self._recordingSaveReady.connect(self._finish_recording_save)

        report_startup("Preparing MIDI input...")
        self._midi_manager = self._midi_manager_factory(self._queue_midi_note_on, self._queue_midi_note_off)
        event_callback = getattr(self._midi_manager, 'set_event_callback', None)
        if callable(event_callback):
            event_callback(self._midiEventReady.emit)
        pedal_callback = getattr(self._midi_manager, 'set_pedal_callback', None)
        if callable(pedal_callback):
            pedal_callback(self._queue_midi_pedal)
        disconnect_callback = getattr(self._midi_manager, 'set_disconnect_callback', None)
        if callable(disconnect_callback):
            disconnect_callback(lambda generation: self._midiDisconnectedReady.emit(self._midi_input_epoch, generation))
        self._midi_routing = MidiRoutingService(self._midi_manager)
        self._midi_dropdown_refresh_active = False
        self._midi_dropdown_refresh_id = 0
        self._recorder = self._recorder_factory()
        self._recording_save_active = False
        self._recording_saved = False
        self._close_after_recording_save = False
        self._approved_sheet_revision: int | None = None
        self._export_close_prompt = None
        self._recording_save_stop_event = threading.Event()
        self._recording_save_thread = None
        self._recording_started_at = 0.0
        self._recording_elapsed_seconds = 0
        self._update_service = UpdateCheckService(
            app_name=APP_NAME,
            app_version=APP_VERSION,
            endpoints=UpdateEndpoints(
                manifest_url=UPDATE_CHECK_MANIFEST_URL,
                page_url=OFFICIAL_WEBSITE_URL,
            ),
        )

        base_theme = get_theme(self._theme_mode)
        effective_theme = apply_key_color_overrides(
            base_theme,
            white=self._white_key_color,
            white_pressed=self._white_key_pressed_color,
            black=self._black_key_color,
            black_pressed=self._black_key_pressed_color,
        )
        if icon_path is None:
            candidates = icon_path_candidates(extra_dirs=[Path(__file__).resolve().parents[1]])
            resolved_icon = next((path for path in candidates if path.exists()), candidates[-1] if candidates else None)
        else:
            resolved_icon = icon_path
        report_startup("Building the piano interface...")
        self.window = MainWindow(
            theme=effective_theme,
            icon_path=resolved_icon,
        )

        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(250)
        self._save_timer.timeout.connect(self._persist_settings_now)

        sheets = self.window.sheets
        sheets.preferred_height = settings.sheet_height
        sheets.delay = settings.sheet_delay
        sheets.speed.setValue(settings.sheet_speed)
        sheets.size_step.setValue(settings.sheet_text_size)
        sheets.recover(sheet_draft_path(self._settings_path), settings.sheet_autosave)
        self.window.sheet_autosave.setChecked(settings.sheet_autosave)
        sheets.preferencesChanged.connect(self._schedule_persist)
        self._update_close_approved = False

        self._stats_timer = QTimer(self)
        self._stats_timer.setInterval(STATS_TICK_MS)
        self._stats_timer.timeout.connect(self._on_stats_tick)
        self._stats_refresh_timer = QTimer(self)
        self._stats_refresh_timer.setSingleShot(True)
        self._stats_refresh_timer.setInterval(16)
        self._stats_refresh_timer.timeout.connect(self._flush_pending_stats)

        self._sustain_timer = QTimer(self)
        self._sustain_timer.setInterval(SUSTAIN_TICK_MS)
        self._sustain_timer.timeout.connect(self._on_sustain_tick)
        self._sustain_deadline_timer = QTimer(self)
        self._sustain_deadline_timer.setSingleShot(True)
        self._sustain_deadline_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._sustain_deadline_timer.timeout.connect(self._expire_sustain_notes)
        self._audio_health_timer = QTimer(self)
        self._audio_health_timer.setInterval(1000)
        self._audio_health_timer.timeout.connect(self._poll_audio_health)

        self._connect_signals()
        self.window.set_piano_download_state(available=self._piano_download_spec is not None)
        self._apply_mode(self._mode, persist=False)
        self._apply_ui_state_to_window()
        self.window.set_recording_elapsed(0)

        report_startup("Starting the audio engine...")
        self._init_audio_engine()
        report_startup("Finding available instruments...")
        self._refresh_instruments()
        self._apply_startup_instrument()
        report_startup("Checking MIDI devices...")
        self._refresh_midi_inputs()
        self._restore_midi_input_device(persist=False, show_warning=False)

        self._app.installEventFilter(self)
        self._keyboard_layout_monitor = KeyboardLayoutMonitor(self._app, self, self._refresh_keyboard_layout)
        self.window.piano_widget.installEventFilter(self)
        self._app.aboutToQuit.connect(self.shutdown)
        self._refresh_stats_ui()

        if self._auto_check_updates:
            QTimer.singleShot(1200, lambda: self._trigger_update_check(manual=False))

    def _connect_signals(self) -> None:
        self.window.modeChanged.connect(self._on_mode_changed)
        self.window.instrumentChanged.connect(self._on_instrument_changed)
        self.window.bankChanged.connect(self._on_bank_changed)
        self.window.presetChanged.connect(self._on_preset_changed)
        self.window.programChanged.connect(self._on_program_changed)
        self.window.volumeChanged.connect(self._on_volume_changed)
        self.window.velocityChanged.connect(self._on_velocity_changed)
        self.window.transposeChanged.connect(self._on_transpose_changed)
        self.window.sustainPercentChanged.connect(self._on_sustain_percent_changed)
        self.window.sustainFadeChanged.connect(self._on_sustain_fade_changed)
        self.window.holdSpaceSustainChanged.connect(self._on_hold_space_sustain_changed)
        self.window.showKeyLabelsChanged.connect(self._on_show_key_labels_changed)
        self.window.showNoteLabelsChanged.connect(self._on_show_note_labels_changed)
        self.window.changeKeybindsRequested.connect(self._on_change_keybinds_requested)
        self.window.resetKeybindsRequested.connect(self._on_reset_keybinds_requested)
        self.window.doneKeybindsRequested.connect(self._on_done_keybinds_requested)
        self.window.discardKeybindsRequested.connect(self._on_discard_keybinds_requested)
        self.window.keybindEditActionBlocked.connect(self._on_keybind_edit_action_blocked)
        self.window.themeModeChanged.connect(self._on_theme_mode_changed)
        self.window.uiScaleChanged.connect(self._on_ui_scale_changed)
        self.window.pianoStyleChanged.connect(self._on_piano_style_changed)
        self.window.animationSpeedChanged.connect(self._on_animation_speed_changed)
        self.window.keyColorChanged.connect(self._on_key_color_changed)
        self.window.autoCheckUpdatesChanged.connect(self._on_auto_check_updates_changed)
        self.window.checkUpdatesNowRequested.connect(lambda: self._trigger_update_check(manual=True))
        self.window.settingsToggled.connect(self._on_settings_toggled)
        self.window.controlsToggled.connect(self._on_controls_toggled)
        self.window.statsToggled.connect(self._on_stats_toggled)
        self.window.midiInputDeviceChanged.connect(self._on_midi_input_device_changed)
        self.window.midiInputDropdownOpened.connect(self._on_midi_input_dropdown_opened)
        self.window.recordingToggled.connect(self._on_recording_toggled)
        self.window.saveRecordingRequested.connect(self._on_save_recording_requested)
        self.window.allNotesOffRequested.connect(self._on_all_notes_off_requested)
        self.window.tutorialRequested.connect(self._on_tutorial_requested)
        self.window.tutorialNextRequested.connect(self._advance_tutorial)
        self.window.tutorialBackRequested.connect(self._rewind_tutorial)
        self.window.tutorialSkipRequested.connect(lambda: self._end_tutorial(completed=False))
        self.window.tutorialFinishRequested.connect(lambda: self._end_tutorial(completed=True))
        self.window.websiteRequested.connect(self._on_website_requested)
        self.window.donateRequested.connect(self._on_donate_requested)
        self.window.resetDefaultsRequested.connect(self._on_reset_defaults_requested)
        self.window.pianoDownloadRequested.connect(self._on_piano_download_requested)
        self.window.pianoDownloadCanceled.connect(self._cancel_piano_download)
        self.window.resetKeyColorsRequested.connect(self._on_reset_key_colors_requested)
        self.window.updateProgressCanceled.connect(self._on_update_progress_canceled)

        self.window.piano_widget.notePressed.connect(self._on_mouse_note_pressed)
        self.window.piano_widget.noteReleased.connect(self._on_mouse_note_released)
        self.window.piano_widget.dragNoteChanged.connect(self._on_mouse_drag_note_changed)
        self.window.piano_widget.keybindKeySelected.connect(self._on_keybind_note_selected)

    def _apply_ui_state_to_window(self) -> None:
        self.window.set_volume(self._volume)
        self.window.set_velocity(self._velocity)
        self.window.set_transpose(self._transpose)
        self.window.set_sustain_percent(self._sustain_percent)
        self.window.set_sustain_fade(self._sustain_fade)
        self.window.set_hold_space_sustain_mode(self._hold_space_for_sustain)
        self.window.set_label_visibility(self._show_key_labels, self._show_note_labels)
        self.window.set_theme_mode(self._theme_mode)
        self.window.set_ui_scale(self._ui_scale)
        self.window.set_piano_style(self._piano_style)
        self.window.set_animation_speed(self._animation_speed)
        self.window.set_auto_check_updates(self._auto_check_updates)
        self.window.set_stats_visible(self._show_stats)
        self.window.set_settings_visible(self._settings_open)
        self.window.set_controls_visible(self._controls_open)
        self.window.set_recording_state(active=self._recorder.is_recording, has_take=self._recorder.has_take())
        self.window.set_key_color("white_key", self._white_key_color)
        self.window.set_key_color("white_key_pressed", self._white_key_pressed_color)
        self.window.set_key_color("black_key", self._black_key_color)
        self.window.set_key_color("black_key_pressed", self._black_key_pressed_color)
        self.window.set_keybind_edit_mode(self._keybind_edit_active)

        self._sync_piano_label_visibility()
        self.window.piano_widget.set_piano_style(self._piano_style)
        self.window.piano_widget.set_animation_speed(self._animation_speed)
        self.window.piano_widget.set_ui_scale(self._ui_scale)
        self.window.piano_widget.set_key_colors(
            self._white_key_color,
            self._white_key_pressed_color,
            self._black_key_color,
            self._black_key_pressed_color,
        )

    def _sync_piano_label_visibility(self) -> None:
        show_key_labels = True if self._keybind_edit_active else self._show_key_labels
        self.window.piano_widget.set_label_visibility(show_key_labels, self._show_note_labels)

    def _init_audio_engine(self) -> None:
        factory = (lambda: FluidSynthAudioEngine(start_output=False)) if self._audio_factory is FluidSynthAudioEngine else self._audio_factory
        self._audio_session = AudioSession(factory, self.audio_engine, self)
        self._audio_session.prepared.connect(self._on_audio_prepared, Qt.ConnectionType.QueuedConnection)
        self._audio_session.activated.connect(self._on_audio_activated, Qt.ConnectionType.QueuedConnection)
        self._audio_session.failed.connect(self._on_audio_preparation_failed, Qt.ConnectionType.QueuedConnection)
        self._audio_health_timer.start()

    def _on_audio_prepared(self, result) -> None:
        if self._is_shutdown or not self._audio_session.is_latest(result.request):
            return
        self._stop_all_notes(preserve_pedal=True)
        self._ignore_mouse_until_release = self.window.piano_widget._mouse_pressed
        self._audio_handoff = True
        if not self._audio_session.accept(result):
            self._audio_handoff = False

    def _on_audio_activated(self, result) -> None:
        if self._is_shutdown:
            return
        if not result.request.retry:
            self._output_recovery_attempts = 0
        recovering = result.request.retry and self._output_recovery_attempts > 0
        if recovering:
            try:
                self._audio_failure_count = result.engine.failure_count()
            except Exception as exc:
                self._audio_session.acknowledge()
                self._on_audio_preparation_failed(AudioPreparation(result.request, error=exc))
                return
        self.audio_engine = result.engine
        if not recovering:
            self._restore_midi_snapshot()
        self._audio_handoff = False
        try:
            self._apply_desired_volume()
            self._sync_pedal_event('panic')
            if not recovering:
                self._instrument_id = result.request.instrument_id
                self._instrument_bank, self._instrument_preset = self.audio_engine.get_current_program()
                self._available_programs = normalize_available_programs(self.audio_engine.get_available_programs())
                self._available_program_names = self._read_available_program_names(self._available_programs)
                self._sync_instrument_choices()
                self._refresh_program_controls()
            self.audio_available = not isinstance(self.audio_engine, SilentAudioEngine)
            self._audio_error_reported = False
            self._audio_startup_error = ''
            if self._audio_session.is_latest(result.request):
                self._audio_request = None
                self.window.set_audio_loading('')
                if result.request.persist:
                    self._unavailable_preference = None
                    self._schedule_persist()
            self._refresh_stats_ui()
            if not recovering:
                self._audio_failure_count = getattr(self.audio_engine, 'failure_count', lambda: 0)()
        except AudioOutputError as exc:
            self._handle_output_failure(exc)
        except Exception as exc:
            self._report_audio_error(exc)
        finally:
            self._audio_session.acknowledge()

    def _on_audio_preparation_failed(self, result) -> None:
        if result.terminal:
            if self._is_shutdown:
                return
            self._audio_handoff = True
            self.audio_engine = SilentAudioEngine()
            self._stop_all_notes(preserve_pedal=True)
            self.audio_available = False
            self._audio_error_reported = True
            self._audio_request = None
            self._audio_health_timer.stop()
            self.window.set_audio_loading('')
            self._sync_instrument_choices()
            self._audio_session.close()
            self.window.show_warning('Audio Error', f'Audio cleanup failed. Please restart OpenPiano.\n{result.error}')
            return
        if self._is_shutdown or not self._audio_session.is_latest(result.request):
            return
        self._audio_request = None
        self._audio_handoff = False
        if (result.request.retry and self._output_recovery_attempts
                and isinstance(result.error, AudioOutputError)
                and result.error.code in (AUDCLNT_E_DEVICE_INVALIDATED, E_NOTFOUND)):
            if self._output_recovery_attempts > 1 or result.error.code == E_NOTFOUND:
                self._output_retry_at = time.monotonic() + OUTPUT_RETRY_SECONDS
            return
        waiting = self._output_recovery_attempts > 0 and not self.audio_available and not result.request.retry
        self.window.set_audio_loading('', waiting=waiting)
        self._sync_instrument_choices()
        if result.request.startup and not self._startup_fallback_attempted and not isinstance(result.error, AudioOutputError):
            self._startup_fallback_attempted = True
            fallback = select_fallback_instrument(self._instruments)
            if fallback is not None and fallback.id != result.request.instrument_id:
                self._apply_instrument_selection(fallback.id, fallback.default_bank, fallback.default_preset,
                    persist=False, startup=True)
                return
        if result.request.retry or result.request.startup:
            self._audio_error_reported = False
            self._report_audio_error(result.error)
        else:
            self.window.show_warning('Instrument Error', f'Failed to load instrument:\n{result.error}')

    def _poll_audio_health(self) -> None:
        if self._is_shutdown or self._audio_error_reported or self._audio_handoff:
            return
        if self._output_recovery_attempts and not self.audio_available:
            if self._audio_request is None and (
                    time.monotonic() >= self._output_retry_at or self._audio_session.output_changed()):
                self._output_recovery_attempts += 1
                self._retry_audio()
            return
        try:
            count = getattr(self.audio_engine, 'failure_count', lambda: 0)()
            self._output_recovery_attempts = 0
            if count > self._audio_failure_count:
                self._report_audio_error(RuntimeError('The audio renderer reported a failed block.'))
            self._audio_failure_count = count
        except AudioOutputError as exc:
            self._handle_output_failure(exc)
        except Exception as exc:
            self._report_audio_error(exc)

    def _handle_output_failure(self, error: AudioOutputError) -> None:
        if error.code == AUDCLNT_E_DEVICE_INVALIDATED:
            if self._audio_request is not None:
                return
            if self._instrument_id in self._instrument_by_id and self._audio_session.can_retry_output:
                self._stop_all_notes(preserve_pedal=True, midi_cutoff=self._midi_sequence_cutoff)
                self.audio_engine = SilentAudioEngine()
                self.audio_available = False
                if self._output_recovery_attempts:
                    self._output_retry_at = time.monotonic() + OUTPUT_RETRY_SECONDS
                    self.window.set_audio_loading('', waiting=True)
                    return
                self._output_retry_at = 0.0
                self._output_recovery_attempts = 1
                self._retry_audio()
                return
        self._report_audio_error(error)

    def _report_audio_error(self, error) -> None:
        if self._is_shutdown or self._audio_error_reported:
            return
        detail = str(error)
        if isinstance(error, AudioOutputError) and (
            error.code == AUDCLNT_E_DEVICE_INVALIDATED or
            (self._output_recovery_attempts and error.code == E_NOTFOUND)
        ):
            detail = 'Your audio device is no longer available. Reconnect it or select another output in Windows.'
        self._output_recovery_attempts = 0
        self._audio_error_reported = True
        QTimer.singleShot(0, self, lambda: self._handle_audio_error(detail))

    def _handle_audio_error(self, detail: str) -> None:
        if self._is_shutdown or self._audio_session.terminal_error is not None:
            return
        self._stop_all_notes(preserve_pedal=True)
        self.audio_available = False
        self.audio_engine = SilentAudioEngine()
        self._audio_handoff = False
        if self.window.ask_audio_retry(detail):
            self._retry_audio()

    def _retry_audio(self) -> None:
        if self._is_shutdown or self._audio_session.terminal_error is not None:
            return
        if not self._output_recovery_attempts and not self._audio_handoff:
            self._stop_all_notes(preserve_pedal=True)
            self._audio_handoff = True
        instrument = self._instrument_by_id.get(self._instrument_id)
        if instrument is None or not self._audio_session.can_retry_output:
            fallback = instrument or select_fallback_instrument(self._instruments)
            if fallback is not None:
                bank = self._instrument_bank if instrument is not None else fallback.default_bank
                preset = self._instrument_preset if instrument is not None else fallback.default_preset
                self._apply_instrument_selection(fallback.id, bank, preset, persist=False, startup=True)
            else:
                self._audio_handoff = False
                self._output_recovery_attempts = 0
                self.window.set_audio_loading('')
            return
        self._audio_request = self._audio_session.request(instrument.id, str(instrument.path),
            self._instrument_bank, self._instrument_preset, self._volume, retry=True)
        if self._output_recovery_attempts <= 1:
            self.window.set_audio_loading(instrument.name, waiting=bool(self._output_recovery_attempts))

    def wait_for_audio_shutdown(self, timeout=None) -> bool:
        started = time.monotonic()
        if not self._audio_session.wait_closed(timeout):
            return False
        for worker in (self._recording_save_thread, self._piano_download_thread):
            if worker is not None and worker is not threading.current_thread():
                remaining = None if timeout is None else max(0.0, timeout - (time.monotonic() - started))
                worker.join(remaining)
                if worker.is_alive():
                    return False
        return True

    def _on_piano_download_requested(self) -> None:
        if self._is_shutdown or self._piano_download_active or self._piano_download_installed:
            return
        if self._piano_download_spec is None:
            return
        if self._piano_download_thread is not None:
            self._piano_download_thread.join()
        self._piano_download_stop = threading.Event()
        self._piano_download_active = True
        self.window.set_piano_download_state(
            available=True, busy=True, status="Connecting to the piano download…", progress_percent=0,
        )
        self._piano_download_thread = threading.Thread(
            target=self._piano_download_worker, name="OpenPiano-PianoDownload", daemon=False,
        )
        try:
            self._piano_download_thread.start()
        except Exception as exc:
            self._piano_download_thread = None
            self._finish_piano_download({"error": str(exc)})

    def _piano_download_worker(self) -> None:
        try:
            service = PianoDownloadService(self._piano_download_spec, localappdata_fonts_dir())
            last_percent = -1

            def progress(received: int, total: int) -> None:
                nonlocal last_percent
                percent = received * 100 // total
                if percent != last_percent:
                    last_percent = percent
                    self._pianoDownloadProgressReady.emit(received, total)

            path = service.download(self._piano_download_stop, progress)
            result = {"path": path}
        except InterruptedError:
            result = {"cancelled": True}
        except Exception as exc:
            result = {"cancelled": True} if self._piano_download_stop.is_set() else {"error": str(exc)}
        self._pianoDownloadReady.emit(result)

    def _on_piano_download_progress(self, received: int, total: int) -> None:
        if self._is_shutdown or not self._piano_download_active or self._piano_download_stop.is_set():
            return
        status = ("Verifying the piano download…" if received == total else
                  f"Downloading: {received / 1_000_000:.1f} / {total / 1_000_000:.1f} MB ({received * 100 // total}%)")
        self.window.set_piano_download_state(
            available=True, busy=True, status=status, progress_percent=received * 100 // total,
        )

    def _cancel_piano_download(self) -> None:
        if self._is_shutdown or not self._piano_download_active:
            return
        self._piano_download_stop.set()
        self.window.set_piano_download_state(
            available=True, busy=True, cancelling=True, status="Cancelling the piano download…",
        )

    def _finish_piano_download(self, result: dict) -> None:
        if self._is_shutdown or not self._piano_download_active:
            return
        self._piano_download_active = False
        if "path" in result:
            self._refresh_instruments()
            self._piano_download_installed = True
            status = "Downloaded and imported. Select Steinway D-274 Hi-Fi in the Instrument list."
        elif result.get("cancelled"):
            status = "Download cancelled. You can try again when ready."
        else:
            status = "Download failed. Check your connection and available disk space, then try again."
            self.window.show_warning("Piano Download Failed", f"{status}\n\n{result.get('error', '')}")
        self.window.set_piano_download_state(
            available=self._piano_download_spec is not None, status=status, installed=self._piano_download_installed,
        )

    def _refresh_midi_inputs(self) -> None:
        self._midi_routing.refresh_inputs(
            preferred_device=self._midi_input_device,
            set_devices=self.window.set_midi_input_devices,
            show_warning=self.window.show_warning,
        )

    def _on_midi_input_dropdown_opened(self) -> None:
        if self._is_shutdown or self._midi_dropdown_refresh_active:
            return
        self._midi_routing.maybe_warn_backend_issue(self.window.show_warning)
        preferred = str(self._midi_input_device).strip()
        self._midi_dropdown_refresh_active = True
        self._midi_dropdown_refresh_id += 1
        refresh_id = self._midi_dropdown_refresh_id
        try:
            worker = threading.Thread(
                target=self._midi_dropdown_refresh_worker,
                args=(preferred, refresh_id),
                daemon=True,
            )
            worker.start()
        except Exception as exc:
            self._midi_dropdown_refresh_active = False
            self.window.show_warning("MIDI Input", f"Could not refresh MIDI inputs:\n{exc}")

    def _midi_dropdown_refresh_worker(self, preferred_device: str, refresh_id: int) -> None:
        preferred = str(preferred_device).strip()
        devices: list[str] = []
        selected = ""
        try:
            devices = self._midi_manager.list_input_devices()
            current_getter = getattr(self._midi_manager, "current_device", None)
            current = str(current_getter() if callable(current_getter) else "").strip()
            selected = current if current in devices else ""
        except Exception:
            devices = []
            selected = ""

        if self._is_shutdown:
            return
        try:
            self._midiDropdownRefreshReady.emit(
                {
                    "refresh_id": int(refresh_id),
                    "preferred": preferred,
                    "devices": devices,
                    "selected": selected,
                }
            )
        except RuntimeError:
            return

    def _finish_midi_dropdown_refresh(self, result: dict[str, object]) -> None:
        if self._is_shutdown:
            return
        try:
            refresh_id = int(result.get("refresh_id") or 0)
        except Exception:
            refresh_id = 0
        if refresh_id and refresh_id != self._midi_dropdown_refresh_id:
            return

        self._midi_dropdown_refresh_active = False
        devices_raw = result.get("devices", [])
        devices: list[str] = []
        if isinstance(devices_raw, list):
            for item in devices_raw:
                text = str(item).strip()
                if text:
                    devices.append(text)

        reported_selected = str(result.get("selected", "")).strip()
        requested_preferred = str(result.get("preferred", "")).strip()
        current_preferred = str(self._midi_input_device).strip()
        selected = reported_selected if reported_selected in devices else ""

        if (
            requested_preferred
            and requested_preferred == current_preferred
            and requested_preferred in devices
        ):
            if reported_selected == requested_preferred:
                selected = requested_preferred
            else:
                try:
                    self._midi_manager.close()
                    self._reset_midi_input()
                    self._midi_manager.open_device(requested_preferred)
                    selected = requested_preferred
                except Exception:
                    selected = ""

        self.window.set_midi_input_devices(devices, selected)

    def _invalidate_midi_dropdown_refresh(self) -> None:
        self._midi_dropdown_refresh_id += 1
        self._midi_dropdown_refresh_active = False

    def _restore_midi_input_device(self, persist: bool, show_warning: bool) -> None:
        self._invalidate_midi_dropdown_refresh()
        self._midi_routing.restore_device(
            preferred_device=self._midi_input_device,
            set_devices=self.window.set_midi_input_devices,
            show_warning=self.window.show_warning,
            warning_enabled=show_warning,
        )
        if persist:
            self._schedule_persist()

    def _queue_midi_note_on(self, note: int, velocity: int) -> None:
        self._midiNoteOnReady.emit(int(note), int(velocity), self._midi_input_epoch, time.monotonic())

    def _queue_midi_note_off(self, note: int) -> None:
        self._midiNoteOffReady.emit(int(note), self._midi_input_epoch, time.monotonic())

    def _queue_midi_pedal(self, value: int) -> None:
        self._midiPedalReady.emit(int(value), self._midi_input_epoch, time.monotonic())

    def _on_midi_event(self, event: MidiInputEvent) -> None:
        if self._is_shutdown or event.generation != self._midi_manager.input_generation():
            return
        if event.sequence <= self._midi_sequence_cutoff or self._tutorial_active:
            return
        source = f'midi:{event.generation}:{event.channel}:{event.note}'
        if event.kind == 'note_on':
            if not self._audio_handoff:
                self._activate_external_source(event.note, source, event.value, timestamp=event.timestamp)
        elif event.kind == 'note_off':
            self._release_source(source, timestamp=event.timestamp)
        elif event.kind == 'control_change':
            if event.note in (64, 121):
                self._midi_pedal_values[event.channel] = event.value if event.note == 64 else 0
                value = max(self._midi_pedal_values.values(), default=0)
                if self._audio_handoff:
                    self._pedal_state.set_midi(value)
                else:
                    self._on_midi_pedal(value, timestamp=event.timestamp)
            elif event.note == 123:
                prefix = f'midi:{event.generation}:{event.channel}:'
                for owned in tuple(self._source_to_sounding_note):
                    if owned.startswith(prefix):
                        self._release_source(owned, timestamp=event.timestamp)
            elif event.note == 120:
                prefix = f'midi:{event.generation}:{event.channel}:'
                for owned in tuple(self._source_to_sounding_note):
                    if owned.startswith(prefix):
                        self._source_to_sounding_note.pop(owned)
                self._note_lifecycle.discard_sources(lambda source: source.startswith(prefix),
                    stop_note=lambda note: self._stop_note(note, timestamp=event.timestamp),
                    set_pressed=self.window.piano_widget.set_pressed)
                self._update_sustain_timer_state()
                self._mark_stats_dirty()

    def _on_midi_note_on(self, note: int, velocity: int, epoch: int | None = None,
                         timestamp: float | None = None) -> None:
        if self._tutorial_active or (epoch is not None and epoch != self._midi_input_epoch):
            return
        source = f"midi:{int(note)}"
        self._activate_external_source(int(note), source, int(velocity), timestamp=timestamp)

    def _on_midi_note_off(self, note: int, epoch: int | None = None,
                          timestamp: float | None = None) -> None:
        if self._tutorial_active or (epoch is not None and epoch != self._midi_input_epoch):
            return
        source = f"midi:{int(note)}"
        self._release_source(source, timestamp=timestamp)

    def _on_midi_pedal(self, value: int, epoch: int | None = None,
                       timestamp: float | None = None) -> None:
        if self._tutorial_active or (epoch is not None and epoch != self._midi_input_epoch):
            return
        self._pedal_state.set_midi(value)
        self._sync_pedal_event('midi', value, timestamp=timestamp)
        self._refresh_sustain_deadlines(timestamp=timestamp)
        self._mark_stats_dirty()

    def _sync_pedal_event(self, source: str, input_value: int | None = None, *,
                          timestamp: float | None = None) -> None:
        pedal = self._pedal_state
        pedal.space_down = self._hold_space_for_sustain and self._space_override_off
        value = pedal.value if pedal.controls_damping else (
            127 if self._sustain_percent > 0 and not self._is_sustain_temporarily_off() else 0)
        setter = getattr(self.audio_engine, 'set_pedal', None)
        recapture_owned = pedal.controls_damping or pedal.space_down
        if callable(setter) and not getattr(self, '_audio_handoff', False):
            try:
                if getattr(self.audio_engine, 'piano_recapture_enabled', False):
                    setter(value, recapture_owned=recapture_owned, emit_contacts=source != 'panic')
                else:
                    setter(value)
            except Exception as exc:
                self._report_audio_error(exc)
        self._recorder.add_pedal(value, controls_damping=pedal.controls_damping,
            source=source, input_value=value if input_value is None else input_value,
            timestamp=timestamp, recapture_owned=recapture_owned)

    def _restore_midi_snapshot(self) -> None:
        snapshot = getattr(self._midi_manager, 'input_snapshot', None)
        if not callable(snapshot):
            return
        _, sequence, pedals = snapshot()
        if not pedals and self._pedal_state.controls_damping:
            self._reset_midi_input()
        self._midi_sequence_cutoff = sequence
        self._midi_pedal_values = pedals
        if pedals:
            self._pedal_state.set_midi(max(pedals.values()))

    def _reset_midi_input(self) -> None:
        self._midi_input_epoch += 1
        self._midi_sequence_cutoff = 0
        self._midi_pedal_values = {}
        midi_owned_pedal = self._pedal_state.controls_damping
        if midi_owned_pedal:
            self._pedal_state.set_midi(0)
            self._sync_pedal_event('disconnect', 0)
        space_owns_pedal = self._hold_space_for_sustain and self._space_override_off
        if midi_owned_pedal and not space_owns_pedal:
            self._release_all_sustained()
        for source in list(self._source_to_sounding_note):
            if source.startswith('midi:'):
                self._source_to_sounding_note.pop(source)
        self._note_lifecycle.discard_sources(lambda source: source.startswith('midi:'),
            stop_note=self._stop_note, set_pressed=self.window.piano_widget.set_pressed)
        if space_owns_pedal and self._pedal_state.controls_damping:
            self._pedal_state.restore_automatic_after_space = True
        else:
            self._pedal_state.reset()
        self._sync_pedal_event('disconnect', 0)
        if midi_owned_pedal:
            self._refresh_sustain_deadlines()
        else:
            self._update_sustain_timer_state()
        self._mark_stats_dirty()

    def _on_midi_disconnected(self, epoch: int, generation: int) -> None:
        if self._is_shutdown:
            return
        current_generation = getattr(self._midi_manager, 'input_generation', None)
        if callable(current_generation):
            if generation != current_generation():
                return
        elif epoch != self._midi_input_epoch:
            return
        self._invalidate_midi_dropdown_refresh()
        self._midi_manager.close()
        self._reset_midi_input()
        self.window.remove_midi_input_device(self._midi_input_device)

    def _sync_instrument_choices(self) -> None:
        active = self._instrument_by_id.get(self._instrument_id)
        self._instrument_by_id = {item.id: item for item in self._instruments}
        choices = self._instruments
        if active and self.audio_available and active.id not in self._instrument_by_id:
            self._instrument_by_id[active.id] = active
            choices = [*choices, active]
        self.window.set_instruments(choices, self._instrument_id)

    def _refresh_instruments(self) -> None:
        self._unavailable_instruments.clear()
        try:
            self._instruments = list(self._instrument_provider())
        except Exception as exc:
            self._instruments = []
            _ = exc
        self._sync_instrument_choices()
        self._piano_download_installed = any(is_hifi_piano(item) for item in self._instruments)
        if not self._piano_download_active:
            self.window.set_piano_download_state(
                available=self._piano_download_spec is not None,
                installed=self._piano_download_installed,
                status=("Select Steinway D-274 Hi-Fi in the Instrument list."
                        if self._piano_download_installed else ""),
            )

    def _apply_startup_instrument(self) -> None:
        source = self._instrument_id.partition(":")[0] + ":"
        if self._instrument_id not in self._instrument_by_id and (
            self._instrument_id in self._unavailable_instruments or source in self._unavailable_instruments
        ):
            self._unavailable_preference = (self._instrument_id, self._instrument_bank, self._instrument_preset)
        if not self._instruments:
            self._instrument_id = ""
            self._available_programs = {}
            self._available_program_names = {}
            self._set_bank_preset_options([], [], 0, 0)
            return

        if self._instrument_id and self._instrument_id in self._instrument_by_id:
            if self._apply_instrument_selection(
                self._instrument_id,
                self._instrument_bank,
                self._instrument_preset,
                persist=False,
                startup=True,
            ):
                return

        fallback = select_fallback_instrument(self._instruments)
        if fallback is None:
            self._instrument_id = ""
            self._available_programs = {}
            self._available_program_names = {}
            self._set_bank_preset_options([], [], 0, 0)
            return
        self._apply_instrument_selection(
            fallback.id,
            fallback.default_bank,
            fallback.default_preset,
            persist=False,
            startup=True,
        )

    def _refresh_program_controls(self) -> None:
        banks = sorted(self._available_programs.keys())
        selected_bank = self._instrument_bank
        selected_preset = self._instrument_preset
        if not banks:
            self._set_bank_preset_options([], [], selected_bank, selected_preset)
            return
        if selected_bank not in self._available_programs:
            selected_bank = banks[0]
        presets = sorted(set(self._available_programs.get(selected_bank, [])))
        if presets and selected_preset not in presets:
            selected_preset = presets[0]
        self._instrument_bank = selected_bank
        self._instrument_preset = selected_preset
        preset_names = self._available_program_names.get(selected_bank, {})
        self._set_bank_preset_options(banks, presets, selected_bank, selected_preset, preset_names=preset_names)

    def _set_bank_preset_options(
        self,
        banks: list[int],
        presets: list[int],
        selected_bank: int,
        selected_preset: int,
        *,
        preset_names: dict[int, str] | None = None,
    ) -> None:
        try:
            self.window.set_bank_preset_options(
                banks,
                presets,
                selected_bank,
                selected_preset,
                preset_names=preset_names or {},
                family_programs=(self._available_programs if self._instrument_id == "builtin:default.sf3" else None),
                family_names=self._available_program_names,
            )
        except TypeError:
            self.window.set_bank_preset_options(banks, presets, selected_bank, selected_preset)

    @staticmethod
    def _normalize_program_name_map(
        raw_names: object,
        programs: dict[int, list[int]],
    ) -> dict[int, dict[int, str]]:
        if not isinstance(raw_names, dict):
            return {}
        normalized: dict[int, dict[int, str]] = {}
        for bank, presets in programs.items():
            bank_key = int(bank)
            bank_names = raw_names.get(bank_key)
            if bank_names is None:
                bank_names = raw_names.get(str(bank_key))
            if not isinstance(bank_names, dict):
                continue
            for preset in presets:
                preset_key = int(preset)
                value = bank_names.get(preset_key)
                if value is None:
                    value = bank_names.get(str(preset_key))
                if not isinstance(value, str):
                    continue
                label = " ".join(value.split()).strip()
                if not label:
                    continue
                normalized.setdefault(bank_key, {})[preset_key] = label
        return normalized

    def _read_available_program_names(self, programs: dict[int, list[int]]) -> dict[int, dict[int, str]]:
        getter = getattr(self.audio_engine, "get_available_program_names", None)
        if not callable(getter):
            return {}
        try:
            raw_names = getter()
        except Exception:
            return {}
        return self._normalize_program_name_map(raw_names, programs)

    def _apply_instrument_selection(
        self,
        instrument_id: str,
        bank: int,
        preset: int,
        persist: bool,
        startup: bool = False,
    ) -> bool:
        if self._is_shutdown or self._audio_session.terminal_error is not None:
            return False
        instrument = self._instrument_by_id.get(instrument_id)
        if instrument is None:
            return False
        if instrument.id == "builtin:default.sf3":
            bank, preset = default_program_selection(bank, preset)
        self._audio_request = self._audio_session.request(instrument.id, str(instrument.path), bank, preset,
            self._volume, persist=persist, startup=startup)
        self.window.set_audio_loading(instrument.name)
        return self._audio_request is not None

    def _apply_program_selection(self, bank: int, preset: int, persist: bool) -> bool:
        if self._audio_request is not None or self._audio_handoff:
            return False
        if self._instrument_id == "builtin:default.sf3":
            bank, preset = default_program_selection(bank, preset)
        if not self.audio_available and self._instrument_id:
            return self._apply_instrument_selection(self._instrument_id, bank, preset, persist)
        if not self._instrument_id:
            self._instrument_bank = max(0, min(16383, int(bank)))
            self._instrument_preset = max(0, min(127, int(preset)))
            self._refresh_program_controls()
            if persist:
                self._schedule_persist()
            return True
        try:
            selector = getattr(self.audio_engine, "select_program", None)
            if callable(selector):
                selector(bank=bank, preset=preset)
            else:
                instrument = self._instrument_by_id.get(self._instrument_id)
                if instrument is None:
                    return False
                self.audio_engine.set_instrument(str(instrument.path), bank=bank, preset=preset)
            current_bank, current_preset = self.audio_engine.get_current_program()
            self._stop_all_notes(preserve_pedal=True)
        except Exception as exc:
            self.window.show_warning(
                "Instrument Error",
                f"Failed to select the requested program:\n{exc}",
            )
            self._refresh_program_controls()
            return False

        self._instrument_bank = int(current_bank)
        self._instrument_preset = int(current_preset)
        self._refresh_program_controls()
        if persist:
            self._unavailable_preference = None
            self._schedule_persist()
        return True

    def _on_mode_changed(self, mode: str) -> None:
        new_mode: PianoMode = "88" if mode == "88" else "61"
        if new_mode == self._mode:
            return
        self._stop_local_notes()
        if self._keybind_edit_active:
            self._apply_mode(new_mode, persist=True, mapping_full=self._keybind_staging_map_full)
        else:
            self._apply_mode(new_mode, persist=True)
        self._refresh_stats_ui()

    def _apply_mode(
        self,
        mode: PianoMode,
        persist: bool,
        mapping_full: dict[int, Binding | None] | None = None,
    ) -> None:
        self._mode = mode
        full_map = mapping_full if mapping_full is not None else self._keybind_committed_map_full
        mode_min, mode_max = MODE_RANGES[mode]
        self._mapping = {note: full_map[note] for note in range(mode_min, mode_max + 1)}
        self._binding_to_notes = build_binding_to_notes(self._mapping)
        self._note_labels = get_note_labels(mode)
        self._keys = sorted(self._mapping.keys())
        self._mode_min, self._mode_max = MODE_RANGES[mode]

        self.window.piano_widget.set_mode(mode, self._mapping, self._note_labels)
        for note in self._note_sources:
            self.window.piano_widget.set_pressed(note, True)
        self._sync_piano_label_visibility()
        self.window.set_mode(mode)
        self.window.set_window_key_count(len(self._keys))
        self.window.refresh_fixed_size()
        if persist:
            self._schedule_persist()

    def _on_instrument_changed(self, instrument_id: str) -> None:
        if instrument_id == self._instrument_id and self.audio_available and self._audio_request is None:
            if self._unavailable_preference is not None:
                self._unavailable_preference = None
                self._schedule_persist()
            return
        self._apply_instrument_selection(
            instrument_id,
            self._instrument_bank,
            self._instrument_preset,
            persist=True,
        )

    def _on_bank_changed(self, bank: int) -> None:
        bank_value = max(0, min(16383, int(bank)))
        if bank_value == self._instrument_bank:
            return
        self._apply_program_selection(
            bank_value,
            self._instrument_preset,
            persist=True,
        )

    def _on_preset_changed(self, preset: int) -> None:
        preset_value = max(0, min(127, int(preset)))
        if preset_value == self._instrument_preset:
            return
        self._apply_program_selection(
            self._instrument_bank,
            preset_value,
            persist=True,
        )

    def _on_program_changed(self, bank: int, preset: int) -> None:
        if (bank, preset) != (self._instrument_bank, self._instrument_preset):
            self._apply_program_selection(bank, preset, persist=True)

    def _on_volume_changed(self, volume: float) -> None:
        self._volume = normalize_volume(volume)
        try:
            self._apply_desired_volume()
        except Exception as exc:
            self._report_audio_error(exc)
        self.window.set_volume(self._volume)
        self._refresh_stats_ui()
        self._schedule_persist()

    def _apply_desired_volume(self) -> None:
        if not self._is_shutdown and not self._audio_handoff:
            self.audio_engine.set_master_volume(self._volume)

    def _on_velocity_changed(self, value: int) -> None:
        clamped = max(NOTE_VELOCITY_MIN, min(NOTE_VELOCITY_MAX, int(value)))
        if clamped == self._velocity:
            return
        self._velocity = clamped
        self.window.set_velocity(self._velocity)
        self._schedule_persist()

    def _on_transpose_changed(self, value: int) -> None:
        clamped = max(TRANSPOSE_MIN, min(TRANSPOSE_MAX, int(value)))
        if clamped == self._transpose:
            return
        self._transpose = clamped
        self.window.set_transpose(self._transpose)
        self._refresh_stats_ui()
        self._schedule_persist()

    def _on_sustain_percent_changed(self, value: int) -> None:
        clamped = max(0, min(100, int(value)))
        if clamped == self._sustain_percent:
            return
        self._sustain_percent = clamped
        self.window.set_sustain_percent(self._sustain_percent)
        self._sync_pedal_event('settings')
        self._refresh_sustain_deadlines()
        self._refresh_stats_ui()
        self._schedule_persist()

    def _on_sustain_fade_changed(self, value: int) -> None:
        clamped = max(0, min(100, int(value)))
        if clamped == self._sustain_fade:
            return
        self._sustain_fade = clamped
        self.window.set_sustain_fade(self._sustain_fade)
        self._apply_sustain_gate_target()
        self._refresh_sustain_deadlines()
        self._refresh_stats_ui()
        self._schedule_persist()

    def _on_hold_space_sustain_changed(self, enabled: bool) -> None:
        mode = bool(enabled)
        if mode == self._hold_space_for_sustain:
            return
        self._hold_space_for_sustain = mode
        self.window.set_hold_space_sustain_mode(self._hold_space_for_sustain)
        self._sync_pedal_event('settings')
        self._apply_sustain_gate_target()
        self._refresh_sustain_deadlines()
        self._refresh_stats_ui()
        self._schedule_persist()

    def _on_show_key_labels_changed(self, enabled: bool) -> None:
        self._show_key_labels = bool(enabled)
        self._sync_piano_label_visibility()
        self._schedule_persist()

    def _on_show_note_labels_changed(self, enabled: bool) -> None:
        self._show_note_labels = bool(enabled)
        self._sync_piano_label_visibility()
        self._schedule_persist()

    def _set_keybind_editor_status(self, text: str = "") -> None:
        self.window.set_keybind_edit_mode(self._keybind_edit_active, text)

    def _on_keybind_edit_action_blocked(self) -> None:
        if not self._keybind_edit_active:
            return
        self._set_keybind_editor_status(
            "Save or discard your key changes to continue.",
        )

    def _on_change_keybinds_requested(self) -> None:
        if self._tutorial_active or self._keybind_edit_active:
            return
        self._stop_local_notes()
        self._keybind_edit_active = True
        self._keybind_selected_note = None
        self._keybind_staging_map_full = dict(self._keybind_committed_map_full)
        self._keybind_edit_undo_stack.clear()
        self.window.piano_widget.set_keybind_edit_mode(True, None)
        self._apply_mode(self._mode, persist=False, mapping_full=self._keybind_staging_map_full)
        self.window.piano_widget.set_label_visibility(True, self._show_note_labels)
        self._set_keybind_editor_status()
        self.window.piano_widget.setFocus()

    def _on_done_keybinds_requested(self) -> None:
        if not self._keybind_edit_active:
            return
        changed_notes = {
            note for note, binding in self._keybind_staging_map_full.items()
            if binding != self._keybind_committed_map_full.get(note)
        }
        changed_notes.update(note for change in self._keybind_edit_undo_stack for note in change)
        for note in changed_notes:
            self._retained_legacy_keybinds.pop(str(note), None)
        self._keybind_committed_map_full = dict(self._keybind_staging_map_full)
        self._custom_keybind_overrides = extract_custom_keybind_overrides(
            self._default_keybind_map_full,
            self._keybind_committed_map_full,
        )
        self._finish_keybind_edit("")
        self._persist_settings_now()

    def _on_reset_keybinds_requested(self) -> None:
        if self._tutorial_active:
            return
        if not self._keybind_edit_active:
            self._on_change_keybinds_requested()
        pending_edits = {note for change in self._keybind_edit_undo_stack for note in change}
        previous = {
            note: self._keybind_staging_map_full[note]
            for note, default in self._default_keybind_map_full.items()
            if self._keybind_staging_map_full[note] != default
            or (str(note) in self._retained_legacy_keybinds and note not in pending_edits)
        }
        if previous:
            self._keybind_edit_undo_stack.append(previous)
            self._keybind_staging_map_full = dict(self._default_keybind_map_full)
            self._apply_mode(self._mode, persist=False, mapping_full=self._keybind_staging_map_full)
            self.window.piano_widget.set_keybind_edit_mode(True, self._keybind_selected_note)
        self._set_keybind_editor_status(
            "Choose Save to keep the default keys. Ctrl+Z undoes the reset."
            if previous else
            "Both layouts already use the default keys.",
        )
        self.window.ensure_settings_target_visible(self.window.keybind_hint_label)
        self.window.piano_widget.setFocus()

    def _on_discard_keybinds_requested(self) -> None:
        if not self._keybind_edit_active:
            return
        self._keybind_staging_map_full = dict(self._keybind_committed_map_full)
        self._finish_keybind_edit("Changes discarded.")

    def _finish_keybind_edit(self, status: str) -> None:
        self._keybind_edit_active = False
        self._keybind_selected_note = None
        self._keybind_edit_undo_stack.clear()
        self.window.piano_widget.set_keybind_edit_mode(False, None)
        self._apply_mode(self._mode, persist=False)
        self.window.piano_widget.set_label_visibility(self._show_key_labels, self._show_note_labels)
        self._set_keybind_editor_status(status)

    def _on_keybind_note_selected(self, note: int) -> None:
        if not self._keybind_edit_active:
            return
        if note not in self._keybind_staging_map_full:
            return
        self._keybind_selected_note = int(note)
        self.window.piano_widget.set_selected_keybind_note(self._keybind_selected_note)
        note_label = self._note_labels.get(self._keybind_selected_note, f"MIDI {self._keybind_selected_note}")
        binding = self._keybind_staging_map_full.get(self._keybind_selected_note)
        binding_label = binding_to_inline_label(binding) if binding is not None else "Unassigned"
        if str(note) in self._retained_legacy_keybinds and not any(
            note in change for change in self._keybind_edit_undo_stack
        ):
            self._set_keybind_editor_status(
                f"The old key for {note_label} isn't recognized. Assign a new one or press Delete to clear it.",
            )
            return
        self._set_keybind_editor_status(
            f"{note_label} ({binding_label}). Press a new key or mouse button, or Delete to clear.",
        )

    def _assign_binding_to_selected_note(self, binding: Binding | None) -> bool:
        if not self._keybind_edit_active or self._keybind_selected_note is None:
            return False
        target_note = int(self._keybind_selected_note)
        if target_note not in self._keybind_staging_map_full:
            return False
        previous_binding = self._keybind_staging_map_full[target_note]
        if binding == previous_binding and str(target_note) not in self._retained_legacy_keybinds:
            note_label = self._note_labels.get(target_note, f"MIDI {target_note}")
            binding_label = binding_to_inline_label(binding) if binding is not None else "Unassigned"
            self._set_keybind_editor_status(
                f"{note_label} already uses {binding_label}." if binding else f"{note_label} has no key assigned.",
            )
            return True
        self._keybind_edit_undo_stack.append({target_note: previous_binding})
        self._keybind_staging_map_full[target_note] = binding
        self._apply_mode(self._mode, persist=False, mapping_full=self._keybind_staging_map_full)
        self.window.piano_widget.set_keybind_edit_mode(True, target_note)
        self.window.piano_widget.set_selected_keybind_note(target_note)
        note_label = self._note_labels.get(target_note, f"MIDI {target_note}")
        binding_label = binding_to_inline_label(binding) if binding is not None else "Unassigned"
        self._set_keybind_editor_status(
            f"{binding_label} now plays {note_label}." if binding else f"Key cleared for {note_label}.",
        )
        return True

    def _undo_last_keybind_assignment(self) -> bool:
        if not self._keybind_edit_active:
            return False
        if not self._keybind_edit_undo_stack:
            self._set_keybind_editor_status("No changes to undo.")
            return True
        previous = self._keybind_edit_undo_stack.pop()
        self._keybind_staging_map_full.update(previous)
        note = next(iter(previous))
        if len(previous) == 1 and note in self._mapping:
            self._keybind_selected_note = note
        self._apply_mode(self._mode, persist=False, mapping_full=self._keybind_staging_map_full)
        self.window.piano_widget.set_keybind_edit_mode(True, self._keybind_selected_note)
        self.window.piano_widget.set_selected_keybind_note(self._keybind_selected_note)
        if len(previous) > 1:
            self._set_keybind_editor_status("Reset undone. Your previous keys are back.")
            return True
        note_label = self._note_labels.get(note, f"MIDI {note}")
        previous_binding = previous[note]
        binding_label = binding_to_inline_label(previous_binding) if previous_binding is not None else "Unassigned"
        self._set_keybind_editor_status(
            f"{binding_label} plays {note_label} again." if previous_binding else f"{note_label} is unassigned again.",
        )
        return True

    def _on_theme_mode_changed(self, mode: str) -> None:
        theme_mode = "light" if mode == "light" else "dark"
        if theme_mode == self._theme_mode:
            return
        self._theme_mode = theme_mode
        self._apply_theme()
        self._schedule_persist()

    def _on_ui_scale_changed(self, scale: float) -> None:
        rounded = normalize_ui_scale(scale)
        if abs(rounded - self._ui_scale) < 0.001:
            return
        self._ui_scale = rounded
        self.window.piano_widget.set_ui_scale(self._ui_scale)
        self.window.set_ui_scale(self._ui_scale)
        self._schedule_persist()

    def _on_piano_style_changed(self, style: str) -> None:
        chosen = normalize_piano_style(style)
        if chosen == self._piano_style:
            return
        self._piano_style = chosen
        self.window.piano_widget.set_piano_style(self._piano_style)
        self.window.set_piano_style(self._piano_style)
        self._schedule_persist()

    def _on_animation_speed_changed(self, speed: str) -> None:
        chosen = speed if speed in ANIMATION_PROFILE else "instant"
        if chosen == self._animation_speed:
            return
        self._animation_speed = chosen
        self.window.piano_widget.set_animation_speed(self._animation_speed)
        self.window.set_animation_speed(self._animation_speed)
        self._schedule_persist()

    def _on_key_color_changed(self, target: str, color: str) -> None:
        clean = str(color).strip().lower()
        if target == "white_key":
            self._white_key_color = clean
        elif target == "white_key_pressed":
            self._white_key_pressed_color = clean
        elif target == "black_key":
            self._black_key_color = clean
        elif target == "black_key_pressed":
            self._black_key_pressed_color = clean
        else:
            return
        self._apply_theme()
        self._schedule_persist()

    def _on_reset_key_colors_requested(self) -> None:
        self._white_key_color = ""
        self._white_key_pressed_color = ""
        self._black_key_color = ""
        self._black_key_pressed_color = ""
        self.window.set_key_color("white_key", "")
        self.window.set_key_color("white_key_pressed", "")
        self.window.set_key_color("black_key", "")
        self.window.set_key_color("black_key_pressed", "")
        self._apply_theme()
        self._schedule_persist()

    def _on_auto_check_updates_changed(self, enabled: bool) -> None:
        self._auto_check_updates = bool(enabled)
        self.window.set_auto_check_updates(self._auto_check_updates)
        self._schedule_persist()

    def _apply_theme(self) -> None:
        base = get_theme(self._theme_mode)
        effective = apply_key_color_overrides(
            base,
            white=self._white_key_color,
            white_pressed=self._white_key_pressed_color,
            black=self._black_key_color,
            black_pressed=self._black_key_pressed_color,
        )
        self.window.set_theme(effective)
        self.window.piano_widget.set_key_colors(
            self._white_key_color,
            self._white_key_pressed_color,
            self._black_key_color,
            self._black_key_pressed_color,
        )
        self.window.set_theme_mode(self._theme_mode)
        self._refresh_stats_ui()

    def _on_settings_toggled(self, visible: bool) -> None:
        if self._tutorial_active:
            return
        self._settings_open = bool(visible)
        self.window.set_settings_visible(self._settings_open)

    def _on_controls_toggled(self, visible: bool) -> None:
        if self._tutorial_active:
            return
        self._controls_open = bool(visible)
        self.window.set_controls_visible(self._controls_open)
        self._schedule_persist()

    def _on_stats_toggled(self, visible: bool) -> None:
        if self._tutorial_active:
            return
        self._show_stats = bool(visible)
        self.window.set_stats_visible(self._show_stats)
        if self._show_stats:
            self._refresh_stats_ui()
        self._schedule_persist()

    def _on_midi_input_device_changed(self, device: str) -> None:
        chosen = str(device).strip()
        if chosen == self._midi_manager.current_device():
            if not chosen:
                self._invalidate_midi_dropdown_refresh()
                if self._midi_input_device:
                    self._midi_input_device = ""
                    self._schedule_persist()
            return
        self._midi_manager.close()
        self._reset_midi_input()
        self._midi_input_device = chosen
        self._restore_midi_input_device(persist=True, show_warning=True)

    def _on_recording_toggled(self, active: bool) -> None:
        if active and self._audio_handoff:
            self.window.set_recording_state(active=self._recorder.is_recording, has_take=self._recorder.has_take())
            return
        if self._recording_save_active:
            self.window.set_recording_state(active=False, has_take=self._recorder.has_take())
            return
        if bool(active):
            self._close_after_recording_save = False
            self._approved_sheet_revision = None
            self._recording_saved = False
            self._recorder.start()
            self._ensure_stats_timer()
            self._recording_started_at = time.monotonic()
            self._recording_elapsed_seconds = 0
            self._record_note_on_for_active_notes()
            self.window.set_recording_state(active=True, has_take=False)
            self.window.set_recording_elapsed(0)
            return
        self._record_note_off_for_active_notes()
        self._recorder.stop()
        if self._recording_started_at > 0.0:
            elapsed = max(0, int(time.monotonic() - self._recording_started_at))
            self._recording_elapsed_seconds = elapsed
        self.window.set_recording_state(active=False, has_take=self._recorder.has_take())
        self.window.set_recording_elapsed(self._recording_elapsed_seconds)

    def _on_save_recording_requested(self, *, close_after=False) -> None:
        if self._recorder.is_recording:
            return
        if self._recording_save_active:
            self.window.show_info("Recording", "A recording export is already in progress.")
            return
        if not self._recorder.has_take():
            self.window.show_info("Recording", "No recording available to save.")
            return
        try:
            path_text, selected_filter = QFileDialog.getSaveFileName(
                self.window,
                "Save Recording",
                str(Path.home() / f"{APP_NAME}_Take.mid"),
                "MIDI / WAV Files (*.mid *.wav);;MIDI Files (*.mid);;WAV Files (*.wav)",
            )
        finally:
            self.window._restore_focus_after_modal()
        if not path_text:
            return
        destination = destination_with_selected_suffix(path_text, selected_filter)
        save_args: dict[str, object] = {}
        if is_wav_destination(destination):
            instrument = self._instrument_by_id.get(self._instrument_id)
            try:
                save_args = wav_export_args(
                    instrument=instrument,
                    bank=self._instrument_bank,
                    preset=self._instrument_preset,
                    master_volume=self._volume,
                )
                if getattr(self.audio_engine, 'piano_recapture_enabled', False):
                    save_args['piano_recapture'] = True
                    if getattr(self.audio_engine, 'piano_half_pedal_enabled', False):
                        save_args['piano_half_pedal'] = True
                        if getattr(self.audio_engine, 'piano_contact_blend_enabled', False):
                            save_args['piano_contact_blend'] = True
            except RuntimeError as exc:
                self.window.show_warning("Recording", str(exc))
                return

        self._recording_save_active = True
        self._close_after_recording_save = close_after
        self._recording_save_stop_event.clear()
        self.window.set_recording_save_busy(True)
        try:
            worker = threading.Thread(
                target=self._recording_save_worker,
                args=(destination, save_args),
                name='OpenPiano recording export',
                daemon=False,
            )
            self._recording_save_thread = worker
            worker.start()
        except Exception as exc:
            self._recording_save_thread = None
            self._finish_recording_save({"error": str(exc)})

    def _recording_save_worker(self, destination: Path, save_args: dict[str, object]) -> None:
        result: dict[str, object] = {"ok": False, "error": "", "path": str(destination)}
        try:
            self._recorder.save_as(
                destination,
                stop_event=self._recording_save_stop_event,
                **save_args,
            )
            result["ok"] = True
        except InterruptedError:
            result["cancelled"] = True
        except Exception as exc:
            result["error"] = str(exc)
        if self._is_shutdown:
            return
        try:
            self._recordingSaveReady.emit(result)
        except RuntimeError:
            return

    def _finish_recording_save(self, result: dict[str, object]) -> None:
        self._recording_save_active = False
        if self._is_shutdown:
            return
        if self._export_close_prompt is not None:
            self._export_close_prompt.reject()
        self.window.set_recording_save_busy(False)
        self.window.set_recording_state(active=False, has_take=self._recorder.has_take())
        if bool(result.get("ok")):
            self._recording_saved = True
            if self._close_after_recording_save:
                QTimer.singleShot(0, self, self._close_after_export)
            else:
                self.window.show_info("Recording", "Recording saved.")
            return
        self._close_after_recording_save = False
        self._approved_sheet_revision = None
        if result.get("cancelled"):
            return
        error = str(result.get("error") or "Unknown error")
        self.window.show_warning(
            "Recording",
            f"Could not save recording:\n{error}",
        )

    def _close_after_export(self) -> None:
        if (self._close_after_recording_save and not self._recording_save_active
                and not self._is_shutdown and QApplication.activeModalWidget() is None):
            self.window.close()

    def _on_all_notes_off_requested(self) -> None:
        self._stop_all_notes()
    def _on_tutorial_requested(self) -> None:
        if self._keybind_edit_active:
            return
        self.start_tutorial()

    def _sync_tutorial_state_from_service(self) -> None:
        self._tutorial_active = self._tutorial_flow.active
        self._tutorial_steps = self._tutorial_flow.steps
        self._tutorial_index = self._tutorial_flow.index

    def start_tutorial(self) -> None:
        if self._tutorial_flow.active:
            return
        if not self._tutorial_flow.start():
            return
        self._sync_tutorial_state_from_service()
        self._tutorial_prev_mode = self._mode
        self._stop_all_notes()
        self.window.set_tutorial_mode(True)
        self._show_tutorial_step()

    def _show_tutorial_step(self) -> None:
        if not self._tutorial_flow.active:
            return
        while self._tutorial_flow.active:
            step = self._tutorial_flow.current_step()
            if step is None:
                break
            mode_value = str(step.get("set_mode", "")).strip()
            if mode_value in ("61", "88"):
                step_mode: PianoMode = "88" if mode_value == "88" else "61"
                if step_mode != self._mode:
                    self._stop_all_notes()
                    self._apply_mode(step_mode, persist=False)
            elif self._tutorial_prev_mode == "61" and self._mode != "61":
                self._stop_all_notes()
                self._apply_mode("61", persist=False)

            target_key = str(step.get("target", "")).strip()
            targets = self.window.tutorialTargets()
            target_widget = targets.get(target_key) if target_key else None
            if target_key and target_widget is None:
                if not self._tutorial_flow.advance():
                    break
                self._sync_tutorial_state_from_service()
                continue
            self.window.show_tutorial_target(target_widget)
            if target_widget is self.window.stats_bar:
                self._refresh_stats_ui()

            self._sync_tutorial_state_from_service()
            self.window.update_tutorial_step(
                title=str(step.get("title", "Tutorial")),
                body=self._format_tutorial_step_body(step),
                index=self._tutorial_index,
                total=len(self._tutorial_steps),
                target_widget=target_widget,
            )
            return

        self._end_tutorial(completed=True)

    def _advance_tutorial(self) -> None:
        if not self._tutorial_flow.active:
            return
        if not self._tutorial_flow.advance():
            self._end_tutorial(completed=True)
            return
        self._sync_tutorial_state_from_service()
        self._show_tutorial_step()

    def _rewind_tutorial(self) -> None:
        if not self._tutorial_flow.active:
            return
        if not self._tutorial_flow.rewind():
            self._show_tutorial_step()
            return
        self._sync_tutorial_state_from_service()
        self._show_tutorial_step()

    def _end_tutorial(self, completed: bool) -> None:
        _ = completed
        if not self._tutorial_flow.active:
            return
        self._tutorial_flow.end()
        if self._mode != self._tutorial_prev_mode:
            self._apply_mode(self._tutorial_prev_mode, persist=False)
        self.window.set_settings_visible(self._settings_open)
        self.window.set_controls_visible(self._controls_open)
        self.window.set_stats_visible(self._show_stats)
        self.window.set_tutorial_mode(False)
        self._sync_tutorial_state_from_service()
        self._restore_midi_snapshot()
        self._sync_pedal_event('panic')
        self._refresh_sustain_deadlines()
        self._mark_stats_dirty()
        self.window.piano_widget.setFocus()

    def _on_website_requested(self) -> None:
        QDesktopServices.openUrl(QUrl(OFFICIAL_WEBSITE_URL))

    def _on_donate_requested(self) -> None:
        QDesktopServices.openUrl(QUrl(DONATE_PAGE_URL))

    def _format_tutorial_step_body(self, step: TutorialStep) -> str:
        if "viewer_body" in step and self.window.sheets.view is not self.window.sheets.editor:
            return str(step["viewer_body"])
        body = str(step.get("body", ""))
        if "{soundfonts_dir}" not in body:
            return body
        soundfonts_dir = localappdata_fonts_dir()
        return body.replace("{soundfonts_dir}", str(soundfonts_dir))

    def _on_background_progress(self, percent: int, message: str) -> None:
        if self._is_shutdown:
            return
        self.window.set_update_progress(int(percent), str(message or ""))

    def _on_reset_defaults_requested(self) -> None:
        if self._tutorial_active:
            return
        self._stop_all_notes()
        self._midi_manager.close()
        self._reset_midi_input()
        defaults = AppSettings()
        self.window.sheet_autosave.setChecked(defaults.sheet_autosave)
        self.window.sheets.preferred_height = defaults.sheet_height
        self.window.sheets.delay = defaults.sheet_delay
        self.window.sheets.speed.setValue(defaults.sheet_speed)
        self.window.sheets.text_percent = defaults.sheet_text_size
        if self.window.sheets.view is self.window.sheets.editor:
            self.window.sheets.size_step.setValue(defaults.sheet_text_size)

        self._mode = defaults.mode
        self._volume = defaults.volume
        self._velocity = defaults.velocity
        self._unavailable_preference = None
        self._show_stats = defaults.show_stats
        self._controls_open = defaults.controls_open
        self._settings_open = False
        self._transpose = defaults.transpose
        self._sustain_percent = defaults.sustain_percent
        self._sustain_fade = defaults.sustain_fade
        self._hold_space_for_sustain = defaults.hold_space_for_sustain
        self._show_key_labels = defaults.show_key_labels
        self._show_note_labels = defaults.show_note_labels
        self._theme_mode = defaults.theme_mode
        self._ui_scale = normalize_ui_scale(defaults.ui_scale)
        self._piano_style = defaults.piano_style
        self._animation_speed = defaults.animation_speed
        self._auto_check_updates = defaults.auto_check_updates
        self._midi_input_device = defaults.midi_input_device
        self._white_key_color = defaults.white_key_color
        self._white_key_pressed_color = defaults.white_key_pressed_color
        self._black_key_color = defaults.black_key_color
        self._black_key_pressed_color = defaults.black_key_pressed_color
        self._window_x = defaults.window_x
        self._window_y = defaults.window_y
        self._default_keybind_map_full = build_default_keybind_map_full()
        self._custom_keybind_overrides = {}
        self._retained_legacy_keybinds = {}
        self._keybind_committed_map_full = dict(self._default_keybind_map_full)
        self._keybind_staging_map_full = dict(self._default_keybind_map_full)
        self._keybind_edit_active = False
        self._keybind_selected_note = None
        self._keybind_edit_undo_stack.clear()
        self._space_override_off = False
        self._sustain_gate_percent = self._sustain_gate_target()
        self._kps_events.clear()

        self._apply_theme()
        self._apply_ui_state_to_window()
        self._apply_desired_volume()
        self._apply_mode(self._mode, persist=False)
        self._refresh_instruments()
        self._refresh_midi_inputs()
        self._restore_midi_input_device(persist=False, show_warning=False)
        fallback = select_fallback_instrument(self._instruments)
        if fallback is not None:
            if self._apply_instrument_selection(
                fallback.id,
                defaults.instrument_bank,
                defaults.instrument_preset,
                persist=True,
            ):
                self._reset_request_serial = self._audio_request.serial
        elif not self.audio_available:
            self._instrument_id = ""
            self._instrument_bank = defaults.instrument_bank
            self._instrument_preset = defaults.instrument_preset
            self._available_programs = {}
            self._available_program_names = {}
            self._set_bank_preset_options([], [], 0, 0)
        self._refresh_stats_ui()
        self._schedule_persist()

    def _on_mouse_note_pressed(self, base_note: int) -> None:
        if self._audio_handoff:
            self._ignore_mouse_until_release = True
            return
        if self._ignore_mouse_until_release:
            return
        if self._tutorial_active or self._keybind_edit_active:
            return
        self._current_mouse_base_note = int(base_note)
        self._activate_mouse_source(self._current_mouse_base_note)

    def _on_mouse_note_released(self, _base_note: int) -> None:
        self._ignore_mouse_until_release = False
        if self._tutorial_active or self._keybind_edit_active:
            return
        self._release_mouse_source()

    def _on_mouse_drag_note_changed(self, base_note: object) -> None:
        if base_note is None and not self.window.piano_widget._mouse_pressed:
            self._ignore_mouse_until_release = False
        if self._audio_handoff or self._ignore_mouse_until_release:
            return
        if self._tutorial_active or self._keybind_edit_active:
            return
        if base_note is None:
            self._current_mouse_base_note = None
            self._release_mouse_source()
            return
        if not isinstance(base_note, int):
            return
        if self._current_mouse_base_note == base_note:
            return
        self._current_mouse_base_note = base_note
        self._activate_mouse_source(base_note)

    def _activate_mouse_source(self, base_note: int) -> None:
        if self._audio_handoff:
            return
        source = "mouse"
        previous = self._source_to_sounding_note.pop(source, None)
        if previous is not None:
            self._release_note_source(previous, source)
        sounding = int(base_note)
        self._source_to_sounding_note[source] = sounding
        self._activate_note(sounding, source, velocity=self._velocity)
        self._record_kps_event()
        self._mark_stats_dirty()

    def _release_mouse_source(self) -> None:
        self._release_source("mouse")

    def _activate_external_source(self, base_note: int, source: str, velocity: int = 100, *,
                                  timestamp: float | None = None) -> None:
        if getattr(self, '_audio_handoff', False):
            return
        previous = self._source_to_sounding_note.pop(source, None)
        if previous is not None:
            self._release_note_source(previous, source, timestamp=timestamp)
        sounding = (max(0, min(127, int(base_note) + self._transpose))
                    if source.startswith('midi:') else self._apply_transpose(base_note))
        self._source_to_sounding_note[source] = sounding
        self._activate_note(sounding, source, velocity=velocity, timestamp=timestamp)
        self._record_kps_event()
        self._mark_stats_dirty()

    def _release_source(self, source: str, *, timestamp: float | None = None) -> None:
        sounding = self._source_to_sounding_note.pop(source, None)
        if sounding is None:
            return
        self._release_note_source(sounding, source, timestamp=timestamp)
        self._mark_stats_dirty()

    def _is_main_window_key_context(self, watched: QObject) -> bool:
        if QApplication.activeModalWidget() is not None:
            return False
        if watched is self.window or watched is self.window.piano_widget:
            return True
        if is_descendant_of(watched, self.window):
            return True
        focus = QApplication.focusWidget()
        if focus is None:
            return False
        if focus is self.window or focus is self.window.piano_widget:
            return True
        return is_descendant_of(focus, self.window)

    def _should_route_piano_key_event(self, event: QKeyEvent) -> bool:
        if self._tutorial_active or self._keybind_edit_active:
            return True
        if int(event.key()) in {int(Qt.Key.Key_Tab), int(Qt.Key.Key_Backtab)}:
            return False
        focus = QApplication.focusWidget()
        return focus is None or focus is self.window or focus is self.window.piano_widget

    def _confirm_window_close(self) -> bool:
        empty_recording = self._recorder.is_recording and not self._recorder.has_take()
        if not empty_recording and not self._confirm_recording_close():
            return False
        sheets = self.window.sheets
        document = sheets.editor.document()
        if self._approved_sheet_revision != document.revision() and not sheets.allow_replace(closing=True):
            return False
        if empty_recording:
            self._approved_sheet_revision = document.revision()
            return self._confirm_recording_close()
        return True

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.ApplicationActivate:
            self._refresh_keyboard_layout()
        if self._close_after_recording_save and watched is self.window and event.type() == QEvent.WindowUnblocked:
            QTimer.singleShot(0, self, self._close_after_export)
        if watched is self.window and event.type() == QEvent.Close:
            self._close_after_recording_save = False
            if not self._is_shutdown and not self._update_close_approved:
                if not self._confirm_window_close():
                    if not self._close_after_recording_save:
                        self._approved_sheet_revision = None
                    event.ignore()
                    return True
            self.shutdown()
            return False
        if watched is self.window and event.type() == QEvent.Move:
            self._on_window_moved()
            return False
        if event.type() in {QEvent.ApplicationDeactivate, QEvent.WindowDeactivate}:
            self._stop_local_notes()
            self._refresh_stats_ui()
            return False
        if event.type() == QEvent.FocusOut and (watched is self.window or watched is self.window.piano_widget):
            self._stop_local_notes()
            self._refresh_stats_ui()
            return False

        if self._keybind_edit_active and event.type() == QEvent.MouseButtonPress:
            if self._is_main_window_key_context(watched):
                mouse_event = event
                if isinstance(mouse_event, QMouseEvent):
                    target = self.window.event_widget_at_pointer(watched, mouse_event)
                    if not self.window.is_keybind_edit_allowed_target(target):
                        self._on_keybind_edit_action_blocked()
                        mouse_event.accept()
                        return True
                    if is_descendant_of(target, self.window.piano_widget) and self._handle_keybind_mouse_press_event(mouse_event):
                        return True

        if not self._keybind_edit_active and isinstance(event, QMouseEvent):
            if event.type() == QEvent.MouseButtonPress and is_descendant_of(watched, self.window.piano_widget):
                if self._handle_mouse_binding_press(event):
                    return True
            elif event.type() == QEvent.MouseButtonRelease:
                if self._handle_mouse_binding_release(event):
                    return True

        if event.type() == QEvent.KeyPress:
            if not self._is_main_window_key_context(watched):
                return super().eventFilter(watched, event)
            key_event = event                            
            if isinstance(key_event, QKeyEvent):
                if not self._should_route_piano_key_event(key_event):
                    return super().eventFilter(watched, event)
                return self._handle_key_press_event(key_event)
        if event.type() == QEvent.KeyRelease:
            if not self._is_main_window_key_context(watched):
                return super().eventFilter(watched, event)
            key_event = event                            
            if isinstance(key_event, QKeyEvent):
                if not self._should_route_piano_key_event(key_event):
                    return super().eventFilter(watched, event)
                return self._handle_key_release_event(key_event)
        return super().eventFilter(watched, event)

    def _step_volume(self, delta: float) -> None:
        self._on_volume_changed(self._volume + delta)

    def _step_transpose(self, delta: int) -> None:
        self._on_transpose_changed(self._transpose + delta)

    def _set_space_pressed(self, pressed: bool) -> None:
        if self._space_override_off == pressed:
            return
        self._space_override_off = pressed
        self._sync_pedal_event('space')
        if self._pedal_state.controls_damping:
            self._refresh_sustain_deadlines()
        self._apply_sustain_gate_target()
        self._mark_stats_dirty()

    def _handle_key_press_event(self, event: QKeyEvent) -> bool:
        key = int(event.key())
        if self._tutorial_active:
            if key == int(Qt.Key.Key_Escape) and not event.isAutoRepeat():
                self._end_tutorial(completed=False)
            return True
        if self._keybind_edit_active:
            if event.isAutoRepeat():
                return True
            modifiers = event.modifiers()
            if (
                bool(modifiers & Qt.ControlModifier)
                and not bool(modifiers & Qt.AltModifier)
                and int(event.key()) == int(Qt.Key.Key_Z)
            ):
                return self._undo_last_keybind_assignment()
            if key == int(Qt.Key.Key_Delete) and not self._is_keypad_event(event):
                if self._keybind_selected_note is None:
                    self._set_keybind_editor_status("Select the piano key you want to clear.")
                else:
                    self._assign_binding_to_selected_note(None)
                return True
            binding = self._binding_from_key_event(event)
            if binding is None:
                self._set_keybind_editor_status("This key can't be assigned. Try another.")
                return True
            reserved = binding_reserved_reason(binding)
            if reserved:
                self._set_keybind_editor_status(reserved)
                return True
            if self._keybind_selected_note is None:
                self._set_keybind_editor_status("Select a piano key first.")
                return True
            self._assign_binding_to_selected_note(binding)
            return True
        if key in {int(Qt.Key.Key_Tab), int(Qt.Key.Key_Backtab)}:
            return True
        if key == int(Qt.Key.Key_Left) and not self._is_keypad_event(event):
            self._step_transpose(-1)
            return True
        if key == int(Qt.Key.Key_Right) and not self._is_keypad_event(event):
            self._step_transpose(+1)
            return True
        if key == int(Qt.Key.Key_Up) and not self._is_keypad_event(event):
            self._step_volume(+0.02)
            return True
        if key == int(Qt.Key.Key_Down) and not self._is_keypad_event(event):
            self._step_volume(-0.02)
            return True

        if key == int(Qt.Key.Key_Space):
            if not event.isAutoRepeat():
                self._set_space_pressed(True)
            return True

        binding = self._binding_from_key_event(event)
        if binding is None:
            return False
        if event.isAutoRepeat():
            return True
        keycodes = self._event_keycodes(event)
        handled = self._handle_binding_press(binding, keycodes)
        if handled:
            self._record_kps_event()
            self._mark_stats_dirty()
        return handled

    def _handle_key_release_event(self, event: QKeyEvent) -> bool:
        key = int(event.key())
        if self._tutorial_active:
            return True
        if self._keybind_edit_active:
            return True
        if key in {int(Qt.Key.Key_Tab), int(Qt.Key.Key_Backtab)}:
            return True
        if key in {
            int(Qt.Key.Key_Left),
            int(Qt.Key.Key_Right),
            int(Qt.Key.Key_Up),
            int(Qt.Key.Key_Down),
        } and not self._is_keypad_event(event):
            return True

        if key == int(Qt.Key.Key_Space):
            if not event.isAutoRepeat():
                self._set_space_pressed(False)
            return True

        if event.isAutoRepeat():
            return True
        keycodes = self._event_keycodes(event)
        binding = self._binding_from_key_event(event)
        handled = self._handle_binding_release(keycodes, binding)
        if handled:
            self._mark_stats_dirty()
        return handled

    @staticmethod
    def _is_keypad_event(event: QKeyEvent) -> bool:
        return bool(event.modifiers() & Qt.KeypadModifier) or is_keypad_scan_code(int(event.nativeScanCode()))

    @staticmethod
    def _event_keycodes(event: QKeyEvent) -> tuple[int, ...]:
        native = normalize_scan_code(int(event.nativeScanCode()))
        if native:
            return ((1 << 32) | native,)
        key = int(event.key())
        keypad = bool(event.modifiers() & Qt.KeypadModifier)
        return ((1 << 33) | (int(keypad) << 30) | key,) if key > 0 else ()

    @staticmethod
    def _normalize_keycodes(keycodes: int | tuple[int, ...]) -> tuple[int, ...]:
        if isinstance(keycodes, int):
            return (int(keycodes),)
        normalized: list[int] = []
        for code in keycodes:
            value = int(code)
            if value not in normalized:
                normalized.append(value)
        return tuple(normalized)

    def _binding_from_key_event(self, event: QKeyEvent) -> Binding | None:
        modifiers = event.modifiers()
        if modifiers & Qt.MetaModifier:
            return None
        native = int(event.nativeScanCode())
        if native:
            return normalize_key_event_physical(
                native,
                shift=bool(modifiers & Qt.ShiftModifier),
                ctrl=bool(modifiers & Qt.ControlModifier),
                alt=bool(modifiers & Qt.AltModifier),
            )
        key = int(event.key())
        named_keys = {
            int(Qt.Key.Key_Space): "space", int(Qt.Key.Key_Tab): "tab",
            int(Qt.Key.Key_Backtab): "tab", int(Qt.Key.Key_Escape): "escape",
            int(Qt.Key.Key_Delete): "delete", int(Qt.Key.Key_Backspace): "backspace",
            int(Qt.Key.Key_Left): "left", int(Qt.Key.Key_Right): "right",
            int(Qt.Key.Key_Up): "up", int(Qt.Key.Key_Down): "down",
            int(Qt.Key.Key_Return): "return", int(Qt.Key.Key_Enter): "enter",
            int(Qt.Key.Key_Insert): "insert", int(Qt.Key.Key_Home): "home",
            int(Qt.Key.Key_End): "end", int(Qt.Key.Key_PageUp): "pageup",
            int(Qt.Key.Key_PageDown): "pagedown",
        }
        if int(Qt.Key.Key_F1) <= key <= int(Qt.Key.Key_F24):
            key_name = f"f{key - int(Qt.Key.Key_F1) + 1}"
        else:
            key_name = named_keys.get(key) or self._key_name_from_event(event)
        return normalize_key_event_physical(
            int(event.nativeScanCode()),
            shift=bool(modifiers & Qt.ShiftModifier),
            ctrl=bool(modifiers & Qt.ControlModifier),
            alt=bool(modifiers & Qt.AltModifier),
            key_name=key_name,
            keypad=bool(modifiers & Qt.KeypadModifier),
        )

    def _handle_keybind_mouse_press_event(self, event: QMouseEvent) -> bool:
        if not self._keybind_edit_active:
            return False
        button = event.button()
        if button == Qt.MouseButton.LeftButton:
            return False
        button_name_map = {
            Qt.MouseButton.RightButton: "right",
            Qt.MouseButton.MiddleButton: "middle",
            Qt.MouseButton.BackButton: "x1",
            Qt.MouseButton.ForwardButton: "x2",
        }
        button_name = button_name_map.get(button, str(button).split(".")[-1])
        modifiers = event.modifiers()
        binding = normalize_mouse_binding(
            button_name,
            shift=bool(modifiers & Qt.ShiftModifier),
            ctrl=bool(modifiers & Qt.ControlModifier),
            alt=bool(modifiers & Qt.AltModifier),
        )
        if binding is None:
            event.accept()
            return True
        if self._keybind_selected_note is None:
            self._set_keybind_editor_status("Select a piano key first.")
            event.accept()
            return True
        self._assign_binding_to_selected_note(binding)
        event.accept()
        return True

    def _handle_mouse_binding_press(self, event: QMouseEvent) -> bool:
        if self._tutorial_active or self._audio_handoff:
            return False
        names = {Qt.MouseButton.RightButton: 'right', Qt.MouseButton.MiddleButton: 'middle',
                 Qt.MouseButton.BackButton: 'x1', Qt.MouseButton.ForwardButton: 'x2'}
        token = names.get(event.button())
        if token is None:
            return False
        mods = event.modifiers()
        binding = normalize_mouse_binding(token, ctrl=bool(mods & Qt.ControlModifier),
            shift=bool(mods & Qt.ShiftModifier), alt=bool(mods & Qt.AltModifier))
        if binding is None or not self._handle_binding_press(binding, ()):
            return False
        self._mouse_button_bindings[int(event.button().value)] = binding
        self._record_kps_event()
        self._mark_stats_dirty()
        event.accept()
        return True

    def _handle_mouse_binding_release(self, event: QMouseEvent) -> bool:
        binding = self._mouse_button_bindings.pop(int(event.button().value), None)
        if binding is None:
            return False
        self._handle_binding_release((), binding)
        event.accept()
        return True

    @staticmethod
    def _key_name_from_event(event: QKeyEvent) -> str:
        key = int(event.key())
        key_a = int(Qt.Key.Key_A)
        key_z = int(Qt.Key.Key_Z)
        key_0 = int(Qt.Key.Key_0)
        key_9 = int(Qt.Key.Key_9)

        if key_a <= key <= key_z:
            return chr(ord("a") + (key - key_a))
        if key_0 <= key <= key_9:
            return str(key - key_0)

        key_names: dict[int, str] = {
            int(Qt.Key.Key_Exclam): "exclam",
            int(Qt.Key.Key_At): "at",
            int(Qt.Key.Key_NumberSign): "numbersign",
            int(Qt.Key.Key_Dollar): "dollar",
            int(Qt.Key.Key_Percent): "percent",
            int(Qt.Key.Key_AsciiCircum): "asciicircum",
            int(Qt.Key.Key_Ampersand): "ampersand",
            int(Qt.Key.Key_Asterisk): "asterisk",
            int(Qt.Key.Key_ParenLeft): "parenleft",
            int(Qt.Key.Key_ParenRight): "parenright",
        }
        if key in key_names:
            return key_names[key]

        text = event.text().strip()
        return text.lower() if len(text) == 1 else ""

    def _source_for_binding(self, binding: Binding) -> str:
        source, token, ctrl, shift, alt = binding
        return f"bind:{source}:{token}:{1 if ctrl else 0}:{1 if shift else 0}:{1 if alt else 0}"

    def _apply_transpose(self, base_note: int) -> int:
        return clamp_transposed_note(base_note, self._transpose, self._mode_min, self._mode_max)

    def _audio_note_on_safe(self, midi_note: int, velocity: int) -> None:
        try:
            self.audio_engine.note_on(midi_note, velocity=velocity)
        except Exception as exc:
            self._report_audio_error(exc)

    def _audio_note_off_safe(self, midi_note: int) -> None:
        try:
            self.audio_engine.note_off(midi_note)
        except Exception as exc:
            self._report_audio_error(exc)

    def _physical_key_release(self, midi_note: int, timestamp: float) -> None:
        try:
            release = getattr(self.audio_engine, 'key_release', None)
            if callable(release):
                release(midi_note)
        except Exception as exc:
            self._report_audio_error(exc)
        self._recorder.add_key_release(midi_note, timestamp=timestamp)

    def _audio_all_notes_off_safe(self) -> None:
        if getattr(self, '_audio_handoff', False):
            return
        try:
            self.audio_engine.all_notes_off()
        except Exception as exc:
            self._report_audio_error(exc)

    def _register_binding_keycodes(self, binding: Binding, keycodes: tuple[int, ...]) -> None:
        stored = self._binding_to_keycodes.setdefault(binding, set())
        for keycode in keycodes:
            previous = self._keycode_to_binding.get(keycode)
            if previous is not None and previous != binding:
                previous_codes = self._binding_to_keycodes.get(previous)
                if previous_codes is not None:
                    previous_codes.discard(keycode)
                    if not previous_codes:
                        self._binding_to_keycodes.pop(previous, None)
            self._keycode_to_binding[keycode] = binding
            stored.add(keycode)

    def _remove_binding_keycodes(self, binding: Binding) -> None:
        keycodes = self._binding_to_keycodes.pop(binding, set())
        for keycode in keycodes:
            if self._keycode_to_binding.get(keycode) == binding:
                self._keycode_to_binding.pop(keycode, None)

    @staticmethod
    def _release_candidates(binding_hint: Binding | None) -> tuple[Binding, ...]:
        if binding_hint is None:
            return ()
        source, token, _, _, _ = binding_hint
        candidates: list[Binding] = [binding_hint]
        if source == "keyboard":
            for ctrl in (False, True):
                for shift in (False, True):
                    for alt in (False, True):
                        candidate: Binding = (source, token, ctrl, shift, alt)
                        if candidate not in candidates:
                            candidates.append(candidate)
        deduped: list[Binding] = []
        for candidate in candidates:
            if candidate not in deduped:
                deduped.append(candidate)
        return tuple(deduped)

    def _resolve_binding_from_keycodes(self, keycodes: tuple[int, ...]) -> Binding | None:
        for keycode in keycodes:
            binding = self._keycode_to_binding.get(keycode)
            if binding is not None:
                return binding
        return None

    def _handle_binding_press(self, binding: Binding, keycodes: int | tuple[int, ...]) -> bool:
        if getattr(self, '_audio_handoff', False):
            return False
        base_notes = self._binding_to_notes.get(binding, ())
        if not base_notes:
            return False
        if binding in self._active_bindings:
            return False

        source = self._source_for_binding(binding)
        self._active_bindings.add(binding)
        source_keys: list[str] = []
        normalized_keycodes = self._normalize_keycodes(keycodes)
        self._register_binding_keycodes(binding, normalized_keycodes)
        for base_note in base_notes:
            sounding_note = self._apply_transpose(base_note)
            source_key = f"{source}:{base_note}"
            source_keys.append(source_key)
            self._source_to_sounding_note[source_key] = sounding_note
            self._activate_note(sounding_note, source_key, velocity=self._velocity)
        self._active_binding_sources[binding] = tuple(source_keys)
        return True

    def _handle_binding_release(self, keycodes: int | tuple[int, ...], binding_hint: Binding | None = None) -> bool:
        normalized_keycodes = self._normalize_keycodes(keycodes)
        binding = self._resolve_binding_from_keycodes(normalized_keycodes)
        if binding is None:
            for candidate in self._release_candidates(binding_hint):
                if candidate in self._active_bindings:
                    binding = candidate
                    break
        if binding is None or binding not in self._active_bindings:
            return False

        self._remove_binding_keycodes(binding)
        self._active_bindings.discard(binding)
        sources = self._active_binding_sources.pop(binding, ())
        released = False
        for source in sources:
            sounding_note = self._source_to_sounding_note.pop(source, None)
            if sounding_note is None:
                continue
            self._release_note_source(sounding_note, source)
            released = True
        return released

    def _activate_note(self, note: int, source: str, velocity: int = 100, *,
                       timestamp: float | None = None) -> None:
        if getattr(self, '_audio_handoff', False):
            return
        if note not in self._note_sources:
            self._note_velocities[int(note)] = max(1, min(127, int(velocity)))
        self._note_lifecycle.activate_note(
            note,
            source,
            velocity,
            note_on=self._audio_note_on_safe,
            record_note_on=lambda midi_note, vel, ts: self._recorder.add_note_on(midi_note, velocity=vel, timestamp=ts),
            set_pressed=self.window.piano_widget.set_pressed,
            now=timestamp,
        )
        self._update_sustain_timer_state()

    def _release_note_source(self, note: int, source: str, *, timestamp: float | None = None) -> None:
        effective_sustain = self._effective_sustain_percent()
        self._note_lifecycle.release_note_source(
            note,
            source,
            sustain_percent=effective_sustain,
            sustain_temporarily_off=effective_sustain <= 0,
            stop_note=(self._stop_note if timestamp is None else
                       lambda key: self._stop_note(key, timestamp=timestamp)),
            set_pressed=self.window.piano_widget.set_pressed,
            key_release=self._physical_key_release,
            now=timestamp,
        )
        self._update_sustain_timer_state()

    def _stop_note(self, note: int, *, timestamp: float | None = None) -> None:
        self._note_velocities.pop(int(note), None)
        self._note_lifecycle.stop_note(
            note,
            note_off=self._audio_note_off_safe,
            record_note_off=lambda midi_note, ts: self._recorder.add_note_off(midi_note, timestamp=ts, key_release_fallback=False),
            set_pressed=self.window.piano_widget.set_pressed,
            now=timestamp,
        )

    def _record_note_on_for_active_notes(self) -> None:
        if not self._recorder.is_recording:
            return
        capture = getattr(self.audio_engine, 'recording_piano_preroll', None)
        preroll = False
        if callable(capture):
            preroll = self._recorder.capture_piano_preroll(capture(self._recorder._start_time))
        if hasattr(self, '_pedal_state'):
            self._sync_pedal_event('snapshot')
        notes = set(self._note_sources.keys()) | set(self._sustained_notes.keys())
        if not notes:
            return
        timestamp = time.monotonic()
        for note in notes:
            velocity = self._note_velocities.get(int(note), self._velocity)
            strike = self._note_lifecycle.strikes.get(int(note))
            self._recorder.add_note_on(int(note), velocity=max(1, min(127, int(velocity))),
                timestamp=timestamp, key_held=note in self._note_sources,
                strike_age_seconds=max(0.0, timestamp-strike.started_at) if strike is not None else 0.0,
                midi_only_snapshot=preroll)

    def _release_all_sustained(self, *, timestamp: float | None = None) -> None:
        self._note_lifecycle.release_all_sustained(
            stop_note=(self._stop_note if timestamp is None else
                       lambda key: self._stop_note(key, timestamp=timestamp)))

    def _sustain_gate_target(self) -> float:
        return 0.0 if self._is_sustain_temporarily_off() else 100.0

    def _sustain_gate_step(self) -> float:
        fade = max(0, min(100, int(self._sustain_fade)))
        if fade <= 0:
            return 100.0
        duration_ms = 12.0 + (float(fade) / 100.0) * 776.0
        return max(0.1, (float(SUSTAIN_TICK_MS) / duration_ms) * 100.0)

    def _effective_sustain_percent(self) -> int:
        if self._pedal_state.controls_damping:
            return 100 if self._pedal_state.down else 0
        base = max(0, min(100, int(self._sustain_percent)))
        gate = max(0.0, min(100.0, float(self._sustain_gate_percent)))
        return max(0, min(100, int(round(base * (gate / 100.0)))))

    def _apply_sustain_gate_target(self) -> bool:
        target = self._sustain_gate_target()
        current = float(self._sustain_gate_percent)
        if self._sustain_fade <= 0:
            if abs(current - target) <= 0.001:
                return False
            previous_effective = self._effective_sustain_percent()
            self._sustain_gate_percent = target
            current_effective = self._effective_sustain_percent()
            if current_effective != previous_effective:
                self._refresh_sustain_deadlines()
            if current_effective <= 0 and self._sustained_notes:
                self._release_all_sustained()
            self._update_sustain_timer_state()
            return True
        self._update_sustain_timer_state()
        return False

    def _update_sustain_timer_state(self) -> None:
        gate_is_moving = abs(float(self._sustain_gate_percent) - self._sustain_gate_target()) > 0.001
        deadlines = [deadline for deadline in self._sustained_notes.values() if deadline is not None]
        deadline_timer = getattr(self, '_sustain_deadline_timer', None)
        if deadline_timer is not None:
            if deadlines:
                delay_ms = max(1, math.ceil((min(deadlines) - time.monotonic()) * 1000))
                deadline_timer.start(min(2147483647, delay_ms))
            else:
                deadline_timer.stop()
        should_run = gate_is_moving or (deadline_timer is None and bool(deadlines))
        if should_run and not self._sustain_timer.isActive():
            self._sustain_timer.start()
        elif not should_run and self._sustain_timer.isActive():
            self._sustain_timer.stop()

    def _expire_sustain_notes(self) -> None:
        if self._is_shutdown:
            return
        now = time.monotonic()
        expired = [note for note, deadline in self._sustained_notes.items()
                   if deadline is not None and deadline <= now]
        for note in expired:
            self._stop_note(note)
        if expired:
            self._mark_stats_dirty()
        self._update_sustain_timer_state()

    def _advance_sustain_gate(self) -> bool:
        target = self._sustain_gate_target()
        current = float(self._sustain_gate_percent)
        if abs(current - target) <= 0.001:
            return False
        step = self._sustain_gate_step()
        if target > current:
            next_value = min(target, current + step)
        else:
            next_value = max(target, current - step)
        if abs(next_value - current) <= 0.001:
            return False
        previous_effective = self._effective_sustain_percent()
        self._sustain_gate_percent = next_value
        current_effective = self._effective_sustain_percent()
        if current_effective != previous_effective:
            self._refresh_sustain_deadlines()
        if current_effective <= 0 and self._sustained_notes:
            self._release_all_sustained()
        return True

    def _record_note_off_for_active_notes(self) -> None:
        if not self._recorder.is_recording:
            return
        notes = set(self._note_sources.keys()) | set(self._sustained_notes.keys())
        if not notes:
            return
        timestamp = time.monotonic()
        for note in notes:
            self._recorder.add_note_off(note, timestamp=timestamp, key_release_fallback=False, damping_resonance=False)

    def _stop_local_notes(self) -> None:
        for source in tuple(self._source_to_sounding_note):
            if not source.startswith('midi:'):
                self._source_to_sounding_note.pop(source)
        self._note_lifecycle.discard_sources(lambda source: not source.startswith('midi:'),
            stop_note=self._stop_note, set_pressed=self.window.piano_widget.set_pressed)
        self._active_bindings.clear()
        self._active_binding_sources.clear()
        self._keycode_to_binding.clear()
        self._binding_to_keycodes.clear()
        self._mouse_button_bindings.clear()
        self._current_mouse_base_note = None
        if self._space_override_off:
            self._space_override_off = False
            self._sync_pedal_event('space')
            self._apply_sustain_gate_target()
            self._refresh_sustain_deadlines()
        self._update_sustain_timer_state()
        self._mark_stats_dirty()

    def _stop_all_notes(self, *, preserve_pedal: bool = False,
                        timestamp: float | None = None, midi_cutoff: int | None = None) -> None:
        self._midi_input_epoch += 1
        snapshot = getattr(self._midi_manager, 'input_snapshot', None)
        if midi_cutoff is None and callable(snapshot):
            _, midi_cutoff, pedals = snapshot()
            if preserve_pedal and pedals:
                self._midi_pedal_values = pedals
                self._pedal_state.set_midi(max(pedals.values()))
        if midi_cutoff is not None:
            self._midi_sequence_cutoff = max(getattr(self, '_midi_sequence_cutoff', 0), midi_cutoff)
        physical_pedal = self._pedal_state.midi_value
        space_down = self._space_override_off
        restore_automatic = self._pedal_state.restore_automatic_after_space
        space_was_overridden = self._space_override_off
        previous_gate = float(self._sustain_gate_percent)
        self._active_bindings.clear()
        getattr(self, '_mouse_button_bindings', {}).clear()
        self._active_binding_sources.clear()
        self._keycode_to_binding.clear()
        self._binding_to_keycodes.clear()
        self._source_to_sounding_note.clear()
        self._current_mouse_base_note = None
        self._space_override_off = False
        if self._pedal_state.controls_damping:
            self._pedal_state.set_midi(0)
        self._pedal_state.space_down = False
        self._sync_pedal_event('panic', 0, timestamp=timestamp)
        self._sustain_gate_percent = self._sustain_gate_target()
        self._note_lifecycle.stop_all_notes(
            recorder_is_recording=self._recorder.is_recording,
            record_note_off=lambda midi_note, ts: self._recorder.add_note_off(midi_note, timestamp=ts,
                key_release_fallback=False, damping_resonance=False),
            set_pressed=self.window.piano_widget.set_pressed,
            all_notes_off=self._audio_all_notes_off_safe,
            record_all_notes_off=lambda ts: self._recorder.add_all_notes_off(timestamp=ts),
            now=timestamp,
        )
        self._note_velocities.clear()
        if restore_automatic:
            self._pedal_state.reset()
            self._sync_pedal_event('disconnect', 0)
        if preserve_pedal:
            if physical_pedal is not None:
                self._pedal_state.set_midi(physical_pedal)
            self._space_override_off = space_down
            self._sync_pedal_event('panic', timestamp=timestamp)
            self._sustain_gate_percent = self._sustain_gate_target()
        self.window.piano_widget.clear_effects()
        self._update_sustain_timer_state()
        if space_was_overridden or abs(previous_gate - self._sustain_gate_percent) > 0.001:
            self._mark_stats_dirty()

    def _refresh_sustain_deadlines(self, *, timestamp: float | None = None) -> None:
        effective_sustain = self._effective_sustain_percent()
        self._note_lifecycle.refresh_sustain_deadlines(
            sustain_percent=effective_sustain,
            sustain_temporarily_off=effective_sustain <= 0,
            release_all_sustained=lambda: self._release_all_sustained(timestamp=timestamp),
            now=timestamp,
        )
        if self._pedal_state.restore_automatic_after_space and not self._pedal_state.space_down:
            self._pedal_state.reset()
            self._sync_pedal_event('disconnect', 0)
        self._update_sustain_timer_state()

    def _record_kps_event(self) -> None:
        now = time.monotonic()
        self._kps_events.append(now)
        trim_kps_events(self._kps_events, KPS_WINDOW_SECONDS, now=now)
        self._ensure_stats_timer()

    def _collect_stats(self) -> dict[str, str]:
        effective_sustain = self._effective_sustain_percent()
        return collect_stats_values(
            volume=self._volume,
            sustain_percent=effective_sustain,
            sustain_temporarily_off=effective_sustain <= 0,
            transpose=self._transpose,
            note_sources=self._note_sources,
            sustained_notes=self._sustained_notes,
            kps_events=self._kps_events,
            kps_window_seconds=KPS_WINDOW_SECONDS,
            stats_order=STATS_ORDER,
        )

    def _refresh_stats_ui(self) -> None:
        values = self._collect_stats()
        sustain_active = self._effective_sustain_percent() > 0
        self.window.set_stats_values(values, sustain_active=sustain_active)
        self._stats_dirty = False

    def _flush_pending_stats(self) -> None:
        if self._stats_dirty or self._recorder.is_recording or self._kps_events:
            self._refresh_stats_ui()

    def _mark_stats_dirty(self) -> None:
        self._stats_dirty = True
        if not self._stats_refresh_timer.isActive():
            self._stats_refresh_timer.start()

    def _ensure_stats_timer(self) -> None:
        if not self._stats_timer.isActive():
            self._stats_timer.start()

    def _on_stats_tick(self) -> None:
        if self._recorder.is_recording and self._recording_started_at > 0.0:
            elapsed = max(0, int(time.monotonic() - self._recording_started_at))
            if elapsed != self._recording_elapsed_seconds:
                self._recording_elapsed_seconds = elapsed
                self.window.set_recording_elapsed(elapsed)
        if self._stats_dirty or self._recorder.is_recording or self._kps_events:
            self._flush_pending_stats()
        if not self._recorder.is_recording and not self._kps_events:
            self._stats_timer.stop()

    def _on_sustain_tick(self) -> None:
        transition_changed = self._advance_sustain_gate()
        if getattr(self, '_sustain_deadline_timer', None) is not None:
            if transition_changed:
                self._mark_stats_dirty()
            self._update_sustain_timer_state()
            return
        effective_sustain = self._effective_sustain_percent()
        if effective_sustain <= 0:
            if self._sustained_notes:
                self._release_all_sustained()
                self._refresh_stats_ui()
                self._update_sustain_timer_state()
                return
            if transition_changed:
                self._refresh_stats_ui()
            self._update_sustain_timer_state()
            return
        if not self._sustained_notes:
            if transition_changed:
                self._refresh_stats_ui()
            self._update_sustain_timer_state()
            return

        now = time.monotonic()
        expired = [
            note
            for note, deadline in self._sustained_notes.items()
            if deadline is not None and now >= deadline
        ]
        if not expired:
            if transition_changed:
                self._refresh_stats_ui()
            self._update_sustain_timer_state()
            return
        for note in expired:
            self._stop_note(note)
        self._refresh_stats_ui()
        self._update_sustain_timer_state()

    def _schedule_persist(self) -> None:
        self._save_timer.start()

    def _persist_settings_now(self) -> None:
        instrument, bank, preset = self._unavailable_preference or (
            self._instrument_id, self._instrument_bank, self._instrument_preset
        )
        request = self._audio_request
        if self._is_shutdown and request is not None and request.serial == self._reset_request_serial:
            instrument, bank, preset = request.instrument_id, request.bank, request.preset
        settings = AppSettings(
            mode=self._tutorial_prev_mode if self._tutorial_active else self._mode,
            instrument_id=instrument,
            volume=self._volume,
            velocity=self._velocity,
            show_stats=self._show_stats,
            controls_open=self._controls_open,
            transpose=self._transpose,
            sustain_percent=self._sustain_percent,
            sustain_fade=self._sustain_fade,
            hold_space_for_sustain=self._hold_space_for_sustain,
            show_key_labels=self._show_key_labels,
            show_note_labels=self._show_note_labels,
            instrument_bank=bank,
            instrument_preset=preset,
            theme_mode=self._theme_mode,
            ui_scale=self._ui_scale,
            piano_style=self._piano_style,
            animation_speed=self._animation_speed,
            auto_check_updates=self._auto_check_updates,
            sheet_autosave=self.window.sheets.autosave,
            sheet_height=self.window.sheets.preferred_height,
            sheet_delay=self.window.sheets.delay,
            sheet_speed=self.window.sheets.speed.value(),
            sheet_text_size=self.window.sheets.text_percent,
            midi_input_device=self._midi_input_device,
            white_key_color=self._white_key_color,
            white_key_pressed_color=self._white_key_pressed_color,
            black_key_color=self._black_key_color,
            black_key_pressed_color=self._black_key_pressed_color,
            window_x=self._window_x,
            window_y=self._window_y,
            custom_keybinds={**self._retained_legacy_keybinds, **serialize_custom_keybind_payload(self._custom_keybind_overrides)},
        )
        try:
            save_settings(settings, self._settings_path)
            self._settings_save_error_shown = False
        except SettingsSaveError as exc:
            if self._is_shutdown or self._settings_save_error_shown:
                return
            self._settings_save_error_shown = True
            self.window.show_warning(
                "Settings Not Saved",
                f"OpenPiano could not save your settings.\n\n{exc}",
            )

    def _refresh_keyboard_layout(self) -> None:
        if self._is_shutdown or not refresh_keyboard_labels():
            return
        self.window.piano_widget.refresh_key_labels()
        if self._keybind_edit_active and self._keybind_selected_note is not None:
            self._on_keybind_note_selected(self._keybind_selected_note)

    def _on_window_moved(self) -> None:
        if self._is_shutdown or self._tutorial_active or not self.window.isVisible() or self.window.isFullScreen():
            return
        position = self.window.pos()
        x = int(position.x())
        y = int(position.y())
        if not self.window.is_window_position_fully_visible(x, y):
            return
        if self._window_x == x and self._window_y == y:
            return
        self._window_x = x
        self._window_y = y
        self._schedule_persist()

    def _is_sustain_temporarily_off(self) -> bool:
        if self._hold_space_for_sustain:
            return not self._space_override_off
        return self._space_override_off

    def _trigger_update_check(self, manual: bool) -> None:
        if self._is_shutdown:
            return
        with self._update_lock:
            busy = self._update_check_active or self._update_install_active
            if not busy:
                self._update_stop_event.clear()
                self._update_check_active = True
        if busy:
            if manual:
                self.window.show_info("Update Check", "An update operation is already in progress.")
            return

        try:
            worker = threading.Thread(
                target=self._update_check_worker,
                args=(manual,),
                daemon=True,
            )
            worker.start()
        except Exception as exc:
            self._finish_update_check(manual, {"status": "error", "error": str(exc)})

    def _update_check_worker(self, manual: bool) -> None:
        if self._is_shutdown:
            return
        result: dict[str, object]
        try:
            check = self._update_service.check_for_updates(
                APP_VERSION,
                stop_event=self._update_stop_event,
            )
            result = update_result_payload(check)
        except Exception as exc:
            result = {"status": "error", "error": str(exc)}
        if self._is_shutdown:
            return
        try:
            self._updateResultReady.emit(manual, result)
        except RuntimeError:
            return

    def _trigger_update_install(self, payload: dict[str, object]) -> None:
        self._update_stop_event.clear()
        with self._update_lock:
            if self._update_install_active:
                return
            self._update_install_active = True
        self.window.show_update_progress(
            "Updating OpenPiano",
            "Preparing update...",
            allow_cancel=True,
        )
        self.window.set_update_progress(0, "Preparing update...")
        try:
            worker = threading.Thread(
                target=self._update_install_worker,
                args=(dict(payload),),
                daemon=True,
            )
            worker.start()
        except Exception as exc:
            self._finish_update_install({"status": "error", "error": str(exc), "url": payload.get("url")})

    def _update_install_worker(self, payload: dict[str, object]) -> None:
        if self._is_shutdown:
            return
        result: dict[str, object]

        def _progress(percent: int, message: str) -> None:
            if self._is_shutdown:
                return
            try:
                self._updateInstallProgressReady.emit(int(percent), str(message or ""))
            except RuntimeError:
                return

        prepared_update = None
        try:
            prepared_update = self._update_service.prepare_update_from_payload(
                prepared_update_payload(
                    payload,
                    current_version=APP_VERSION,
                    fallback_url=OFFICIAL_WEBSITE_URL,
                ),
                stop_event=self._update_stop_event,
                progress_callback=_progress,
            )
            if self._is_shutdown:
                return
            self._update_handoff_continue = False
            self._update_handoff_restart = True
            self._update_handoff_event.clear()
            try:
                self._updateInstallHandoffRequested.emit(
                    {
                        "version": str(getattr(prepared_update, "latest_version", "") or payload.get("latest") or ""),
                        "url": str(payload.get("url") or OFFICIAL_WEBSITE_URL),
                        "requires_elevation": bool(getattr(prepared_update, "requires_elevation", False)),
                    }
                )
            except RuntimeError:
                return
            while not self._update_handoff_event.is_set():
                if self._is_shutdown:
                    return
                if self._update_stop_event.is_set():
                    raise InterruptedError("Update operation stopped.")
                time.sleep(0.05)
            if not self._update_handoff_continue:
                if prepared_update is not None:
                    self._update_service.discard_prepared_update(prepared_update)
                result = {
                    "status": "aborted",
                    "url": str(payload.get("url") or OFFICIAL_WEBSITE_URL),
                }
            else:
                self._update_service.launch_prepared_update(
                    prepared_update,
                    restart_after_update=bool(self._update_handoff_restart),
                    stop_event=self._update_stop_event,
                )
                version = str(getattr(prepared_update, "latest_version", "") or payload.get("latest") or "")
                result = {
                    "status": "ready",
                    "version": str(version or ""),
                    "url": str(payload.get("url") or OFFICIAL_WEBSITE_URL),
                    "restart_after_update": bool(self._update_handoff_restart),
                }
        except InterruptedError:
            if prepared_update is not None:
                try:
                    self._update_service.discard_prepared_update(prepared_update)
                except Exception:
                    pass
            result = {
                "status": "canceled",
                "url": str(payload.get("url") or OFFICIAL_WEBSITE_URL),
            }
        except Exception as exc:
            if prepared_update is not None:
                try:
                    self._update_service.discard_prepared_update(prepared_update)
                except Exception:
                    pass
            result = {
                "status": "error",
                "error": str(exc),
                "url": str(payload.get("url") or OFFICIAL_WEBSITE_URL),
            }
        if self._is_shutdown:
            return
        try:
            self._updateInstallReady.emit(result)
        except RuntimeError:
            return

    def _on_update_install_handoff_requested(self, payload: dict[str, object]) -> None:
        if self._is_shutdown or self._update_stop_event.is_set():
            self._update_handoff_continue = False
            self._update_handoff_event.set()
            return
        version = str(payload.get("version") or "")
        requires_elevation = bool(payload.get("requires_elevation", False))
        continue_update, restart_after = self.window.ask_update_handoff(
            version=version,
            default_restart=True,
            requires_elevation=requires_elevation,
        )
        if continue_update:
            continue_update = self.window.sheets.allow_replace(closing=True)
        self._update_handoff_continue = bool(continue_update)
        self._update_handoff_restart = bool(restart_after)
        self._update_handoff_event.set()

    def _on_update_progress_canceled(self) -> None:
        if self._is_shutdown:
            return
        with self._update_lock:
            if not self._update_install_active:
                return
        self.window.set_update_progress(0, "Canceling update...")
        self._update_stop_event.set()

    def _finish_update_check(self, manual: bool, result: dict[str, object]) -> None:
        if self._is_shutdown:
            return
        with self._update_lock:
            self._update_check_active = False
        self._update_stop_event.clear()

        status = str(result.get("status", "error"))
        if status == "available":
            latest = str(result.get("latest", ""))
            url = str(result.get("url", "") or OFFICIAL_WEBSITE_URL)
            install_supported = bool(
                result.get("install_supported", False)
                and result.get("setup_url")
                and result.get("setup_sha256")
                and int(result.get("setup_size") or 0) > 0
            )
            requires_manual_update = bool(result.get("requires_manual_update", False))
            if not getattr(sys, "frozen", False):
                install_supported = False
            if requires_manual_update:
                install_supported = False
            proceed, auto_install = self.window.ask_update_install_preference(
                latest_version=latest,
                details_text=update_notes_text(result),
                install_supported=install_supported,
            )
            if proceed:
                if install_supported and auto_install:
                    self._trigger_update_install(result)
                else:
                    QDesktopServices.openUrl(QUrl(url))
            return

        if status == "up_to_date":
            if manual:
                show_update_notice(self.window, "You are up to date", "You are using the latest version of OpenPiano.")
            return

        if manual:
            message = str(result.get("error", "Unknown error"))
            self._finish_update_install({"status": "error", "error": "Could not check for updates.\n" + message})

    def _finish_update_install(self, payload: dict[str, object]) -> None:
        if self._is_shutdown:
            return
        with self._update_lock:
            self._update_install_active = False
        self._update_stop_event.clear()
        status = str(payload.get("status", "error"))
        if status == "canceled":
            self.window.close_update_progress()
            return
        if status == "aborted":
            self.window.close_update_progress()
            return
        if status == "ready":
            self._update_close_approved = True
            version = str(payload.get("version") or "")
            if bool(payload.get("restart_after_update", True)):
                self.window.set_update_progress(
                    100,
                    f"Handing off to installer for v{version or 'latest'} (app will restart after update).",
                )
            else:
                self.window.set_update_progress(
                    100,
                    f"Handing off to installer for v{version or 'latest'}...",
                )
            QTimer.singleShot(0, self.window.close)
            return
        self.window.close_update_progress()
        message = str(payload.get("error", "Unknown error"))
        choice = show_update_failure(self.window, message, retry=True)
        if choice == "manual":
            QDesktopServices.openUrl(QUrl(str(payload.get("url") or OFFICIAL_WEBSITE_URL)))
        elif choice == "retry":
            QTimer.singleShot(0, lambda: self._trigger_update_check(manual=True))

    def _update_blocked_reason(self) -> str:
        if self._audio_request is not None:
            return "Wait for the instrument to finish loading before installing the update. Choose Cancel to return to OpenPiano."
        if self._recorder.is_recording or self._recording_save_active or self._piano_download_active or self._audio_handoff:
            return "Finish the current recording, export or instrument download before installing the update. Choose Cancel to return to OpenPiano."
        return ""

    def _confirm_update_recording(self) -> bool:
        return self._confirm_recording_close(updating=True)

    def _confirm_recording_close(self, *, updating=False) -> bool:
        if self._recording_save_active:
            if updating or self._export_close_prompt is not None:
                return False
            return self._confirm_export_close()
        if not self._recorder.has_take() or self._recording_saved:
            return True
        if updating:
            text = "Save this recording before installing the update?"
        elif self._recorder.is_recording:
            text = "Stop and save this recording before closing OpenPiano?"
        else:
            text = "Save this recording before closing OpenPiano?"
        answer = self.window._show_themed_message(
            icon=QMessageBox.NoIcon, title="Save recording?", text=text,
            buttons=QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel,
            default_button=QMessageBox.Save,
        )
        if answer == QMessageBox.Save:
            if self._recorder.is_recording:
                self._on_recording_toggled(False)
            self._on_save_recording_requested(close_after=not updating)
        return answer == QMessageBox.Discard

    def _confirm_export_close(self) -> bool:
        with self.window.themed_message(
            icon=QMessageBox.NoIcon, title="Saving recording",
            text="Wait for the export to finish? Closing now will discard any unsaved recording.",
            buttons=QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel,
            default_button=QMessageBox.Save,
        ) as prompt:
            prompt.button(QMessageBox.Save).setText("Finish and close")
            prompt.button(QMessageBox.Discard).setText("Cancel export and close")
            prompt.button(QMessageBox.Cancel).setText("Keep open")
            self._export_close_prompt = prompt
            try:
                answer = prompt.exec()
            finally:
                self._export_close_prompt = None
        self._close_after_recording_save = answer == QMessageBox.Save and self._recording_save_active
        return answer == QMessageBox.Discard

    @staticmethod
    def _safe_call(action: Callable[[], None]) -> None:
        try:
            action()
        except Exception:
            pass

    def shutdown(self) -> None:
        if self._is_shutdown:
            return
        self._is_shutdown = True
        self.window.sheets.stop_scroll()
        if self.window.sheets.draft_timer.isActive():
            self.window.sheets.flush_draft()
        self._keyboard_layout_monitor.close()
        self._update_stop_event.set()
        self._recording_save_stop_event.set()
        self._piano_download_stop.set()
        self._piano_download_active = False
        self._midi_dropdown_refresh_active = False
        self._recording_save_active = False
        with self._update_lock:
            self._update_check_active = False
            self._update_install_active = False

        if self._stats_timer.isActive():
            self._stats_timer.stop()
        if self._stats_refresh_timer.isActive():
            self._stats_refresh_timer.stop()
        if self._sustain_timer.isActive():
            self._sustain_timer.stop()
        self._sustain_deadline_timer.stop()
        self._audio_health_timer.stop()
        if self._save_timer.isActive():
            self._save_timer.stop()

        self._safe_call(self._midi_manager.close)
        self._safe_call(
            lambda: self._record_note_off_for_active_notes()
            if self._recorder.is_recording
            else None
        )
        self._safe_call(
            lambda: self._recorder.stop()
            if self._recorder.is_recording
            else None
        )
        self._recording_started_at = 0.0
        self._recording_elapsed_seconds = 0
        self._safe_call(lambda: self.window.set_recording_elapsed(0))
        self._safe_call(self._stop_all_notes)
        self._audio_session.close()
        self._safe_call(self.window.close_update_progress)
        self._safe_call(lambda: self.window.set_recording_save_busy(False))
        self._safe_call(self._persist_settings_now)

    def run(self) -> None:
        self.window._update_install_gate = self._update_blocked_reason
        self.window._update_install_confirm = self._confirm_update_recording
        self.window.show_at_position_or_centered(self._window_x, self._window_y)
        QTimer.singleShot(400, self._post_startup_prompts)

    def _maybe_warn_audio_unavailable(self) -> None:
        if self.audio_available or not self._audio_startup_error:
            return
        self.window.show_warning(
            "Audio Unavailable",
            "OpenPiano could not start the FluidSynth audio engine.\n\n"
            f"{self._audio_startup_error}\n\n"
            "The interface will remain available, but piano playback will be silent until the audio backend is fixed.",
        )
        self._audio_startup_error = ""

    def _post_startup_prompts(self) -> None:
        if self._is_shutdown:
            return
        self._maybe_warn_audio_unavailable()
