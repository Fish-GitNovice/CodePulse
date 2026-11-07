"""The decoder transport must never queue old frames or retain shared pixels."""
import time

from PySide6.QtGui import QColor, QImage

from codepulse.desktop.workspace.desktop_video_channel import VideoChannel, _CAPACITY, _HEADER, _STAMP


def test_latest_frame_owns_its_pixels_after_overwrite_and_close():
    writer = VideoChannel()
    reader = VideoChannel(writer.name)
    image = QImage(19, 11, QImage.Format.Format_RGB888)
    try:
        for index in range(20):
            image.fill(QColor(index, 40, 90))
            writer.publish(image, 6500 + index * 42)
        before = time.monotonic()
        frame = reader.read()
        assert frame.isValid() and frame.startTime() == 7298 * 1000
        assert frame.clock <= before and before - frame.clock < 1
        assert frame.toImage().pixelColor(1, 1) == QColor(19, 40, 90)
        assert reader.read() is None, "An unchanged frame must not be replayed"
        for _ in range(3):
            image.fill(QColor("red"))
            writer.publish(image, 7500)
    finally:
        reader.close()
        writer.close()
    assert frame.toImage().pixelColor(1, 1) == QColor(19, 40, 90)
    assert reader.read() is None
    writer.close()  # shutdown and window-close can race


def test_unfinished_slot_does_not_expose_torn_pixels():
    writer = VideoChannel()
    reader = VideoChannel(writer.name)
    image = QImage(8, 8, QImage.Format.Format_RGB32)
    image.fill(QColor("blue"))
    try:
        writer.publish(image, 7000)
        assert reader.read().position == 7000
        writer.publish(image, 7041)
        offset = writer.sequence % 2 * (_HEADER + _CAPACITY)
        _STAMP.pack_into(writer.memory.buf, offset, 0)
        assert reader.read() is None, "Ignore a slot until the write is committed"
        _STAMP.pack_into(writer.memory.buf, offset, writer.sequence)
        assert reader.read().position == 7041
    finally:
        reader.close()
        writer.close()


def test_oversized_frame_is_refused_instead_of_raising(monkeypatch):
    import codepulse.desktop.workspace.desktop_video_channel as channel_module

    writer = VideoChannel()
    try:
        monkeypatch.setattr(channel_module, "_CAPACITY", 64)
        image = QImage(19, 11, QImage.Format.Format_RGB32)
        assert writer.publish(image, 6500) is False
        assert writer.sequence == 0, "A refused frame must not advance the stamp"
    finally:
        writer.close()
