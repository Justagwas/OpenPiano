from __future__ import annotations

import math
import re
from bisect import bisect_right

from PySide6.QtCore import QPointF, QRectF, QSizeF, Qt
from PySide6.QtGui import QAbstractTextDocumentLayout, QPalette, QTextLayout


_CHORD = re.compile(r"\[[^\[\]\n]+\]")


class SheetTextLayout(QAbstractTextDocumentLayout):
    def __init__(self, document):
        super().__init__(document)
        self._tops = []
        self._size = QSizeF()
        self._width = None
        self.scroll_phase = 0.0

    def documentChanged(self, position, removed, added):
        doc = self.document()
        width = doc.textWidth()
        margin = doc.documentMargin()
        line_width = max(1.0, width - 2 * margin)
        first = doc.findBlock(position)
        if not first.isValid() or self._width != width or not self._tops:
            first = doc.begin()
            last_number = doc.blockCount() - 1
        else:
            last = doc.findBlock(min(position + added, doc.characterCount() - 1))
            last_number = last.blockNumber()
        self._width = width
        block = first
        index = block.blockNumber()
        y = self._tops[index] if index < len(self._tops) else margin
        count = doc.blockCount()
        same_count = count == len(self._tops)
        if not same_count:
            self._tops[index:] = [0.0] * (count - index)
        while block.isValid():
            if same_count and index > last_number and self._tops[index] == y:
                self.update.emit()
                return
            if index <= last_number or block.layout().lineCount() == 0:
                block.clearLayout()
                self._wrap(block, line_width)
            layout = block.layout()
            self._tops[index] = y
            layout.setPosition(QPointF(margin, y))
            y += layout.boundingRect().height()
            index += 1
            block = block.next()
        size = QSizeF(max(1, width), y + margin)
        if size != self._size:
            self._size = size
            self.documentSizeChanged.emit(size)
        self.update.emit()

    def _wrap(self, block, width):
        layout = block.layout()
        layout.setCacheEnabled(True)
        layout.setTextOption(self.document().defaultTextOption())
        text = block.text()
        chords = []
        offset = 0
        previous = 0
        for match in _CHORD.finditer(text):
            offset += len(text[previous:match.start()].encode("utf-16-le")) // 2
            end = offset + len(match[0].encode("utf-16-le")) // 2
            chords.append((offset, end))
            previous, offset = match.end(), end
        layout.beginLayout()
        y = 0.0
        chord_index = 0
        while True:
            line = layout.createLine()
            if not line.isValid():
                break
            line.setLineWidth(width)
            end = line.textStart() + line.textLength()
            while chord_index < len(chords) and chords[chord_index][1] <= end:
                chord_index += 1
            if chord_index < len(chords):
                start, stop = chords[chord_index]
                if line.textStart() < start < end < stop:
                    columns = start - line.textStart()
                    while columns > 0:
                        line.setNumColumns(columns)
                        overflow = line.textStart() + line.textLength() - start
                        if overflow <= 0:
                            break
                        columns -= overflow
            line.setPosition(QPointF(0, y))
            y += line.height()
        layout.endLayout()

    def documentSize(self):
        return self._size

    def pageCount(self):
        return 1

    def frameBoundingRect(self, frame):
        return QRectF(QPointF(), self._size)

    def blockBoundingRect(self, block):
        layout = block.layout()
        return layout.boundingRect().translated(layout.position())

    def _at_y(self, y):
        return self.document().findBlockByNumber(max(0, bisect_right(self._tops, y) - 1))

    def hitTest(self, point, accuracy):
        block = self._at_y(point.y())
        layout = block.layout()
        local = point - layout.position()
        for index in range(layout.lineCount()):
            line = layout.lineAt(index)
            if local.y() < line.y() + line.height():
                if accuracy == Qt.ExactHit and not line.naturalTextRect().contains(local):
                    return -1
                return block.position() + line.xToCursor(local.x())
        return -1 if accuracy == Qt.ExactHit else block.position() + block.length() - 1

    def draw(self, painter, context):
        painter.save()
        transform = painter.deviceTransform()
        x = transform.dx()
        snap = (math.floor(x + 0.5) - x) / transform.m11() if transform.m11() else 0.0
        painter.translate(snap, self.scroll_phase)
        painter.setPen(context.palette.color(QPalette.Text))
        clip = context.clip.translated(0, -self.scroll_phase)
        block = self._at_y(clip.top()) if clip.isValid() else self.document().begin()
        while block.isValid():
            layout = block.layout()
            if clip.isValid() and layout.position().y() > clip.bottom():
                break
            selections = []
            for selection in context.selections:
                start = max(0, selection.cursor.selectionStart() - block.position())
                end = min(block.length(), selection.cursor.selectionEnd() - block.position())
                if start < end:
                    span = QTextLayout.FormatRange()
                    span.start, span.length, span.format = start, end - start, selection.format
                    selections.append(span)
            layout.draw(painter, QPointF(), selections)
            caret = context.cursorPosition - block.position()
            if 0 <= caret < block.length():
                layout.drawCursor(painter, QPointF(), caret)
            block = block.next()
        painter.restore()
