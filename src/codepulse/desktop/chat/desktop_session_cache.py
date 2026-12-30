"""Bounded, per-window ownership of inactive conversation pages."""
from collections import OrderedDict
from dataclasses import dataclass, field

from codepulse import sessions
from codepulse.conversation import UsageAnchor
from codepulse.session.projects import resolved_path


def session_key(project, session_id):
    # 侧栏刷新会对每一行调一次；`Path.resolve()` 在 Windows 上是系统调用，
    # 走项目注册表那份缓存（见 `codepulse.session.projects.resolved_path`）。
    return resolved_path(project), session_id


DRAFT_ATTACHMENT_BUDGET = 128 * 1024 * 1024


def check_draft_budget(window, *, image=False, additional_bytes=192_000):
    """Refuse additional attachments before allocation, never evict user drafts."""
    from codepulse.desktop.chat.desktop_attachments import _MAX_PNG_BYTES

    view = getattr(window, "conversation_view", None)
    if view is None:
        return
    active = session_key(window.project, window.session_id)
    image_limit = ((_MAX_PNG_BYTES + 2) // 3) * 4
    # Reserve the maximum encoded size for pending images. Accessing their
    # data property would block the UI waiting for compression.
    def size(files, images):
        return sum(len(value.encode("utf-8")) for value in files.values()) + sum(
            image_limit if hasattr(block, "is_ready") else len(block.data)
            for block in images.values())

    total = size(window._attached_files, window._attached_images)
    for states in (view.session_states, view._evicted_drafts):
        for key, state in states.items():
            if key != active and (state.files or state.images):
                total += size(state.files, state.images)
    if total + (image_limit if image else additional_bytes) > DRAFT_ATTACHMENT_BUDGET:
        raise ValueError("草稿附件已达到窗口容量，请先发送或移除部分附件。已有草稿已保留。")


def archive_version(project, session_id):
    path = sessions.get_session_file_path(project, session_id)
    paths = (path, path.with_name("metadata.json"), path.parent.parent / f"{session_id}.json",
             path.with_name(sessions.USAGE_FILE_NAME), path.with_name("requests.jsonl"),
             path.with_name("requests.jsonl.prev"), path.with_name("usage-events.jsonl"))
    return tuple(sessions._file_fingerprint(item) for item in paths)


def history_version(conversation):
    history = conversation.history
    return id(history), len(history), id(history[-1]) if history else None, getattr(conversation, "version", 0)


def page_cost(conversation, message_count: int) -> int:
    """Estimate retained in-memory cost of a cached SessionPage."""
    total = max(0, int(message_count)) * 16_384
    history = getattr(conversation, "history", ()) or ()
    for msg in history:
        total += len(getattr(msg, "content", "") or "") + len(getattr(msg, "attachment_context", "") or "") + 256
        for image in getattr(msg, "images", ()) or ():
            total += len(getattr(image, "data", "") or "")
        for tu in getattr(msg, "tool_uses", ()) or ():
            raw = getattr(tu, "raw_arguments", None)
            if raw:
                total += len(raw)
            elif isinstance(getattr(tu, "input", None), str):
                total += len(tu.input)
            elif isinstance(getattr(tu, "input", None), dict):
                total += sum(len(v) for v in tu.input.values() if isinstance(v, str))
        for tr in getattr(msg, "tool_results", ()) or ():
            total += len(getattr(tr, "content", "") or "")
            img = getattr(tr, "image", None)
            if img is not None and getattr(img, "data", None):
                total += len(img.data)
        for tb in getattr(msg, "thinking_blocks", ()) or ():
            total += len(getattr(tb, "thinking", "") or "") + len(getattr(tb, "signature", "") or "")
    return total


@dataclass(slots=True)
class ComposerDraft:
    draft: str
    files: dict
    images: dict
    cursor: tuple


@dataclass
class SessionState:
    """Logical session state survives eviction of its expensive QWidget page."""
    key: tuple
    archive_version: tuple
    runtime: object
    history_start: int
    scroll: int
    follow_bottom: bool
    draft: str
    files: dict
    images: dict
    usage: tuple
    flags: dict = field(default_factory=dict)
    skills: dict = field(default_factory=dict)
    expanded_rows: tuple = ()
    context_signature: tuple = ()
    context_used: int | None = None
    token_anchor: UsageAnchor = field(default_factory=UsageAnchor)
    cursor: tuple = (0, 0)
    checkpoint: tuple | None = None
    activity_disclosures: tuple = ()
    pending_messages: tuple = ()
    last_input: int | None = None
    telemetry: object = None


@dataclass
class SessionPage:
    key: tuple
    conversation: object
    transcript: object
    metadata: object
    archive_version: tuple
    history_version: tuple
    history_start: int
    scroll: int
    follow_bottom: bool
    theme: str
    cost: int
    draft: str
    files: dict
    images: dict
    usage: tuple
    last_input: int | None = None
    telemetry: object = None


class SessionPageCache:
    def __init__(self, *, max_pages=8, max_bytes=128 * 1024 * 1024):
        self.max_pages = max_pages
        self.max_bytes = max_bytes
        self.pages = OrderedDict()

    @staticmethod
    def dispose(page):
        transcript = page.transcript
        dispose_fn = getattr(transcript, "dispose_resources", None)
        if callable(dispose_fn):
            dispose_fn()
        else:
            transcript.hide()
            transcript.deleteLater()

    def take(self, project, session_id):
        page = self.pages.pop(session_key(project, session_id), None)
        if page is None:
            return None
        try:
            valid = (page.archive_version == archive_version(project, session_id)
                     and page.history_version == history_version(page.conversation))
        except (OSError, ValueError):
            valid = False
        if not valid:
            self.dispose(page)
            return None
        return page

    def put(self, page):
        old = self.pages.pop(page.key, None)
        if old is not None and old.transcript is not page.transcript:
            self.dispose(old)
        self.pages[page.key] = page
        release_fn = getattr(page.transcript, "release_idle_buffers", None)
        if callable(release_fn):
            release_fn()
        while (len(self.pages) > self.max_pages
               or sum(item.cost for item in self.pages.values()) > self.max_bytes):
            self.dispose(self.pages.popitem(last=False)[1])

    def clear(self):
        for page in self.pages.values():
            self.dispose(page)
        self.pages.clear()
