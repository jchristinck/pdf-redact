"""Shows the pages of a document, with zoom."""

from __future__ import annotations

import math

from PySide6.QtCore import QPoint, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPalette
from PySide6.QtWidgets import QScrollArea, QWidget

from .work import DPI

MARGIN, GAP = 20, 14
# Pages do not get wider than this by themselves, however large the window is.
WIDEST = 900
SMALLEST, LARGEST = 0.25, 6.0
SHARPEST = 300  # dots per inch


class Canvas(QWidget):
    """All pages one below the other. Only the visible part is ever drawn."""

    def __init__(self, area: PageArea) -> None:
        super().__init__()
        self.area = area

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        # A little darker than the window, so that white pages stand out.
        window = self.palette().color(QPalette.ColorRole.Window)
        painter.fillRect(event.rect(), window.darker(130 if window.lightness() < 128 else 112))
        area = self.area
        if not area.images:
            painter.setPen(self.palette().color(QPalette.ColorRole.PlaceholderText))
            painter.drawText(self.rect().adjusted(40, 40, -40, -40), Qt.AlignmentFlag.AlignCenter
                             | Qt.TextFlag.TextWordWrap, area.text)
        for number, place in enumerate(area.places):
            if place.intersects(QRectF(event.rect())):
                painter.fillRect(place.adjusted(-1, -1, 1, 2), QColor(0, 0, 0, 60))
                painter.drawImage(place, area.sharp.get(number, area.images[number]))


class PageArea(QScrollArea):
    zoomed = Signal(int)  # per cent
    blurred = Signal(object)  # dict: page -> dots per inch that would be sharp

    def __init__(self) -> None:
        super().__init__()
        self.images: list[QImage] = []
        self.sharp: dict[int, QImage] = {}
        self.places: list[QRectF] = []
        self.text = ""
        self.zoom = 1.0
        self.grip: QPoint | None = None
        self.canvas = Canvas(self)
        self.setWidget(self.canvas)
        # Always there, otherwise the width would depend on the height and back.
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        self.timer = QTimer(self, singleShot=True, interval=200)
        self.timer.timeout.connect(self.look_sharp)
        for bar in (self.verticalScrollBar(), self.horizontalScrollBar()):
            bar.valueChanged.connect(lambda _: self.timer.start())

    def show_pages(self, images: list[QImage], text: str = "",
                   place: tuple[float, float] = (0, 0)) -> None:
        """text: shown if there are no pages. place: what "place" returned earlier"""
        self.images, self.sharp, self.text = images, {}, text
        self.arrange()
        self.horizontalScrollBar().setValue(round(place[0] * self.canvas.width()))
        self.verticalScrollBar().setValue(round(place[1] * self.canvas.height()))
        self.timer.start()

    def place(self) -> tuple[float, float]:
        return (self.horizontalScrollBar().value() / max(1, self.canvas.width()),
                self.verticalScrollBar().value() / max(1, self.canvas.height()))

    def arrange(self) -> None:
        room = self.viewport().size()
        width = max(50, min(room.width() - 2 * MARGIN, WIDEST) * self.zoom)
        whole = max(room.width(), math.ceil(width) + 2 * MARGIN)
        self.places, top = [], float(MARGIN)
        for image in self.images:
            height = width * image.height() / max(1, image.width())
            self.places.append(QRectF((whole - width) / 2, top, width, height))
            top += height + GAP
        self.canvas.resize(whole, max(room.height(), math.ceil(top) - GAP + MARGIN))
        self.canvas.update()

    def set_zoom(self, zoom: float, at: QPointF | None = None) -> None:
        """at: the point of the viewport that stays where it is, usually the mouse"""
        zoom = min(LARGEST, max(SMALLEST, zoom))
        if zoom == self.zoom:
            return
        at = at or QPointF(self.viewport().rect().center())
        point = at - QPointF(self.canvas.pos())
        page = max((n for n, place in enumerate(self.places) if place.top() <= point.y()), default=0)
        old = self.places[page] if self.places else None
        self.zoom = zoom
        self.arrange()
        if old:
            new, factor = self.places[page], self.places[page].width() / old.width()
            self.horizontalScrollBar().setValue(
                round(new.left() + (point.x() - old.left()) * factor - at.x()))
            self.verticalScrollBar().setValue(
                round(new.top() + (point.y() - old.top()) * factor - at.y()))
        self.zoomed.emit(round(zoom * 100))
        self.timer.start()

    def look_sharp(self) -> None:
        """Asks for the visible pages in more detail, if they are shown larger than drawn."""
        top = self.verticalScrollBar().value()
        view = QRectF(0, top, self.canvas.width(), self.viewport().height())
        visible = [number for number, place in enumerate(self.places) if place.intersects(view)]
        self.sharp = {number: image for number, image in self.sharp.items() if number in visible}
        wanted = {}
        for number in visible:
            needed = self.places[number].width() * self.devicePixelRatioF()
            base = self.images[number].width()
            dpi = min(SHARPEST, math.ceil(DPI * needed / base / 20) * 20)
            now = self.sharp.get(number, self.images[number]).width()
            if needed > now * 1.05 and base * dpi / DPI > now * 1.05:
                wanted[number] = dpi
        if wanted:
            self.blurred.emit(wanted)

    def set_sharp(self, images: dict[int, QImage]) -> None:
        self.sharp |= images
        self.canvas.update()

    def wheelEvent(self, event) -> None:
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            turns = event.angleDelta().y() / 120
            self.set_zoom(self.zoom * 1.15 ** turns,
                          QPointF(self.viewport().mapFromGlobal(event.globalPosition())))
            event.accept()
        else:
            super().wheelEvent(event)

    # Moving the page with the mouse button held down

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.images:
            self.grip = event.globalPosition().toPoint()
            self.viewport().setCursor(Qt.CursorShape.ClosedHandCursor)

    def mouseMoveEvent(self, event) -> None:
        if self.grip is not None:
            now = event.globalPosition().toPoint()
            moved, self.grip = now - self.grip, now
            for bar, way in ((self.horizontalScrollBar(), moved.x()),
                             (self.verticalScrollBar(), moved.y())):
                bar.setValue(bar.value() - way)

    def mouseReleaseEvent(self, _event) -> None:
        self.grip = None
        self.viewport().unsetCursor()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.arrange()
        self.timer.start()
