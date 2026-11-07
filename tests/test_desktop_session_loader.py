"""Readers are bounded and obsolete queued selections never consume I/O."""
from threading import Event, Lock
from time import monotonic, sleep

from codepulse.desktop.chat.desktop_session_loader import LatestSessionLoader


def idle(loader):
    deadline = monotonic() + 3
    while monotonic() < deadline:
        with loader._lock:
            if loader._workers == 0:
                return True
        sleep(.002)
    return False


def test_two_readers_and_only_the_last_queued_request():
    loader = LatestSessionLoader(max_workers=2)
    entered = [Event(), Event()]
    release, finished = Event(), Event()
    lock = Lock()
    reads, running, peak = [], [0], [0]

    def work(name, block=None):
        with lock:
            reads.append(name)
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        if block is not None:
            entered[block].set()
            release.wait(3)
        with lock:
            running[0] -= 1
        return name

    try:
        loader.submit("a", lambda: work("a", 0), lambda _: None)
        assert entered[0].wait(1)
        loader.submit("b", lambda: work("b", 1), lambda _: None)
        assert entered[1].wait(1)
        for index in range(100):
            name = f"queued-{index}"
            loader.submit(name, lambda name=name: work(name), lambda _: finished.set())
        with loader._lock:
            assert loader._pending[0] == "queued-99"
        assert reads == ["a", "b"]
        release.set()
        assert finished.wait(2) and idle(loader)
        assert reads == ["a", "b", "queued-99"]
        assert peak[0] <= 2
    finally:
        release.set()
        loader.close()
        assert idle(loader)


def test_repeated_clicks_share_one_active_archive_read():
    loader = LatestSessionLoader()
    entered, release, finished = Event(), Event(), Event()
    deliveries = []

    def read():
        entered.set()
        release.wait(3)
        return "archive"

    def forbidden():
        raise AssertionError("Same active archive was loaded twice")

    try:
        loader.submit("same", read, lambda _: deliveries.append("old"))
        assert entered.wait(1)
        for index in range(30):
            loader.submit("same", forbidden, lambda result, index=index:
                          (deliveries.append((index, result)), finished.set()))
        release.set()
        assert finished.wait(2) and idle(loader)
        assert deliveries == [(29, "archive")]
    finally:
        release.set()
        loader.close()
        assert idle(loader)


def test_close_drops_pending_and_suppresses_late_delivery():
    loader = LatestSessionLoader(max_workers=1)
    entered, release = Event(), Event()
    deliveries = []

    def read():
        entered.set()
        release.wait(3)
        return "old"

    try:
        loader.submit("old", read, deliveries.append)
        assert entered.wait(1)
        loader.submit("pending", lambda: "pending", deliveries.append)
        loader.close()
        release.set()
        assert idle(loader)
        assert deliveries == []
    finally:
        release.set()
        loader.close()
        assert idle(loader)


def test_failed_read_does_not_stop_later_work():
    loader = LatestSessionLoader()
    failed, succeeded = Event(), Event()
    deliveries = []

    def bad():
        raise OSError("simulated read failure")

    loader.submit("bad", bad, lambda result: (deliveries.append(result), failed.set()))
    assert failed.wait(1)
    loader.submit("good", lambda: "good", lambda result: (deliveries.append(result), succeeded.set()))
    assert succeeded.wait(1) and idle(loader)
    assert isinstance(deliveries[0][2], OSError)
    assert deliveries[1] == "good"
    loader.close()
