"""SSE 回合落库失败必须可见（审计 P2-1）。

回答已经显示在页面上，但历史没写进去时：日志要留 WARNING，
done 帧要带 persist_error，前端才能告诉用户刷新可能丢内容。
"""
import json
import logging

import yaml
from starlette.testclient import TestClient

from codepulse.agent.types import Event
from codepulse.conversation import Conversation
from codepulse.server import ServerState, create_app


def _make_state(tmp_path, *, service_builder) -> ServerState:
    proj = tmp_path / "demo_proj"
    proj.mkdir(exist_ok=True)
    cfg = tmp_path / "user-config.yaml"
    cfg.write_text(yaml.safe_dump({"providers": []}), encoding="utf-8")
    return ServerState(
        token="test-token-123",
        extra_projects=[proj],
        allowed_hosts={"testserver"},
        user_config_file=cfg,
        service_builder=service_builder,
    )


class FakeService:
    def __init__(self):
        self.conversation = Conversation()

    async def run_turn(self, _mode):
        yield Event(text="回答正文")
        yield Event(done=True, outcome="completed")

    def cancel(self):
        return True


def test_done_frame_and_warning_report_a_failed_history_save(tmp_path, monkeypatch, caplog):
    from codepulse.server import app as server_app

    def broken_writer(*_args, **_kwargs):
        raise OSError("磁盘已满")

    monkeypatch.setattr(server_app.sessions, "Writer", broken_writer)
    state = _make_state(tmp_path, service_builder=lambda *_a, **_k: (FakeService(), lambda: None))
    proj = str((tmp_path / "demo_proj").resolve())
    client = TestClient(create_app(state))
    auth = {"Authorization": "Bearer test-token-123"}
    sid = client.post("/api/sessions", json={"project": proj}, headers=auth).json()["session_id"]

    events = []
    with caplog.at_level(logging.WARNING):
        with client.stream(
            "POST",
            f"/api/sessions/{sid}/messages",
            json={"project": proj, "prompt": "hi"},
            headers=auth,
        ) as stream:
            assert stream.status_code == 200
            name = ""
            for line in stream.iter_lines():
                if line.startswith("event:"):
                    name = line[6:].strip()
                elif line.startswith("data:"):
                    events.append((name, json.loads(line[5:].strip())))

    done = [payload for name, payload in events if name == "done"]
    assert done and done[0]["persist_error"] == "保存会话历史失败"
    assert any("保存会话历史失败" in record.getMessage() for record in caplog.records)
