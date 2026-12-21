"""SSE ↔ AMQP pipe. Runs next to antares-agent; carries no business logic.

The Pi is behind NAT and the bot host is not, so neither can dial the other --
both dial the broker instead (D10). This process is the Pi-side end of that:
it turns `agent.cmd` messages into HTTP calls and the resulting event stream
into `agent.event` messages.

What it deliberately does *not* do is translate. The bus carries
`02-sse-api.md`'s events verbatim (D11), so nothing here knows what a Telegram
message is, and adding a new event type to the agent needs no change here.

Standalone: depends only on `httpx` and `aio_pika`. Configure by environment.

Env:
  ANTARES_API_SOCKET   unix socket of the agent (preferred)
  ANTARES_API_URL      http base URL instead; default http://127.0.0.1:60001
  AGENT_EXCHANGE       topic exchange, default `agent`
  AGENT_CMD_QUEUE      durable queue for commands, default `agent.cmd`
  QUEUE_TTL_MS         message TTL on that queue, default 3600000
  QUEUE_MAX_LEN        max depth, default 5000
  RMQ_HOST RMQ_PORT RMQ_USER RMQ_PASS RMQ_VHOST
  RMQ_CAFILE RMQ_CERTFILE RMQ_KEYFILE   (mTLS; TLS is used when all three are set)
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import sqlite3
import ssl
import time
from pathlib import Path
from typing import Any

import aio_pika
import httpx
from aio_pika import ExchangeType

log = logging.getLogger("antares_agent.relay")

EXCHANGE = os.environ.get("AGENT_EXCHANGE", "agent")
CMD_QUEUE = os.environ.get("AGENT_CMD_QUEUE", "agent.cmd")
CMD_KEY = "agent.cmd"
EVENT_KEY = "agent.event"

#: Bounds on how much the broker holds while the bot is down. Past either one
#: the bot recovers with `{"op": "resume", "after": N}` instead, so these only
#: decide when the cheap path stops working -- not whether events are lost.
QUEUE_TTL_MS = int(os.environ.get("QUEUE_TTL_MS", 3_600_000))
QUEUE_MAX_LEN = int(os.environ.get("QUEUE_MAX_LEN", 5000))

#: Relay-originated envelopes. They share `agent.event` with real agent events
#: so the bot has one dispatch, and they are namespaced so it can tell them
#: apart from anything the agent itself will ever emit.
#: One envelope for both `new_thread` and `switch`: the bot does the same
#: thing either way -- point the chat at a thread -- and a second name would
#: only mean a second code path that has to stay in step with the first.
THREAD_BOUND = "relay.thread_bound"
THREAD_LIST = "relay.thread_list"
CMD_FAILED = "relay.cmd_failed"
REPORT = "relay.report"
#: Announced once per start. The relay is bound to the agent's lifetime, so
#: this is also the agent's "I restarted" -- which the bot cannot otherwise
#: notice, and needs to, because a restart is exactly when the agent has
#: something new to say about threads nobody is currently following.
ONLINE = "relay.online"

#: How long to wait for the agent's socket before giving up and letting
#: systemd restart us. The unit orders this process after the agent's, but
#: `Type=exec` promises only that it was exec'd -- uvicorn binds the socket
#: about a second later, and preflight runs before that.
API_WAIT_S = 60.0

_TIMEOUT = httpx.Timeout(30.0, read=None)


class Relay:
    #: Pause before re-opening a dropped stream. Reconnecting immediately would
    #: spin against whatever caused the drop.
    _retry_delay = 3.0
    _report_interval = 5.0

    def __init__(self, http: httpx.AsyncClient) -> None:
        self.transfers = None
        self._http = http
        self._exchange: aio_pika.abc.AbstractExchange | None = None
        #: One follower task per thread. The key is what keeps a burst of
        #: messages to a busy thread from opening a second stream.
        self._followers: dict[str, asyncio.Task[None]] = {}

    # -- bus -------------------------------------------------------------

    async def run(self) -> None:
        kwargs = _amqp_kwargs()
        # Every one of these has a default that is silently wrong in
        # production: no RMQ_USER means `guest`, which the broker refuses from
        # off-box, and a missing vhost or a half-set certificate triple fails
        # just as opaquely. Saying it out loud costs one line and turns an
        # ACCESS_REFUSED into something that names its own cause.
        log.info(
            "connecting to amqp%s://%s@%s:%s vhost=%s",
            "s" if kwargs.get("ssl") else "",
            kwargs.get("login", "guest (RMQ_USER unset)"),
            kwargs["host"],
            kwargs["port"],
            kwargs.get("virtualhost", "/"),
        )
        connection = await aio_pika.connect_robust(**kwargs)
        async with connection:
            channel = await connection.channel(on_return_raises=True)
            # One in flight at a time: commands for a thread are ordered, and
            # dispatching two `message` ops concurrently would race the queue
            # position the user is told about.
            await channel.set_qos(prefetch_count=1)
            self._exchange = await channel.declare_exchange(
                EXCHANGE, ExchangeType.TOPIC, durable=True
            )
            queue = await channel.declare_queue(
                CMD_QUEUE,
                durable=True,
                arguments={"x-message-ttl": QUEUE_TTL_MS, "x-max-length": QUEUE_MAX_LEN},
            )
            await queue.bind(self._exchange, routing_key=CMD_KEY)
            log.info(
                "relay up: exchange=%s queue=%s api=%s", EXCHANGE, CMD_QUEUE, self._http.base_url
            )
            # Before consuming, not after: the bot answers `relay.online` with
            # a `resume` per thread it knows about, and a socket that is not
            # there yet turns every one of them into a red message in the
            # chat -- for a restart that is going perfectly well. The queue is
            # durable, so waiting here costs latency and nothing else.
            await self._await_api()
            await queue.consume(self._on_command)
            # After consume, so the resume commands this provokes arrive at a
            # relay that can already answer them.
            await self._publish(ONLINE, {})
            await self._report_loop()

    async def deliver_reports(self) -> int:
        data = await self._get("/v1/reports/pending")
        delivered = 0
        for item in data.get("reports", []):
            await self._publish(REPORT, item)
            await self._post(f"/v1/reports/{item['report_id']}/ack", {})
            log.info("Published report %s to AMQP", item["report_id"])
            delivered += 1
        return delivered

    async def _report_loop(self) -> None:
        while True:
            try:
                await self.deliver_reports()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("report delivery failed: %s", exc)
            await asyncio.sleep(self._report_interval)

    async def _await_api(self) -> None:
        """Block until the agent answers, so `online` means what it says."""
        deadline = time.monotonic() + API_WAIT_S
        announced = False
        while True:
            try:
                await self._http.get("/v1/health")
                return
            except httpx.HTTPError as exc:
                if time.monotonic() >= deadline:
                    raise
                if not announced:
                    log.info("waiting for the agent API at %s (%s)", self._http.base_url, exc)
                    announced = True
                await asyncio.sleep(0.5)

    async def _publish(self, type_: str, payload: dict[str, Any]) -> None:
        if self._exchange is None:
            raise ConnectionError("消息总线未连接")
        body = json.dumps({"type": type_, "payload": payload}, ensure_ascii=False).encode()
        await self._exchange.publish(
            aio_pika.Message(body=body, delivery_mode=aio_pika.DeliveryMode.PERSISTENT),
            routing_key=EVENT_KEY,
        )

    async def _on_command(self, message: aio_pika.abc.AbstractIncomingMessage) -> None:
        async with message.process(requeue=True):
            try:
                cmd = json.loads(message.body)
                if not isinstance(cmd, dict) or not isinstance(cmd.get("op"), str):
                    raise ValueError("命令格式无效")
            except ValueError:
                log.warning("undecodable command: %.100s", message.body)
                return
            try:
                chat_id(cmd)
                if self.transfers is not None and cmd.get("op") == "message":
                    self.transfers.enqueue(cmd)
                else:
                    await self._dispatch(cmd)
            except Exception as exc:
                if self.transfers is not None and isinstance(exc, sqlite3.Error):
                    raise
                log.exception("command failed: %s", cmd.get("op"))
                await self._publish(
                    CMD_FAILED,
                    {
                        "op": cmd.get("op"),
                        "chat_id": cmd.get("chat_id"),
                        "thread_id": cmd.get("thread_id"),
                        "detail": str(exc),
                        "status": getattr(exc, "status", None),
                        **(
                            {"background": True}
                            if cmd.get("op") == "resume" and cmd.get("background") is True
                            else {}
                        ),
                    },
                )

    # -- commands --------------------------------------------------------

    async def _dispatch(self, cmd: dict[str, Any]) -> None:
        chat = chat_id(cmd)
        op = cmd.get("op")
        thread_id = cmd.get("thread_id")

        if op == "new_thread":
            body = {"chat_id": chat}
            if cmd.get("profile"):
                body["profile"] = cmd["profile"]
            if cmd.get("model") is not None:
                body["model"] = cmd["model"]
            if cmd.get("effort") is not None:
                body["effort"] = cmd["effort"]
            thread = await self._post("/v1/threads", body)
            if thread.get("effort_reset"):
                models = (await self._get("/v1/models"))["models"]
                info = next(m for m in models if m["id"] == thread["model"])
                thread["default_effort"] = info["default_effort"]
            await self._bind(thread, cmd.get("chat_id"))
            return

        if op == "prompt":
            path = f"/v1/chats/{chat}/prompt"
            reply = (
                await self._post(path, {"text": cmd["text"]})
                if "text" in cmd
                else await self._get(path)
            )
            await self._publish("relay.prompt", reply)
            return

        if op in {"models", "efforts"}:
            reply = await self._get("/v1/models")
            models = reply["models"]
            current = None
            if thread_id:
                if "select" in cmd and op == "models":
                    current = await self._post(
                        f"/v1/threads/{thread_id}/model",
                        {"model": None if cmd["select"] == "default" else cmd["select"]},
                        chat_id=chat,
                    )
                else:
                    current = await self._get(f"/v1/threads/{thread_id}", chat_id=chat)
            selected_model = current.get("model") if current else cmd.get("model")
            if op == "models" and "select" in cmd:
                selected_model = cmd["select"]
            if selected_model == "default":
                selected_model = None
            info = next(
                (
                    m
                    for m in models
                    if m["id"] == selected_model or (selected_model is None and m["is_default"])
                ),
                None,
            )
            if info is None:
                raise ValueError("模型不可用，请使用 /model 重新选择")
            if op == "efforts" and "select" in cmd:
                effort = None if cmd["select"] == "default" else cmd["select"]
                if effort is not None and effort not in info["supported_efforts"]:
                    raise ValueError("当前模型不支持该 effort，请使用 /effort 重新选择")
                if thread_id:
                    current = await self._post(
                        f"/v1/threads/{thread_id}/effort",
                        {"effort": effort},
                        chat_id=chat,
                    )
            await self._publish(
                "relay." + op,
                {
                    "chat_id": cmd["chat_id"],
                    "models": models,
                    "model": info,
                    "current": current,
                    **({"select": cmd["select"]} if "select" in cmd else {}),
                },
            )
            return

        if op == "list":
            reply = await self._get("/v1/threads", chat_id=chat)
            await self._publish(
                THREAD_LIST, {"chat_id": cmd.get("chat_id"), "threads": reply["threads"]}
            )
            return

        if not isinstance(thread_id, str):
            raise ValueError(f"{op} needs a thread_id")

        match op:
            case "message":
                # `attachments` is passed through untouched: the relay knows
                # only that the API will validate it, which is the same thing
                # it knows about every other field here.
                await self._post(
                    f"/v1/threads/{thread_id}/messages",
                    {
                        "text": cmd.get("text", ""),
                        "attachments": cmd.get("attachments") or [],
                        **({"request_id": cmd["request_id"]} if "request_id" in cmd else {}),
                        **(
                            {"capabilities": cmd["capabilities"]} if cmd.get("capabilities") else {}
                        ),
                    },
                    chat_id=chat,
                )
                self._follow(thread_id, cmd.get("after"), chat)
            case "interrupt":
                await self._post(f"/v1/threads/{thread_id}/interrupt", {}, chat_id=chat)
            case "mode":
                await self._post(
                    f"/v1/threads/{thread_id}/mode", {"mode": cmd["mode"]}, chat_id=chat
                )
            case "resume":
                await self._resume(thread_id, cmd.get("after"), chat)
            case "switch":
                # Reads the thread rather than trusting the id: a typo would
                # otherwise bind the chat to something that does not exist, and
                # every later command would fail one at a time instead of once.
                # This endpoint does not wake the thread (manager.status only
                # reads the live map).
                await self._bind(
                    await self._get(f"/v1/threads/{thread_id}", chat_id=chat), cmd.get("chat_id")
                )
            case _:
                raise ValueError(f"unknown op {op!r}")

    async def _bind(self, thread: dict[str, Any], chat_id: Any) -> None:
        if thread.get("chat_id") != str(chat_id):
            raise RelayError(404, "会话不存在或无权访问")
        await self._publish(
            THREAD_BOUND,
            {
                "chat_id": chat_id,
                "thread_id": thread["thread_id"],
                "owner_chat_id": thread["chat_id"],
                "profile": thread.get("profile"),
                "model": thread.get("model"),
                "effort": thread.get("effort"),
                "effort_reset": thread.get("effort_reset", False),
                "default_effort": thread.get("default_effort"),
                "summary": thread.get("summary"),
                "status": thread.get("status"),
                "last_event_id": thread.get("last_event_id"),
            },
        )

    async def _get(self, path: str, **params: Any) -> dict[str, Any]:
        response = await self._http.get(path, params=params or None)
        if response.status_code >= 400:
            raise RelayError(response.status_code, _detail(response))
        return response.json()

    async def _post(self, path: str, body: dict[str, Any], **params: Any) -> dict[str, Any]:
        response = await self._http.post(path, json=body, params=params or None)
        if response.status_code >= 400:
            raise RelayError(response.status_code, _detail(response))
        return response.json() if response.content else {}

    async def _resume(self, thread_id: str, after: int | None, chat: str | None = None) -> None:
        """Fill the gap from sqlite, then follow only if there is a turn running.

        This uses the replay endpoint rather than the stream precisely so that
        catching up after a bot restart does not spin up a CLI process for
        every thread the bot happened to have open.
        """
        data = await self._get(
            f"/v1/threads/{thread_id}/events/replay",
            after=after or 0,
            **({"chat_id": chat} if chat else {}),
        )
        for event in data["events"]:
            await self._publish(event["type"], event["payload"])
        if data["status"] != "idle":
            self._follow(thread_id, data["last_event_id"], chat)

    # -- following -------------------------------------------------------

    def _follow(self, thread_id: str, after: int | None, chat: str | None = None) -> None:
        existing = self._followers.get(thread_id)
        if existing is not None and not existing.done():
            return
        task = asyncio.create_task(self._follow_until_idle(thread_id, after, chat))
        self._followers[thread_id] = task
        task.add_done_callback(lambda t: self._followers.pop(thread_id, None))

    async def _follow_until_idle(
        self, thread_id: str, after: int | None, chat: str | None = None
    ) -> None:
        snapshot = await self._get(
            f"/v1/threads/{thread_id}", **({"chat_id": chat} if chat else {})
        )
        # Historical idle events cannot end live following.
        boundary = snapshot["last_event_id"]
        cursor = after
        while True:
            try:
                async for type_, payload in self._stream(thread_id, cursor, chat):
                    # Advanced only once the broker has confirmed the publish
                    # (aio_pika confirms by default), never before. Bumping it
                    # first would make the retry below resume *past* the event
                    # that failed to publish, quietly dropping it -- and the
                    # confirm exists precisely so that cannot happen.
                    await self._publish(type_, payload)
                    cursor = _event_id(payload) or cursor
                    if (cursor or 0) >= boundary and (
                        snapshot["status"] == "idle"
                        or (type_ == "thread.status" and payload.get("status") == "idle")
                    ):
                        return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 404:
                    return
                # The cursor is the whole recovery story: reconnecting with it
                # replays the gap, so a dropped connection costs latency and
                # nothing else.
                log.warning("stream for %s dropped at %s (%s); retrying", thread_id, cursor, exc)
                await asyncio.sleep(self._retry_delay)
                continue
            # A clean end of stream without idle means the server closed it
            # (shutdown, eviction). Reconnecting would revive the thread, so
            # stop and let the next command decide.
            log.info("stream for %s ended without idle at %s", thread_id, cursor)
            return

    async def _stream(self, thread_id: str, after: int | None, chat: str | None = None):
        params = {"after": after or 0, **({"chat_id": chat} if chat else {})}
        async with self._http.stream(
            "GET", f"/v1/threads/{thread_id}/events", params=params, timeout=_TIMEOUT
        ) as response:
            response.raise_for_status()
            type_ = ""
            data = ""
            async for line in response.aiter_lines():
                if not line:
                    if data:
                        with contextlib.suppress(json.JSONDecodeError):
                            yield type_ or "message", json.loads(data)
                    type_, data = "", ""
                elif line.startswith("event:"):
                    type_ = line[6:].strip()
                elif line.startswith("data:"):
                    data += line[5:].strip()
                # `id:` is ignored on purpose -- the payload carries `id` too,
                # and one source of truth for the cursor is enough. `:` comment
                # lines (sse-starlette's keepalive pings) fall through here.


def chat_id(command: dict) -> str:
    value = command.get("chat_id")
    if type(value) not in (str, int) or not re.fullmatch(r"-?[1-9][0-9]{0,31}", str(value)):
        raise ValueError("缺少有效聊天归属")
    return str(value)


class RelayError(RuntimeError):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"HTTP {status}: {detail}")
        self.status = status
        self.detail = detail


def _detail(response: httpx.Response) -> str:
    with contextlib.suppress(Exception):
        return str(response.json().get("detail", response.text))
    return response.text


def _event_id(payload: dict[str, Any]) -> int | None:
    raw = str(payload.get("id", "")).removeprefix("evt_")
    return int(raw) if raw.isdigit() else None


def _amqp_kwargs() -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "host": os.environ.get("RMQ_HOST", "127.0.0.1"),
        "port": int(os.environ.get("RMQ_PORT", 5671)),
    }
    vhost = os.environ.get("RMQ_VHOST", "/")
    if vhost and vhost != "/":
        kwargs["virtualhost"] = vhost
    if user := os.environ.get("RMQ_USER"):
        kwargs["login"] = user
        kwargs["password"] = os.environ.get("RMQ_PASS", "")

    cafile = os.environ.get("RMQ_CAFILE")
    certfile = os.environ.get("RMQ_CERTFILE")
    keyfile = os.environ.get("RMQ_KEYFILE")
    if cafile and certfile and keyfile:
        context = ssl.create_default_context(cafile=cafile)
        context.load_cert_chain(certfile=certfile, keyfile=keyfile)
        # Matches the existing clients against this broker; its certificate
        # predates the stricter X509 checks Python now applies by default.
        context.verify_flags &= ~ssl.VERIFY_X509_STRICT
        kwargs["ssl"] = True
        kwargs["ssl_context"] = context
    return kwargs


def _http_client() -> httpx.AsyncClient:
    socket = os.environ.get("ANTARES_API_SOCKET")
    if socket:
        # base_url still has to be a well-formed URL; the host part is unused
        # once the transport is bound to the socket.
        return httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=socket),
            base_url="http://agent",
            timeout=_TIMEOUT,
        )
    return httpx.AsyncClient(
        base_url=os.environ.get("ANTARES_API_URL", "http://127.0.0.1:60001"),
        timeout=_TIMEOUT,
    )


def main() -> int:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )

    async def run() -> None:
        async with _http_client() as http:
            relay = Relay(http)
            endpoint = os.environ.get("ANTARES_FILE_URL")
            if not endpoint:
                await relay.run()
                return
            if not endpoint.startswith("https://"):
                raise ValueError("文件服务必须使用 HTTPS")
            from .transfers import Transfers

            async with httpx.AsyncClient(
                base_url=endpoint,
                auth=(os.environ["ANTARES_FILE_USER"], os.environ["ANTARES_FILE_PASSWORD"]),
                timeout=httpx.Timeout(120, connect=30),
                trust_env=False,
            ) as remote:
                relay.transfers = Transfers(
                    relay, remote, Path(os.environ["ANTARES_RELAY_STATE"]) / "transfers.sqlite"
                )
                tasks = [
                    asyncio.create_task(relay.run()),
                    asyncio.create_task(relay.transfers.run()),
                ]
                try:
                    await asyncio.gather(*tasks)
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    relay.transfers.jobs.close()

    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(run())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
