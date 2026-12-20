"""Bounded archive loading: two readers and one replaceable pending request."""
import logging
import threading

_LOG = logging.getLogger(__name__)


class LatestSessionLoader:
    def __init__(self, max_workers=2):
        self.max_workers = max_workers
        self._lock = threading.Lock()
        self._workers = 0
        self._active = {}
        self._pending = None
        self._closed = False

    def submit(self, key, work, deliver, post_deliver=None):
        with self._lock:
            if self._closed:
                return
            job = (key, work, deliver, post_deliver)
            if key in self._active:
                # Reuse an in-flight read and deliver to the latest requester.
                self._active[key] = job
                self._pending = None
                return
            self._pending = job
            if self._workers < self.max_workers:
                self._workers += 1
                threading.Thread(target=self._run, name="codepulse-session-load", daemon=True).start()

    def cancel_pending(self):
        with self._lock:
            self._pending = None

    def close(self):
        with self._lock:
            self._closed = True
            self._pending = None

    def _run(self):
        while True:
            with self._lock:
                if self._closed or self._pending is None:
                    self._workers -= 1
                    return
                key, work, deliver, post_deliver = self._pending
                self._pending = None
                self._active[key] = (key, work, deliver, post_deliver)
            try:
                result = work()
            except Exception as error:
                result = (None, None, error)
            with self._lock:
                _, _, deliver, post_deliver = self._active.pop(key)
                closed = self._closed
            if not closed:
                try:
                    deliver(result)
                except RuntimeError:
                    pass  # The window may already have been destroyed.
                except Exception:
                    # Keep this worker available for the next queued request.
                    _LOG.exception("会话加载结果投递失败")
            if post_deliver is not None and not self._closed:
                try:
                    post_deliver()
                except Exception:
                    _LOG.debug("会话加载 post_deliver 回调失败", exc_info=True)
