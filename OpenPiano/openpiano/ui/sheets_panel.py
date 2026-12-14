from __future__ import annotations

import math
import time
from pathlib import Path

from PySide6.QtCore import QIODevice, QPointF, QRectF, QSaveFile, QSignalBlocker, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFontMetrics, QFontMetricsF, QIcon, QImageReader, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QBoxLayout, QFileDialog, QFrame, QHBoxLayout, QLabel, QLayout, QMessageBox,
    QPushButton, QSizePolicy, QStackedWidget, QWidget,
    QVBoxLayout,
)


from openpiano.ui.modal_utils import message_box_stylesheet, apply_dialog_button_cursors
from openpiano.ui.sheet_views import ScrollOffset, SheetImage, SheetPdf, SheetText
from openpiano.ui.styled_controls import ChevronComboBox


class SheetFileCombo(ChevronComboBox):
    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Down, Qt.Key_Up, Qt.Key_Space, Qt.Key_Return, Qt.Key_Enter, Qt.Key_F4):
            self.showPopup()
            event.accept()
        else:
            event.ignore()

    def wheelEvent(self, event):
        event.ignore()


class StepControl(QWidget):
    changed = Signal(int)

    def __init__(self, label, value, low, high, step, suffix, parent):
        super().__init__(parent)
        self.row = QHBoxLayout(self)
        self.row.setContentsMargins(0, 0, 0, 0)
        self.label = QLabel(label, self)
        self.row.addWidget(self.label)
        group = QFrame(self)
        group.setObjectName("sheetStepper")
        self.row.addWidget(group)
        segments = QHBoxLayout(group)
        segments.setContentsMargins(0, 0, 0, 0)
        segments.setSpacing(0)
        self.minus = QPushButton("−", group)
        self.plus = QPushButton("+", group)
        self.display = QLabel(group)
        self.display.setObjectName("sheetNumber")
        self.display.setAlignment(Qt.AlignCenter)
        self.suffix = suffix
        self.step = step
        for button, direction in ((self.minus, -1), (self.plus, 1)):
            button.setAutoRepeat(True)
            button.clicked.connect(lambda checked=False, d=direction: self.step_by(d))
        for widget in (self.minus, self.display, self.plus):
            segments.addWidget(widget)
        self._value = None
        self.configure(label, low, high, value)

    def configure(self, label, low, high, value):
        self.low, self.high = low, high
        self.label.setText(label)
        self.minus.setAccessibleName("Decrease " + label.lower())
        self.plus.setAccessibleName("Increase " + label.lower())
        self.setValue(value)

    def step_by(self, steps):
        self.setValue(self._value + steps * self.step)

    def setValue(self, value):
        value = min(self.high, max(self.low, int(value)))
        changed = self._value != value
        self._value = value
        self.display.setText(f"{value}{self.suffix}")
        self.minus.setEnabled(value > self.low)
        self.plus.setEnabled(value < self.high)
        if changed:
            self.changed.emit(value)

    def value(self):
        return self._value


class HeightGrip(QFrame):
    dragged = Signal(int)

    def __init__(self, parent):
        super().__init__(parent)
        self.setObjectName("sheetGrip")
        self.setCursor(Qt.SizeVerCursor)
        self.setToolTip("Drag to resize the sheet")
        self._origin = None

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._origin = (event.globalPosition().y(), self.parentWidget().height())
            event.accept()

    def mouseMoveEvent(self, event):
        if self._origin is not None:
            y, height = self._origin
            self.dragged.emit(round(height + y - event.globalPosition().y()))

    def mouseReleaseEvent(self, event):
        self._origin = None


def _write_text(path: Path, text: str) -> None:
    output = QSaveFile(str(path))
    data = text.encode("utf-8")
    if not output.open(QIODevice.WriteOnly) or output.write(data) != len(data) or not output.commit():
        raise OSError(output.errorString())


class SheetsPanel(QFrame):
    pianoFocusRequested = Signal()
    preferencesChanged = Signal()
    readingHeightChanged = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("sheetsPanel")
        self.preferred_height = 210
        self.autosave = False
        self.draft_path: Path | None = None
        self._unrecovered_draft: Path | None = None
        self.path: Path | None = None
        self._state = "idle"
        self._fraction = 0.0
        self._last_tick = 0.0
        self._scale = 1.0
        self.text_percent = 100
        self._draft_error = ""
        self.timer = QTimer(self)
        self.timer.setTimerType(Qt.PreciseTimer)
        self.timer.setInterval(16)
        self.timer.timeout.connect(self._tick)
        self.draft_timer = QTimer(self)
        self.draft_timer.setSingleShot(True)
        self.draft_timer.setInterval(600)
        self.draft_timer.timeout.connect(self.flush_draft)

        self.column = QVBoxLayout(self)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.column.setSizeConstraint(QLayout.SetNoConstraint)
        self.toolbar = QHBoxLayout()
        self.column.addLayout(self.toolbar)
        self.document_row = QHBoxLayout()
        self.document_tools = QHBoxLayout()
        self.document_row.addLayout(self.document_tools)
        self.grip = HeightGrip(self)
        self.playback_tools = QHBoxLayout()
        self.toolbar.addLayout(self.document_row, 1)
        self.toolbar.addWidget(self.grip)
        self.toolbar.addLayout(self.playback_tools, 1)
        self.playback_tools.addStretch()
        self.files = SheetFileCombo(self)
        self.files.setObjectName("sheetFileCombo")
        self.files.setAccessibleName("Sheet file actions")
        self.files.addItems(("New sheet", "Open sheet…", "Save As…"))
        self.files.setCurrentIndex(-1)
        self.files.activated.connect(self._activate_file_action)
        self.open_button = QPushButton("Open", self.files)
        self.open_button.setObjectName("sheetOpenButton")
        self.open_button.setAccessibleName("Open sheet")
        self.open_button.clicked.connect(self.open_sheet)
        self.file_layout = QHBoxLayout(self.files)
        self.file_layout.addWidget(self.open_button)
        self.document_tools.addWidget(self.files)
        self.size_step = StepControl("Text size", 100, 70, 200, 10, "%", self)
        self.size_step.changed.connect(self._change_size)
        self.document_tools.addWidget(self.size_step)
        self.fit_width = QPushButton("Fit width", self)
        self.fit_width.clicked.connect(self._fit_width)
        self.fit_width.hide()
        self.document_tools.addWidget(self.fit_width)
        self.title = QLabel("Untitled sheet", self)
        self.title.setObjectName("sheetTitle")
        self._title = self.title.text()
        self.title.setMinimumWidth(0)
        self.title.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.document_row.addWidget(self.title, 1)
        self.delay_step = StepControl("Delay", 3, 0, 30, 1, " s", self)
        self.delay_step.changed.connect(lambda _value: self.preferencesChanged.emit())
        self.playback_tools.addWidget(self.delay_step)
        self.speed = StepControl("Speed", 20, 2, 100, 1, "", self)
        self.speed.changed.connect(lambda _value: self.preferencesChanged.emit())
        self.playback_tools.addWidget(self.speed)
        self.scroll = QPushButton("Auto Scroll", self)
        self.scroll.setAccessibleName("Auto Scroll")
        self.scroll.setCheckable(True)
        self._scroll_icons = {}
        self.scroll.clicked.connect(self.toggle_scroll)
        self.playback_tools.addWidget(self.scroll)
        self.close_button = QPushButton("×", self)
        self.close_button.setAccessibleName("Close sheet")
        self.close_button.setToolTip("Close sheet")
        self.close_button.clicked.connect(self.close_sheet)
        self.playback_tools.addWidget(self.close_button)

        self.pages = QStackedWidget(self)
        self.column.addWidget(self.pages, 1)
        self.editor = SheetText(self)
        self.pages.addWidget(self.editor)
        self.editor.editStarted.connect(self._pause_for_edit)
        self.editor.textSizeStepsRequested.connect(self.size_step.step_by)
        self.editor.returnToPiano.connect(self.pianoFocusRequested.emit)
        self.offset = ScrollOffset(self.editor)
        self.editor.textChanged.connect(self._text_changed)
        self.editor.document().modificationChanged.connect(self._update_title)
        self._sync_controls()
        self._update_title()

    def _activate_file_action(self, index):
        action = (self.new_sheet, self.open_sheet, self.save_as)[index]
        self.files.setCurrentIndex(-1)
        QTimer.singleShot(0, self, action)

    def _update_title(self, *_):
        self.close_button.setEnabled(bool(self.path) or not self.editor.document().isEmpty()
                                     or self.editor.document().isModified())
        name = self._title + (" *" if self.editor.document().isModified() else "")
        self.title.setText(self.title.fontMetrics().elidedText(name, Qt.ElideMiddle, self.title.width()))
        tip = name if self.title.text() != name else ""
        self.title.setToolTip(str(self.path) if self.path else tip)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._arrange_toolbar()

    def _arrange_toolbar(self):
        margins = self.column.contentsMargins()
        available = self.contentsRect().width() - margins.left() - margins.right()
        title_width = round(60 * self._scale)
        needed = (self.document_tools.minimumSize().width() + self.playback_tools.minimumSize().width()
                  + self.document_row.spacing() + title_width + self.grip.width() + 2 * self.toolbar.spacing())
        direction = QBoxLayout.TopToBottom if available < needed else QBoxLayout.LeftToRight
        if self.toolbar.direction() != direction:
            if direction == QBoxLayout.TopToBottom:
                self.toolbar.removeWidget(self.grip)
                self.document_row.addWidget(self.grip)
            else:
                self.document_row.removeWidget(self.grip)
                self.toolbar.insertWidget(1, self.grip)
            self.toolbar.setDirection(direction)
            self.readingHeightChanged.emit()
        self.title.setMinimumWidth(0 if direction == QBoxLayout.TopToBottom else title_width)
        self.column.activate()
        self._update_title()

    def minimum_reading_height(self):
        minimum = round(96 * self._scale)
        if self.view is self.editor:
            doc = self.editor.document()
            line = QFontMetricsF(doc.defaultFont(), self.editor).height()
            margins = (self.contentsMargins() + self.column.contentsMargins()
                       + self.pages.contentsMargins() + self.editor.contentsMargins())
            required = (margins.top() + margins.bottom() + self.toolbar.sizeHint().height()
                        + self.column.spacing() + math.ceil(line + 2 * doc.documentMargin()))
            return max(minimum, required)
        if self.toolbar.direction() == QBoxLayout.TopToBottom:
            minimum += self.playback_tools.sizeHint().height() + self.toolbar.spacing()
        return minimum

    @property
    def save_action(self):
        return self.files.model().item(2)

    @property
    def delay(self):
        return self.delay_step.value()

    @delay.setter
    def delay(self, seconds):
        self.delay_step.setValue(seconds)

    @property
    def editing(self):
        return self.view is self.editor and not self.editor.isReadOnly()

    @property
    def view(self):
        return self.pages.currentWidget()

    def style_for(self, theme, scale):
        self._scale = scale
        px = lambda n: max(1, round(n * scale))
        height = px(29)
        self.grip.setFixedSize(px(54), height)
        grip_bottom = height - px(1) - px(3)
        self.column.setContentsMargins(px(10), px(6), px(10), px(8))
        self.column.setSpacing(px(6))
        self.toolbar.setSpacing(px(8))
        self.document_row.setSpacing(px(12))
        self.document_tools.setSpacing(px(12))
        self.playback_tools.setSpacing(px(12))
        self._theme = theme
        self.editor.set_text_pixels(px(19 * self.text_percent / 100))
        for button in (self.files, self.open_button, self.fit_width, self.scroll, self.close_button):
            button.setFixedHeight(height)
            button.setCursor(Qt.PointingHandCursor)
            button.setFocusPolicy(Qt.TabFocus)
        self.close_button.setFixedWidth(height)
        self.file_layout.setContentsMargins(0, 0, px(24) + 2, 0)
        for control in (self.size_step, self.speed, self.delay_step):
            control.row.setSpacing(px(6))
            for button in (control.minus, control.plus):
                button.setFixedSize(px(23), height - 2)
                button.setCursor(Qt.PointingHandCursor)
                button.setFocusPolicy(Qt.TabFocus)
        hover = QColor(theme.border)
        hover = hover.darker(108) if QColor(theme.app_bg).lightness() > 128 else hover.lighter(128)
        self.setStyleSheet(f"""
            QFrame#sheetsPanel {{ background: {theme.panel_bg}; border: 1px solid {theme.border}; border-radius: 8px; }}
            #sheetGrip {{ background: {theme.text_secondary}; border-radius: 1px;
                          margin: {px(1)}px {px(8)}px {grip_bottom}px; }}
            #sheetGrip:hover {{ background: {theme.text_primary}; }}
            QTextEdit {{ background: {theme.app_bg}; color: {theme.text_primary}; border: 1px solid {theme.border};
                         border-radius: 5px; padding: {px(5)}px;
                         selection-background-color: {theme.accent}; }}
            QTextEdit:focus {{ border-color: {theme.accent}; }}
            QLabel {{ color: {theme.text_secondary}; background: transparent; font: 600 {px(11)}pt "Segoe UI"; }}
            QLabel#sheetTitle {{ font: 400 {px(10)}pt "Segoe UI"; }}
            QFrame#sheetStepper {{ background: {theme.app_bg}; border: 1px solid {theme.border}; border-radius: 6px; }}
            QLabel#sheetNumber {{ color: {theme.text_primary}; font: 700 {px(10)}pt "Consolas"; }}
            QPushButton {{ color: {theme.text_primary}; background: {theme.app_bg};
                border: 1px solid {theme.border}; border-radius: 6px; padding: 0 {px(4)}px;
                font: 600 {px(10)}pt "Segoe UI"; }}
            #sheetOpenButton {{ background: transparent; border-color: transparent;
                border-top-right-radius: 0; border-bottom-right-radius: 0; }}
            #sheetOpenButton:hover, #sheetOpenButton:focus {{ border-color: {theme.accent}; }}
            QPushButton:hover, QPushButton:focus {{ border-color: {theme.accent}; }}
            #sheetStepper QPushButton {{ background: transparent; border: 1px solid transparent; border-radius: 4px; padding: 0; }}
            #sheetStepper QPushButton:hover {{ background: {hover.name()}; }}
            QPushButton:pressed, #sheetStepper QPushButton:pressed {{ background: {theme.border}; }}
            QPushButton:checked {{ border-color: {theme.accent}; }}
            #sheetStepper QPushButton:focus {{ border-color: {theme.accent}; }}
            #sheetStepper QPushButton:disabled {{ color: {theme.text_secondary}; background: {theme.panel_bg}; }}
            QPushButton:disabled {{ color: {theme.text_secondary}; }}
        """)
        view = self.files.view()
        view.ensurePolished()
        font = view.font()
        font.setBold(True)
        metrics = QFontMetrics(font)
        widest = max(metrics.horizontalAdvance(self.files.itemText(i)) for i in range(self.files.count()))
        self.files.setFixedWidth(max(widest + px(20), self.open_button.sizeHint().width() + px(26)))
        for control, widest in ((self.size_step, "300%"), (self.speed, "100"), (self.delay_step, "30 s")):
            control.display.ensurePolished()
            control.display.setFixedWidth(control.display.fontMetrics().horizontalAdvance(widest) + px(6))
        icon_size = px(13)
        self.scroll.setIconSize(QSize(icon_size, icon_size))
        self._scroll_icons = {}
        for state in ("idle", "waiting", "running"):
            pixmap = QPixmap(48, 48)
            pixmap.fill(Qt.transparent)
            painter = QPainter(pixmap)
            painter.setRenderHint(QPainter.Antialiasing)
            painter.scale(4, 4)
            color = QColor(theme.accent if state == "running" else theme.text_secondary)
            painter.setPen(QPen(color, 1.4, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            if state == "running":
                painter.setBrush(color)
            painter.drawEllipse(QRectF(1.5, 1.5, 9, 9))
            if state == "waiting":
                painter.drawLine(QPointF(6, 3.5), QPointF(6, 6))
                painter.drawLine(QPointF(6, 6), QPointF(8, 7))
            painter.end()
            self._scroll_icons[state] = QIcon(pixmap)
        self.scroll.ensurePolished()
        metrics = self.scroll.fontMetrics()
        self.scroll.setFixedWidth(max(metrics.horizontalAdvance(label) for label in ("Auto Scroll", "Delay · 30 s"))
                                  + icon_size + px(25))
        self._sync_controls()
        self._arrange_toolbar()

    def set_editing(self, editing):
        if editing and self.view is self.editor:
            self.editor.begin_edit()
            self.editor.setFocus()
        else:
            self.editor.setReadOnly(True)
            self.pianoFocusRequested.emit()

    def _pause_for_edit(self):
        self.stop_scroll()
        self._fraction = 0.0
        self.offset.set_offset(None)

    def _fit_width(self):
        if isinstance(self.view, SheetPdf):
            with QSignalBlocker(self.size_step):
                self.size_step.setValue(100)
            self.view.set_zoom(100, fit=True)
        else:
            self.size_step.setValue(100)

    def _change_size(self, value):
        if self.view is self.editor:
            self.text_percent = value
            self.editor.set_text_pixels(round(19 * self._scale * value / 100))
            self.readingHeightChanged.emit()
            self.preferencesChanged.emit()
        else:
            self.view.set_zoom(value)

    def _run_dialog(self, dialog):
        host = self.window()
        dialog.setStyleSheet(message_box_stylesheet(self._theme, self._scale))
        dialog.setWindowIcon(host.windowIcon())
        apply_dialog_button_cursors(dialog)
        with host._transient_dialog(dialog):
            host._apply_windows_title_bar_theme(dialog)
            return dialog.exec()

    def _sync_controls(self):
        state = self._state
        if state == "waiting":
            self._set_countdown(self._last_tick - time.monotonic())
        else:
            self.scroll.setText("Auto Scroll")
        self.scroll.setChecked(state in ("waiting", "running"))
        if self._scroll_icons:
            self.scroll.setIcon(self._scroll_icons["idle" if state == "paused" else state])
        self.scroll.setAccessibleDescription({
            "idle": "Start scrolling", "waiting": "Cancel the countdown",
            "running": "Pause scrolling", "paused": "Continue without the delay",
        }[state])

    def _set_countdown(self, seconds):
        label = f"Delay · {max(1, math.ceil(seconds))} s"
        if label != self.scroll.text():
            self.scroll.setText(label)

    def toggle_scroll(self):
        if self.editing:
            self.set_editing(False)
        if self._state in ("running", "waiting"):
            self.stop_scroll()
        elif self.view.verticalScrollBar().value() < self.view.verticalScrollBar().maximum():
            wait = self.delay if self._state == "idle" else 0
            self._last_tick = time.monotonic() + wait
            self._state = "waiting" if wait else "running"
            self.timer.start()
        self._sync_controls()
        self.pianoFocusRequested.emit()

    def stop_scroll(self, *, reset=False):
        self.timer.stop()
        self._state = "paused" if not reset and self._state in ("paused", "running") else "idle"
        if reset:
            self._fraction = 0.0
            self.offset.set_offset(None)
        self._sync_controls()

    def _tick(self):
        now = time.monotonic()
        elapsed = now - self._last_tick
        if elapsed < 0:
            self._set_countdown(-elapsed)
            return
        if self._state == "waiting":
            self._state = "running"
            self._sync_controls()
        self._last_tick = now
        self._fraction += elapsed * self.speed.value() * self._scale
        pixels = int(self._fraction)
        self._fraction -= pixels
        bar = self.view.verticalScrollBar()
        bar.setValue(bar.value() + pixels)
        self.offset.set_offset(self._fraction)
        if bar.value() >= bar.maximum():
            self.stop_scroll(reset=True)

    def _text_changed(self):
        if self.autosave:
            self.draft_timer.start()

    def set_autosave(self, enabled):
        if enabled and not self.autosave and self.draft_path is None:
            self.window().show_warning(
                "Sheets", "Auto-save is paused to protect an earlier draft. "
                "Save your current sheet with Save As, then restart OpenPiano to try recovering the draft."
            )
        self.autosave = enabled
        self.draft_timer.stop()
        if enabled and self.editor.document().isModified():
            self.flush_draft()
        elif not enabled:
            self._remove_draft()
        self.preferencesChanged.emit()

    def _remove_draft(self):
        if self.draft_path:
            try:
                self.draft_path.unlink(missing_ok=True)
            except OSError as exc:
                self._warn("Could not remove the saved draft", exc)

    def flush_draft(self):
        self.draft_timer.stop()
        if not self.autosave or self.draft_path is None:
            return False
        if not self.editor.document().isModified():
            self._remove_draft()
            return True
        try:
            self.draft_path.parent.mkdir(parents=True, exist_ok=True)
            _write_text(self.draft_path, self.editor.text_for_save())
            self._draft_error = ""
            return True
        except OSError as exc:
            if str(exc) != self._draft_error:
                self._draft_error = str(exc)
                self._warn("Could not save the sheet draft", exc)
            return False

    def recover(self, path, enabled):
        self.draft_path = None
        self._unrecovered_draft = path
        self.autosave = enabled
        try:
            if not enabled:
                path.stat()
                return
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            pass
        except (OSError, UnicodeError) as exc:
            if enabled:
                self._warn("Could not read the sheet draft. Auto-save is paused. "
                           "Use Save As for new sheets and restart OpenPiano to try again", exc)
            return
        else:
            self._replace(text, None, recovered=True)
        self.draft_path = path
        self._unrecovered_draft = None

    def _is_reserved_draft(self, path):
        draft = self.draft_path or self._unrecovered_draft
        if draft is None:
            return False
        if path == draft or path.resolve() == draft.resolve():
            return True
        try:
            return path.samefile(draft)
        except OSError:
            return False

    def _replace(self, text, path, *, recovered=False):
        self.stop_scroll(reset=True)
        self._show_view(self.editor)
        self.path = path
        self.editor.setPlainText(text)
        self.editor.document().setModified(recovered)
        self.set_editing(False)
        self.view.verticalScrollBar().setValue(0)
        self.draft_timer.stop()
        self._title = path.name if path else ("Recovered draft" if recovered else "Untitled sheet")
        self._update_title()

    def _warn(self, message, error):
        self.window().show_warning("Sheets", f"{message}.\n\n{error}")

    def allow_replace(self, *, closing=False):
        if not self.editor.document().isModified():
            return True
        if closing and self.autosave and self.flush_draft():
            return True
        self.stop_scroll()
        box = QMessageBox(self.window())
        box.setOption(QMessageBox.DontUseNativeDialog, True)
        box.setWindowTitle("Sheets")
        box.setText("Save changes to this sheet?")
        save = box.addButton("Save As…", QMessageBox.AcceptRole)
        discard = box.addButton(QMessageBox.Discard)
        box.addButton(QMessageBox.Cancel)
        box.setDefaultButton(save)
        self._run_dialog(box)
        if box.clickedButton() is save:
            return self.save_as()
        if box.clickedButton() is not discard:
            return False
        if closing:
            self._remove_draft()
        return True

    def new_sheet(self):
        if self.close_sheet():
            self.set_editing(True)

    def close_sheet(self):
        if not self.allow_replace():
            return False
        self._replace("", None)
        self._remove_draft()
        return True

    def _show_view(self, view):
        old = self.view
        if view is not old:
            if view is not self.editor:
                self.pages.addWidget(view)
            self.pages.setCurrentWidget(view)
            if old is not self.editor:
                self.pages.removeWidget(old)
                if isinstance(old, SheetPdf):
                    old.release()
                old.deleteLater()
            self.offset = view.viewport().graphicsEffect() or ScrollOffset(view)
        text = view is self.editor
        self.save_action.setEnabled(text)
        self.fit_width.setVisible(not text)
        self.size_step.configure("Text size" if text else "Zoom", 70 if text else 30,
                                 200 if text else 300, self.text_percent if text else 100)
        self._arrange_toolbar()
        if view is not old:
            self.readingHeightChanged.emit()

    def open_sheet(self):
        if self.timer.isActive():
            self.stop_scroll()
        name, _ = QFileDialog.getOpenFileName(self, "Open sheet", "", "Piano sheets (*.txt *.pdf *.png *.jpg *.jpeg)")
        if not name:
            return
        path = Path(name)
        candidate = None
        try:
            if self._is_reserved_draft(path):
                self.window().show_warning(
                    "Sheets", "OpenPiano uses this file for automatic recovery. To open it as a sheet, "
                    "make a copy with a different name and open the copy."
                )
                return
            if path.suffix.lower() == ".pdf":
                candidate = SheetPdf(path, self.pages)
            elif path.suffix.lower() in (".png", ".jpg", ".jpeg"):
                reader = QImageReader(str(path))
                reader.setAutoTransform(True)
                image = reader.read()
                if image.isNull():
                    raise ValueError(reader.errorString())
                candidate = SheetImage(image, self.pages)
            else:
                text = path.read_text(encoding="utf-8-sig")
                had_edits = self.editor.document().isModified()
                if not self.allow_replace():
                    return
                if had_edits and not self.editor.document().isModified():
                    text = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError, ValueError) as exc:
            self._warn("Could not open the sheet", exc)
            return
        if candidate is None:
            self._replace(text, path)
        else:
            if not self.allow_replace():
                if isinstance(candidate, SheetPdf):
                    candidate.release()
                candidate.deleteLater()
                return
            self.stop_scroll(reset=True)
            self.editor.clear()
            self.editor.document().setModified(False)
            self.draft_timer.stop()
            self._show_view(candidate)
            self.path = path
            self._title = path.name
            self._update_title()
            candidate.verticalScrollBar().setValue(0)
            self.pianoFocusRequested.emit()
        self._remove_draft()

    def save_as(self):
        self.stop_scroll()
        name, _ = QFileDialog.getSaveFileName(self, "Save keyboard sheet", str(self.path or "Sheet.txt"), "Text sheets (*.txt)")
        if not name:
            return False
        path = Path(name)
        try:
            if self._is_reserved_draft(path):
                self.window().show_warning(
                    "Sheets", "OpenPiano uses this file for automatic recovery. Choose another name or folder."
                )
                return False
            _write_text(path, self.editor.text_for_save())
        except OSError as exc:
            self._warn("Could not save the sheet", exc)
            return False
        self.path = path
        self._title = path.name
        self.editor.document().setModified(False)
        self._update_title()
        self.draft_timer.stop()
        self._remove_draft()
        return True
