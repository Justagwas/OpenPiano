from __future__ import annotations


from contextlib import contextmanager

import sys
from pathlib import Path
from typing import TYPE_CHECKING

from .update_dialog import get_update_dialog, ask_update_install_preference, ask_update_handoff
from shiboken6 import isValid

from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, QSize, Qt, Signal, QTimer
from PySide6.QtGui import QColor, QGuiApplication, QIcon, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QAbstractItemView,
    QButtonGroup,
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDialog,
    QFrame,
    QGraphicsDropShadowEffect,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QLineEdit,
    QPlainTextEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSlider,
    QTextEdit,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from openpiano.core.config import (
    APP_NAME,
    APP_VERSION,
    DEFAULT_MASTER_VOLUME,
    DEFAULT_PIANO_STYLE,
    MASTER_VOLUME_MAX,
    UI_SCALE_MAX,
    UI_SCALE_MIN,
    UI_SCALE_STEP,
    normalize_piano_style,
)
from openpiano.core.audio_levels import normalize_volume
from openpiano.core.object_tree import is_descendant_of
from openpiano.core.preset_families import FamilyPreset, default_family_catalog, default_preset_family
from openpiano.core.theme import ThemePalette
from openpiano.ui.combo_options import (
    bank_options, family_options, family_preset_options, instrument_options, midi_input_options,
    named_piano_bank, preset_options,
)
from openpiano.ui.modal_utils import (
    apply_dialog_button_cursors as apply_dialog_button_cursors_util,
    message_box_stylesheet as message_box_stylesheet_util,
)
from openpiano.ui.panel_drawer import PanelDrawerState
from openpiano.ui.panel_sections import (
    add_labeled_slider_row,
    add_settings_field,
)
from openpiano.ui.piano_widget import PianoWidget
from openpiano.ui.sheets_panel import SheetsPanel
from openpiano.ui.spotlight_overlay import SpotlightOverlay
from openpiano.ui.stats_bar import StatsBar
from openpiano.ui.styled_controls import ChevronComboBox, RoundHandleSliderStyle, SquareCheckBoxStyle
from openpiano.ui.theme_icons import build_theme_icon
from openpiano.ui.footer import (
    FooterButton, build_footer_icon, build_footer_stylesheet, describe_footer_button,
)
from openpiano.ui.tutorial_overlay import TutorialOverlay

if TYPE_CHECKING:

    from openpiano.core.instrument_registry import InstrumentInfo
    from openpiano.core.keymap import PianoMode


ANIMATION_SPEED_LABELS = {
    "instant": "Instant",
    "fast": "Fast",
    "normal": "Normal",
    "slow": "Slow",
    "very_slow": "Very Slow",
}
PIANO_STYLE_LABELS = {
    "premium": "Premium",
    "classic": "Classic",
    "effects": "Effects",
}

FOOTER_ICON_SIZE = 18


class MainWindow(QMainWindow):
    
    modeChanged = Signal(str)
    instrumentChanged = Signal(str)
    bankChanged = Signal(int)
    presetChanged = Signal(int)
    programChanged = Signal(int, int)
    volumeChanged = Signal(float)
    velocityChanged = Signal(int)
    transposeChanged = Signal(int)
    sustainPercentChanged = Signal(int)
    sustainFadeChanged = Signal(int)
    holdSpaceSustainChanged = Signal(bool)
    showKeyLabelsChanged = Signal(bool)
    showNoteLabelsChanged = Signal(bool)
    changeKeybindsRequested = Signal()
    resetKeybindsRequested = Signal()
    doneKeybindsRequested = Signal()
    discardKeybindsRequested = Signal()
    keybindEditActionBlocked = Signal()
    themeModeChanged = Signal(str)
    uiScaleChanged = Signal(float)
    pianoStyleChanged = Signal(str)
    animationSpeedChanged = Signal(str)
    keyColorChanged = Signal(str, str)
    autoCheckUpdatesChanged = Signal(bool)
    checkUpdatesNowRequested = Signal()
    settingsToggled = Signal(bool)
    controlsToggled = Signal(bool)
    statsToggled = Signal(bool)
    midiInputDeviceChanged = Signal(str)
    midiInputDropdownOpened = Signal()
    recordingToggled = Signal(bool)
    saveRecordingRequested = Signal()
    allNotesOffRequested = Signal()
    tutorialRequested = Signal()
    tutorialNextRequested = Signal()
    tutorialBackRequested = Signal()
    tutorialSkipRequested = Signal()
    tutorialFinishRequested = Signal()
    websiteRequested = Signal()
    donateRequested = Signal()
    resetDefaultsRequested = Signal()
    pianoDownloadRequested = Signal()
    pianoDownloadCanceled = Signal()
    resetKeyColorsRequested = Signal()
    updateProgressCanceled = Signal()

    def __init__(self, theme: ThemePalette, icon_path: Path | None = None) -> None:
        super().__init__()
        self.theme = theme
        self._ui_scale = 1.0
        self._applied_ui_scale = 1.0
        self._fitting_to_screen = False
        self._piano_style = DEFAULT_PIANO_STYLE
        self._effects_layout_active = False
        self._effects_panels_detached = False
        self._effects_previous_geometry: QRect | None = None
        self._effects_previous_window_flags: Qt.WindowType | None = None
        self._layout_transition_id = 0
        self._settings_visible = False
        self._controls_visible = False
        self._family_browsing = False
        self._family_entries: list[FamilyPreset] = []
        self._family_instrument_id = ""
        self._selected_program = (0, 0)
        self._drawer_state = PanelDrawerState()
        self._stats_visible = True
        self._theme_mode = "dark"
        self._tutorial_mode = False
        self._pre_tutorial_settings_page = 0
        self._pre_tutorial_scroll: tuple[int, int] | None = None
        self._tutorial_target_widget: QWidget | None = None
        self._recording_active = False
        self._recording_has_take = False
        self._recording_save_busy = False
        self._keybind_edit_active = False
        self._window_pinned = False
        self._ui_scale_steps = int(round((UI_SCALE_MAX - UI_SCALE_MIN) / UI_SCALE_STEP))
        self._ui_scale_commit_timer = QTimer(self)
        self._ui_scale_commit_timer.setSingleShot(True)
        self._ui_scale_commit_timer.setInterval(120)
        self._ui_scale_commit_timer.timeout.connect(self._commit_ui_scale_if_changed)
        self._layout_refresh_timer = QTimer(self)
        self._layout_refresh_timer.setSingleShot(True)
        self._layout_refresh_timer.setInterval(0)
        self._layout_refresh_timer.timeout.connect(self.refresh_fixed_size)
        self._slider_styles: list[RoundHandleSliderStyle] = []
        self._checkbox_styles: list[SquareCheckBoxStyle] = []
        self._wheel_allowed_widgets: tuple[QWidget, ...] = ()
        self._wheel_allowed_widget_ids: set[int] = set()
        self._global_event_filter_installed = False
        self._pending_midi_input_devices: tuple[list[str], str] | None = None
        self._last_stylesheet = ""
        self._update_progress_dialog: QDialog | None = None
        self._key_color_values: dict[str, str] = {
            "white_key": "",
            "white_key_pressed": "",
            "black_key": "",
            "black_key_pressed": "",
        }
        self.setWindowTitle(APP_NAME)
        self.setWindowFlag(Qt.WindowMaximizeButtonHint, False)
        self._icon_path = icon_path
        if hasattr(Qt, "MSWindowsFixedSizeDialogHint"):
            self.setWindowFlag(Qt.MSWindowsFixedSizeDialogHint, True)
        if icon_path is not None and icon_path.exists():
            self.setWindowIcon(QIcon(str(icon_path)))

        self._build_ui()
        self._set_interaction_cursors()
        self._install_wheel_guards()
        self._apply_style()
        self.refresh_fixed_size()

    def _sp(self, value: int) -> int:
        return max(1, int(round(value * self._ui_scale)))

    def _build_ui(self) -> None:
        root = QWidget(self)
        self.setCentralWidget(root)

        outer = QVBoxLayout(root)
        outer.setContentsMargins(14, 14, 14, self._sp(6))
        outer.setSpacing(10)
        self._outer_layout = outer

        self.piano_widget = PianoWidget(self.theme, root)
        outer.addWidget(self.piano_widget, 0, Qt.AlignHCenter)

        self.sheets = SheetsPanel(root)
        outer.addWidget(self.sheets)
        self.sheets.hide()
        self.sheets.pianoFocusRequested.connect(lambda: self.piano_widget.setFocus(Qt.OtherFocusReason))
        self.sheets.grip.dragged.connect(self._resize_sheets)
        self.sheets.readingHeightChanged.connect(self._schedule_layout_refresh)

        self.stats_bar = StatsBar(self.theme, root)
        outer.addWidget(self.stats_bar)

        self.controls_scroll = QScrollArea(root)
        self.controls_scroll.setObjectName("controlsScroll")
        self.controls_scroll.setWidgetResizable(True)
        self.controls_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.controls_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.controls_scroll.setFrameShape(QFrame.NoFrame)
        self.controls_scroll.setVisible(False)
        self.controls_scroll.setFixedHeight(90)
        outer.addWidget(self.controls_scroll)

        self._build_controls_panel()

        self.settings_panel = QFrame(root)
        self.settings_panel.setObjectName("settingsPanel")
        self.settings_panel.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.settings_panel.hide()
        outer.addWidget(self.settings_panel)

        self._build_settings_panel()
        self._build_footer(outer)
        self._build_tutorial_overlay(root)
        self._build_keybind_spotlight_overlay(root)

        self.recording_indicator = QFrame(root)
        self.recording_indicator.setObjectName("recordingIndicator")
        self.recording_indicator.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.recording_indicator.hide()
        self._recording_indicator_effect = QGraphicsDropShadowEffect(self.recording_indicator)
        self._recording_indicator_effect.setOffset(0, 0)
        self.recording_indicator.setGraphicsEffect(self._recording_indicator_effect)
        self._position_recording_indicator()

    def _build_settings_panel(self) -> None:
        layout = QHBoxLayout(self.settings_panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.settings_navigation = QVBoxLayout()
        layout.addLayout(self.settings_navigation)
        category_holder = QFrame(self.settings_panel)
        category_holder.setObjectName("settingsCategoryGroup")
        category_holder.setCursor(Qt.PointingHandCursor)
        category_layout = QVBoxLayout(category_holder)
        category_layout.setContentsMargins(2, 2, 2, 2)
        category_layout.setSpacing(0)
        self.settings_navigation.addWidget(category_holder)
        divider = QFrame(self.settings_panel)
        divider.setObjectName("settingsDivider")
        divider.setFixedWidth(1)
        layout.addWidget(divider)
        self.settings_pages = QStackedWidget(self.settings_panel)
        layout.addWidget(self.settings_pages, 1)
        self.settings_categories = QButtonGroup(self.settings_panel)
        self.settings_categories.idClicked.connect(self._select_settings_page)

        def add_page(title: str) -> tuple[QWidget, QGridLayout]:
            page = QWidget(self.settings_pages)
            page.setAccessibleName(title)
            index = self.settings_pages.addWidget(page)
            button = QPushButton(title, category_holder)
            button.setObjectName("settingsCategory")
            button.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
            button.setCheckable(True)
            self.settings_categories.addButton(button, index)
            button.setChecked(index == 0)
            category_layout.addWidget(button)
            page_layout = QGridLayout(page)
            page_layout.setColumnStretch(1, 1)
            page_layout.setAlignment(Qt.AlignTop)
            return page, page_layout

        self.sound_card, sound_layout = add_page("Sound")
        self.keyboard_card, keyboard_layout = add_page("Keyboard")
        self.interface_card, interface_layout = add_page("Appearance")
        self.general_page, general_layout = add_page("General")

        self.volume_slider, self.volume_value = add_labeled_slider_row(
            self.sound_card,
            sound_layout,
            row=0, column=0,
            label_text="Volume",
            slider_object_name="volumeSlider",
            slider_range=(0, round(MASTER_VOLUME_MAX * 100)),
            slider_value=round(DEFAULT_MASTER_VOLUME * 100),
            value_text=f"{DEFAULT_MASTER_VOLUME:.0%}",
            on_value_changed=self._on_volume_value_changed,
        )
        self.volume_slider.setToolTip(
            "Go above 100% to boost the volume."
        )
        self.transpose_slider, self.transpose_value = add_labeled_slider_row(
            self.sound_card,
            sound_layout,
            row=0, column=2,
            label_text="Transpose",
            slider_object_name="transposeSlider",
            slider_range=(-21, 21),
            slider_value=0,
            value_text="+0",
            on_value_changed=self._on_transpose_value_changed,
        )
        self.velocity_slider, self.velocity_value = add_labeled_slider_row(
            self.sound_card,
            sound_layout,
            row=1, column=0,
            label_text="Velocity",
            slider_object_name="velocitySlider",
            slider_range=(1, 127),
            slider_value=100,
            value_text="100",
            on_value_changed=self._on_velocity_value_changed,
        )
        self.sustain_slider, self.sustain_value = add_labeled_slider_row(
            self.sound_card,
            sound_layout,
            row=1, column=2,
            label_text="Sustain",
            slider_object_name="sustainSlider",
            slider_range=(0, 100),
            slider_value=100,
            value_text="100%",
            on_value_changed=self._on_sustain_percent_changed,
        )
        self.sustain_fade_slider, self.sustain_fade_value = add_labeled_slider_row(
            self.sound_card,
            sound_layout,
            row=2, column=0,
            label_text="Sustain fade",
            slider_object_name="sustainFadeSlider",
            slider_range=(0, 100),
            slider_value=0,
            value_text="0%",
            on_value_changed=self._on_sustain_fade_changed,
        )

        def choices(parent, labels):
            holder = QFrame(parent)
            holder.setObjectName("modeHolder")
            row = QHBoxLayout(holder)
            row.setContentsMargins(2, 2, 2, 2)
            row.setSpacing(2)
            group = QButtonGroup(holder)
            for index, label in enumerate(labels):
                button = QPushButton(label, holder)
                button.setObjectName("modeButton")
                button.setCheckable(True)
                row.addWidget(button)
                group.addButton(button, index)
            return holder, group

        mode_holder, self.mode_group = choices(self.keyboard_card, ("61 keys", "88 keys"))
        self.mode_61_btn = self.mode_group.button(0)
        self.mode_88_btn = self.mode_group.button(1)
        self.mode_61_btn.clicked.connect(lambda checked: self._on_mode_clicked(checked, "61"))
        self.mode_88_btn.clicked.connect(lambda checked: self._on_mode_clicked(checked, "88"))
        add_settings_field(keyboard_layout, 0, 0, "Piano range", mode_holder)

        sustain_holder, self.sustain_mode_group = choices(self.keyboard_card, ("Sustain off", "Sustain on"))
        self.sustain_mode_group.button(0).setAccessibleName("Turn sustain off while holding Space")
        self.sustain_mode_group.button(1).setAccessibleName("Turn sustain on while holding Space")
        self.set_hold_space_sustain_mode(False)
        self.sustain_mode_group.idClicked.connect(lambda mode: self.holdSpaceSustainChanged.emit(bool(mode)))
        add_settings_field(keyboard_layout, 3, 0, "While holding Space", sustain_holder)

        self.show_key_labels_checkbox = QCheckBox("Computer keys", self.keyboard_card)
        self.show_key_labels_checkbox.setObjectName("settingCheckbox")
        self.show_key_labels_checkbox.setChecked(True)
        self.show_key_labels_checkbox.toggled.connect(self.showKeyLabelsChanged.emit)
        self.show_note_labels_checkbox = QCheckBox("Note names", self.keyboard_card)
        self.show_note_labels_checkbox.setObjectName("settingCheckbox")
        self.show_note_labels_checkbox.setChecked(False)
        self.show_note_labels_checkbox.toggled.connect(self.showNoteLabelsChanged.emit)
        add_settings_field(keyboard_layout, 0, 1, "Key labels", self.show_key_labels_checkbox, self.show_note_labels_checkbox)

        self.keybind_row_widget = QWidget(self.keyboard_card)
        keybind_row = QHBoxLayout(self.keybind_row_widget)
        keybind_row.setContentsMargins(0, 0, 0, 0)
        self.change_keybinds_button = QPushButton("Change bindings", self.keybind_row_widget)
        self.change_keybinds_button.setObjectName("actionButton")
        self.change_keybinds_button.clicked.connect(self.changeKeybindsRequested.emit)
        self.reset_keybinds_button = QPushButton("Reset bindings", self.keybind_row_widget)
        self.reset_keybinds_button.setObjectName("actionButton")
        self.reset_keybinds_button.setToolTip(
            "Choose Save to reset both the 61-key and 88-key layouts."
        )
        self.reset_keybinds_button.clicked.connect(self.resetKeybindsRequested.emit)
        self.save_keybinds_button = QPushButton("Save", self.keybind_row_widget)
        self.save_keybinds_button.setObjectName("actionButton")
        self.save_keybinds_button.clicked.connect(self.doneKeybindsRequested.emit)
        self.save_keybinds_button.setVisible(False)
        self.discard_keybinds_button = QPushButton("Discard", self.keybind_row_widget)
        self.discard_keybinds_button.setObjectName("actionButton")
        self.discard_keybinds_button.clicked.connect(self.discardKeybindsRequested.emit)
        self.discard_keybinds_button.setVisible(False)
        keybind_row.addWidget(self.change_keybinds_button)
        keybind_row.addWidget(self.save_keybinds_button)
        keybind_row.addWidget(self.discard_keybinds_button)
        keybind_row.addWidget(self.reset_keybinds_button)
        add_settings_field(keyboard_layout, 3, 1, "Key bindings", self.keybind_row_widget)

        self.keybind_hint_label = QLabel(self.keyboard_card)
        self.keybind_hint_label.setObjectName("settingHint")
        self.keybind_hint_label.setWordWrap(True)
        self.keybind_hint_label.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        keyboard_layout.addWidget(self.keybind_hint_label, keyboard_layout.rowCount(), 1)
        self.keybind_hint_label.hide()

        self.ui_scale_slider, self.ui_scale_value = add_labeled_slider_row(
            self.interface_card,
            interface_layout,
            row=0, column=0,
            label_text="Interface size",
            slider_object_name="uiScaleSlider",
            slider_range=(0, self._ui_scale_steps),
            slider_value=int(round((1.0 - UI_SCALE_MIN) / UI_SCALE_STEP)),
            value_text="100%",
            on_value_changed=self._on_ui_scale_value_changed,
            label_above=True,
        )
        self.ui_scale_slider.setSingleStep(1)
        self.ui_scale_slider.setPageStep(1)
        self.ui_scale_slider.setTracking(True)
        self.ui_scale_slider.sliderPressed.connect(self._on_ui_scale_slider_pressed)
        self.ui_scale_slider.sliderReleased.connect(self._on_ui_scale_slider_released)

        piano_style_holder, self.piano_style_group = choices(self.interface_card, PIANO_STYLE_LABELS.values())
        self.piano_style_buttons: dict[str, QPushButton] = {}
        for index, style in enumerate(PIANO_STYLE_LABELS):
            button = self.piano_style_group.button(index)
            self.piano_style_buttons[style] = button
            button.clicked.connect(lambda checked, selected_style=style: self._on_piano_style_clicked(checked, selected_style))
        add_settings_field(interface_layout, 3, 0, "Piano style", piano_style_holder)

        self.anim_speed_combo = ChevronComboBox(self.interface_card)
        self.anim_speed_combo.setObjectName("animCombo")
        for speed, label in ANIMATION_SPEED_LABELS.items():
            self.anim_speed_combo.addItem(label, userData=speed)
        self.anim_speed_combo.currentIndexChanged.connect(self._on_anim_index_changed)
        add_settings_field(interface_layout, 0, 1, "Backlight fade", self.anim_speed_combo)

        self.white_key_color_button = QPushButton("White", self.interface_card)
        self.white_key_color_button.setObjectName("colorButton")
        self.white_key_color_button.clicked.connect(lambda: self._on_key_color_clicked("white_key"))
        self.white_key_pressed_color_button = QPushButton("White pressed", self.interface_card)
        self.white_key_pressed_color_button.setObjectName("colorButton")
        self.white_key_pressed_color_button.clicked.connect(lambda: self._on_key_color_clicked("white_key_pressed"))
        self.black_key_color_button = QPushButton("Black", self.interface_card)
        self.black_key_color_button.setObjectName("colorButton")
        self.black_key_color_button.clicked.connect(lambda: self._on_key_color_clicked("black_key"))
        self.black_key_pressed_color_button = QPushButton("Black pressed", self.interface_card)
        self.black_key_pressed_color_button.setObjectName("colorButton")
        self.black_key_pressed_color_button.clicked.connect(lambda: self._on_key_color_clicked("black_key_pressed"))
        self.reset_key_colors_button = QPushButton("Reset colors", self.interface_card)
        self.reset_key_colors_button.setObjectName("actionButton")
        self.reset_key_colors_button.clicked.connect(self._on_reset_key_colors_clicked)
        add_settings_field(
            interface_layout, 3, 1, "Key colors", self.white_key_color_button, self.white_key_pressed_color_button,
            self.black_key_color_button, self.black_key_pressed_color_button, self.reset_key_colors_button,
        )

        self.sheet_autosave = QCheckBox("Save automatically", self.general_page)
        self.sheet_autosave.setObjectName("settingCheckbox")
        self.sheet_autosave.setAccessibleName("Save sheet drafts automatically")
        self.sheet_autosave.toggled.connect(self.sheets.set_autosave)

        self.check_updates_button = QPushButton("Check now", self.general_page)
        self.check_updates_button.setObjectName("actionButton")
        self.check_updates_button.clicked.connect(self.checkUpdatesNowRequested.emit)
        self.auto_updates_checkbox = QCheckBox("Check automatically", self.general_page)
        self.auto_updates_checkbox.setObjectName("settingCheckbox")
        self.auto_updates_checkbox.setAccessibleName("Check for updates automatically")
        self.auto_updates_checkbox.setChecked(True)
        self.auto_updates_checkbox.toggled.connect(self.autoCheckUpdatesChanged.emit)

        self.piano_download_button = QPushButton("Download Hi-Fi D-274 Piano (~400 MB)", self.general_page)
        self.piano_download_button.setObjectName("actionButton")
        self.piano_download_button.clicked.connect(self.pianoDownloadRequested.emit)
        self.piano_installed_label = QLabel("Hi-Fi D-274 installed", self.general_page)
        self.piano_installed_label.setObjectName("settingLabel")
        self.piano_installed_label.setToolTip("Choose Steinway D-274 Hi-Fi in the Instrument list.")
        self.set_piano_download_state(available=False)
        self.reset_defaults_button = QPushButton("Reset to defaults", self.general_page)
        self.reset_defaults_button.setObjectName("actionButton")
        self.reset_defaults_button.clicked.connect(self._on_reset_defaults_clicked)

        general_layout.setColumnStretch(1, 0)
        general_layout.setColumnStretch(3, 1)
        for row, (title, control) in enumerate((
            ("Sheet drafts", self.sheet_autosave),
            ("Updates", self.check_updates_button),
            ("Optional piano", self.piano_download_button),
        )):
            label = QLabel(title, self.general_page)
            label.setObjectName("settingLabel")
            label.setBuddy(control)
            if control is self.check_updates_button:
                label.setObjectName("updatesLabel")
                self.version_label = QLabel(f"v{APP_VERSION}", self.general_page)
                self.version_label.setObjectName("updatesLabel")
                self.updates_heading = QHBoxLayout()
                self.updates_heading.addWidget(label)
                self.updates_heading.addWidget(self.version_label)
                self.updates_heading.addStretch()
                general_layout.addLayout(self.updates_heading, row, 0)
            else:
                general_layout.addWidget(label, row, 0)
            span = 1 if control is self.check_updates_button else 2
            general_layout.addWidget(control, row, 1, 1, span, Qt.AlignLeft | Qt.AlignVCenter)
        general_layout.addWidget(self.piano_installed_label, 2, 1, 1, 2, Qt.AlignLeft | Qt.AlignVCenter)
        general_layout.addWidget(self.auto_updates_checkbox, 1, 2, Qt.AlignLeft | Qt.AlignVCenter)
        general_layout.addWidget(self.reset_defaults_button, 3, 0, 1, 3, Qt.AlignLeft | Qt.AlignVCenter)
        self._install_slider_styles()
        self._install_checkbox_styles()

    def set_piano_download_state(
        self, *, available: bool, busy: bool = False, status: str = "", installed: bool = False,
        cancelling: bool = False, progress_percent: int | None = None,
    ) -> None:
        download_text = "Downloading Hi-Fi D-274 Piano…"
        if progress_percent is not None:
            download_text = f"Downloading Hi-Fi D-274 Piano: {max(0, min(100, int(progress_percent)))}%"
        self.piano_download_button.setText(
            "Hi-Fi D-274 Piano Installed" if installed else
            download_text if busy else "Download Hi-Fi D-274 Piano (~400 MB)"
        )
        self.piano_installed_label.setAccessibleDescription(status)
        self.piano_installed_label.setVisible(installed)
        self.piano_download_button.setVisible(not installed)
        self.piano_download_button.setEnabled(available and not busy and not installed)
        if installed:
            download_tip = "Choose Steinway D-274 Hi-Fi in the Instrument list."
        elif not available:
            download_tip = "This piano isn't available to download yet."
        else:
            download_tip = ""
        self.piano_download_button.setToolTip(download_tip)
        self.piano_download_button.setAccessibleDescription(status)

    def _build_controls_panel(self) -> None:
        self.controls_body = QWidget(self.controls_scroll)
        self.controls_body.setObjectName("controlsBody")
        self.controls_scroll.setWidget(self.controls_body)

        layout = QVBoxLayout(self.controls_body)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.controls_card = QFrame(self.controls_body)
        self.controls_card.setObjectName("settingsCard")
        controls_layout = QVBoxLayout(self.controls_card)
        controls_layout.setContentsMargins(self._sp(8), self._sp(6), self._sp(8), self._sp(6))
        controls_layout.setSpacing(self._sp(4))
        layout.addWidget(self.controls_card)

        grid = QGridLayout()
        grid.setContentsMargins(self._sp(6), self._sp(2), self._sp(6), self._sp(2))
        grid.setHorizontalSpacing(self._sp(8))
        grid.setVerticalSpacing(self._sp(8))
        grid.setColumnStretch(1, 5)
        grid.setColumnStretch(3, 2)
        grid.setColumnStretch(5, 3)
        self.controls_grid = grid

        instrument_label = QLabel("Instrument", self.controls_card)
        self.instrument_label = instrument_label
        instrument_label.setObjectName("settingLabel")
        self.instrument_combo = ChevronComboBox(self.controls_card)
        self.instrument_combo.setObjectName("instrumentCombo")
        self.instrument_combo.activated.connect(self._on_instrument_index_changed)

        bank_label = QLabel("Bank", self.controls_card)
        bank_label.setObjectName("settingLabel")
        self.bank_label = bank_label
        self.bank_combo = ChevronComboBox(self.controls_card)
        self.bank_combo.setObjectName("bankCombo")
        self.bank_combo.currentIndexChanged.connect(self._on_bank_index_changed)
        self.family_combo = ChevronComboBox(self.controls_card)
        self.family_combo.setObjectName("familyCombo")
        self.family_combo.setAccessibleName("Instrument bank")
        self.family_combo.currentIndexChanged.connect(self._on_family_index_changed)
        self.family_combo.hide()

        preset_label = QLabel("Preset", self.controls_card)
        preset_label.setObjectName("settingLabel")
        self.preset_combo = ChevronComboBox(self.controls_card)
        self.preset_combo.setObjectName("presetCombo")
        self.preset_combo.currentIndexChanged.connect(self._on_preset_index_changed)

        midi_label = QLabel("MIDI In", self.controls_card)
        midi_label.setObjectName("settingLabel")
        self.midi_input_combo = ChevronComboBox(self.controls_card)
        self.midi_input_combo.setObjectName("midiInputCombo")
        self.midi_input_combo.activated.connect(self._on_midi_input_index_changed)
        self.midi_input_combo.popupAboutToShow.connect(self.midiInputDropdownOpened.emit)
        self.midi_input_combo.popupClosed.connect(self._schedule_pending_midi_input_devices)
        self.recording_toggle_button = QPushButton("Start Recording", self.controls_card)
        self.recording_toggle_button.setObjectName("actionButton")
        self.recording_toggle_button.setCheckable(True)
        self.recording_toggle_button.setMinimumWidth(self._sp(110))
        self.recording_toggle_button.toggled.connect(self.recordingToggled.emit)

        self.recording_timer_label = QLabel("00:00", self.controls_card)
        self.recording_timer_label.setObjectName("recordingTimer")
        self.recording_timer_label.setAlignment(Qt.AlignCenter)

        self.save_recording_button = QPushButton("Save recording", self.controls_card)
        self.save_recording_button.setObjectName("actionButton")
        self.save_recording_button.setMinimumWidth(self._sp(124))
        self.save_recording_button.setEnabled(False)
        self.save_recording_button.clicked.connect(self.saveRecordingRequested.emit)

        self.all_notes_off_button = QPushButton("All Notes OFF", self.controls_card)
        self.all_notes_off_button.setObjectName("actionButton")
        self.all_notes_off_button.clicked.connect(self.allNotesOffRequested.emit)

        self.recording_layout = QHBoxLayout()
        self.recording_layout.setSpacing(self._sp(6))
        self.recording_layout.addWidget(self.recording_toggle_button)
        self.recording_layout.addWidget(self.recording_timer_label)
        self.recording_layout.addWidget(self.save_recording_button)

        grid.addWidget(instrument_label, 0, 0)
        grid.addWidget(self.instrument_combo, 0, 1)
        grid.addWidget(bank_label, 0, 2)
        grid.addWidget(self.bank_combo, 0, 3)
        grid.addWidget(self.family_combo, 0, 3)
        grid.addWidget(preset_label, 0, 4)
        grid.addWidget(self.preset_combo, 0, 5)
        grid.addWidget(midi_label, 1, 0)
        grid.addWidget(self.midi_input_combo, 1, 1)
        grid.addWidget(self.all_notes_off_button, 1, 2, 1, 2)
        grid.addLayout(self.recording_layout, 1, 4, 1, 2)

        controls_layout.addLayout(grid)

    def _refresh_scaled_layout_metrics(self) -> None:
        if not self._effects_layout_active:
            margins = self._outer_layout.contentsMargins()
            self._outer_layout.setContentsMargins(
                margins.left(),
                margins.top(),
                margins.right(),
                self._sp(6),
            )
        controls_outer = self.controls_body.layout()
        if isinstance(controls_outer, QVBoxLayout):
            controls_outer.setSpacing(self._sp(8))

        self.settings_navigation.setContentsMargins(self._sp(6), self._sp(8), self._sp(6), self._sp(8))
        self.updates_heading.setSpacing(self._sp(6))
        sound = self.sound_card.layout()
        sound.setContentsMargins(self._sp(16), self._sp(10), self._sp(16), self._sp(10))
        sound.setAlignment(Qt.AlignmentFlag(0))
        sound.setColumnStretch(3, 1)
        sound.setHorizontalSpacing(self._sp(12))
        sound.setVerticalSpacing(self._sp(5))
        for column in (0, 2):
            sound.setColumnMinimumWidth(column, self._sp(96))
        for row in range(sound.rowCount()):
            sound.setRowMinimumHeight(row, self._sp(32))
            sound.setRowStretch(row, 1)
        for index in range(sound.count()):
            fields = sound.itemAt(index).layout()
            if fields is not None:
                fields.setSpacing(self._sp(8))

        general = self.general_page.layout()
        general.setContentsMargins(self._sp(20), self._sp(10), self._sp(20), self._sp(10))
        general.setHorizontalSpacing(self._sp(16))
        general.setVerticalSpacing(self._sp(5))
        general.setColumnMinimumWidth(0, self._sp(144))
        for row in range(general.rowCount()):
            general.setRowMinimumHeight(row, self._sp(30))

        for page in (self.keyboard_card, self.interface_card):
            grid = page.layout()
            grid.setContentsMargins(self._sp(20), self._sp(12), self._sp(20), self._sp(12))
            grid.setColumnStretch(0, 1)
            grid.setColumnStretch(1, 1)
            grid.setHorizontalSpacing(self._sp(28))
            grid.setVerticalSpacing(self._sp(4))
            grid.setRowMinimumHeight(2, self._sp(14))
            for row in (1, 4):
                grid.setRowMinimumHeight(row, self._sp(34))
                for column in (0, 1):
                    fields = grid.itemAtPosition(row, column).layout()
                    if fields is not None:
                        fields.setSpacing(self._sp(12))

        self.keybind_row_widget.layout().setSpacing(self._sp(12))
        for holder in self.settings_pages.findChildren(QFrame, "modeHolder"):
            holder.setMinimumWidth(self._sp(86) * holder.layout().count())
        for slider in self._setting_sliders():
            slider.setMaximumWidth(self._sp(440))
        self.anim_speed_combo.setMinimumWidth(self._sp(200))
        controls_layout = self.controls_card.layout()
        controls_layout.setContentsMargins(self._sp(6), self._sp(4), self._sp(6), self._sp(4))
        controls_layout.setSpacing(self._sp(4))

        self.controls_grid.setContentsMargins(self._sp(4), self._sp(1), self._sp(4), self._sp(1))
        self.controls_grid.setHorizontalSpacing(self._sp(6))
        self.controls_grid.setVerticalSpacing(self._sp(6))
        self.controls_grid.setColumnMinimumWidth(0, self._sp(80))
        self.instrument_combo.setMinimumWidth(self._sp(200))
        self.midi_input_combo.setMinimumWidth(self._sp(200))
        for combo in (self.bank_combo, self.family_combo):
            combo.setMinimumWidth(self._sp(192))
        self.preset_combo.setMinimumWidth(self._sp(220))
        self.recording_layout.setSpacing(self.controls_grid.horizontalSpacing())
        self.recording_toggle_button.setMinimumWidth(self._sp(108))
        self.recording_timer_label.setMinimumWidth(self._sp(50))
        self.recording_timer_label.setMaximumWidth(self._sp(58))
        self.save_recording_button.setMinimumWidth(self._sp(108))
        controls_row_height = self._sp(32)
        self.all_notes_off_button.setMinimumHeight(controls_row_height)
        self.all_notes_off_button.setMaximumHeight(controls_row_height)
        self.recording_toggle_button.setMinimumHeight(controls_row_height)
        self.recording_toggle_button.setMaximumHeight(controls_row_height)
        self.recording_timer_label.setMinimumHeight(controls_row_height)
        self.recording_timer_label.setMaximumHeight(controls_row_height)
        self.save_recording_button.setMinimumHeight(controls_row_height)
        self.save_recording_button.setMaximumHeight(controls_row_height)
        footer_layout = getattr(self, "_footer_layout", None)
        if isinstance(footer_layout, QHBoxLayout):
            footer_layout.setContentsMargins(self._sp(2), 0, self._sp(2), 0)
            footer_layout.setSpacing(self._sp(8))
        if hasattr(self, "theme_toggle_button"):
            icon_px = max(16, self._sp(FOOTER_ICON_SIZE))
            self.theme_toggle_button.setIconSize(QSize(icon_px, icon_px))
            if hasattr(self, "pin_toggle_button"):
                self.pin_toggle_button.setIconSize(QSize(icon_px, icon_px))
                self._refresh_pin_toggle_icon()
            self._refresh_footer_action_icons(icon_px)

    def _setting_sliders(self) -> tuple[QSlider, ...]:
        return (
            self.volume_slider,
            self.velocity_slider,
            self.transpose_slider,
            self.sustain_slider,
            self.sustain_fade_slider,
            self.ui_scale_slider,
        )

    def _install_slider_styles(self) -> None:
        self._slider_styles.clear()
        handle_size = max(12, min(36, self._sp(18)))
        groove_height = max(4, min(14, self._sp(6)))
        for slider in self._setting_sliders():
            style = RoundHandleSliderStyle(
                handle_color=self.theme.text_primary,
                border_color=self.theme.border,
                groove_color=self.theme.border,
                fill_color=self.theme.accent,
                handle_size=handle_size,
                groove_height=groove_height,
            )
            slider.setStyle(style)
            self._slider_styles.append(style)

    def _refresh_slider_style_colors(self) -> None:
        handle_size = max(12, min(36, self._sp(18)))
        groove_height = max(4, min(14, self._sp(6)))
        for style in self._slider_styles:
            style.set_colors(
                handle_color=self.theme.text_primary,
                border_color=self.theme.border,
                groove_color=self.theme.border,
                fill_color=self.theme.accent,
            )
            style.set_metrics(handle_size=handle_size, groove_height=groove_height)
        for slider in self._setting_sliders():
            slider.update()

    def _install_checkbox_styles(self) -> None:
        self._checkbox_styles.clear()
        size = max(18, min(40, self._sp(24)))
        radius = max(3, int(round(size / 5)))
        for checkbox in self.findChildren(QCheckBox):
            style = SquareCheckBoxStyle(
                border_color=self.theme.border,
                fill_color=self.theme.accent,
                check_color=self.theme.text_primary,
                size=size,
                radius=radius,
            )
            checkbox.setStyle(style)
            self._checkbox_styles.append(style)


    def _refresh_checkbox_style_colors(self) -> None:
        size = max(18, min(40, self._sp(24)))
        radius = max(3, int(round(size / 5)))
        for style in self._checkbox_styles:
            style.set_colors(
                border_color=self.theme.border,
                fill_color=self.theme.accent,
                check_color=self.theme.text_primary,
            )
            style.set_metrics(size=size, radius=radius)
        for checkbox in self.findChildren(QCheckBox):
            checkbox.updateGeometry()
            checkbox.update()

    def _build_footer(self, outer: QVBoxLayout) -> None:
        self.footer_bar = QFrame(self.centralWidget())
        self.footer_bar.setObjectName("footerBar")
        row = QHBoxLayout(self.footer_bar)
        row.setContentsMargins(self._sp(2), 0, self._sp(2), 0)
        row.setSpacing(self._sp(8))
        self._footer_layout = row

        self.theme_toggle_button = FooterButton("", self.footer_bar)
        self.theme_toggle_button.setObjectName("footerIcon")
        self.theme_toggle_button.setFlat(True)
        self.theme_toggle_button.setIconSize(QSize(self._sp(FOOTER_ICON_SIZE), self._sp(FOOTER_ICON_SIZE)))
        self.theme_toggle_button.clicked.connect(self._on_theme_toggle_clicked)

        self.pin_toggle_button = FooterButton("", self.footer_bar)
        self.pin_toggle_button.setObjectName("footerIcon")
        self.pin_toggle_button.setFlat(True)
        self.pin_toggle_button.setCheckable(True)
        self.pin_toggle_button.setChecked(False)
        self.pin_toggle_button.setIconSize(QSize(self._sp(FOOTER_ICON_SIZE), self._sp(FOOTER_ICON_SIZE)))
        self.pin_toggle_button.toggled.connect(self._on_pin_toggled)

        self.settings_toggle_button = FooterButton("", self.footer_bar)
        self.settings_toggle_button.setObjectName("footerIcon")
        self.settings_toggle_button.setCheckable(True)
        self.settings_toggle_button.clicked.connect(self._on_settings_toggle_clicked)

        self.stats_toggle_button = FooterButton("", self.footer_bar)
        self.stats_toggle_button.setObjectName("footerIcon")
        self.stats_toggle_button.setCheckable(True)
        self.stats_toggle_button.setChecked(self._stats_visible)
        self.stats_toggle_button.clicked.connect(self._on_stats_toggle_clicked)

        self.sheets_button = FooterButton("", self.footer_bar)
        self.sheets_button.setObjectName("footerIcon")
        self.sheets_button.setCheckable(True)
        self.sheets_button.toggled.connect(self._toggle_sheets)

        self.controls_toggle_button = FooterButton("", self.footer_bar)
        self.controls_toggle_button.setObjectName("footerIcon")
        self.controls_toggle_button.setCheckable(True)
        self.controls_toggle_button.setChecked(self._controls_visible)
        self.controls_toggle_button.clicked.connect(self._on_controls_toggle_clicked)

        self.tutorial_button = FooterButton("Tutorial", self.footer_bar)
        self.tutorial_button.setObjectName("footerLink")
        self.tutorial_button.clicked.connect(self.tutorialRequested.emit)

        self.website_button = FooterButton("", self.footer_bar)
        self.website_button.setObjectName("footerIcon")
        self.website_button.clicked.connect(self.websiteRequested.emit)
        self.donate_button = FooterButton("Donate", self.footer_bar)
        self.donate_button.setObjectName("footerDonate")
        self.donate_button.clicked.connect(self.donateRequested.emit)

        for button in (
            self.settings_toggle_button,
            self.stats_toggle_button,
            self.controls_toggle_button,
            self.tutorial_button,
            self.website_button,
            self.donate_button,
        ):
            button.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
            button.setFlat(True)

        for button, name, description in (
            (self.theme_toggle_button, "Color theme", "Switch between light and dark mode"),
            (self.pin_toggle_button, "Keep window on top", "Pin or unpin this window"),
            (self.settings_toggle_button, "Settings", "Show or hide settings"),
            (self.controls_toggle_button, "Controls", "Show or hide instrument and recording controls"),
            (self.stats_toggle_button, "Stats", "Show or hide playing stats"),
            (self.sheets_button, "Sheets", "Show or hide sheets"),
            (self.website_button, "Official website", "Open the OpenPiano website in your browser"),
            (self.tutorial_button, "Tutorial", "Start the guided tutorial"),
            (self.donate_button, "Donate", "Support Justagwas with an optional donation in your browser"),
        ):
            describe_footer_button(button, name, description)
        footer_buttons = (
            self.theme_toggle_button, self.pin_toggle_button, self.settings_toggle_button,
            self.controls_toggle_button, self.stats_toggle_button, self.sheets_button,
            self.website_button, self.tutorial_button, self.donate_button,
        )
        for previous, following in zip(footer_buttons, footer_buttons[1:]):
            QWidget.setTabOrder(previous, following)

        row.addWidget(self.theme_toggle_button, 0, Qt.AlignLeft)
        row.addWidget(self.pin_toggle_button, 0, Qt.AlignLeft)
        row.addWidget(self.settings_toggle_button, 0, Qt.AlignLeft)
        row.addWidget(self.controls_toggle_button, 0, Qt.AlignLeft)
        row.addWidget(self.stats_toggle_button, 0, Qt.AlignLeft)
        row.addWidget(self.sheets_button, 0, Qt.AlignLeft)
        row.addStretch(1)
        row.addWidget(self.website_button, 0, Qt.AlignRight)
        row.addWidget(self.tutorial_button, 0, Qt.AlignRight)
        row.addWidget(self.donate_button, 0, Qt.AlignRight)

        outer.addWidget(self.footer_bar, 0)

    def _build_theme_icon(self, mode: str) -> QIcon:
        if not hasattr(self, "theme_toggle_button"):
            return QIcon()
        size = int(self.theme_toggle_button.iconSize().width())
        return build_theme_icon(mode=mode, size=size, color=self.theme.text_primary)

    def _refresh_footer_action_icons(self, size: int) -> None:
        accent = self.theme.accent_hover if self._theme_mode == "dark" else self.theme.accent
        for button, name in (
            (self.settings_toggle_button, "settings"),
            (self.controls_toggle_button, "controls"),
            (self.stats_toggle_button, "stats"),
            (self.sheets_button, "sheets"),
            (self.website_button, "website"),
        ):
            button.setIconSize(QSize(size, size))
            button.setIcon(build_footer_icon(name, self.theme.text_primary, size, checked_color=accent))
        self.donate_button.setIconSize(QSize(size, size))
        self.donate_button.setIcon(build_footer_icon("heart", accent, size))

    def _build_pin_icon(self, pinned: bool) -> QIcon:
        if not hasattr(self, "pin_toggle_button"):
            return QIcon()
        size = int(self.pin_toggle_button.iconSize().width())
        if size <= 0:
            size = 16
        screen = QGuiApplication.primaryScreen()
        dpr = float(screen.devicePixelRatio()) if screen is not None else 1.0
        px = int(round(size * dpr))
        icon = QPixmap(px, px)
        icon.setDevicePixelRatio(dpr)
        icon.fill(Qt.transparent)
        color = QColor(self.theme.accent if pinned else self.theme.text_primary)
        painter = QPainter(icon)
        painter.setRenderHint(QPainter.Antialiasing, True)
        pen = QPen(color, max(1.1, size * 0.10), Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        center = QPointF(size * 0.5, size * 0.56)
        if not pinned:
            painter.translate(center)
            painter.rotate(-28)
            painter.translate(-center)
        head_radius = size * 0.21
        head_center = QPointF(center.x(), center.y() - size * 0.30)
        painter.setBrush(color)
        painter.drawEllipse(head_center, head_radius, head_radius)
        painter.setBrush(Qt.NoBrush)
        stem_top = QPointF(center.x(), head_center.y() + head_radius * 0.95)
        stem_mid = QPointF(center.x(), center.y() + size * 0.12)
        painter.drawLine(stem_top, stem_mid)
        cross_y = head_center.y() + head_radius * 0.45
        cross_half = size * 0.14
        painter.drawLine(
            QPointF(center.x() - cross_half, cross_y),
            QPointF(center.x() + cross_half, cross_y),
        )
        needle_top = stem_mid
        needle_bottom = QPointF(center.x(), center.y() + size * 0.40)
        painter.drawLine(needle_top, needle_bottom)
        painter.end()
        return QIcon(icon)

    def _refresh_pin_toggle_icon(self) -> None:
        if not hasattr(self, "pin_toggle_button"):
            return
        self.pin_toggle_button.setIcon(self._build_pin_icon(self._window_pinned))
        self._update_pin_tooltip(self._window_pinned)

    def _on_theme_toggle_clicked(self) -> None:
        next_mode = "light" if self._theme_mode == "dark" else "dark"
        self.themeModeChanged.emit(next_mode)

    def _on_pin_toggled(self, checked: bool) -> None:
        self._apply_window_pin_state(bool(checked))

    def _apply_window_pin_state(self, enabled: bool) -> None:
        pinned = bool(enabled)
        if getattr(self, "_window_pinned", False) == pinned:
            self._refresh_pin_toggle_icon()
            return
        self._window_pinned = pinned
        was_maximized = self.isMaximized()
        was_fullscreen = self.isFullScreen()
        self.setWindowFlag(Qt.WindowStaysOnTopHint, pinned)
        self.show()
        if was_fullscreen:
            self.showFullScreen()
        elif was_maximized:
            self.showMaximized()
        self._apply_windows_title_bar_theme()
        self._refresh_pin_toggle_icon()

    def _update_pin_tooltip(self, pinned: bool) -> None:
        if not hasattr(self, "pin_toggle_button"):
            return
        self.pin_toggle_button.setToolTip(
            "Stop keeping OpenPiano on top" if pinned else "Keep OpenPiano on top"
        )

    def _build_tutorial_overlay(self, parent: QWidget) -> None:
        self._tutorial_overlay = TutorialOverlay(self.theme, parent)
        self._tutorial_overlay.nextRequested.connect(self.tutorialNextRequested.emit)
        self._tutorial_overlay.backRequested.connect(self.tutorialBackRequested.emit)
        self._tutorial_overlay.skipRequested.connect(self.tutorialSkipRequested.emit)
        self._tutorial_overlay.finishRequested.connect(self.tutorialFinishRequested.emit)
        self._tutorial_overlay.setGeometry(parent.rect())
        self._tutorial_overlay.hide()

    def _build_keybind_spotlight_overlay(self, parent: QWidget) -> None:
        self._keybind_overlay = SpotlightOverlay(self.theme, parent)
        self._keybind_overlay.setGeometry(parent.rect())
        self._keybind_overlay.hide()

    def _set_interaction_cursors(self) -> None:
        self.piano_widget.setFocusPolicy(Qt.StrongFocus)
        self.controls_scroll.setFocusPolicy(Qt.NoFocus)
        self.controls_scroll.viewport().setFocusPolicy(Qt.NoFocus)
        for button in self.findChildren(QPushButton):
            self._set_widget_cursor(button)
            button.setFocusPolicy(Qt.TabFocus)
        for combo in self.findChildren(QComboBox):
            self._set_widget_cursor(combo)
            combo.setFocusPolicy(Qt.TabFocus)
            view = combo.view()
            if view is not None:
                self._set_widget_cursor(view)
                viewport = view.viewport()
                if viewport is not None:
                    self._set_widget_cursor(viewport)
        for checkbox in self.findChildren(QCheckBox):
            self._set_widget_cursor(checkbox)
            checkbox.setFocusPolicy(Qt.TabFocus)
        for slider in self.findChildren(QSlider):
            self._set_widget_cursor(slider)
            slider.setFocusPolicy(Qt.TabFocus)

    @staticmethod
    def _set_widget_cursor(widget: QWidget) -> None:
        if widget.isEnabled():
            widget.setCursor(Qt.PointingHandCursor)
        else:
            widget.unsetCursor()

    def _install_wheel_guards(self) -> None:
        if not self._global_event_filter_installed:
            app = QApplication.instance()
            if app is not None:
                app.installEventFilter(self)
                self._global_event_filter_installed = True
        wheel_targets: list[QWidget] = []
        wheel_target_ids: set[int] = set()
        for combo in self.findChildren(QComboBox):
            view = combo.view()
            if view is not None:
                wheel_targets.append(view)
                wheel_target_ids.add(id(view))
                viewport = view.viewport()
                if viewport is not None:
                    wheel_targets.append(viewport)
                    wheel_target_ids.add(id(viewport))
        self._wheel_allowed_widgets = tuple(wheel_targets)
        self._wheel_allowed_widget_ids = wheel_target_ids

    def _wheel_allowed(self, watched: object) -> bool:
        if id(watched) in self._wheel_allowed_widget_ids:
            return True
        for target in self._wheel_allowed_widgets:
            if is_descendant_of(watched, target):
                return True
        return False

    def _is_tutorial_descendant(self, watched: object) -> bool:
        overlay = getattr(self, "_tutorial_overlay", None)
        if overlay is None:
            return False
        return is_descendant_of(watched, overlay)

    def is_keybind_edit_allowed_target(self, watched: object) -> bool:
        if is_descendant_of(watched, self.piano_widget):
            return True
        if is_descendant_of(watched, self.keybind_row_widget):
            return True
        return is_descendant_of(watched, self.keybind_hint_label)

    @staticmethod
    def event_widget_at_pointer(watched: object, event: QEvent) -> object:
        global_pos_getter = getattr(event, "globalPosition", None)
        if callable(global_pos_getter):
            try:
                global_pos = global_pos_getter()
                widget = QApplication.widgetAt(global_pos.toPoint())
                if widget is not None:
                    return widget
            except Exception:
                return watched
        return watched

    @staticmethod
    def _is_interactive_control(watched: object) -> bool:
        return isinstance(watched, (QPushButton, QComboBox, QSlider, QCheckBox, QAbstractItemView))

    def eventFilter(self, watched, event):                          
        event_type = event.type()
        in_window_scope = watched is self or is_descendant_of(watched, self)
        popup_target = self._wheel_allowed(watched)
        wheel_popup_target = event_type == QEvent.Wheel and popup_target
        if not in_window_scope and not popup_target:
            return super().eventFilter(watched, event)

        if watched is self._tutorial_target_widget and event_type in (QEvent.Move, QEvent.Resize):
            self._sync_tutorial_overlay()

        if (event_type == QEvent.MouseButtonPress and self.sheets.editing
                and isinstance(watched, QWidget) and watched.window() is self
                and not is_descendant_of(watched, self.sheets.editor.viewport())):
            self.sheets.set_editing(False)

        if event_type in {QEvent.EnabledChange, QEvent.Polish}:
            if (
                isinstance(watched, QWidget)
                and (self._is_interactive_control(watched) or self._wheel_allowed(watched))
            ):
                self._set_widget_cursor(watched)

        if self._tutorial_mode or self._keybind_edit_active:
            modal = QApplication.activeModalWidget()
            if modal is not None and is_descendant_of(watched, modal):
                return super().eventFilter(watched, event)

        if self._tutorial_mode and not self._is_tutorial_descendant(watched):
            if event_type in {
                QEvent.MouseButtonPress,
                QEvent.MouseButtonRelease,
                QEvent.MouseButtonDblClick,
                QEvent.MouseMove,
                QEvent.Wheel,
                QEvent.KeyPress,
                QEvent.KeyRelease,
                QEvent.Shortcut,
                QEvent.ShortcutOverride,
                QEvent.ContextMenu,
            }:
                event.accept()
                return True

        if self._keybind_edit_active:
            blocked_mouse_events = {
                QEvent.MouseButtonPress,
                QEvent.MouseButtonRelease,
                QEvent.MouseButtonDblClick,
                QEvent.MouseMove,
                QEvent.ContextMenu,
            }
            if event_type == QEvent.Wheel:
                self.keybindEditActionBlocked.emit()
                event.accept()
                return True
            target = self.event_widget_at_pointer(watched, event)
            if event_type in blocked_mouse_events and not self.is_keybind_edit_allowed_target(target):
                if event_type in {QEvent.MouseButtonPress, QEvent.ContextMenu}:
                    self.keybindEditActionBlocked.emit()
                event.accept()
                return True

        if (event_type == QEvent.MouseButtonRelease and isinstance(watched, QWidget)
                and watched.window() is self and not self._tutorial_mode
                and not self._keybind_edit_active):
            QTimer.singleShot(0, self, self._restore_piano_focus_after_mouse)

        if event_type == QEvent.Wheel:
            if wheel_popup_target:
                return super().eventFilter(watched, event)
            if self._is_interactive_control(watched):
                event.accept()
                return True
        return super().eventFilter(watched, event)

    def _position_recording_indicator(self) -> None:
        if not hasattr(self, "recording_indicator"):
            return
        dot = self.recording_indicator
        root = self.centralWidget()
        if root is None:
            return
        margin = self._sp(10)
        x = max(margin, root.width() - dot.width() - margin)
        y = margin
        dot.move(x, y)
        if self._recording_active:
            dot.raise_()


    def _apply_style(self) -> None:
        light_theme = QColor(self.theme.app_bg).lightnessF() > 0.6
        accent_foreground = "#FFFFFF"
        stats_slot_bg = "#F7F4EF" if light_theme else "transparent"
        popup_body_bg = self.theme.panel_bg if light_theme else self.theme.app_bg
        effects_backdrop = "#D9B4BA" if light_theme else self.theme.app_bg
        label_font = self._sp(11)
        stats_value_font = self._sp(12)
        card_title_font = self._sp(12)
        button_font = self._sp(10)
        footer_font = max(8, int(round(10.2 * self._ui_scale)))
        combo_height = self._sp(24)
        slider_min_h = max(16, self._sp(24))
        self.controls_scroll.setFixedHeight(self._sp(90))
        dot_size = max(12, self._sp(14))
        dot_radius = dot_size // 2
        self.recording_indicator.setFixedSize(dot_size, dot_size)
        self._recording_indicator_effect.setBlurRadius(max(16, self._sp(22)))
        glow_color = QColor(self.theme.accent_hover)
        glow_color.setAlpha(210)
        self._recording_indicator_effect.setColor(glow_color)
        self._refresh_scaled_layout_metrics()
        style_sheet = f"""
            QMainWindow {{
                background-color: {self.theme.app_bg};
            }}
            QMainWindow[effectsLayout="true"] {{
                background-color: {effects_backdrop};
            }}
            #statsBar {{
                background: {self.theme.panel_bg};
                border: 1px solid {self.theme.border};
                border-radius: 8px;
            }}
            #statsBar[effectsPopup="true"] {{
                background: {self.theme.panel_bg};
                border: 1px solid {self.theme.border};
                border-radius: 8px;
            }}
            #statsSlot {{
                background: {stats_slot_bg};
                border: none;
                border-radius: 6px;
                min-width: {self._sp(112)}px;
            }}
            #statsTitle {{
                color: {self.theme.text_secondary};
                font: 600 {self._sp(8)}pt "Segoe UI";
            }}
            #statsValue {{
                color: {self.theme.text_primary};
                font: 700 {stats_value_font}pt "Consolas";
            }}
            #settingsPanel {{
                background: {self.theme.panel_bg};
                border: 1px solid {self.theme.border};
                border-radius: 8px;
            }}
            #settingsDivider {{ background: {self.theme.border}; }}
            QPushButton#settingsCategory {{
                text-align: left;
                padding: {self._sp(6)}px {self._sp(10)}px;
                border: 1px solid transparent;
                border-radius: {self._sp(5)}px;
                color: {self.theme.text_secondary};
                background: transparent;
                font: 600 {button_font}pt "Segoe UI";
            }}
            QPushButton#settingsCategory:focus {{ border-color: {self.theme.accent}; }}
            QPushButton#settingsCategory:checked:focus {{ border-color: {accent_foreground}; }}
            #controlsScroll {{
                background: {self.theme.app_bg};
                border: none;
            }}
            QScrollArea#controlsScroll[effectsPopup="true"] {{
                background: {self.theme.panel_bg};
                border: 1px solid {self.theme.border};
                border-radius: 8px;
            }}
            QScrollArea#controlsScroll QWidget#qt_scrollarea_viewport {{
                background: {self.theme.app_bg};
                border: none;
            }}
            QScrollArea#controlsScroll[effectsPopup="true"] QWidget#qt_scrollarea_viewport {{
                background: {self.theme.panel_bg};
                border: none;
            }}
            QScrollArea#controlsScroll[effectsPopup="true"] #controlsBody {{
                background: {popup_body_bg};
            }}
            #controlsBody {{
                background: {self.theme.app_bg};
            }}
            #settingsCard {{
                background: {self.theme.panel_bg};
                border: 1px solid {self.theme.border};
                border-radius: 8px;
            }}
            #settingsCardTitle {{
                color: {self.theme.text_primary};
                font: 700 {card_title_font}pt "Segoe UI";
            }}
            #settingLabel {{
                color: {self.theme.text_secondary};
                font: 600 {label_font}pt "Segoe UI";
            }}
            #settingsPanel #settingLabel {{
                font: 600 {button_font}pt "Segoe UI";
                min-width: {self._sp(80)}px;
            }}
            #updatesLabel {{
                color: {self.theme.text_secondary};
                font: 600 {button_font}pt "Segoe UI";
            }}
            #settingsPanel #modeButton, #settingsPanel #animCombo {{ font: 600 {button_font}pt "Segoe UI"; }}
            #settingValue {{
                color: {self.theme.text_primary};
                font: 600 {button_font}pt "Consolas";
                min-width: {self._sp(54)}px;
            }}
            #settingHint {{
                color: {self.theme.text_secondary};
                font: 500 {self._sp(9)}pt "Segoe UI";
            }}
            #settingCheckbox {{
                color: {self.theme.text_primary};
                font: 600 {self._sp(10)}pt "Segoe UI";
                spacing: 6px;
                padding: {self._sp(2)}px 0 {self._sp(2)}px 0;
                margin: 0;
            }}
            #modeHolder, #settingsCategoryGroup {{
                background: {self.theme.app_bg};
                border: 1px solid {self.theme.border};
                border-radius: 8px;
            }}
            #modeButton {{
                background: transparent;
                color: {self.theme.text_secondary};
                border: none;
                border-radius: 6px;
                padding: {self._sp(4)}px {self._sp(11)}px;
                font: 600 {self._sp(11)}pt "Segoe UI";
            }}
            #modeButton:hover, QPushButton#settingsCategory:hover {{
                color: {self.theme.text_primary};
                background: {self.theme.panel_bg};
            }}
            #modeButton:checked, QPushButton#settingsCategory:checked {{
                color: {accent_foreground};
                background: {self.theme.accent};
            }}
            #instrumentCombo, #bankCombo, #familyCombo, #presetCombo, #animCombo, #midiInputCombo, #sheetFileCombo {{
                background: {self.theme.app_bg};
                color: {self.theme.text_primary};
                border: 1px solid {self.theme.border};
                border-radius: 6px;
                padding: {self._sp(2)}px {self._sp(7)}px;
                padding-right: {self._sp(26)}px;
                font: 600 {label_font}pt "Segoe UI";
                min-height: {combo_height}px;
            }}
            #controlsBody QComboBox {{
                padding-right: {self._sp(6)}px;
            }}
            #instrumentCombo::drop-down,
            #bankCombo::drop-down,
            #familyCombo::drop-down,
            #presetCombo::drop-down,
            #animCombo::drop-down,
            #sheetFileCombo::drop-down,
            #midiInputCombo::drop-down {{
                subcontrol-origin: padding;
                subcontrol-position: top right;
                width: {self._sp(24)}px;
                border: none;
                border-left: 1px solid {self.theme.border};
                border-top-right-radius: 6px;
                border-bottom-right-radius: 6px;
                background: {self.theme.panel_bg};
            }}
            #instrumentCombo::down-arrow,
            #bankCombo::down-arrow,
            #familyCombo::down-arrow,
            #presetCombo::down-arrow,
            #animCombo::down-arrow,
            #sheetFileCombo::down-arrow,
            #midiInputCombo::down-arrow {{
                image: none;
                width: 0px;
                height: 0px;
                border: none;
                margin: 0;
                padding: 0;
                background: transparent;
            }}
            #instrumentCombo QAbstractItemView,
            #bankCombo QAbstractItemView,
            #familyCombo QAbstractItemView,
            #presetCombo QAbstractItemView,
            #animCombo QAbstractItemView,
            #sheetFileCombo QAbstractItemView,
            #midiInputCombo QAbstractItemView {{
                background: {self.theme.panel_bg};
                color: {self.theme.text_primary};
                border: 1px solid {self.theme.border};
                selection-background-color: {self.theme.accent};
                selection-color: {accent_foreground};
                font: 700 {button_font}pt "Segoe UI";
            }}
            #volumeSlider,
            #velocitySlider,
            #transposeSlider,
            #sustainSlider,
            #sustainFadeSlider,
            #uiScaleSlider {{
                min-height: {slider_min_h}px;
                background: transparent;
            }}
            #colorButton, #actionButton {{
                background: {self.theme.panel_bg};
                color: {self.theme.text_primary};
                border: 1px solid {self.theme.border};
                border-radius: 6px;
                padding: {self._sp(4)}px {self._sp(8)}px;
                font: 600 {button_font}pt "Segoe UI";
            }}
            #recordingTimer {{
                background: {self.theme.app_bg};
                color: {self.theme.text_primary};
                border: 1px solid {self.theme.border};
                border-radius: 6px;
                padding: {self._sp(4)}px {self._sp(7)}px;
                font: 700 {self._sp(10)}pt "Consolas";
            }}
            #colorButton:hover, #actionButton:hover {{
                background: {self.theme.accent};
                color: {accent_foreground};
            }}
            #actionButton:disabled {{
                color: {self.theme.text_secondary};
                border-color: {self.theme.border};
                background: {self.theme.app_bg};
            }}
            #footerBar {{
                background: transparent;
                border: none;
            }}
            #footerDivider {{
                background: {self.theme.border};
                border: none;
            }}
            #footerLink {{
                background: transparent;
                color: {self.theme.accent};
                border: none;
                padding-top: 2px;
                padding-right: 2px;
                padding-bottom: 2px;
                padding-left: 2px;
                font: 700 {footer_font}pt "Segoe UI";
                text-align: left;
            }}
            #footerLink:hover {{
                color: {self.theme.text_primary};
                background: transparent;
            }}
            #footerVersion {{
                color: {self.theme.text_secondary};
                font: 700 {footer_font}pt "Segoe UI";
                padding-top: 0px;
            }}
            #footerIcon {{
                background: transparent;
                color: {self.theme.text_primary};
                border: none;
                min-width: {self._sp(FOOTER_ICON_SIZE + 5)}px;
                min-height: {self._sp(FOOTER_ICON_SIZE + 5)}px;
                padding: 2px;
                margin: 0;
            }}
            #footerIcon:hover {{
                background: transparent;
            }}
            #recordingIndicator {{
                background: {self.theme.accent};
                border: 1px solid {self.theme.accent_hover};
                border-radius: {dot_radius}px;
            }}
            """
        style_sheet += build_footer_stylesheet(self.theme, self._ui_scale, "light" if light_theme else "dark", frame_name="footerBar")
        self._refresh_checkbox_style_colors()
        if style_sheet != self._last_stylesheet:
            self._last_stylesheet = style_sheet
            self.setStyleSheet(style_sheet)
        self.sheets.style_for(self.theme, self._ui_scale)
        self._refresh_key_color_buttons()
        self._refresh_slider_style_colors()
        hover = QColor(self.theme.border)
        hover = hover.darker(108) if light_theme else hover.lighter(128)
        for combo in self.findChildren(ChevronComboBox):
            combo.set_arrow_colors(self.theme.text_secondary, self.theme.text_primary)
            combo.set_popup_colors(
                accent=self.theme.accent,
                text=self.theme.text_primary,
                panel=self.theme.panel_bg,
                hover=hover.name(),
            )
        self.set_theme_mode(self._theme_mode)
        self._position_recording_indicator()
        overlay = getattr(self, "_tutorial_overlay", None)
        if overlay is not None:
            overlay.set_theme(self.theme)
        keybind_overlay = getattr(self, "_keybind_overlay", None)
        if keybind_overlay is not None:
            keybind_overlay.set_theme(self.theme)
        self._position_effects_overlays()

    def _schedule_layout_refresh(self) -> None:
        if self._layout_refresh_timer.isActive():
            return
        self._layout_refresh_timer.start()

    def _set_effects_panels_attached(self, attached: bool) -> None:
        root = self.centralWidget()
        if root is None:
            return
        if attached:
            if not self._effects_panels_detached:
                self.footer_bar.show()
                return
            normal_widgets = (
                self.stats_bar,
                self.controls_scroll,
                self.settings_panel,
            )
            self._outer_layout.removeWidget(self.footer_bar)
            for widget in normal_widgets:
                self._outer_layout.removeWidget(widget)
            for index, widget in enumerate(normal_widgets, start=2):
                self._outer_layout.insertWidget(index, widget)
            self._outer_layout.addWidget(self.footer_bar, 0)
            self._effects_panels_detached = False
            self.stats_bar.setProperty("effectsPopup", False)
            self.controls_scroll.setProperty("effectsPopup", False)
            self.settings_panel.setProperty("effectsPopup", False)
            self._refresh_effects_popup_polish()
            self.footer_bar.show()
            return

        if self._effects_panels_detached:
            return
        for widget in (self.stats_bar, self.controls_scroll, self.settings_panel):
            self._outer_layout.removeWidget(widget)
        self._effects_panels_detached = True
        self.stats_bar.setProperty("effectsPopup", True)
        self.controls_scroll.setProperty("effectsPopup", True)
        self.settings_panel.setProperty("effectsPopup", True)
        self._refresh_effects_popup_polish()

    def _refresh_effects_popup_polish(self) -> None:
        for widget in (self.stats_bar, self.controls_scroll, self.settings_panel):
            widget.style().unpolish(widget)
            widget.style().polish(widget)
            widget.update()

    def _set_window_resizable_for_effects(self, enabled: bool) -> QRect | None:
        maximum = 16777215
        if enabled:
            if self._effects_previous_geometry is None and not self.isFullScreen():
                self._effects_previous_geometry = self.geometry()
            if self._effects_previous_window_flags is None:
                self._effects_previous_window_flags = self.windowFlags()
            self.setMinimumSize(0, 0)
            self.setMaximumSize(maximum, maximum)
            was_visible = self.isVisible()
            if hasattr(Qt, "MSWindowsFixedSizeDialogHint"):
                self.setWindowFlag(Qt.MSWindowsFixedSizeDialogHint, False)
            self.setWindowFlag(Qt.FramelessWindowHint, True)
            if was_visible:
                self.showFullScreen()
                QTimer.singleShot(0, self, lambda: self._apply_windows_borderless_frame(True))
            return None

        self.setMinimumSize(0, 0)
        self.setMaximumSize(maximum, maximum)
        was_visible = self.isVisible()
        flags = self._effects_previous_window_flags
        self._effects_previous_window_flags = None
        if flags is None:
            self.setWindowFlag(Qt.FramelessWindowHint, False)
            if hasattr(Qt, "MSWindowsFixedSizeDialogHint"):
                self.setWindowFlag(Qt.MSWindowsFixedSizeDialogHint, True)
        else:
            self.setWindowFlags(flags)
        self.setWindowFlag(Qt.WindowStaysOnTopHint, self._window_pinned)
        if was_visible:
            self.showNormal()
        elif self.isFullScreen():
            self.setWindowState(self.windowState() & ~Qt.WindowFullScreen)
        self._apply_windows_borderless_frame(False)
        previous = self._effects_previous_geometry
        self._effects_previous_geometry = None
        return previous

    def _effects_panels(self) -> list[tuple[QWidget, int]]:
        panels = []
        if self._controls_visible:
            panels.append((self.controls_scroll, self.controls_scroll.height()))
        if self._stats_visible:
            panels.append((self.stats_bar, max(self._sp(56), self.stats_bar.sizeHint().height())))
        if self._settings_visible:
            panels.append((self.settings_panel, self.settings_panel.sizeHint().height()))
        return panels

    def _effects_overlay_height(self, panels: list[tuple[QWidget, int]]) -> int:
        if not panels:
            return 0
        return self._sp(14) + sum(height + self._sp(10) for _, height in panels)

    def _position_effects_overlays(self) -> None:
        if not self._effects_layout_active:
            return
        root = self.centralWidget()
        if root is None:
            return
        margin = self._sp(14)
        gap = self._sp(10)
        width = max(1, min(root.width() - (margin * 2), self._sp(980)))
        x = max(margin, int((root.width() - width) / 2))
        panels = self._effects_panels()
        self.piano_widget.set_effects_overlay_height(self._effects_overlay_height(panels))
        y = self.piano_widget.y() + self.piano_widget.key_top_y()
        for widget, height in panels:
            y -= gap + height
            widget.setGeometry(x, y, width, height)
            widget.raise_()
        self.footer_bar.raise_()
        self.recording_indicator.raise_()
        if self._keybind_edit_active:
            self._sync_keybind_overlay()
            self._keybind_overlay.raise_()
        if self._tutorial_mode:
            self._sync_tutorial_overlay()

    def _finalize_normal_layout_transition(
        self,
        transition_id: int,
        previous_geometry: QRect | None = None,
    ) -> None:
        if transition_id != self._layout_transition_id or self._effects_layout_active:
            return
        root = self.centralWidget()
        if root is None:
            return
        self._set_effects_panels_attached(True)
        self.stats_bar.setVisible(self._stats_visible)
        self.controls_scroll.setVisible(self._controls_visible)
        self.settings_panel.setVisible(self._settings_visible)
        self.footer_bar.show()
        self._outer_layout.invalidate()
        root.updateGeometry()
        self.refresh_fixed_size()
        if previous_geometry is not None and not previous_geometry.isEmpty():
            self._restore_position_or_center(previous_geometry.x(), previous_geometry.y())
        self.footer_bar.raise_()

    def _schedule_normal_layout_restoration(self, previous_geometry: QRect | None) -> None:
        transition_id = self._layout_transition_id
        saved_geometry = (
            QRect(previous_geometry)
            if previous_geometry is not None and not previous_geometry.isEmpty()
            else None
        )
        QTimer.singleShot(
            0,
            self,
            lambda: self._finalize_normal_layout_transition(transition_id, saved_geometry),
        )
        QTimer.singleShot(
            50,
            self,
            lambda: self._finalize_normal_layout_transition(transition_id),
        )

    def _set_effects_layout_active(self, active: bool) -> None:
        target = bool(active)
        if target == self._effects_layout_active:
            self._position_effects_overlays()
            return
        self._layout_transition_id += 1
        self._effects_layout_active = target
        self.setProperty("effectsLayout", target)
        self.style().unpolish(self)
        self.style().polish(self)
        self.update()

        if target:
            self._set_effects_panels_attached(False)
            self.stats_bar.setVisible(self._stats_visible)
            self._outer_layout.setContentsMargins(0, 0, 0, 0)
            self._outer_layout.setSpacing(0)
            self._outer_layout.setAlignment(self.piano_widget, Qt.AlignmentFlag(0))
            self.piano_widget.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
            self._set_window_resizable_for_effects(True)
            self._sync_drawer_visibility()
            self._position_effects_overlays()
            return

        self._outer_layout.setContentsMargins(14, 14, 14, self._sp(6))
        self._outer_layout.setSpacing(10)
        self._outer_layout.setAlignment(self.piano_widget, Qt.AlignHCenter)
        self.piano_widget.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)
        previous_geometry = self._set_window_resizable_for_effects(False)
        self._set_effects_panels_attached(True)
        self.stats_bar.setVisible(self._stats_visible)
        self._sync_drawer_visibility()
        self.footer_bar.show()
        self._outer_layout.invalidate()
        self._schedule_normal_layout_restoration(previous_geometry)

    def _toggle_sheets(self, visible: bool) -> None:
        if not visible:
            self.sheets.stop_scroll()
            if self.sheets.editing:
                self.sheets.set_editing(False)
        self.sheets.setVisible(visible)
        self.refresh_fixed_size()
        if visible and not self._tutorial_mode:
            self._restore_sheet_scroll()
        self.piano_widget.setFocus(Qt.OtherFocusReason)

    def _restore_sheet_scroll(self) -> None:
        if self._pre_tutorial_scroll is None or self.sheets.isHidden():
            return
        x, y = self._pre_tutorial_scroll
        self._pre_tutorial_scroll = None
        self.sheets.view.horizontalScrollBar().setValue(x)
        self.sheets.view.verticalScrollBar().setValue(y)

    def _available_client_height(self, screen: QRect) -> int:
        frame = max(24, self.frameGeometry().height() - self.height() + 8)
        return max(1, screen.height() - frame)

    def _sheet_height_limit(self) -> int:
        screen = self._available_geometry_for_window()
        minimum = self.sheets.minimum_reading_height()
        if self._effects_layout_active:
            reserved = (self.footer_bar.sizeHint().height() + self.piano_widget.minimumSizeHint().height()
                        + self._effects_overlay_height(self._effects_panels()))
            available = self.centralWidget().height() - reserved
            return max(minimum, min(screen.height() // 2, available))
        self._outer_layout.activate()
        sheet_item = self._outer_layout.itemAt(self._outer_layout.indexOf(self.sheets))
        other = self.sizeHint().height() - sheet_item.sizeHint().height()
        return max(minimum, self._available_client_height(screen) - other)

    def _resize_sheets(self, height: int) -> None:
        height = min(max(self.sheets.minimum_reading_height(), height), self._sheet_height_limit())
        previous = self.sheets.height()
        top = self.y()
        self.sheets.preferred_height = round(height / self._ui_scale)
        self.refresh_fixed_size()
        if not self._effects_layout_active:
            screen = self._available_geometry_for_window()
            self.move(self.x(), max(screen.top(), top + previous - self.sheets.height()))
        self.sheets.preferencesChanged.emit()

    def _fit_normal_height(self, height: int) -> int:
        screen = self._available_geometry_for_window()
        if self._ui_scale > UI_SCALE_MIN or screen.isEmpty():
            return height
        available = self._available_client_height(screen)
        if height <= available:
            return height
        self._outer_layout.setSpacing(self._sp(4))
        self._outer_layout.activate()
        if self.minimumSizeHint().height() > available:
            self._outer_layout.setSpacing(0)
            self._outer_layout.setContentsMargins(14, 0, 14, 0)
            self._outer_layout.activate()
        return max(self.minimumSizeHint().height(), min(available, self.sizeHint().height()))

    def refresh_fixed_size(self) -> None:
        if not self._effects_layout_active and self._outer_layout.spacing() != 10:
            self._outer_layout.setSpacing(10)
            self._outer_layout.setContentsMargins(14, 14, 14, self._sp(6))
        if not self.sheets.isHidden():
            height = max(self.sheets.minimum_reading_height(), self._sp(self.sheets.preferred_height))
            self.sheets.setFixedHeight(min(height, self._sheet_height_limit()))
        if self._effects_layout_active:
            self.centralWidget().layout().activate()
            if self.isVisible():
                self._fit_to_available_screen()
            self._position_recording_indicator()
            self._sync_tutorial_overlay()
            self._position_effects_overlays()
            return
        self.centralWidget().layout().activate()
        self.adjustSize()
        target_size = self.sizeHint()
        target_size.setHeight(self._fit_normal_height(target_size.height()))
        if self._controls_visible:
            margins = self.centralWidget().layout().contentsMargins()
            controls_width = self.controls_body.minimumSizeHint().width()
            target_size.setWidth(max(target_size.width(), controls_width + margins.left() + margins.right()))
        self.setFixedSize(target_size)
        if self.isVisible():
            self._fit_to_available_screen()
            if not self.sheets.isHidden() or self._outer_layout.spacing() < 10:
                screen = self._available_geometry_for_window()
                overflow = self.frameGeometry().bottom() - screen.bottom()
                if overflow > 0:
                    self.move(self.x(), max(screen.top(), self.y() - overflow))
        self._position_recording_indicator()
        self._sync_tutorial_overlay()
        self._sync_keybind_overlay()

    def _available_geometry_for_window(self) -> QRect:
        handle = self.windowHandle()
        screen = handle.screen() if handle is not None else QGuiApplication.primaryScreen()
        if screen is None:
            return QRect(0, 0, 0, 0)
        return screen.availableGeometry()

    def _available_screen_geometries(self) -> list[QRect]:
        geometries = [screen.availableGeometry() for screen in QGuiApplication.screens()]
        return [geometry for geometry in geometries if not geometry.isEmpty()]

    def is_window_position_fully_visible(self, x: int, y: int) -> bool:
        window_rect = QRect(QPoint(int(x), int(y)), self.size())
        return any(available.contains(window_rect) for available in self._available_screen_geometries())

    def move_to_saved_position_if_visible(self, x: int | None, y: int | None) -> bool:
        if x is None or y is None:
            return False
        self.refresh_fixed_size()
        self._fit_to_available_screen()
        try:
            target_x = int(x)
            target_y = int(y)
        except (TypeError, ValueError):
            return False
        if not self.is_window_position_fully_visible(target_x, target_y):
            return False
        self.move(QPoint(target_x, target_y))
        return True

    def _fit_to_available_screen(self) -> None:
        if self._fitting_to_screen:
            return
        available = self._available_geometry_for_window()
        if available.isEmpty():
            return
        frame = self.frameGeometry()
        width_margin = max(24, frame.width() - self.width() + 8)
        max_width = max(1, available.width() - width_margin)
        max_height = self._available_client_height(available)
        initial_scale = self._ui_scale
        self._fitting_to_screen = True
        try:
            for _ in range(self._ui_scale_steps + 1):
                current_size = self.sizeHint() if self._effects_layout_active else self.size()
                if current_size.width() <= max_width and current_size.height() <= max_height:
                    break
                if self._ui_scale <= UI_SCALE_MIN + 0.001:
                    break
                ratio = min(max_width / max(1, current_size.width()),
                            max_height / max(1, current_size.height()))
                steps = int((self._ui_scale * ratio - UI_SCALE_MIN) / UI_SCALE_STEP)
                fitted_scale = round(max(UI_SCALE_MIN, min(
                    UI_SCALE_MIN + max(0, steps) * UI_SCALE_STEP,
                    self._ui_scale - UI_SCALE_STEP)), 2)
                self.set_ui_scale(fitted_scale)
                self.refresh_fixed_size()
            if not self._tutorial_mode and abs(self._ui_scale - initial_scale) >= 0.001:
                self.uiScaleChanged.emit(self._ui_scale)
        finally:
            self._fitting_to_screen = False

    def center_on_screen(self) -> None:
        self.refresh_fixed_size()
        self._fit_to_available_screen()
        available = self._available_geometry_for_window()
        if available.isEmpty():
            return
        frame = self.frameGeometry()
        frame.moveCenter(available.center())
        top_left = frame.topLeft()
        if frame.left() < available.left():
            top_left.setX(available.left())
        if frame.top() < available.top():
            top_left.setY(available.top())
        if frame.right() > available.right():
            top_left.setX(max(available.left(), available.right() - frame.width() + 1))
        if frame.bottom() > available.bottom():
            top_left.setY(max(available.top(), available.bottom() - frame.height() + 1))
        self.move(top_left)

    def _restore_position_or_center(self, x: int | None, y: int | None) -> None:
        if not self.move_to_saved_position_if_visible(x, y):
            self.center_on_screen()

    def show_at_position_or_centered(self, x: int | None, y: int | None) -> None:
        if self._effects_layout_active:
            previous = self._effects_previous_geometry
            if previous is not None and not previous.isEmpty() and x is not None and y is not None:
                try:
                    saved_position = QPoint(int(x), int(y))
                    candidate = QRect(saved_position, previous.size())
                except (TypeError, ValueError):
                    saved_position = None
                    candidate = QRect()
                target_screen = QGuiApplication.screenAt(saved_position) if saved_position is not None else None
                if target_screen is not None:
                    self.winId()
                    handle = self.windowHandle()
                    if handle is not None:
                        handle.setScreen(target_screen)
                if any(available.contains(candidate) for available in self._available_screen_geometries()):
                    self._effects_previous_geometry = candidate
            self.showFullScreen()
            QTimer.singleShot(0, self, lambda: self._apply_windows_borderless_frame(True))
            QTimer.singleShot(0, self, self._position_effects_overlays)
            return
        self.show()
        QTimer.singleShot(0, self, lambda: self._restore_position_or_center(x, y))

    def resizeEvent(self, event) -> None:                          
        super().resizeEvent(event)
        if self._effects_layout_active and not self.sheets.isHidden():
            self._schedule_layout_refresh()
        self._position_recording_indicator()
        self._sync_tutorial_overlay()
        self._sync_keybind_overlay()
        self._position_effects_overlays()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._apply_windows_title_bar_theme()
        self._apply_windows_borderless_frame(self._effects_layout_active)

    def _on_mode_clicked(self, checked: bool, mode: str) -> None:
        if checked:
            self.modeChanged.emit(mode)

    def _on_instrument_index_changed(self, index: int) -> None:
        if index < 0:
            return
        instrument_id = self.instrument_combo.itemData(index, role=Qt.UserRole)
        if isinstance(instrument_id, str):
            self.instrumentChanged.emit(instrument_id)

    def _on_bank_index_changed(self, index: int) -> None:
        if index < 0:
            return
        bank = self.bank_combo.itemData(index, role=Qt.UserRole)
        if isinstance(bank, int):
            self.bankChanged.emit(bank)

    def _on_preset_index_changed(self, index: int) -> None:
        if index < 0:
            return
        preset = self.preset_combo.itemData(index, role=Qt.UserRole)
        if self._family_browsing and isinstance(preset, tuple) and len(preset) == 2:
            self._selected_program = preset
            self.programChanged.emit(*preset)
            return
        if isinstance(preset, int):
            self.presetChanged.emit(preset)

    def _on_family_index_changed(self, index: int) -> None:
        if index < 0 or not self._family_browsing:
            return
        family = self.family_combo.itemData(index, role=Qt.UserRole)
        if not isinstance(family, int):
            return
        options = family_preset_options(self._family_entries, family)
        if not options:
            return
        old_program = self._selected_program
        addresses = {address for _, address in options}
        selected = old_program if old_program in addresses else options[0][1]
        self._populate_family_presets(options, selected)
        self._selected_program = selected
        if selected != old_program:
            self.programChanged.emit(*selected)

    def _populate_family_presets(
        self, options: list[tuple[str, tuple[int, int]]], selected: tuple[int, int],
    ) -> None:
        self._populate_combo(self.preset_combo, options, selected=selected, default_index=0)
        for index in range(self.preset_combo.count()):
            bank, preset = self.preset_combo.itemData(index, role=Qt.UserRole)
            address = f"Bank {bank}, preset {preset}"
            if address not in self.preset_combo.itemText(index):
                self.preset_combo.setItemData(index, f"MIDI bank {bank}, preset {preset}", Qt.ToolTipRole)

    def _on_midi_input_index_changed(self, index: int) -> None:
        if index < 0:
            return
        device = self.midi_input_combo.itemData(index, role=Qt.UserRole)
        if isinstance(device, str):
            self.midiInputDeviceChanged.emit(device)

    def _schedule_pending_midi_input_devices(self) -> None:
        if self._pending_midi_input_devices is not None:
            QTimer.singleShot(0, self._apply_pending_midi_input_devices)

    def _apply_pending_midi_input_devices(self) -> None:
        pending = self._pending_midi_input_devices
        if pending is None:
            return
        view = self.midi_input_combo.view()
        if view is not None and view.isVisible():
            return
        self._pending_midi_input_devices = None
        items, selected = pending
        self._set_midi_input_devices_now(items, selected)

    def _on_volume_value_changed(self, value: int) -> None:
        self.volume_value.setText(f"{value}%")
        self.volumeChanged.emit(normalize_volume(value / 100.0))

    def _on_velocity_value_changed(self, value: int) -> None:
        velocity = max(1, min(127, int(value)))
        self.velocity_value.setText(str(velocity))
        self.velocityChanged.emit(velocity)

    def _on_transpose_value_changed(self, value: int) -> None:
        self.transpose_value.setText(f"{value:+d}")
        self.transposeChanged.emit(int(value))

    def _on_sustain_percent_changed(self, value: int) -> None:
        self.sustain_value.setText(f"{int(value)}%")
        self.sustainPercentChanged.emit(int(value))

    def _on_sustain_fade_changed(self, value: int) -> None:
        self.sustain_fade_value.setText(f"{int(value)}%")
        self.sustainFadeChanged.emit(int(value))

    def _on_ui_scale_value_changed(self, value: int) -> None:
        scale = UI_SCALE_MIN + (int(value) * UI_SCALE_STEP)
        scale = max(UI_SCALE_MIN, min(UI_SCALE_MAX, round(scale, 2)))
        self.ui_scale_value.setText(f"{int(round(scale * 100.0))}%")
        if not self.ui_scale_slider.isSliderDown():
            self._ui_scale_commit_timer.start()

    def _on_ui_scale_slider_pressed(self) -> None:
        self._ui_scale_commit_timer.stop()

    def _on_ui_scale_slider_released(self) -> None:
        self._ui_scale_commit_timer.stop()
        self._commit_ui_scale_if_changed()

    def _commit_ui_scale_if_changed(self) -> None:
        steps = int(self.ui_scale_slider.value())
        scale = UI_SCALE_MIN + (steps * UI_SCALE_STEP)
        scale = max(UI_SCALE_MIN, min(UI_SCALE_MAX, round(scale, 2)))
        if abs(scale - self._applied_ui_scale) < 0.0001:
            return
        self._applied_ui_scale = scale
        self.uiScaleChanged.emit(scale)

    def _on_anim_index_changed(self, index: int) -> None:
        if index < 0:
            return
        speed = self.anim_speed_combo.itemData(index, role=Qt.UserRole)
        if isinstance(speed, str):
            self.animationSpeedChanged.emit(speed)

    def _on_piano_style_clicked(self, checked: bool, style: str) -> None:
        if not checked:
            return
        self.pianoStyleChanged.emit(style)

    def _on_key_color_clicked(self, target: str) -> None:
        fallback = {
            "white_key": self.theme.white_key,
            "white_key_pressed": self.theme.white_key_pressed,
            "black_key": self.theme.black_key,
            "black_key_pressed": self.theme.black_key_pressed,
        }
        current = (self._key_color_values.get(target) or fallback.get(target) or self.theme.accent)
        dialog = QColorDialog(QColor(current), self)
        with self._transient_dialog(dialog):
            dialog.setOption(QColorDialog.DontUseNativeDialog, True)
            dialog.setWindowTitle("Choose key color")
            dialog.setStyleSheet(self._message_box_stylesheet())
            self._apply_windows_title_bar_theme(dialog)
            apply_dialog_button_cursors_util(dialog)
            accepted = dialog.exec() == QDialog.Accepted
            if not accepted:
                return
            color = dialog.selectedColor()
            if not color.isValid():
                return
            hex_color = color.name(QColor.HexRgb)
            self.set_key_color(target, hex_color)
            self.keyColorChanged.emit(target, hex_color)

    def _on_settings_toggle_clicked(self) -> None:
        self.settingsToggled.emit(not self._settings_visible)

    def _on_controls_toggle_clicked(self) -> None:
        self.controlsToggled.emit(not self._controls_visible)
        self.controls_toggle_button.setChecked(self._controls_visible)

    def _on_stats_toggle_clicked(self) -> None:
        self.statsToggled.emit(not self._stats_visible)
        self.stats_toggle_button.setChecked(self._stats_visible)

    def _on_reset_defaults_clicked(self) -> None:
        if self.ask_yes_no(
            "Reset to Defaults",
            "Reset all settings to their default values?",
            default_yes=False,
        ):
            self.resetDefaultsRequested.emit()

    def _on_reset_key_colors_clicked(self) -> None:
        if self.ask_yes_no(
            "Reset Key Colors",
            "Reset key colors to the current theme defaults?",
            default_yes=False,
        ):
            self.resetKeyColorsRequested.emit()

    def _message_box_stylesheet(self) -> str:
        return message_box_stylesheet_util(self.theme, self._ui_scale)


    def _show_themed_message(self, **options) -> QMessageBox.StandardButton:
        with self.themed_message(**options) as dialog:
            return QMessageBox.StandardButton(dialog.exec())

    @contextmanager
    def themed_message(
        self,
        *,
        icon: QMessageBox.Icon,
        title: str,
        text: str,
        buttons: QMessageBox.StandardButtons = QMessageBox.Ok,
        default_button: QMessageBox.StandardButton | None = None,
    ):
        dialog = QMessageBox(self)
        with self._transient_dialog(dialog):
            dialog.setOption(QMessageBox.DontUseNativeDialog, True)
            dialog.setIcon(icon)
            dialog.setWindowTitle(title)
            dialog.setText(str(text))
            dialog.setTextFormat(Qt.PlainText)
            dialog.setStandardButtons(buttons)
            if default_button is not None:
                dialog.setDefaultButton(default_button)
            window_icon = self.windowIcon()
            if not window_icon.isNull():
                dialog.setWindowIcon(window_icon)
            dialog.setStyleSheet(self._message_box_stylesheet())
            apply_dialog_button_cursors_util(dialog)
            self._apply_windows_title_bar_theme(dialog)
            yield dialog

    @contextmanager
    def _transient_dialog(self, dialog):
        try:
            yield dialog
        finally:
            if isValid(dialog):
                dialog.deleteLater()
            if isValid(self):
                self._restore_focus_after_modal()

    def _restore_piano_focus_after_mouse(self) -> None:
        if (not self.isVisible() or self._tutorial_mode or self._keybind_edit_active
                or QApplication.activeModalWidget() is not None
                or QApplication.activePopupWidget() is not None):
            return
        focus = QApplication.focusWidget()
        if focus is not None and focus.window() is not self:
            return
        if isinstance(focus, (QLineEdit, QPlainTextEdit, QTextEdit)) and (
                focus is not self.sheets.editor or self.sheets.editing):
            return
        self.piano_widget.setFocus(Qt.MouseFocusReason)

    def _restore_focus_after_modal(self) -> None:
        QTimer.singleShot(0, self, self._restore_piano_focus_after_mouse)

    def show_info(self, title: str, text: str) -> None:
        self._show_themed_message(
            icon=QMessageBox.Information,
            title=title,
            text=text,
        )

    def show_warning(self, title: str, text: str) -> None:
        self._show_themed_message(
            icon=QMessageBox.Warning,
            title=title,
            text=text,
        )

    def ask_yes_no(self, title: str, text: str, *, default_yes: bool = False) -> bool:
        default_button = QMessageBox.Yes if default_yes else QMessageBox.No
        response = self._show_themed_message(
            icon=QMessageBox.Question,
            title=title,
            text=text,
            buttons=QMessageBox.Yes | QMessageBox.No,
            default_button=default_button,
        )
        return response == QMessageBox.Yes

    def set_audio_loading(self, name: str, *, waiting: bool = False) -> None:
        if waiting:
            self.instrument_label.setText('No output')
            self.instrument_label.setToolTip('Audio will resume when a Windows output device is available.')
        else:
            self.instrument_label.setText('Instrument')
            self.instrument_label.setToolTip(f'Loading {name}' if name else '')
        for control in (self.bank_combo, self.preset_combo, self.family_combo):
            control.set_loading(bool(name) and not waiting)
            control.setEnabled(not name and not waiting)

    def ask_audio_retry(self, detail: str) -> bool:
        response = self._show_themed_message(icon=QMessageBox.Warning, title='Audio Unavailable',
            text=f'Audio playback failed.\n\n{detail}\n\nYou can retry the audio output.',
            buttons=QMessageBox.Retry | QMessageBox.Close, default_button=QMessageBox.Close)
        return response == QMessageBox.Retry

    def ask_update_install_preference(self, *, latest_version: str, details_text: str = "", install_supported: bool = True) -> tuple[bool, bool]:
        return ask_update_install_preference(self, latest_version=latest_version, details_text=details_text, install_supported=install_supported)

    def ask_update_handoff(self, *, version: str, default_restart: bool = True, requires_elevation: bool = False) -> tuple[bool, bool]:
        return ask_update_handoff(self, version=version, default_restart=default_restart, requires_elevation=requires_elevation)

    def show_update_progress(self, title: str, text: str, *, allow_cancel: bool = True) -> None:
        dialog = get_update_dialog(self)
        if not getattr(dialog, "_openpiano_cancel_connected", False):
            dialog.canceled.connect(self.updateProgressCanceled.emit)
            dialog._openpiano_cancel_connected = True
        self._update_progress_dialog = dialog
        dialog.set_progress(0, text)
        dialog.set_cancel_enabled(allow_cancel)
        dialog.show()

    def set_update_progress(self, value: int, text: str = "") -> None:
        if self._update_progress_dialog is not None:
            self._update_progress_dialog.set_progress(value, text)

    def close_update_progress(self) -> None:
        dialog = self._update_progress_dialog
        self._update_progress_dialog = None
        if dialog is not None:
            dialog.hide()

    def _apply_windows_title_bar_theme(self, target: QWidget | None = None) -> None:
        if sys.platform != "win32":
            return
        widget = target or self
        hwnd = int(widget.winId())
        if hwnd <= 0:
            return
        use_dark_title_bar = 1 if self._theme_mode == "dark" else 0
        try:
            import ctypes

            value = ctypes.c_int(use_dark_title_bar)
            for attribute in (20, 19):
                result = ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    ctypes.c_void_p(hwnd),
                    ctypes.c_uint(attribute),
                    ctypes.byref(value),
                    ctypes.sizeof(value),
                )
                if result == 0:
                    break
        except Exception:
            return

    def _apply_windows_borderless_frame(self, enabled: bool) -> None:
        if sys.platform != "win32":
            return
        hwnd = int(self.winId())
        if hwnd <= 0:
            return
        try:
            import ctypes

            border_color = ctypes.c_uint(0xFFFFFFFE if enabled else 0xFFFFFFFF)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                ctypes.c_void_p(hwnd),
                ctypes.c_uint(34),
                ctypes.byref(border_color),
                ctypes.sizeof(border_color),
            )
            corner_preference = ctypes.c_int(1 if enabled else 0)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                ctypes.c_void_p(hwnd),
                ctypes.c_uint(33),
                ctypes.byref(corner_preference),
                ctypes.sizeof(corner_preference),
            )
        except Exception:
            return

    def set_theme(self, theme: ThemePalette) -> None:
        self.theme = theme
        self.stats_bar.set_theme(theme)
        self.piano_widget.set_theme(theme)
        self._apply_style()

    def set_mode(self, mode: PianoMode) -> None:
        target = self.mode_88_btn if mode == "88" else self.mode_61_btn
        target.setChecked(True)

    def _populate_combo(
        self,
        combo: ChevronComboBox,
        options: list[tuple[str, object]],
        *,
        selected: object,
        default_index: int = -1,
        keep_enabled_when_empty: bool = False,
    ) -> int:
        signals_were_blocked = combo.blockSignals(True)
        current_options = [
            (combo.itemText(index), combo.itemData(index, role=Qt.UserRole))
            for index in range(combo.count())
        ]
        if current_options != options:
            combo.clear()
            for label, user_data in options:
                combo.addItem(label, userData=user_data)

        target_index = -1
        for idx in range(combo.count()):
            if combo.itemData(idx, role=Qt.UserRole) == selected:
                target_index = idx
                break

        if target_index < 0 and default_index >= 0 and combo.count() > default_index:
            target_index = default_index
        if target_index >= 0:
            combo.setCurrentIndex(target_index)

        combo.blockSignals(signals_were_blocked)
        combo.setEnabled((keep_enabled_when_empty or combo.count() > 0) and not combo._loading)
        return target_index

    def set_instruments(self, instruments: list[InstrumentInfo], selected_id: str) -> None:
        self._populate_combo(
            self.instrument_combo,
            instrument_options(instruments),
            selected=str(selected_id or ""),
            default_index=0,
        )

    def set_bank_preset_options(
        self,
        banks: list[int],
        presets: list[int],
        selected_bank: int,
        selected_preset: int,
        preset_names: dict[int, str] | None = None,
        *,
        family_programs: dict[int, list[int]] | None = None,
        family_names: dict[int, dict[int, str]] | None = None,
    ) -> None:
        family_browsing = bool(family_programs)
        previous_browsing = self._family_browsing
        instrument_id = str(self.instrument_combo.currentData(Qt.UserRole) or "")
        same_instrument = instrument_id == self._family_instrument_id
        piano_bank = named_piano_bank(instrument_id)
        self._family_browsing = family_browsing
        self._family_instrument_id = instrument_id
        self.bank_label.setText("Bank")
        self.bank_label.setBuddy(self.family_combo if family_browsing else self.bank_combo)
        self.bank_combo.setVisible(not family_browsing)
        self.family_combo.setVisible(family_browsing)
        if family_browsing:
            self._family_entries = default_family_catalog(family_programs, family_names or {})
            self._selected_program = int(selected_bank), int(selected_preset)
            current_family = default_preset_family(*self._selected_program)
            requested_family = self.family_combo.currentData(Qt.UserRole)
            if not previous_browsing or not same_instrument or requested_family not in (-1, current_family):
                requested_family = current_family
            self._populate_combo(self.family_combo, family_options(self._family_entries),
                                 selected=requested_family, default_index=0)
            options = family_preset_options(self._family_entries, self.family_combo.currentData(Qt.UserRole))
            self._populate_family_presets(options, self._selected_program)
            return
        self._family_entries = []
        bank_names = None
        if piano_bank == "Pianos":
            bank_names = {0: f"Pianos ({len(set(presets))})"}
        elif piano_bank == "Steinway":
            bank_names = {0: "Steinway"}
        if piano_bank == "Steinway" and int(selected_bank) == 0:
            preset_names = {**(preset_names or {}), 0: "D-274 Concert"}
        self._populate_combo(
            self.bank_combo,
            bank_options(banks, bank_names),
            selected=int(selected_bank),
            default_index=0,
        )

        self._populate_combo(
            self.preset_combo,
            preset_options(presets, preset_names, include_numbers=piano_bank is None),
            selected=int(selected_preset),
            default_index=0,
        )

    def set_midi_input_devices(self, items: list[str], selected: str) -> None:
        normalized_items = [str(item).strip() for item in items if str(item).strip()]
        normalized_selected = str(selected).strip()
        view = self.midi_input_combo.view()
        if view is not None and view.isVisible():
            self._pending_midi_input_devices = (normalized_items, normalized_selected)
            return
        self._pending_midi_input_devices = None
        self._set_midi_input_devices_now(normalized_items, normalized_selected)

    def remove_midi_input_device(self, device: str) -> None:
        if self._pending_midi_input_devices is not None:
            items, _ = self._pending_midi_input_devices
        else:
            combo = self.midi_input_combo
            items = [combo.itemData(index) for index in range(combo.count())]
        self.set_midi_input_devices([name for name in items if name and name != device], "")

    def _set_midi_input_devices_now(self, items: list[str], selected: str) -> None:
        self._populate_combo(
            self.midi_input_combo,
            midi_input_options(items),
            selected=str(selected).strip(),
            default_index=0,
            keep_enabled_when_empty=True,
        )

    def set_recording_state(self, active: bool, has_take: bool) -> None:
        is_active = bool(active)
        has_recording = bool(has_take)
        self._recording_active = is_active
        self._recording_has_take = has_recording
        self.recording_toggle_button.blockSignals(True)
        self.recording_toggle_button.setChecked(is_active)
        self.recording_toggle_button.setText("Stop Recording" if is_active else "Start Recording")
        self.recording_toggle_button.blockSignals(False)
        self.recording_toggle_button.setEnabled(not self._recording_save_busy)
        self.save_recording_button.setText("Saving..." if self._recording_save_busy else "Save recording")
        self.save_recording_button.setEnabled(has_recording and not is_active and not self._recording_save_busy)
        self.recording_indicator.setVisible(is_active)
        self._position_recording_indicator()

    def set_recording_save_busy(self, busy: bool) -> None:
        self._recording_save_busy = bool(busy)
        self.set_recording_state(self._recording_active, self._recording_has_take)

    def set_recording_elapsed(self, seconds: int) -> None:
        total = max(0, int(seconds))
        minutes, secs = divmod(total, 60)
        self.recording_timer_label.setText(f"{minutes:02d}:{secs:02d}")

    @staticmethod
    def _set_slider_and_label(slider: QSlider, label: QLabel, value: int, text: str) -> None:
        slider.blockSignals(True)
        slider.setValue(int(value))
        slider.blockSignals(False)
        label.setText(text)

    def set_volume(self, volume: float) -> None:
        value = int(round(normalize_volume(volume) * 100))
        self._set_slider_and_label(self.volume_slider, self.volume_value, value, f"{value}%")

    def set_velocity(self, value: int) -> None:
        clamped = max(1, min(127, int(value)))
        self._set_slider_and_label(self.velocity_slider, self.velocity_value, clamped, str(clamped))

    def set_transpose(self, value: int) -> None:
        clamped = max(-21, min(21, int(value)))
        self._set_slider_and_label(self.transpose_slider, self.transpose_value, clamped, f"{clamped:+d}")

    def set_sustain_percent(self, value: int) -> None:
        clamped = max(0, min(100, int(value)))
        self._set_slider_and_label(self.sustain_slider, self.sustain_value, clamped, f"{clamped}%")

    def set_sustain_fade(self, value: int) -> None:
        clamped = max(0, min(100, int(value)))
        self._set_slider_and_label(self.sustain_fade_slider, self.sustain_fade_value, clamped, f"{clamped}%")

    def set_hold_space_sustain_mode(self, enabled: bool) -> None:
        self.sustain_mode_group.button(int(bool(enabled))).setChecked(True)

    def set_label_visibility(self, show_key_labels: bool, show_note_labels: bool) -> None:
        self.show_key_labels_checkbox.blockSignals(True)
        self.show_note_labels_checkbox.blockSignals(True)
        self.show_key_labels_checkbox.setChecked(bool(show_key_labels))
        self.show_note_labels_checkbox.setChecked(bool(show_note_labels))
        self.show_key_labels_checkbox.blockSignals(False)
        self.show_note_labels_checkbox.blockSignals(False)

    def set_keybind_edit_mode(self, active: bool, status_text: str = "") -> None:
        if active and not status_text:
            status_text = (
                "Click a piano key, then press the keys or mouse button to use. "
                "Delete clears it. Ctrl+Z undoes a change."
            )
        layout_changed = active != self._keybind_edit_active or status_text != self.keybind_hint_label.text()
        self._keybind_edit_active = bool(active)
        self.change_keybinds_button.setVisible(not self._keybind_edit_active)
        self.save_keybinds_button.setVisible(self._keybind_edit_active)
        self.save_keybinds_button.setEnabled(self._keybind_edit_active)
        self.discard_keybinds_button.setVisible(self._keybind_edit_active)
        self.discard_keybinds_button.setEnabled(self._keybind_edit_active)
        self.keybind_hint_label.setText(status_text)
        self.keybind_hint_label.setVisible(bool(status_text))
        if layout_changed:
            self._schedule_layout_refresh()
        if self._keybind_edit_active:
            self._sync_keybind_overlay()
            self._keybind_overlay.show()
            self._keybind_overlay.raise_()
        else:
            self._keybind_overlay.hide()

    def set_theme_mode(self, mode: str) -> None:
        self._theme_mode = "light" if mode == "light" else "dark"
        if not hasattr(self, "theme_toggle_button"):
            self._apply_windows_title_bar_theme()
            return
        icon_px = max(16, self._sp(FOOTER_ICON_SIZE))
        self.theme_toggle_button.setIconSize(QSize(icon_px, icon_px))
        if hasattr(self, "pin_toggle_button"):
            self.pin_toggle_button.setIconSize(QSize(icon_px, icon_px))
        self._refresh_footer_action_icons(icon_px)
        self._refresh_pin_toggle_icon()
        if self._theme_mode == "dark":
            self.theme_toggle_button.setText("")
            self.theme_toggle_button.setIcon(self._build_theme_icon("moon"))
            self.theme_toggle_button.setToolTip("Switch to light mode")
        else:
            self.theme_toggle_button.setText("")
            self.theme_toggle_button.setIcon(self._build_theme_icon("sun"))
            self.theme_toggle_button.setToolTip("Switch to dark mode")
        self._apply_windows_title_bar_theme()

    def set_ui_scale(self, scale: float) -> None:
        clamped = max(UI_SCALE_MIN, min(UI_SCALE_MAX, float(scale)))
        self.piano_widget.set_ui_scale(clamped)
        if abs(clamped - self._ui_scale) < 0.001:
            return
        self._ui_scale = clamped
        self._applied_ui_scale = clamped
        slider_value = int(round((clamped - UI_SCALE_MIN) / UI_SCALE_STEP))
        self.ui_scale_slider.blockSignals(True)
        self.ui_scale_slider.setValue(slider_value)
        self.ui_scale_slider.blockSignals(False)
        self.ui_scale_value.setText(f"{int(round(clamped * 100.0))}%")
        self._apply_style()
        self._schedule_layout_refresh()

    def set_piano_style(self, style: str) -> None:
        target = normalize_piano_style(style)
        self._piano_style = target
        self.piano_widget.set_piano_style(target)
        for button in self.piano_style_buttons.values():
            button.blockSignals(True)
        self.piano_style_buttons[target].setChecked(True)
        for button in self.piano_style_buttons.values():
            button.blockSignals(False)
        self._set_effects_layout_active(target == "effects")

    def set_animation_speed(self, speed: str) -> None:
        target = speed if speed in ANIMATION_SPEED_LABELS else "instant"
        self.anim_speed_combo.blockSignals(True)
        for idx in range(self.anim_speed_combo.count()):
            if self.anim_speed_combo.itemData(idx, role=Qt.UserRole) == target:
                self.anim_speed_combo.setCurrentIndex(idx)
                break
        self.anim_speed_combo.blockSignals(False)

    def set_auto_check_updates(self, enabled: bool) -> None:
        self.auto_updates_checkbox.blockSignals(True)
        self.auto_updates_checkbox.setChecked(bool(enabled))
        self.auto_updates_checkbox.blockSignals(False)

    def _readable_text_color(self, background: str) -> str:
        color = QColor(background)
        if not color.isValid():
            return self.theme.text_primary
        luminance = (
            (0.2126 * color.redF())
            + (0.7152 * color.greenF())
            + (0.0722 * color.blueF())
        )
        return "#111111" if luminance > 0.54 else "#F5F5F5"

    def _build_key_color_button_style(self, background: str, text_color: str) -> str:
        return f"background: {background}; color: {text_color};"

    def _refresh_key_color_buttons(self) -> None:
        mapping = {
            "white_key": self.white_key_color_button,
            "white_key_pressed": self.white_key_pressed_color_button,
            "black_key": self.black_key_color_button,
            "black_key_pressed": self.black_key_pressed_color_button,
        }
        labels = {
            "white_key": "White",
            "white_key_pressed": "White pressed",
            "black_key": "Black",
            "black_key_pressed": "Black pressed",
        }
        fallback = {
            "white_key": self.theme.white_key,
            "white_key_pressed": self.theme.white_key_pressed,
            "black_key": self.theme.black_key,
            "black_key_pressed": self.theme.black_key_pressed,
        }
        for key, button in mapping.items():
            color = (self._key_color_values.get(key) or fallback[key]).upper()
            text_color = self._readable_text_color(color)
            label = labels.get(key, "Color")
            button.setText(label)
            button.setToolTip(color)
            button.setAccessibleDescription(color)
            button.setStyleSheet(self._build_key_color_button_style(color, text_color))

    def set_key_color(self, target: str, color: str) -> None:
        if target not in self._key_color_values:
            return
        self._key_color_values[target] = color
        self._refresh_key_color_buttons()

    def _sync_drawer_visibility(self) -> None:
        self._settings_visible = self._drawer_state.settings_visible
        self._controls_visible = self._drawer_state.controls_visible
        self.settings_panel.setVisible(self._settings_visible)
        self.controls_scroll.setVisible(self._controls_visible)
        self.settings_toggle_button.setChecked(self._settings_visible)
        self.controls_toggle_button.setChecked(self._controls_visible)
        if self._effects_layout_active:
            self._position_effects_overlays()
        self._sync_keybind_overlay()
        self._schedule_layout_refresh()

    def set_settings_visible(self, visible: bool) -> None:
        self._drawer_state.set_settings_visible(bool(visible))
        self._sync_drawer_visibility()

    def set_controls_visible(self, visible: bool) -> None:
        self._drawer_state.set_controls_visible(bool(visible))
        self._sync_drawer_visibility()

    def set_stats_visible(self, visible: bool) -> None:
        self._stats_visible = bool(visible)
        self.stats_bar.setVisible(self._stats_visible)
        self.stats_toggle_button.setChecked(self._stats_visible)
        self._position_effects_overlays()
        self._schedule_layout_refresh()

    def set_stats_values(self, values: dict[str, str], sustain_active: bool) -> None:
        self.stats_bar.set_values(values, sustain_active=sustain_active)

    def set_window_key_count(self, count: int) -> None:
        self.setWindowTitle(f"{APP_NAME} - {count} Keys")

    def tutorialTargets(self) -> dict[str, QWidget]:
        return {
            "piano": self.piano_widget,
            "stats": self.stats_bar,
            "footer": self.footer_bar,
            "settings_toggle": self.settings_toggle_button,
            "controls_toggle": self.controls_toggle_button,
            "controls_instrument": self.instrument_combo,
            "controls_midi": self.midi_input_combo,
            "controls_recording": self.recording_toggle_button,
            "controls_all_notes_off": self.all_notes_off_button,
            "sheets_toggle": self.sheets_button,
            "sheets_open": self.sheets.files,
            "sheets_view": self.sheets.view,
            "sheets_resize": self.sheets.grip,
            "sheets_scroll": self.sheets.scroll,
            "sound_section": self.sound_card,
            "sound_velocity": self.velocity_slider,
            "keyboard_section": self.keyboard_card,
            "keyboard_88": self.mode_88_btn,
            "keyboard_keybinds": self.keybind_row_widget,
            "interface_section": self.interface_card,
            "general_section": self.general_page,
            "sheet_drafts": self.sheet_autosave,
            "controls_section": self.controls_card,
            "reset_defaults": self.reset_defaults_button,
        }

    def _select_settings_page(self, index: int) -> None:
        self.settings_categories.button(index).setChecked(True)
        self.settings_pages.setCurrentIndex(index)

    def ensure_settings_target_visible(self, target: QWidget) -> None:
        for index in range(self.settings_pages.count()):
            if is_descendant_of(target, self.settings_pages.widget(index)):
                self._select_settings_page(index)
                break
        else:
            return
        self._sync_tutorial_overlay()
        self._sync_keybind_overlay()

    def ensure_controls_target_visible(self, target: QWidget) -> None:
        if not is_descendant_of(target, self.controls_scroll):
            return
        self.controls_scroll.ensureWidgetVisible(target, 0, self._sp(18))
        self._sync_tutorial_overlay()

    def set_tutorial_mode(self, active: bool) -> None:
        if active and not self._tutorial_mode:
            self._pre_tutorial_settings_page = self.settings_pages.currentIndex()
            self._pre_tutorial_sheets = self.sheets_button.isChecked()
            self._pre_tutorial_scale = self._ui_scale
            self._pre_tutorial_position = self.pos() if not self.isFullScreen() else None
            if self._pre_tutorial_scroll is None:
                view = self.sheets.view
                self._pre_tutorial_scroll = (view.horizontalScrollBar().value(), view.verticalScrollBar().value())
            self.sheets.stop_scroll()
        elif self._tutorial_mode and not active:
            self._select_settings_page(self._pre_tutorial_settings_page)
            self.sheets_button.setChecked(self._pre_tutorial_sheets)
            self.set_ui_scale(self._pre_tutorial_scale)
            self.refresh_fixed_size()
            position = self._pre_tutorial_position
            if position is not None and self.is_window_position_fully_visible(position.x(), position.y()):
                self.move(position)
            self._restore_sheet_scroll()
        self._tutorial_mode = bool(active)
        overlay = getattr(self, "_tutorial_overlay", None)
        if overlay is None:
            return
        if self._tutorial_mode:
            self._sync_tutorial_overlay()
            overlay.show()
            overlay.raise_()
            overlay.setFocus(Qt.ActiveWindowFocusReason)
        else:
            self._tutorial_target_widget = None
            overlay.hide()

    def show_tutorial_target(self, target: QWidget | None) -> None:
        settings = is_descendant_of(target, self.settings_panel)
        controls = is_descendant_of(target, self.controls_scroll)
        stats = target is self.stats_bar
        if settings != self._settings_visible:
            self.set_settings_visible(settings)
        if controls != self._controls_visible:
            self.set_controls_visible(controls)
        if stats != self._stats_visible:
            self.set_stats_visible(stats)
        self.sheets_button.setChecked(is_descendant_of(target, self.sheets))
        if settings:
            self.ensure_settings_target_visible(target)
        if controls:
            self.ensure_controls_target_visible(target)

    def update_tutorial_step(
        self,
        *,
        title: str,
        body: str,
        index: int,
        total: int,
        target_widget: QWidget | None,
    ) -> None:
        overlay = getattr(self, "_tutorial_overlay", None)
        if overlay is None:
            return
        self._tutorial_target_widget = target_widget
        overlay.set_step(
            title=title,
            body=body,
            index=index,
            total=total,
            is_first=index <= 0,
            is_last=index >= (total - 1),
        )
        self._sync_tutorial_overlay()
        overlay.raise_()
        overlay.setFocus(Qt.ActiveWindowFocusReason)

    def _sync_tutorial_overlay(self) -> None:
        overlay = getattr(self, "_tutorial_overlay", None)
        if overlay is None:
            return
        overlay.sync_to_parent()
        target = self._tutorial_target_widget
        target_rect = None
        if target is not None and isValid(target) and target.isVisible():
            target_rect = QRect(target.mapTo(self.centralWidget(), QPoint(0, 0)), target.size())
        overlay.set_target_rect(target_rect)
        if self._tutorial_mode:
            overlay.raise_()

    def _sync_keybind_overlay(self) -> None:
        overlay = getattr(self, "_keybind_overlay", None)
        if overlay is None:
            return
        overlay.sync_to_parent()
        if not self._keybind_edit_active:
            overlay.set_target_rects([])
            return

        root = self.centralWidget()
        if root is None:
            overlay.set_target_rects([])
            return

        targets: list[QRect] = []
        for widget in (self.piano_widget,):
            if widget is None or (not widget.isVisible()):
                continue
            top_left = widget.mapTo(root, QPoint(0, 0))
            targets.append(QRect(top_left, widget.size()))
        row_widget = self.keybind_row_widget
        hint_widget = self.keybind_hint_label
        if (
            row_widget is not None
            and hint_widget is not None
            and row_widget.isVisible()
            and hint_widget.isVisible()
        ):
            row_top_left = row_widget.mapTo(root, QPoint(0, 0))
            hint_top_left = hint_widget.mapTo(root, QPoint(0, 0))
            row_rect = QRect(row_top_left, row_widget.size())
            hint_rect = QRect(hint_top_left, hint_widget.size())
            targets.append(row_rect.united(hint_rect))
        overlay.set_target_rects(targets)
