from __future__ import annotations

from typing import Literal, TypeAlias


PianoMode: TypeAlias = Literal["61", "88"]
TutorialStep: TypeAlias = dict[str, str | bool]


class TutorialFlowService:
    def __init__(self) -> None:
        self._active = False
        self._steps: list[TutorialStep] = []
        self._index = 0

    @staticmethod
    def build_default_steps() -> list[TutorialStep]:
        return [
            {
                "id": "welcome",
                "title": "Welcome to OpenPiano",
                "body": "This tour highlights the controls as you go. Choose Next to begin or press Esc to leave at any time.",
                "target": "",
            },
            {
                "id": "piano",
                "title": "Play a note",
                "body": "Press a key on your computer keyboard, click a piano key or drag across several keys. Turn on key labels in Settings under Keyboard to see what to press.",
                "target": "piano",
            },
            {
                "id": "stats",
                "title": "Stats",
                "body": "The bar chart icon shows your playing stats. KPS counts key presses per second. Held Keys counts the keys still down, while Polyphony includes notes still ringing.",
                "target": "stats",
            },
            {
                "id": "footer",
                "title": "Choose what stays on screen",
                "body": "Use the moon or sun to switch themes and the pin to keep OpenPiano on top. The next four icons show or hide Settings, Controls, Stats and Sheets.",
                "target": "footer",
            },
            {
                "id": "controls_toggle",
                "title": "Controls",
                "body": "The sliders icon opens Controls. Here you can choose a sound, connect a MIDI keyboard and record a take.",
                "target": "controls_toggle",
            },
            {
                "id": "controls_instrument",
                "title": "Choose a sound",
                "body": "Choose an instrument, then use Bank and Preset to explore its sounds.",
                "target": "controls_instrument",
            },
            {
                "id": "soundfont_folder",
                "title": "Add your own sounds",
                "body": "Put SF2 or SF3 SoundFont files in the folder below, then restart OpenPiano to find them in Instrument.\n{soundfonts_dir}",
                "target": "controls_instrument",
            },
            {
                "id": "controls_midi",
                "title": "Connect a MIDI keyboard",
                "body": "Connect your keyboard, then open MIDI In and select it. Reopen the list to check for newly connected devices.",
                "target": "controls_midi",
            },
            {
                "id": "controls_all_notes_off",
                "title": "Stop stuck notes",
                "body": "If a note keeps playing after you let go, click All Notes OFF to silence the piano.",
                "target": "controls_all_notes_off",
            },
            {
                "id": "controls_recording",
                "title": "Record a performance",
                "body": "Click Start Recording, play, then click Stop Recording. Use Save recording for editable MIDI notes or WAV audio with the sound and volume selected at export.",
                "target": "controls_recording",
            },
            {
                "id": "sheets_toggle",
                "title": "Sheets",
                "body": "Click the book to show or hide Sheets without losing your place. To close the current sheet, use the × beside Auto Scroll.",
                "target": "sheets_toggle",
            },
            {
                "id": "sheets_open",
                "title": "Open a sheet",
                "body": "Click Open to load a TXT, PDF, PNG or JPEG file. Use the arrow beside Open for New sheet or Save As. Only text sheets can be saved here.",
                "target": "sheets_open",
            },
            {
                "id": "sheets_view",
                "title": "Read and edit",
                "body": "Click in the sheet to type or paste music. Adjust Text size for easier reading. Press Esc or click outside the text to play again.",
                "viewer_body": "PDFs and images are read-only. To type or paste a keyboard sheet, choose New sheet from the arrow beside Open. Press Esc after editing to play again.",
                "target": "sheets_view",
            },
            {
                "id": "sheets_resize",
                "title": "Make room for music",
                "body": "Drag the handle up or down to resize Sheets. For PDFs and images, use Zoom to see details or Fit width to show the full page width.",
                "target": "sheets_resize",
            },
            {
                "id": "sheets_scroll",
                "title": "Auto Scroll",
                "body": "Scroll to your starting point. Set Delay to give yourself time to play the first lines, then click Auto Scroll. Adjust Speed as you play. Click again to pause.",
                "target": "sheets_scroll",
            },
            {
                "id": "settings_toggle",
                "title": "Settings",
                "body": "Click the gear, then choose Sound, Keyboard, Appearance or General on the left.",
                "target": "settings_toggle",
            },
            {
                "id": "sound_section",
                "title": "Sound",
                "body": "Use the up and down arrow keys while playing to adjust volume. Left and right change Transpose by one semitone. Sustain and Sustain fade control how notes linger.",
                "target": "sound_section",
            },
            {
                "id": "sound_velocity",
                "title": "Velocity",
                "body": "Velocity sets how hard you strike notes with the computer keyboard or mouse. A MIDI keyboard supplies its own velocity.",
                "target": "sound_velocity",
            },
            {
                "id": "keyboard_section",
                "title": "Keyboard",
                "body": "Show computer keys, note names or both. Choose whether holding Space turns sustain off or on. When you release Space, sustain returns to its previous state.",
                "target": "keyboard_section",
            },
            {
                "id": "keyboard_88_mode",
                "title": "Piano range",
                "body": "Choose 61 keys for a smaller piano or 88 keys for the full range. The default layout uses Ctrl with other keys to reach the extra notes.",
                "target": "keyboard_88",
                "set_mode": "88",
            },
            {
                "id": "keyboard_keybinds",
                "title": "Change bindings",
                "body": "Choose Change bindings, click a piano key and press the shortcut you want. Delete clears it. Ctrl+Z undoes a change. Save applies your edits and Discard cancels them.",
                "target": "keyboard_keybinds",
            },
            {
                "id": "interface_section",
                "title": "Appearance",
                "body": "Set the interface size, key colors and backlight fade. Choose Premium or Classic for a window, or Effects for a full-screen piano with a note visualizer.",
                "target": "interface_section",
            },
            {
                "id": "general_section",
                "title": "General",
                "body": "Your version appears next to Updates. Click Check now or turn on automatic checks. You can also download the optional Hi-Fi piano here.",
                "target": "general_section",
            },
            {
                "id": "sheet_drafts",
                "title": "Keep a sheet draft",
                "body": "Turn on Save automatically to recover unfinished text next time you open OpenPiano. Use Save As in Sheets to save a separate text file.",
                "target": "sheet_drafts",
            },
            {
                "id": "finish",
                "title": "Ready to play",
                "body": "Choose Finish to return to your piano. You can reopen this guide anytime with Tutorial.",
                "target": "",
            },
        ]

    def start(self) -> bool:
        if self._active:
            return False
        steps = self.build_default_steps()
        if not steps:
            return False
        self._active = True
        self._steps = steps
        self._index = 0
        return True

    def end(self) -> None:
        self._active = False
        self._steps = []
        self._index = 0

    @property
    def active(self) -> bool:
        return self._active

    @property
    def steps(self) -> list[TutorialStep]:
        return list(self._steps)

    @property
    def index(self) -> int:
        return self._index

    def current_step(self) -> TutorialStep | None:
        if not self._active:
            return None
        if self._index < 0 or self._index >= len(self._steps):
            return None
        return self._steps[self._index]

    def advance(self) -> bool:
        if not self._active:
            return False
        if self._index >= len(self._steps) - 1:
            return False
        self._index += 1
        return True

    def rewind(self) -> bool:
        if not self._active:
            return False
        if self._index <= 0:
            return False
        self._index -= 1
        return True
