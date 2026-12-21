from __future__ import annotations

import base64
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from antares_agent import api as api_mod
from antares_agent import preflight
from antares_agent.config import Settings
from antares_agent.events import Event, EventType
from antares_agent.store import Store


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    workspace = tmp_path / "agent_work"
    workspace.mkdir()
    return Settings(
        workspace=workspace,
        db_path=tmp_path / "antares.db",
        profiles_dir=tmp_path / "profiles",
        # The real check needs bwrap; the API surface under test does not.
        require_sandbox=False,
    )


@pytest.fixture
def client(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    started: list[Any] = []

    class FakeRunner:
        """Enough of ThreadRunner for the HTTP layer."""

        def __init__(self, thread_id: str, event_log: Any) -> None:
            self.state = type(
                "S",
                (),
                {"session_id": "sess", "summary": "", "status": "idle", "permission_mode": "auto"},
            )()
            self.log = event_log
            self.thread_id = thread_id
            self.scratch = settings.workspace / ".agent"
            self.sent: list[str] = []
            self.caps: list[tuple[str, ...]] = []
            self.busy = False
            self.mode: str | None = None
            self.interrupts = 0
            self.translator = type("T", (), {"background_tasks": set()})()

        async def send(self, text: str, capabilities: Any = ()) -> int | None:
            self.sent.append(text)
            self.caps.append(tuple(capabilities))
            return None

        async def interrupt(self) -> None:
            self.interrupts += 1

        async def set_permission_mode(self, mode: str) -> None:
            self.mode = mode

        async def set_model(self, model: str, effort: str | None = None) -> None:
            if self.busy:
                raise ValueError("会话正在执行")
            self.state.effort = effort
            self.persist_model(model, effort)

        async def set_effort(self, effort):
            if self.busy:
                raise ValueError("会话正在执行")
            self.state.effort = effort
            self.persist_model(None, effort)

        async def close(self) -> None: ...

    async def fake_runner(self: Any, thread_id: str) -> Any:
        existing = self._live.get(thread_id)
        if existing is not None:
            return existing
        if self.store.get_thread(thread_id) is None:
            from antares_agent.manager import UnknownThread

            raise UnknownThread(thread_id)
        from antares_agent.eventlog import EventLog

        event_log = self._logs.get(thread_id) or EventLog(
            thread_id, capacity=64, sink=self.store.append_event
        )
        event_log._next_id = self.store.last_event_id(thread_id) + 1
        self._logs[thread_id] = event_log
        runner = FakeRunner(thread_id, event_log)
        runner.state.effort = self.store.get_thread(thread_id).effort
        runner.persist_model = lambda model, effort: self.store.touch(
            thread_id, model=model, effort=effort
        )
        self._live[thread_id] = runner
        started.append(runner)
        return runner

    monkeypatch.setattr("antares_agent.manager.ThreadManager.runner", fake_runner)
    monkeypatch.setattr(preflight, "run", lambda s: preflight.PreflightReport(ok=True))
    monkeypatch.setattr(api_mod.preflight, "run", lambda s: preflight.PreflightReport(ok=True))

    with TestClient(api_mod.create_app(settings)) as c:
        c.started = started  # type: ignore[attr-defined]
        yield c


def new_thread(client: TestClient, profile: str | None = None) -> str:
    response = client.post("/v1/threads", json={"profile": profile})
    assert response.status_code == 201, response.text
    return response.json()["thread_id"]


# --- discovery -----------------------------------------------------------


def test_health_lists_profiles(client: TestClient) -> None:
    body = client.get("/v1/health").json()
    assert body["status"] == "ok"
    assert "auto" in body["profiles"] and "plan" in body["profiles"]


def test_fixed_profiles(client: TestClient, settings: Settings) -> None:
    assert not settings.profiles_dir.exists()
    assert {p["name"] for p in client.get("/v1/profiles").json()["profiles"]} == {"auto", "plan"}


def test_unknown_profile_is_rejected(client: TestClient) -> None:
    assert client.post("/v1/threads", json={"profile": "nope"}).status_code == 400


def test_workspace_skills(client: TestClient, settings: Settings) -> None:
    root = settings.workspace
    content = '---\nname: "shared"\ndescription: Shared skill\n---\n'
    for directory in (root, root / "repo"):
        skill = directory / ".agents/skills/one/SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text(content)
    (root / "workspace.toml").write_text('[[repo]]\npath = "repo"\n')
    assert client.post("/v1/threads", json={}).status_code == 201
    other = root / ".agents/skills/two/SKILL.md"
    other.parent.mkdir()
    other.write_text(content)
    assert client.post("/v1/threads", json={}).status_code == 400
    other.unlink()
    outside = root.parent / "external-skill"
    outside.write_text(content)
    other.symlink_to(outside)
    response = client.post("/v1/threads", json={})
    assert response.status_code == 400 and "超出工作区" in response.json()["detail"]


def test_model_selection(client: TestClient, settings: Settings, monkeypatch) -> None:
    from antares_agent.runtime import ModelsUnavailable

    models = [
        {
            "id": "model-a",
            "name": "A",
            "is_default": True,
            "default_effort": "medium",
            "supported_efforts": ["low", "medium", "high"],
        },
        {
            "id": "model-b",
            "name": "B",
            "is_default": False,
            "default_effort": "high",
            "supported_efforts": ["medium", "high", "ultra"],
        },
    ]
    catalog = AsyncMock(return_value=models)
    monkeypatch.setattr(client.app.state.manager.runtime, "models", catalog)
    assert client.get("/v1/models").json() == {"models": models}
    response = client.post("/v1/threads", json={"model": "model-b"})
    assert response.status_code == 201
    thread = response.json()["thread_id"]
    assert response.json()["model"] == "model-b"
    assert client.post("/v1/threads", json={"model": "typo"}).status_code == 400
    assert client.post("/v1/threads", json={"model": ""}).status_code == 422
    endpoint = f"/v1/threads/{thread}/model"
    assert client.post(endpoint, json={"model": "typo"}).status_code == 400
    assert client.post(endpoint, json={"model": None}).json()["model"] == "model-a"
    client.started[-1].busy = True
    assert client.post(endpoint, json={"model": "model-b"}).status_code == 409
    assert client.get(f"/v1/threads/{thread}").json()["model"] == "model-a"
    reopened = Store(settings.db_path)
    assert reopened.get_thread(thread).model == "model-a"
    reopened.close()
    catalog.side_effect = ModelsUnavailable("模型列表暂不可用")
    assert client.get("/v1/models").status_code == 503
    assert client.post("/v1/threads", json={"model": "model-b"}).status_code == 503


# --- threads -------------------------------------------------------------


def test_thread_lifecycle(client: TestClient) -> None:
    thread_id = new_thread(client)

    assert client.get(f"/v1/threads/{thread_id}").status_code == 200
    assert any(t["thread_id"] == thread_id for t in client.get("/v1/threads").json()["threads"])

    assert client.delete(f"/v1/threads/{thread_id}").status_code == 200
    assert client.get(f"/v1/threads/{thread_id}").status_code == 404


def test_deleted_threads_stay_deleted(client: TestClient, settings: Settings) -> None:
    # Soft delete: the row survives so a stale id keeps 404-ing after restart.
    thread_id = new_thread(client)
    client.delete(f"/v1/threads/{thread_id}")

    store = Store(settings.db_path)
    try:
        assert store.get_thread(thread_id) is None
    finally:
        store.close()


def test_unknown_thread_is_404_everywhere(client: TestClient) -> None:
    for call in (
        lambda: client.get("/v1/threads/thr_missing"),
        lambda: client.post("/v1/threads/thr_missing/messages", json={"text": "hi"}),
        lambda: client.delete("/v1/threads/thr_missing"),
        lambda: client.get("/v1/threads/thr_missing/events"),
    ):
        assert call().status_code == 404


# --- messages and control ------------------------------------------------


def test_post_message_returns_immediately(client: TestClient) -> None:
    thread_id = new_thread(client)
    response = client.post(f"/v1/threads/{thread_id}/messages", json={"text": "改一下登录页"})

    assert response.status_code == 202
    assert client.started[-1].sent == ["改一下登录页"]  # type: ignore[attr-defined]


def test_empty_message_is_rejected(client: TestClient) -> None:
    thread_id = new_thread(client)
    assert client.post(f"/v1/threads/{thread_id}/messages", json={"text": ""}).status_code == 422


# --- attachments ---------------------------------------------------------

PNG = base64.b64encode(b"\x89PNG\r\n\x1a\n rest of a png").decode()


def test_an_attachment_lands_in_the_workspace_and_is_named_in_the_prompt(
    client: TestClient, settings: Settings
) -> None:
    thread_id = new_thread(client)
    response = client.post(
        f"/v1/threads/{thread_id}/messages",
        json={
            "text": "这张图哪里不对",
            "attachments": [{"name": "screen.png", "mime": "image/png", "data_b64": PNG}],
        },
    )
    assert response.status_code == 202

    inbox = settings.workspace / ".agent" / "inbox" / thread_id
    written = list(inbox.iterdir())
    assert len(written) == 1
    assert written[0].suffix == ".png"  # from the mime type, not the sender's name
    assert written[0].read_bytes() == base64.b64decode(PNG)

    prompt = client.started[-1].sent[0]  # type: ignore[attr-defined]
    # Caption first: it is what becomes the thread's summary.
    assert prompt[1] == {"type": "localImage", "path": str(written[0])}
    prompt = prompt[0]["text"]
    assert prompt.startswith("这张图哪里不对\n")
    assert str(written[0]) in prompt
    assert "screen.png" in prompt


def test_a_caption_is_optional(client: TestClient) -> None:
    thread_id = new_thread(client)
    response = client.post(
        f"/v1/threads/{thread_id}/messages",
        json={"attachments": [{"name": "a.png", "mime": "image/png", "data_b64": PNG}]},
    )
    assert response.status_code == 202
    assert client.started[-1].sent[0][0]["text"].startswith("[用户发来图片")  # type: ignore[attr-defined]


def test_the_senders_name_cannot_choose_the_path(client: TestClient, settings: Settings) -> None:
    thread_id = new_thread(client)
    client.post(
        f"/v1/threads/{thread_id}/messages",
        json={
            "text": "hi",
            "attachments": [
                {"name": "../../../../etc/evil.png", "mime": "image/png", "data_b64": PNG}
            ],
        },
    )
    inbox = settings.workspace / ".agent" / "inbox" / thread_id
    assert [p.parent for p in inbox.iterdir()] == [inbox]
    assert not (settings.workspace.parent / "evil.png").exists()


def test_undecodable_base64_is_a_422_not_a_500(client: TestClient) -> None:
    thread_id = new_thread(client)
    response = client.post(
        f"/v1/threads/{thread_id}/messages",
        json={"text": "hi", "attachments": [{"mime": "image/png", "data_b64": "not base64!!"}]},
    )
    assert response.status_code == 422


def test_mode_switch(client: TestClient) -> None:
    thread_id = new_thread(client)
    assert client.post(f"/v1/threads/{thread_id}/mode", json={"mode": "auto"}).status_code == 200
    assert client.started[-1].mode == "auto"  # type: ignore[attr-defined]
    assert client.post(f"/v1/threads/{thread_id}/mode", json={"mode": "bogus"}).status_code == 422


def test_approval_endpoint_removed(client: TestClient) -> None:
    thread_id = new_thread(client)
    response = client.post(
        f"/v1/threads/{thread_id}/approve",
        json={"approval_id": "apr_x", "decision": "allow"},
    )
    assert response.status_code == 404


# --- SSE -----------------------------------------------------------------


def parse_sse(body: str) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    event_type: str | None = None
    for line in body.splitlines():
        if line.startswith("event:"):
            event_type = line.split(":", 1)[1].strip()
        elif line.startswith("data:"):
            frames.append(
                {"type": event_type, "payload": json.loads(line.split(":", 1)[1].strip())}
            )
    return frames


def seed(client: TestClient, count: int = 3) -> tuple[str, Any]:
    """A thread with `count` text events, and a log closed so the stream ends.

    Live follow is covered in test_eventlog.py; here the point is what the
    endpoint hands back for a given `?after=`, and an open stream would just
    hang the test waiting for a next event that never comes.
    """
    thread_id = new_thread(client)
    client.post(f"/v1/threads/{thread_id}/messages", json={"text": "hi"})
    runner = client.started[-1]  # type: ignore[attr-defined]
    for i in range(count):
        runner.log.publish(
            Event(type=EventType.TEXT, thread_id=thread_id, data={"content": f"m{i}"})
        )
    return thread_id, runner


def test_events_replay_from_after(client: TestClient) -> None:
    thread_id, runner = seed(client)
    runner.log.close()

    frames = parse_sse(client.get(f"/v1/threads/{thread_id}/events?after=1").text)

    assert [f["payload"]["content"] for f in frames] == ["m1", "m2"]
    assert frames[0]["type"] == "text"
    assert frames[0]["payload"]["id"] == "evt_000002"
    assert frames[0]["payload"]["agent"]["id"] == "root"


def test_replay_falls_back_to_sqlite_when_the_buffer_has_rolled(client: TestClient) -> None:
    # The ring buffer is bounded; anything older has to come from disk, or a
    # client silently loses events it explicitly asked for -- which is how an
    # approval.required goes missing and a thread waits forever.
    thread_id, runner = seed(client)
    runner.log._buffer.clear()
    runner.log.close()

    frames = parse_sse(client.get(f"/v1/threads/{thread_id}/events?after=0").text)

    assert [f["payload"]["content"] for f in frames] == ["m0", "m1", "m2"]


def test_no_after_starts_from_now(client: TestClient) -> None:
    thread_id, runner = seed(client)
    runner.log.close()

    frames = parse_sse(client.get(f"/v1/threads/{thread_id}/events").text)

    assert frames == []


def test_replay_endpoint_does_not_wake_the_thread(client: TestClient) -> None:
    # D13: the streaming endpoint revives the thread by subscribing, at ~123MB
    # a piece (V4). Catching up on missed history must not pay that -- the
    # relay does exactly this for every thread the bot had open when it
    # restarted.
    thread_id, _ = seed(client)
    client.app.state.manager._live.clear()  # type: ignore[attr-defined]
    before = len(client.started)  # type: ignore[attr-defined]

    body = client.get(f"/v1/threads/{thread_id}/events/replay?after=1").json()

    assert [e["payload"]["content"] for e in body["events"]] == ["m1", "m2"]
    assert body["last_event_id"] == 3
    assert body["status"] == "idle"
    assert len(client.started) == before  # type: ignore[attr-defined]


def test_startup_recovers_busy(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    # End to end for the recovery pass: the correction has to be readable
    # through `/events/replay`, which is the only endpoint the bot uses after a
    # restart -- writing it anywhere the client does not look would be no fix.
    store = Store(settings.db_path)
    store.create_thread("thr_x", "auto")
    for n, (type_, data) in enumerate(
        [
            (EventType.TEXT, {"content": "处理中"}),
            (EventType.THREAD_STATUS, {"status": "busy"}),
        ],
        start=1,
    ):
        store.append_event(Event(type=type_, thread_id="thr_x", data=data).with_id(n))
    store.close()

    monkeypatch.setattr(api_mod.preflight, "run", lambda s: preflight.PreflightReport(ok=True))
    with TestClient(api_mod.create_app(settings)) as fresh:
        body = fresh.get("/v1/threads/thr_x/events/replay?after=2").json()

    assert [e["type"] for e in body["events"]] == ["error", "thread.status"]
    assert body["events"][0]["payload"]["code"] == "interrupted"
    assert body["events"][1]["payload"]["status"] == "idle"


def test_event_ids_continue_across_a_restart(settings: Settings) -> None:
    store = Store(settings.db_path)
    try:
        store.create_thread("thr_x", "auto")
        store.append_event(
            Event(type=EventType.TEXT, thread_id="thr_x", data={"content": "a"}).with_id(7)
        )
        assert store.last_event_id("thr_x") == 7
    finally:
        store.close()


def test_file_references(client: TestClient, settings: Settings) -> None:
    import hashlib

    thread_id = new_thread(client)
    data = b"file contents"
    item = {
        "artifact_id": "a" * 32,
        "name": "../../report.txt",
        "mime": "text/plain",
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }
    route = f"/v1/threads/{thread_id}/attachments/{item['artifact_id']}"
    params = {k: v for k, v in item.items() if k != "artifact_id"}
    assert client.put(route, params=params, content=data).status_code == 200
    assert client.put(route, params=params, content=data).status_code == 200
    assert client.put(route, params=params, content=b"x" * len(data)).status_code == 422
    body = {"text": "inspect", "attachments": [item], "request_id": "b" * 32}
    response = client.post(f"/v1/threads/{thread_id}/messages", json=body)
    assert response.status_code == 202
    assert client.post(f"/v1/threads/{thread_id}/messages", json=body).json() == response.json()
    assert len(client.started[-1].sent) == 1
    inbox = settings.workspace / ".agent" / "inbox" / thread_id
    assert [p.read_bytes() for p in inbox.iterdir()] == [data]
    other = new_thread(client)
    assert (
        client.post(f"/v1/threads/{other}/messages", json={"attachments": [item]}).status_code
        == 422
    )
    body["text"] = "changed"
    assert client.post(f"/v1/threads/{thread_id}/messages", json=body).status_code == 409


def test_uncertain_requests(client: TestClient) -> None:
    import hashlib

    from antares_agent.api import NewMessage

    thread_id = new_thread(client)
    body = NewMessage(text="run", request_id="c" * 32)
    fingerprint = hashlib.sha256(body.model_dump_json().encode()).hexdigest()
    client.app.state.store.begin_request(body.request_id, thread_id, fingerprint)
    response = client.post(f"/v1/threads/{thread_id}/messages", json=body.model_dump())
    assert response.status_code == 409
    assert not client.started


def test_chat_isolation(client):
    ids = {}
    for chat in ("7", "8"):
        response = client.post("/v1/threads", json={"chat_id": chat})
        assert response.status_code == 201
        ids[chat] = response.json()["thread_id"]
    legacy = new_thread(client)
    listed = client.get("/v1/threads", params={"chat_id": "7"}).json()["threads"]
    assert [row["thread_id"] for row in listed] == [ids["7"]]
    assert listed[0]["chat_id"] == "7"
    for thread in (ids["8"], legacy):
        for method, suffix, body in (
            ("GET", "", None),
            ("GET", "/events", None),
            ("GET", "/events/replay", None),
            ("DELETE", "", None),
            ("POST", "/messages", {"text": "secret"}),
            ("POST", "/interrupt", {}),
            ("POST", "/mode", {"mode": "plan"}),
            ("POST", "/model", {"model": None}),
            ("PUT", "/attachments/" + "a" * 32, {}),
        ):
            response = client.request(
                method, f"/v1/threads/{thread}{suffix}", params={"chat_id": "7"}, json=body
            )
            assert response.status_code == 404
            assert "summary" not in response.json()
    assert client.get(f"/v1/threads/{ids['7']}").status_code == 404
    assert client.get(f"/v1/threads/{ids['7']}", params={"chat_id": "7"}).status_code == 200
    assert (
        client.post(
            f"/v1/threads/{ids['7']}/messages", params={"chat_id": "7"}, json={"text": "own"}
        ).status_code
        == 202
    )
    store = Store(client.app.state.settings.db_path)
    assert store.get_thread(ids["7"]).chat_id == "7"
    store.close()


def test_effort_and_prompt(client, settings, monkeypatch):
    catalog = [
        {
            "id": "a",
            "is_default": True,
            "default_effort": "medium",
            "supported_efforts": ["low", "medium"],
        },
        {
            "id": "b",
            "is_default": False,
            "default_effort": "high",
            "supported_efforts": ["high", "ultra"],
        },
    ]
    mgr = client.app.state.manager
    monkeypatch.setattr(mgr.runtime, "models", AsyncMock(return_value=catalog))
    assert client.post("/v1/chats/-7/prompt", json={"text": "偏好甲\n多行"}).status_code == 200
    thread = client.post(
        "/v1/threads", json={"chat_id": "-7", "profile": "plan", "effort": "low"}
    ).json()
    tid = thread["thread_id"]
    assert (thread["permission_mode"], thread["model"], thread["effort"]) == ("plan", "a", "low")
    assert mgr.store.get_thread(tid).prompt == "偏好甲\n多行"
    path = f"/v1/threads/{tid}"
    assert (
        client.post(
            path + "/effort", params={"chat_id": "8"}, json={"effort": "medium"}
        ).status_code
        == 404
    )
    params = {"chat_id": "-7"}
    assert client.post(path + "/effort", params=params, json={"effort": "ultra"}).status_code == 400
    assert (
        client.post(path + "/effort", params=params, json={"effort": None}).json()["effort"] is None
    )
    assert client.post(path + "/effort", params=params, json={"effort": "low"}).status_code == 200
    client.started[-1].busy = True
    assert client.post(path + "/effort", params=params, json={"effort": None}).status_code == 409
    assert mgr.store.get_thread(tid).effort == "low"
    client.started[-1].busy = False
    changed = client.post(path + "/model", params=params, json={"model": "b"}).json()
    assert changed["effort"] is None and changed["effort_reset"]
    assert client.post(path + "/effort", params=params, json={"effort": "ultra"}).status_code == 200
    assert (
        client.post(path + "/model", params=params, json={"model": "b"}).json()["effort"] == "ultra"
    )
    assert client.post(path + "/effort", params=params, json={"effort": None}).status_code == 200
    assert client.post("/v1/chats/-7/prompt", json={"text": "偏好乙"}).status_code == 200
    assert mgr.store.get_thread(tid).prompt == "偏好甲\n多行"
    other = client.post("/v1/threads", json={"chat_id": "8"}).json()["thread_id"]
    assert mgr.store.get_thread(other).prompt == ""
    next_thread = client.post(
        "/v1/threads", json={"chat_id": "-7", "model": "b", "effort": "low"}
    ).json()
    assert next_thread["effort_reset"] and next_thread["effort"] is None
    assert mgr.store.get_thread(next_thread["thread_id"]).prompt == "偏好乙"
    assert client.post("/v1/chats/-7/prompt", json={"text": ""}).status_code == 200
    cleared = client.post("/v1/threads", json={"chat_id": "-7"}).json()["thread_id"]
    assert mgr.store.get_thread(cleared).prompt == ""
    assert client.get("/v1/chats/8/prompt").json()["text"] == ""
    for text in (" ", "x" * 4001, "bad\x00text", 7):
        assert client.post("/v1/chats/-7/prompt", json={"text": text}).status_code == 422
    assert client.post("/v1/chats/not-chat/prompt", json={"text": "x"}).status_code == 422
    reopened = Store(settings.db_path)
    assert reopened.get_thread(tid).effort is None
    assert reopened.get_thread(tid).prompt == "偏好甲\n多行"
    reopened.close()


def test_reports_and_capabilities(client: TestClient, settings: Settings) -> None:
    thread_id = new_thread(client)
    res = client.post(
        f"/v1/threads/{thread_id}/messages",
        json={"text": "检查邮箱", "capabilities": ["mail"]},
    )
    assert res.status_code == 202
    assert client.started[-1].caps == [("mail",)]
    assert (
        client.post(
            f"/v1/threads/{thread_id}/messages",
            json={"text": "bad", "capabilities": ["shell"]},
        ).status_code
        == 422
    )

    created = client.post(
        "/v1/reports",
        json={"topic": "mail_scan", "title": "每日邮件扫描", "text": "请扫描这封邮件"},
    )
    assert created.status_code == 202
    report = created.json()
    report_id = report["report_id"]
    report_thread = report["thread_id"]
    assert report["state"] == "running"
    assert client.post(f"/v1/reports/{report_id}/ack").status_code == 404
    assert client.get(f"/v1/reports/{report_id}").json()["thread_id"] == report_thread
    assert all(t["thread_id"] != report_thread for t in client.get("/v1/threads").json()["threads"])
    assert (
        client.post(f"/v1/threads/{report_thread}/messages", json={"text": "追问"}).status_code
        == 409
    )

    store = client.app.state.store
    store.finish_report(report_id, "ok", "发现 1 封钓鱼邮件", "")
    pending = client.get("/v1/reports/pending").json()["reports"]
    assert len(pending) == 1 and pending[0]["report_id"] == report_id
    assert pending[0]["text"] == "发现 1 封钓鱼邮件"
    assert client.post(f"/v1/reports/{report_id}/ack").status_code == 200
    assert client.get("/v1/reports/pending").json()["reports"] == []
    assert client.post("/v1/reports/rep_missing/ack").status_code == 404


def test_startup_recovers_running_reports(settings: Settings, monkeypatch: pytest.MonkeyPatch):
    store = Store(settings.db_path)
    store.create_thread("thr_rep", "readonly", None, "", interactive=False)
    store.create_report("rep_1", "thr_rep", "mail_scan", "每日邮件扫描")
    store.close()
    monkeypatch.setattr(api_mod.preflight, "run", lambda s: preflight.PreflightReport(ok=True))
    with TestClient(api_mod.create_app(settings)) as fresh:
        pending = fresh.get("/v1/reports/pending").json()["reports"]
    assert len(pending) == 1
    assert pending[0]["report_id"] == "rep_1"
    assert pending[0]["status"] == "error"
    assert "重启" in pending[0]["error"]
