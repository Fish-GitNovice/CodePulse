"""Bounded, latest-frame transport for the startup's single decoder.

Two slots and a sequence stamp avoid blocking either GUI or queuing old video
frames. Readers copy the published slot and validate the stamp afterwards.
"""
from __future__ import annotations

from dataclasses import dataclass
from multiprocessing.shared_memory import SharedMemory
import struct
import time

from PySide6.QtGui import QImage

_STAMP = struct.Struct("<Q")
_META = struct.Struct("<IIIIqd")
_HEADER = 64
_CAPACITY = 1664 * 856 * 4


@dataclass
class ImageFrame:
    image: QImage
    position: int
    clock: float

    def isValid(self):
        return not self.image.isNull()

    def startTime(self):
        return self.position * 1000

    def toImage(self):
        return self.image


class VideoChannel:
    def __init__(self, name=None):
        self.owner = name is None
        self.memory = SharedMemory(name=name, create=self.owner,
                                   size=2 * (_HEADER + _CAPACITY) if self.owner else 0)
        self.name = self.memory.name
        self.sequence = 0
        self.closed = False

    def publish(self, image, position):
        if self.closed or image.isNull():
            return False
        image = image.convertToFormat(QImage.Format.Format_RGB32)
        length = image.sizeInBytes()
        if length > _CAPACITY:
            # A larger source cannot use this transport; the caller falls back
            # to the wallpaper's own decoder instead of failing every frame.
            return False
        sequence = self.sequence + 1
        offset = sequence % 2 * (_HEADER + _CAPACITY)
        buffer = self.memory.buf
        # Mark this slot as being written, then publish its complete contents.
        _STAMP.pack_into(buffer, offset, 0)
        buffer[offset + _HEADER:offset + _HEADER + length] = image.constBits()
        _META.pack_into(buffer, offset + 8, image.width(), image.height(),
                        image.bytesPerLine(), length, position, time.monotonic())
        _STAMP.pack_into(buffer, offset, sequence)
        self.sequence = sequence
        return True

    def read(self):
        if self.closed:
            return None
        buffer = self.memory.buf
        stamps = [_STAMP.unpack_from(buffer, slot * (_HEADER + _CAPACITY))[0] for slot in (0, 1)]
        slot = int(stamps[1] > stamps[0])
        sequence = stamps[slot]
        if sequence <= self.sequence:
            return None
        offset = slot * (_HEADER + _CAPACITY)
        width, height, stride, length, position, clock = _META.unpack_from(buffer, offset + 8)
        if not (width > 0 and height > 0 and 0 < length <= _CAPACITY
                and stride >= width * 4 and length == stride * height):
            return None
        # Own the bytes before releasing the shared mapping: no QImage may
        # retain a view into a slot that the decoder will overwrite next.
        data = bytes(buffer[offset + _HEADER:offset + _HEADER + length])
        if _STAMP.unpack_from(buffer, offset)[0] != sequence:
            return None
        self.sequence = sequence
        return ImageFrame(QImage(data, width, height, stride, QImage.Format.Format_RGB32).copy(),
                          position, clock)

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.memory.close()
        if self.owner:
            self.memory.unlink()
