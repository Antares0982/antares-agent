from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest

from antares_agent import relay as relay_mod
from antares_agent.relay import Relay, RelayError


def sse(frames: list[tuple[str, dict[str, Any]]]) -> bytes:
    """Serialise like sse-starlette does, keepalive comment included."""
    out = [": ping\n\n"]
    for type_, payload in frames:
        out.append(
            f"event: {type_}\r\nid: {payload['id']}\r\n"
            f"data: {json.dumps(payload, ensure_ascii=False)}\r\n\r\n"
        )
    return "".join(out).encode()


def event(event_id: int, type_: str, **data: Any) -> tuple[str, dict[str, Any]]:
    return type_, {"id": f"evt_{event_id:06d}", "thread_id": "thr_x", **data}


class FakeRelay(Relay):
    """Captures what would have gone onto the bus."""

    def __init__(self, http: httpx.AsyncClient) -> None:
        super().__init__(http)
        self.published: list[tuple[str, dict[str, Any]]] = []

    async def _publish(self, type_: str, payload: dict[str, Any]) -> None:
        self.published.append((type_, payload))


def relay_over(handler: Any) -> FakeRelay:
    transport = httpx.MockTransport(handler)
    return FakeRelay(httpx.AsyncClient(transport=transport, base_url="http://agent"))


# --- startup -------------------------------------------------------------


async def test_online_waits_for_the_agent_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    # Measured on the Pi: the relay's broker connection was up a second
    # before uvicorn bound the socket, and the bot's four `resume` commands
    # all came back as ConnectError.
    attempts: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        if len(attempts) < 3:
            raise httpx.ConnectError("[Errno 2] No such file or directory")
        return httpx.Response(200, json={"status": "ok"})

    monkeypatch.setattr(asyncio, "sleep", _no_wait)
    await relay_over(handler)._await_api()
    assert len(attempts) == 3


async def test_waiting_for_the_agent_gives_up_eventually(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Rather than blocking forever: systemd restarts us, and a process that
    # never reports its own failure is one nobody can see is stuck.
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("[Errno 2] No such file or directory")

    monkeypatch.setattr(asyncio, "sleep", _no_wait)
    monkeypatch.setattr(relay_mod, "API_WAIT_S", 0.0)
    with pytest.raises(httpx.ConnectError):
        await relay_over(handler)._await_api()


async def _no_wait(_seconds: float) -> None:
    return None


@pytest.mark.parametrize(
    ("op", "extra", "background"),
    [
        ("resume", {"background": True}, True),
        ("resume", {}, False),
        ("resume", {"background": False}, False),
        ("resume", {"background": 1}, False),
        ("resume", {"background": "true"}, False),
        ("switch", {"background": True}, False),
        ("message", {"background": True}, False),
    ],
)
async def test_failure_context(op, extra, background) -> None:
    relay = relay_over(lambda r: httpx.Response(404, json={"detail": "会话不存在或无权访问"}))
    cmd = {"op": op, "thread_id": "expired", "chat_id": "7", **extra}
    message = MagicMock()
    message.body = json.dumps(cmd).encode()
    try:
        await relay._on_command(message)
        assert relay.published == [
            (
                relay_mod.CMD_FAILED,
                {
                    "op": op,
                    "thread_id": "expired",
                    "chat_id": "7",
                    "status": 404,
                    "detail": "HTTP 404: 会话不存在或无权访问",
                    **({"background": True} if background else {}),
                },
            )
        ]
        message.process.assert_called_once_with(requeue=True)
    finally:
        await relay._http.aclose()


# --- following -----------------------------------------------------------


@pytest.mark.parametrize("after", [None, 0])
async def test_first_turn_replay(after) -> None:
    frames = [
        event(1, "thread.status", status="busy"),
        event(2, "text", content="hi"),
        event(3, "thread.status", status="idle"),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(202, json={"status": "accepted"})
        if request.url.path.endswith("/events"):
            replay = request.url.params.get("after") == "0"
            return httpx.Response(200, content=sse(frames if replay else frames[-1:]))
        return httpx.Response(200, json={"status": "busy", "last_event_id": 1})

    relay = relay_over(handler)
    await relay._dispatch(
        {"op": "message", "chat_id": "7", "thread_id": "thr_x", "text": "hi", "after": after}
    )
    await relay._followers["thr_x"]
    assert relay.published == frames


async def test_follow_stops_at_idle_and_forwards_everything() -> None:
    frames = [
        event(2, "thread.status", status="busy"),
        event(3, "text", content="hi"),
        event(4, "thread.status", status="idle"),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/events"):
            assert request.url.params["after"] == "1"
            return httpx.Response(200, content=sse(frames))
        return httpx.Response(200, json={"status": "idle", "last_event_id": 4})

    relay = relay_over(handler)
    await relay._follow_until_idle("thr_x", after=1)

    assert [t for t, _ in relay.published] == ["thread.status", "text", "thread.status"]
    assert relay.published[1][1]["content"] == "hi"


@pytest.mark.parametrize("after", [1, 3])
@pytest.mark.parametrize("mode", ["plan", "auto"])
@pytest.mark.parametrize("status, last_id", [("busy", 6), ("idle", 8)])
async def test_mode_idle_replay(after, mode, status, last_id) -> None:
    frames = [
        event(2, "thread.status", status="busy"),
        event(3, "thread.status", status="idle"),
        event(4, "thread.status", status="idle", permission_mode=mode),
        event(5, "thread.status", status="busy"),
        event(6, "text", content="working"),
        event(7, "turn.done"),
        event(8, "thread.status", status="idle"),
        event(9, "text", content="never reached"),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/events"):
            return httpx.Response(
                200, content=sse([frame for frame in frames if int(frame[1]["id"][4:]) > after])
            )
        return httpx.Response(200, json={"status": status, "last_event_id": last_id})

    relay = relay_over(handler)
    await relay._follow_until_idle("thr_x", after=after)

    assert relay.published == frames[after - 1 : -1]


@pytest.mark.parametrize("status, last_id", [("busy", 8), ("idle", 9)])
async def test_resume_without_busy(status, last_id) -> None:
    frames = [event(9, "thread.status", status="idle")]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/events"):
            return httpx.Response(200, content=sse(frames))
        return httpx.Response(200, json={"status": status, "last_event_id": last_id})

    relay = relay_over(handler)
    await relay._follow_until_idle("thr_x", after=8)

    assert relay.published == frames


async def test_idle_snapshot_tail() -> None:
    frames = [
        event(9, "thread.status", status="idle"),
        event(10, "error", code="interrupted"),
        event(11, "text", content="never reached"),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/events"):
            return httpx.Response(200, content=sse(frames))
        return httpx.Response(200, json={"status": "idle", "last_event_id": 10})

    relay = relay_over(handler)
    await relay._follow_until_idle("thr_x", after=8)

    assert relay.published == frames[:2]


async def test_a_failed_publish_is_retried_from_the_event_that_failed() -> None:
    """The cursor may only pass an event the broker has acknowledged.

    Publishes are confirmed, so a failure is known rather than silent -- but
    only if the cursor lags it. Advancing first would make the reconnect ask
    for events *after* the one that was lost, and it would never be sent.
    """
    attempts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/events"):
            attempts.append(request.url.params.get("after", ""))
            return httpx.Response(
                200,
                content=sse(
                    [
                        event(2, "thread.status", status="busy"),
                        event(3, "text", content="lost"),
                        event(4, "thread.status", status="idle"),
                    ]
                ),
            )
        return httpx.Response(200, json={"status": "idle", "last_event_id": 4})

    relay = relay_over(handler)
    failed: list[str] = []
    original = relay._publish

    async def flaky(type_: str, payload: dict[str, Any]) -> None:
        if payload.get("content") == "lost" and not failed:
            failed.append(type_)
            raise RuntimeError("broker went away")
        await original(type_, payload)

    relay._publish = flaky  # type: ignore[method-assign]
    relay._retry_delay = 0  # type: ignore[attr-defined]
    await relay._follow_until_idle("thr_x", after=1)

    # Second attempt resumes at 2 -- the last confirmed event -- not at 3.
    assert attempts == ["1", "2"]
    assert [p.get("content") for _, p in relay.published] == [None, None, "lost", None]


async def test_one_follower_per_thread() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/events"):
            return httpx.Response(200, content=sse([event(2, "thread.status", status="idle")]))
        return httpx.Response(200, json={"status": "busy", "last_event_id": 1})

    relay = relay_over(handler)
    relay._follow("thr_x", 1)
    first = relay._followers["thr_x"]
    relay._follow("thr_x", 1)
    assert relay._followers["thr_x"] is first
    await first


# --- commands ------------------------------------------------------------


async def test_resume_replays_from_sqlite_without_following_an_idle_thread() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(
            200,
            json={
                "events": [{"type": "text", "payload": {"id": "evt_000002", "content": "m"}}],
                "last_event_id": 2,
                "status": "idle",
            },
        )

    relay = relay_over(handler)
    await relay._dispatch({"op": "resume", "chat_id": "7", "thread_id": "thr_x", "after": 1})

    assert relay.published == [("text", {"id": "evt_000002", "content": "m"})]
    assert calls == ["/v1/threads/thr_x/events/replay"]  # never opened the stream
    assert relay._followers == {}


async def test_approval_op_removed() -> None:
    relay = relay_over(lambda request: httpx.Response(200))
    with pytest.raises(ValueError, match="unknown op"):
        await relay._dispatch({"op": "approve", "chat_id": "7", "thread_id": "thr_x"})


async def test_message_posts_then_follows() -> None:
    posted: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            posted.append(json.loads(request.content))
            return httpx.Response(202, json={"status": "accepted", "position": None})
        if request.url.path.endswith("/events"):
            return httpx.Response(200, content=sse([event(3, "thread.status", status="idle")]))
        return httpx.Response(200, json={"status": "busy", "last_event_id": 2})

    relay = relay_over(handler)
    await relay._dispatch(
        {"op": "message", "chat_id": "7", "thread_id": "thr_x", "text": "go", "after": 2}
    )
    await relay._followers["thr_x"]

    assert posted == [{"text": "go", "attachments": []}]
    assert relay.published == [
        ("thread.status", {"id": "evt_000003", "thread_id": "thr_x", "status": "idle"})
    ]


async def test_switch_reads_the_thread_before_binding_the_chat_to_it() -> None:
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(
            200,
            json={
                "thread_id": "thr_b",
                "chat_id": "7",
                "profile": "plan",
                "summary": "重构索引",
                "status": "idle",
                "last_event_id": 42,
            },
        )

    relay = relay_over(handler)
    await relay._dispatch({"op": "switch", "thread_id": "thr_b", "chat_id": "7"})

    assert paths == ["/v1/threads/thr_b"]
    type_, payload = relay.published[0]
    assert type_ == "relay.thread_bound"
    assert payload["chat_id"] == "7" and payload["last_event_id"] == 42


async def test_switching_to_a_thread_that_does_not_exist_fails_loudly() -> None:
    # Otherwise the chat binds to a typo and every later command fails one at
    # a time, with nothing pointing at the cause.
    relay = relay_over(lambda r: httpx.Response(404, json={"detail": "unknown thread"}))
    with pytest.raises(RelayError) as caught:
        await relay._dispatch({"op": "switch", "thread_id": "thr_typo", "chat_id": "7"})
    assert caught.value.status == 404
    assert relay.published == []


async def test_new_thread_and_switch_publish_the_same_envelope() -> None:
    # One envelope, because the bot does the same thing either way. A second
    # name would be a second code path to keep in step.
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(201, json={"chat_id": "7", "thread_id": "thr_a", "profile": "auto"})

    relay = relay_over(handler)
    await relay._dispatch({"op": "new_thread", "chat_id": "7"})
    assert relay.published[0][0] == "relay.thread_bound"
    assert relay.published[0][1]["thread_id"] == "thr_a"


async def test_model_commands() -> None:
    calls = []

    def handler(request):
        body = json.loads(request.content) if request.content else None
        calls.append((request.method, request.url.path, body))
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"models": [{"id": "model-a", "is_default": True}]})
        return httpx.Response(200, json={"chat_id": "7", "thread_id": "thr_a", "model": "model-a"})

    relay = relay_over(handler)
    await relay._dispatch({"op": "new_thread", "chat_id": "7", "model": "model-a"})
    assert calls[0] == ("POST", "/v1/threads", {"chat_id": "7", "model": "model-a"})
    await relay._dispatch(
        {"op": "models", "chat_id": "7", "thread_id": "thr_a", "select": "default"}
    )
    assert calls[-1] == ("POST", "/v1/threads/thr_a/model", {"model": None})
    kind, payload = relay.published[-1]
    assert kind == "relay.models"
    assert payload["current"]["model"] == "model-a"
    assert payload["select"] == "default"
    await relay._dispatch({"op": "models", "chat_id": "7"})
    assert relay.published[-1][1]["current"] is None
    assert "select" not in relay.published[-1][1]


async def test_list_passes_the_threads_through_untouched() -> None:
    threads = [
        {"thread_id": "thr_a", "summary": "a", "status": "idle"},
        {"thread_id": "thr_b", "summary": "b", "status": "busy"},
    ]
    relay = relay_over(lambda r: httpx.Response(200, json={"threads": threads}))
    await relay._dispatch({"op": "list", "chat_id": "7"})

    assert relay.published == [("relay.thread_list", {"chat_id": "7", "threads": threads})]


async def test_unknown_op_is_reported_not_swallowed() -> None:
    relay = relay_over(lambda r: httpx.Response(200, json={}))
    with pytest.raises(ValueError, match="unknown op"):
        await relay._dispatch({"op": "teleport", "chat_id": "7", "thread_id": "thr_x"})


# --- connection parameters -----------------------------------------------


def test_vhost_is_passed_through_but_the_default_is_left_implicit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `/` is aio_pika's own default, so sending it explicitly would only be a
    # second place for it to be wrong. Anything else has to reach the broker:
    # the wrong vhost is an ACCESS_REFUSED that reads exactly like bad
    # credentials.
    from antares_agent.relay import _amqp_kwargs

    monkeypatch.setenv("RMQ_VHOST", "/")
    assert "virtualhost" not in _amqp_kwargs()

    monkeypatch.setenv("RMQ_VHOST", "hermes")
    assert _amqp_kwargs()["virtualhost"] == "hermes"


def test_credentials_are_omitted_rather_than_sent_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from antares_agent.relay import _amqp_kwargs

    monkeypatch.delenv("RMQ_USER", raising=False)
    assert "login" not in _amqp_kwargs()

    monkeypatch.setenv("RMQ_USER", "rpi")
    monkeypatch.setenv("RMQ_PASS", "s3cret")
    kwargs = _amqp_kwargs()
    assert (kwargs["login"], kwargs["password"]) == ("rpi", "s3cret")


def test_tls_needs_the_whole_certificate_triple(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    # Two out of three silently downgrades to plaintext, which then hangs
    # against a TLS listener instead of saying why.
    from antares_agent.relay import _amqp_kwargs

    monkeypatch.setenv("RMQ_CAFILE", str(tmp_path / "ca.crt"))
    monkeypatch.setenv("RMQ_CERTFILE", str(tmp_path / "client.crt"))
    monkeypatch.delenv("RMQ_KEYFILE", raising=False)
    assert "ssl" not in _amqp_kwargs()


async def test_scoped_commands():
    calls = []

    def handler(request):
        calls.append(request)
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"models": []})
        assert request.url.params["chat_id"] == "7"
        return httpx.Response(404, json={"detail": "会话不存在或无权访问"})

    relay = relay_over(handler)
    for op in ("switch", "message", "mode", "interrupt", "resume", "models"):
        with pytest.raises(RelayError):
            await relay._dispatch(
                {"op": op, "chat_id": "7", "thread_id": "foreign", "mode": "plan"}
            )
    with pytest.raises(ValueError):
        await relay._dispatch({"op": "list"})
    with pytest.raises(RelayError):
        await relay._bind({"thread_id": "foreign", "chat_id": "8"}, "7")
    assert not relay.published


async def test_settings_commands():
    calls = []
    busy = False
    models = [
        {
            "id": "a",
            "is_default": True,
            "default_effort": "medium",
            "supported_efforts": ["medium", "high"],
        },
        {
            "id": "b",
            "is_default": False,
            "default_effort": "high",
            "supported_efforts": ["high", "ultra"],
        },
    ]

    def handler(request):
        body = json.loads(request.content) if request.content else None
        calls.append((request.url.path, dict(request.url.params), body))
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"models": models})
        if request.url.path.endswith("/prompt"):
            return httpx.Response(
                200, json={"chat_id": "7", "text": body["text"] if body else "stored"}
            )
        if request.url.path.endswith("/effort") and busy:
            return httpx.Response(409, json={"detail": "正在执行"})
        return httpx.Response(200, json={"thread_id": "t", "chat_id": "7", "model": "a"})

    relay = relay_over(handler)
    await relay._dispatch({"op": "efforts", "chat_id": "7", "model": "b", "select": "ultra"})
    assert relay.published[-1][0] == "relay.efforts"
    assert relay.published[-1][1]["current"] is None
    assert relay.published[-1][1]["model"] == models[1]
    cmd = {"op": "efforts", "chat_id": "7", "thread_id": "t", "model": "b"}
    await relay._dispatch(cmd)
    assert relay.published[-1][1]["model"] == models[0]
    count = len(relay.published)
    with pytest.raises(ValueError):
        await relay._dispatch({**cmd, "select": "ultra"})
    assert len(relay.published) == count
    await relay._dispatch({**cmd, "select": "default"})
    assert calls[-1] == ("/v1/threads/t/effort", {"chat_id": "7"}, {"effort": None})
    count = len(relay.published)
    busy = True
    with pytest.raises(RelayError) as caught:
        await relay._dispatch({**cmd, "select": "high"})
    assert caught.value.status == 409
    assert len(relay.published) == count
    with pytest.raises(ValueError):
        await relay._dispatch({"op": "models", "chat_id": "7", "select": "missing"})
    for command in ({}, {"text": "new\ntext"}, {"text": ""}):
        await relay._dispatch({"op": "prompt", "chat_id": "7", **command})
        assert relay.published[-1] == (
            "relay.prompt",
            {"chat_id": "7", "text": command.get("text", "stored")},
        )
        assert calls[-1][0] == "/v1/chats/7/prompt"


async def test_message_forwards_capabilities_and_delivers_reports() -> None:
    posted: list[dict[str, Any]] = []
    acked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/messages"):
            posted.append(json.loads(request.content))
            return httpx.Response(202, json={"status": "accepted", "position": None})
        if request.url.path == "/v1/reports/pending":
            return httpx.Response(
                200,
                json={
                    "reports": [
                        {
                            "report_id": "rep_1",
                            "thread_id": "thr_r",
                            "topic": "mail_scan",
                            "title": "每日邮件扫描",
                            "status": "ok",
                            "text": "扫描完成",
                            "error": "",
                        }
                    ]
                },
            )
        if request.method == "POST" and request.url.path.endswith("/ack"):
            acked.append(request.url.path)
            return httpx.Response(200, json={"status": "delivered"})
        if request.url.path.endswith("/events"):
            return httpx.Response(200, content=sse([event(3, "thread.status", status="idle")]))
        return httpx.Response(200, json={"status": "busy", "last_event_id": 2})

    relay = relay_over(handler)
    await relay._dispatch(
        {
            "op": "message",
            "chat_id": "7",
            "thread_id": "thr_x",
            "text": "看邮箱",
            "capabilities": ["mail"],
            "after": 2,
        }
    )
    await relay._followers["thr_x"]
    assert posted == [{"text": "看邮箱", "attachments": [], "capabilities": ["mail"]}]
    assert await relay.deliver_reports() == 1
    assert acked == ["/v1/reports/rep_1/ack"]
    assert relay.published[-1] == (
        "relay.report",
        {
            "report_id": "rep_1",
            "thread_id": "thr_r",
            "topic": "mail_scan",
            "title": "每日邮件扫描",
            "status": "ok",
            "text": "扫描完成",
            "error": "",
        },
    )
