# -*- coding: utf-8 -*-
"""Lightweight fieldset-style group box with a true title gap in the border."""
from PyQt5.QtCore import Qt, QRectF
from PyQt5.QtGui import QColor, QFont, QFontMetrics, QPainter, QPainterPath, QPen
from PyQt5.QtWidgets import QFrame, QSizePolicy, QVBoxLayout

from ui.theme._tokens import RADIUS


class FieldsetGroupBox(QFrame):
    """A transparent group box whose border is interrupted by the title."""

    def __init__(self, title="", parent=None, compact=False, flat=False):
        super().__init__(parent)
        self._compact = bool(compact)
        self._flat = bool(flat)
        self._title = title
        self._marker = ""
        self._marker_color = "#2ea043"
        self._title_color = "#e6edf3"
        self._border_color = "#3d444d"
        self._border_radius = RADIUS
        self._background_color = None

        self._title_font = QFont()
        self._title_font.setPixelSize(max(1, 15))
        self._title_font.setBold(True)
        self._content_font = QFont()
        self._content_font.setPixelSize(max(1, 14))

        self.setFrameShape(QFrame.NoFrame)
        self.setAutoFillBackground(False)
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)

        self._layout = QVBoxLayout(self)
        if self._compact:
            self._layout.setContentsMargins(10, 8, 10, 8)
            self._layout.setSpacing(5)
        else:
            self._layout.setContentsMargins(14, 14, 14, 12)
            self._layout.setSpacing(8)
        if self._flat:
            self._layout.setContentsMargins(10, 2, 10, 4)
            self._layout.setSpacing(4)
        self.setFont(self._content_font)
        self._update_margins()

    def set_title(self, title):
        self._title = str(title)
        self.update()

    def set_title_color(self, color):
        self._title_color = color
        self.update()

    def set_border_color(self, color):
        self._border_color = color
        self.update()

    def set_border_radius(self, radius):
        self._border_radius = max(0, int(radius))
        self.update()

    def set_background_color(self, color):
        self._background_color = color
        self.update()

    def set_marker(self, marker, color):
        self._marker = str(marker)
        self._marker_color = color
        self.update()

    def set_title_font_size(self, px):
        self._title_font.setPixelSize(max(1, int(px)))
        self._update_margins()
        self.updateGeometry()
        self.update()

    def set_content_font_size(self, px):
        self._content_font.setPixelSize(max(1, int(px)))
        self.setFont(self._content_font)
        self.updateGeometry()
        self.update()

    def _update_margins(self):
        metrics = QFontMetrics(self._title_font)
        if getattr(self, "_flat", False):
            top = 2
        elif getattr(self, "_compact", False):
            top = max(8, metrics.height() + 4)
        else:
            top = max(12, metrics.height() + 8)
        margins = self._layout.contentsMargins()
        self._layout.setContentsMargins(margins.left(), top, margins.right(), margins.bottom())
        self.updateGeometry()

    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        if getattr(self, "_flat", False):
            painter.end()
            return          # 设置页 flat 分组：不画边框/标题，只作单列清单的普通分隔

        metrics = QFontMetrics(self._title_font)
        line_y = max(2, metrics.height() // 2 + 1)
        left = self._layout.contentsMargins().left()
        rect = self.rect().adjusted(1, line_y, -1, -1)

        marker_width = metrics.horizontalAdvance(self._marker) if self._marker else 0
        title_width = metrics.horizontalAdvance(self._title)
        gap_left = max(1, left - 2)
        gap_right = gap_left + marker_width + (6 if self._marker else 0) + title_width + 6

        painter.setPen(QPen(QColor(self._border_color), 1))
        if rect.width() > 1 and rect.height() > 1:
            radius = min(self._border_radius, int(rect.width() // 2), int(rect.height() // 2))
            if radius > 0:
                x1, y1 = rect.left(), line_y
                x2, y2 = rect.right(), rect.bottom()
                path = QPainterPath()
                path.moveTo(gap_left, y1)
                path.lineTo(x2 - radius, y1)
                path.arcTo(x2 - 2 * radius, y1, 2 * radius, 2 * radius, 90.0, -90.0)
                path.lineTo(x2, y2 - radius)
                path.arcTo(x2 - 2 * radius, y2 - 2 * radius, 2 * radius, 2 * radius, 0.0, -90.0)
                path.lineTo(x1 + radius, y2)
                path.arcTo(x1, y2 - 2 * radius, 2 * radius, 2 * radius, 270.0, -90.0)
                path.lineTo(x1, y1 + radius)
                path.arcTo(x1, y1, 2 * radius, 2 * radius, 180.0, -90.0)
                path.lineTo(gap_left, y1)
                painter.drawPath(path)
            else:
                if rect.width() > 1:
                    painter.drawLine(rect.left(), line_y, gap_left, line_y)
                    painter.drawLine(max(gap_left, gap_right), line_y, rect.right(), line_y)
                if rect.height() > 1:
                    painter.drawLine(rect.left(), line_y, rect.left(), rect.bottom())
                    painter.drawLine(rect.right(), line_y, rect.right(), rect.bottom())
                    painter.drawLine(rect.left(), rect.bottom(), rect.right(), rect.bottom())

        if self._background_color:
            text_height = max(metrics.height(), metrics.ascent() + metrics.descent())
            background_rect = QRectF(
                max(1, gap_left - 2),
                line_y - text_height / 2.0 - 1,
                max(2, gap_right - gap_left + 4),
                text_height + 2,
            )
            painter.fillRect(background_rect, QColor(self._background_color))

        painter.setFont(self._title_font)
        y = line_y - metrics.height() / 2.0
        x = left
        if self._marker:
            painter.setPen(QPen(QColor(self._marker_color), 1))
            painter.drawText(QRectF(x, y, marker_width, metrics.height()), Qt.AlignVCenter | Qt.AlignLeft, self._marker)
            x += marker_width + 6
        if self._title:
            painter.setPen(QPen(QColor(self._title_color), 1))
            painter.drawText(QRectF(x, y, title_width + 8, metrics.height()), Qt.AlignVCenter | Qt.AlignLeft, self._title)
        painter.end()
