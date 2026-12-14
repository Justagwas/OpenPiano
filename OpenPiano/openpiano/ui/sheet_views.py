from __future__ import annotations

from PySide6.QtCore import QEvent, QFile, QIODevice, QObject, QPoint, QPointF, Qt, Signal
from PySide6.QtGui import QFont, QGuiApplication, QPixmap, QTextOption, QTransform
from PySide6.QtPdf import QPdfDocument
from PySide6.QtPdfWidgets import QPdfView
from PySide6.QtWidgets import QGraphicsEffect, QGraphicsScene, QGraphicsView, QTextEdit

from openpiano.ui.sheet_text_layout import SheetTextLayout


class ScrollOffset(QGraphicsEffect):
    def __init__(self, view):
        super().__init__(view)
        self.offset = 0.0
        self.setEnabled(False)
        view.viewport().setGraphicsEffect(self)

    def set_offset(self, offset):
        view = self.parent()
        enabled = offset is not None
        self.offset = offset if enabled else 0.0
        if isinstance(view, SheetText) and view._sheet_layout is not None:
            layout = view._sheet_layout
            dpr = view.viewport().devicePixelRatioF()
            device_y = view.verticalScrollBar().value() * dpr
            phase = (device_y % 1) / dpr if enabled else 0.0
            if layout.scroll_phase != phase:
                layout.scroll_phase = phase
                view.viewport().update()
            self.offset += phase
        self.setEnabled(enabled)
        self.update()

    def draw(self, painter):
        origin = QPoint()
        pixmap = self.sourcePixmap(Qt.LogicalCoordinates, origin, self.PixmapPadMode.NoPad)
        painter.save()
        dpr = pixmap.devicePixelRatio()
        distance = self.offset * dpr
        whole = int(distance)
        at = QPointF(origin.x(), origin.y() - whole / dpr)
        painter.drawPixmap(at, pixmap)
        painter.setOpacity(distance - whole)
        painter.drawPixmap(at - QPointF(0, 1 / dpr), pixmap)
        painter.restore()


class _SheetInput(QObject):
    def eventFilter(self, watched, event):
        kind = event.type()
        if kind not in (QEvent.FocusIn, QEvent.FocusOut, QEvent.KeyPress):
            return False
        editor = self.parent()
        if not isinstance(editor, SheetText):
            return False
        if watched is editor and kind == QEvent.FocusIn and event.reason() in (
                Qt.TabFocusReason, Qt.BacktabFocusReason):
            editor.begin_edit()
        elif watched is editor and kind == QEvent.FocusOut and event.reason() not in (
                Qt.PopupFocusReason, Qt.ActiveWindowFocusReason):
            editor.setReadOnly(True)
        elif watched is editor and kind == QEvent.KeyPress and event.key() == Qt.Key_Escape:
            editor.returnToPiano.emit()
            event.accept()
            return True
        return False


class SheetText(QTextEdit):
    editStarted = Signal()
    returnToPiano = Signal()
    textSizeStepsRequested = Signal(int)

    def __init__(self, parent):
        super().__init__(parent)
        self._sheet_layout = None
        self._resize_anchor = None
        self._wheel_delta = 0
        self.setReadOnly(True)
        self.setAcceptRichText(False)
        self.setTabChangesFocus(True)
        self.setFocusPolicy(Qt.TabFocus)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOn)
        self.verticalScrollBar().rangeChanged.connect(self._sync_scrollbar)
        self.verticalScrollBar().hide()
        self.setWordWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
        self.setAccessibleName("Keyboard sheet")
        self.setPlaceholderText("Type or paste a keyboard sheet here.")
        self._input = _SheetInput(self)
        self.installEventFilter(self._input)

    def _sync_scrollbar(self, minimum, maximum):
        self.verticalScrollBar().setVisible(maximum > minimum)

    def showEvent(self, event):
        if self._sheet_layout is None:
            document = self.document()
            self._sheet_layout = SheetTextLayout(document)
            document.setDocumentLayout(self._sheet_layout)
        super().showEvent(event)

    def begin_edit(self):
        if self.isReadOnly():
            self.editStarted.emit()
            self.setReadOnly(False)

    def mousePressEvent(self, event):
        scroll = None
        if event.button() == Qt.LeftButton:
            if self.isReadOnly():
                scroll = self.verticalScrollBar().value()
                self.begin_edit()
            self.setFocus(Qt.MouseFocusReason)
        super().mousePressEvent(event)
        if scroll is not None:
            self.verticalScrollBar().setValue(scroll)

    def text_for_save(self) -> str:
        return self.document().toRawText().replace("\u2029", "\n")

    def wheelEvent(self, event):
        if not event.modifiers() & Qt.ControlModifier:
            self._wheel_delta = 0
            super().wheelEvent(event)
            return
        delta = event.angleDelta().y()
        if event.phase() == Qt.ScrollBegin or self._wheel_delta * delta < 0:
            self._wheel_delta = 0
        self._wheel_delta += delta
        steps = int(self._wheel_delta / 120)
        if steps:
            self._wheel_delta -= steps * 120
            self.textSizeStepsRequested.emit(steps)
        event.accept()

    def _reading_anchor(self):
        cursor = self.cursorForPosition(QPoint(1, 0))
        return cursor, self.cursorRect(cursor).top()

    def _restore_anchor(self, cursor, y):
        bar = self.verticalScrollBar()
        bar.setValue(bar.value() + self.cursorRect(cursor).top() - y)

    def resizeEvent(self, event):
        if self._sheet_layout is None or event.size().width() == event.oldSize().width():
            super().resizeEvent(event)
            return
        bar = self.verticalScrollBar()
        revision = self.document().revision()
        if self._resize_anchor is not None and self._resize_anchor[0] == (revision, bar.value()):
            _, anchor = self._resize_anchor
        else:
            anchor = self._reading_anchor()
        super().resizeEvent(event)
        self._restore_anchor(*anchor)
        self._resize_anchor = ((revision, bar.value()), anchor)

    def set_text_pixels(self, pixels):
        font = QFont("Consolas")
        font.setPixelSize(pixels)
        if self.document().defaultFont() == font:
            return
        self._resize_anchor = None
        keep_caret = not self.isReadOnly() and self.viewport().rect().intersects(self.cursorRect())
        anchor = self._reading_anchor()
        self.setFont(font)
        self.viewport().setFont(font)
        self._restore_anchor(*anchor)
        if keep_caret:
            self.ensureCursorVisible()


class SheetImage(QGraphicsView):
    def __init__(self, image, parent):
        super().__init__(parent)
        scene = QGraphicsScene(self)
        self.setScene(scene)
        item = scene.addPixmap(QPixmap.fromImage(image))
        item.setTransformationMode(Qt.SmoothTransformation)
        self.setSceneRect(item.boundingRect())
        self.setAlignment(Qt.AlignHCenter | Qt.AlignTop)
        self.setFocusPolicy(Qt.NoFocus)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOn)
        self.zoom = 100
        self._resize_position = None

    def set_zoom(self, percent):
        bar = self.verticalScrollBar()
        if self._resize_position is not None and self._resize_position[0] == bar.value():
            _, row = self._resize_position
        else:
            row = self.mapToScene(QPoint()).y()
        self.zoom = percent
        factor = self.viewport().width() / max(1, self.sceneRect().width()) * percent / 100
        self.setTransform(QTransform.fromScale(factor, factor))
        bar.setValue(round(row * factor))
        self._resize_position = (bar.value(), row)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.set_zoom(self.zoom)


class SheetPdf(QPdfView):
    def __init__(self, path, parent):
        super().__init__(parent)
        self.zoom = 100
        self._resize_position = None
        self._zoom_anchor = None
        self._zoom_reference_width = None
        doc = QPdfDocument(self)
        self.file = QFile(str(path), self)
        if not self.file.open(QIODevice.ReadOnly):
            self.deleteLater()
            raise OSError(self.file.errorString())
        doc.load(self.file)
        if doc.status() != QPdfDocument.Status.Ready or not doc.pageCount():
            error = doc.error()
            doc.close()
            self.file.close()
            self.deleteLater()
            raise ValueError(f"PDF could not be opened ({error.name}).")
        self.setFocusPolicy(Qt.NoFocus)
        self.setPageMode(QPdfView.PageMode.MultiPage)
        self.setZoomMode(QPdfView.ZoomMode.FitToWidth)
        self.setDocument(doc)

    def release(self):
        self.document().close()
        self.file.close()

    def _page_layout(self):
        margins = self.documentMargins()
        width = max(1, self.viewport().width() - margins.left() - margins.right())
        resolution = QGuiApplication.primaryScreen().logicalDotsPerInch() / 72
        top = margins.top()
        spacing = self.pageSpacing()
        fit_width = self.zoomMode() == QPdfView.ZoomMode.FitToWidth
        factor = self.zoomFactor()
        doc = self.document()
        for page in range(doc.pageCount()):
            size = doc.pagePointSize(page) * resolution
            if fit_width:
                pixels = size.toSize()
                height = (pixels * (width / max(1, pixels.width()))).height()
            else:
                height = (size * factor).toSize().height()
            yield page, top, height
            top += height + spacing

    def set_zoom(self, percent, *, fit=False):
        self._resize_position = None
        pan = self._horizontal_pan()
        bar = self.verticalScrollBar()
        if self._zoom_anchor is not None and self._zoom_anchor[0] == bar.value():
            _, page, fraction, reference = self._zoom_anchor
        elif not bar.value():
            self._zoom_anchor = None
            self._apply_zoom(percent, 0, pan, fit)
            return
        else:
            reference = int(bar.pageStep() * 0.4)
            position = bar.value() + reference
            for page, top, height in self._page_layout():
                if position < top + height:
                    fraction = (position - top) / max(1, height)
                    break
            else:
                return
        self._apply_zoom(percent, page, pan, fit)
        for index, top, height in self._page_layout():
            if index == page:
                bar.setValue(round(top + fraction * height) - reference)
                self._zoom_anchor = (bar.value(), page, fraction, reference)
                break

    def _horizontal_pan(self):
        bar = self.horizontalScrollBar()
        return (bar.value() - bar.maximum() / 2) / self.zoomFactor()

    def _apply_zoom(self, percent, page, pan, fit):
        points = self.document().pagePointSize(page).width()
        if points <= 0:
            return
        self.zoom = percent
        if fit or (percent == 100 and self._zoom_reference_width in (None, points)):
            self._zoom_reference_width = None
            self.setZoomMode(QPdfView.ZoomMode.FitToWidth)
            return
        if self._zoom_reference_width is None:
            self._zoom_reference_width = points
        self._scale_page(points, pan)

    def _scale_page(self, points, pan):
        margins = self.documentMargins()
        width = max(1, self.viewport().width() - margins.left() - margins.right())
        resolution = QGuiApplication.primaryScreen().logicalDotsPerInch() / 72
        factor = width * self.zoom / (100 * self._zoom_reference_width * resolution)
        self.setZoomMode(QPdfView.ZoomMode.Custom)
        self.setZoomFactor(factor)
        bar = self.horizontalScrollBar()
        limit = max(0, points * resolution * factor - width) / 2
        bar.setValue(round(bar.maximum() / 2 + max(-limit, min(limit, pan * factor))))

    def resizeEvent(self, event):
        if event.size().width() == event.oldSize().width() or not self.document():
            super().resizeEvent(event)
            return
        self._zoom_anchor = None
        pan = self._horizontal_pan()
        bar = self.verticalScrollBar()
        page = max(0, self.pageNavigator().currentPage())
        margins = self.documentMargins()
        spacing = self.pageSpacing()
        fixed_height = margins.top() + margins.bottom() + self.document().pageCount() * spacing
        offset = margins.top() + page * spacing
        if not bar.value():
            fraction = None
            self._resize_position = None
        elif self._resize_position is not None and self._resize_position[0] == bar.value():
            _, offset, fraction = self._resize_position
        else:
            height = bar.maximum() + bar.pageStep() - fixed_height
            fraction = (bar.value() - offset) / max(1, height)
        super().resizeEvent(event)
        if self._zoom_reference_width is not None:
            self._scale_page(self.document().pagePointSize(page).width(), pan)
        if fraction is not None:
            height = bar.maximum() + bar.pageStep() - fixed_height
            bar.setValue(round(offset + fraction * height))
            self._resize_position = (bar.value(), offset, fraction)
