"""Persistent threads with a shared Codex runtime."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import mimetypes
import secrets
import shutil
import time
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from . import profiles as profiles_mod
from .artifacts import Artifacts
from .config import Settings
from .eventlog import EventLog
from .events import Event, EventType, ThreadStatus
from .mail import MailClient
from .profiles import READONLY, Profile
from .runner import ThreadRunner
from .runtime import Runtime
from .skills import check_skills
from .store import Store, ThreadRow

log = logging.getLogger(__name__)


class UnknownThread(KeyError):
    pass


class UnknownProfile(KeyError):
    pass


class UnknownEffort(ValueError):
    pass


class UnknownModel(ValueError):
    pass


@dataclass(frozen=True)
class Attachment:
    name: str
    mime: str
    data: bytes = b""
    path: Path | None = None


class ThreadManager:
    def __init__(self, settings: Settings, store: Store) -> None:
        self.settings = settings
        self.store = store
        self.artifacts = Artifacts(settings.artifact_path)
        self.profiles: dict[str, Profile] = profiles_mod.PROFILES
        self._live: OrderedDict[str, ThreadRunner] = OrderedDict()
        self._logs: dict[str, EventLog] = {}
        self._lock = asyncio.Lock()
        self.activity_lock = asyncio.Lock()
        self.runtime = Runtime(settings)
        self.mail = (
            MailClient(settings.mail_control_socket) if settings.mail_control_socket else None
        )
        self._cleanups: set[asyncio.Task[Any]] = set()

    # -- lifecycle -------------------------------------------------------

    async def create(
        self,
        profile_name: str | None = None,
        model: str | None = None,
        chat_id: str | None = None,
        effort: str | None = None,
    ) -> ThreadRow:
        name = profile_name or self.settings.workspace_options().default_profile
        if name not in self.profiles:
            raise UnknownProfile(name)
        if model is not None or effort is not None:
            info = await self.model_info(model)
            model = info["id"]
            if effort not in info["supported_efforts"]:
                effort = None

        check_skills(self.settings.workspace)

        thread_id = "thr_" + secrets.token_hex(6)
        self.store.create_thread(thread_id, name, chat_id, self.store.get_prompt(chat_id))
        self.store.touch(
            thread_id,
            permission_mode=self.profiles[name].permission_mode,
            model=model,
            effort=effort,
        )
        row = self.store.get_thread(thread_id)
        assert row is not None
        return row

    async def create_report(
        self,
        topic: str,
        title: str,
        text: str,
        *,
        model: str | None = None,
        effort: str | None = None,
        chat_id: str | None = None,
    ) -> dict[str, Any]:
        if model is not None or effort is not None:
            info = await self.model_info(model)
            model = info["id"]
            if effort not in info["supported_efforts"]:
                effort = None

        check_skills(self.settings.workspace)

        thread_id = "thr_" + secrets.token_hex(6)
        report_id = "rep_" + secrets.token_hex(8)
        self.store.create_thread(thread_id, READONLY.name, None, "", interactive=False)
        self.store.touch(
            thread_id,
            permission_mode=READONLY.permission_mode,
            model=model,
            effort=effort,
        )
        self.store.create_report(report_id, thread_id, topic, title, chat_id)

        def finish(status: str, body: str, error: str) -> None:
            self.store.finish_report(report_id, status, body, error)
            task = asyncio.create_task(self.close_thread(thread_id))
            self._cleanups.add(task)
            task.add_done_callback(self._cleanups.discard)

        try:
            runner = await self.runner(thread_id)
            runner.on_finish = finish
            await runner.send(text)
        except Exception as exc:
            self.store.finish_report(report_id, "error", "", str(exc))
            raise
        row = self.store.get_report(report_id)
        assert row is not None
        return row

    async def model_info(self, model: str | None) -> dict:
        models = await self.runtime.models()
        info = next(
            (m for m in models if m["id"] == model or (model is None and m["is_default"])), None
        )
        if info is None:
            raise UnknownModel("模型不可用，请使用 /model 重新选择")
        return info

    async def set_model(self, thread_id: str, model: str | None) -> ThreadRow:
        info = await self.model_info(model)
        runner = await self.runner(thread_id)
        effort = runner.state.effort
        if effort not in info["supported_efforts"]:
            effort = None
        await runner.set_model(info["id"], effort)
        row = self.store.get_thread(thread_id)
        assert row is not None
        return row

    async def set_effort(self, thread_id: str, effort: str | None) -> ThreadRow:
        row = self.store.get_thread(thread_id)
        if row is None:
            raise UnknownThread(thread_id)
        info = await self.model_info(row.model)
        if effort is not None and effort not in info["supported_efforts"]:
            raise UnknownEffort("当前模型不支持该 effort，请使用 /effort 重新选择")
        runner = await self.runner(thread_id)
        await runner.set_effort(effort)
        row = self.store.get_thread(thread_id)
        assert row is not None
        return row

    async def runner(self, thread_id: str) -> ThreadRunner:
        """The live runner for a thread, starting or reviving it as needed."""
        async with self._lock:
            existing = self._live.get(thread_id)
            if existing is not None:
                self._live.move_to_end(thread_id)
                # Being asked for counts as activity. Without this the reaper
                # could close a runner between here and the `send()` the caller
                # is about to make on it.
                existing.last_active = time.monotonic()
                return existing

            row = self.store.get_thread(thread_id)
            if row is None:
                raise UnknownThread(thread_id)

            await self._evict_if_needed()

            profile = (
                READONLY
                if row.profile == READONLY.name
                else (self.profiles.get(row.profile) or Profile(name=row.profile))
            )
            event_log = self._logs.get(thread_id)
            if event_log is None:
                event_log = EventLog(
                    thread_id,
                    capacity=self.settings.event_buffer,
                    sink=self.store.append_event,
                )
                # Continue the sequence rather than restarting it, so a client
                # reconnecting with `?after=` across a restart is not sent the
                # whole history again under reused ids.
                event_log._next_id = self.store.last_event_id(thread_id) + 1
                self._logs[thread_id] = event_log
            else:
                # The log outlives eviction, and `close()` left it closed --
                # every later `stream()` would end right after its replay, so
                # the thread would go on working with nobody able to follow it.
                event_log.reopen()

            runner = ThreadRunner(
                thread_id=thread_id,
                settings=self.settings,
                scratch=self.settings.workspace_options().scratch,
                profile=profile,
                event_log=event_log,
                artifacts=self.artifacts,
                runtime=self.runtime,
                prompt=row.prompt,
                interactive=row.interactive,
                mail=self.mail,
                persist=lambda state: self.store.touch(
                    state.thread_id,
                    session_id=state.session_id,
                    summary=state.summary,
                    permission_mode=state.permission_mode,
                    model=state.model,
                    effort=state.effort,
                ),
            )
            runner.state.session_id = row.session_id
            runner.state.summary = row.summary
            runner.state.permission_mode = row.permission_mode
            runner.state.model = row.model
            runner.state.effort = row.effort
            await runner.start(resume=row.session_id)
            self._live[thread_id] = runner
            return runner

    async def _evict_if_needed(self) -> None:
        while len(self._live) >= self.settings.max_live_threads:
            victim = next(
                (tid for tid, r in self._live.items() if not r.busy),
                None,
            )
            if victim is None:
                log.warning("all %d live threads are busy; not evicting", len(self._live))
                return
            log.info("evicting idle thread %s", victim)
            await self._retire(victim)

    async def _retire(self, thread_id: str) -> None:
        """Drop a live runner, keeping everything a revive needs.

        The caller holds `_lock`. The session id has to reach the store before
        the client goes, or the next message starts a conversation from
        nothing instead of resuming this one.
        """
        runner = self._live.pop(thread_id)
        self.store.touch(thread_id, session_id=runner.state.session_id, activity=False)
        await runner.close()

    async def reap_idle(self) -> list[str]:
        """Evict idle runner caches."""
        ttl = self.settings.idle_ttl_s
        if ttl <= 0:
            return []
        now = time.monotonic()
        reaped: list[str] = []
        async with self._lock:
            for thread_id, runner in list(self._live.items()):
                if runner.busy or now - runner.last_active < ttl:
                    continue
                log.info("reaping thread %s after %.0fs idle", thread_id, now - runner.last_active)
                await self._retire(thread_id)
                reaped.append(thread_id)
        return reaped

    async def reap_forever(self) -> None:
        """The reaper's own loop. Cancelled at shutdown."""
        ttl = self.settings.idle_ttl_s
        if ttl <= 0:
            return
        while True:
            # A quarter of the TTL: a thread is closed somewhere between one
            # and one-and-a-quarter TTLs after its last turn, which is close
            # enough for something whose only cost is a revive.
            await asyncio.sleep(max(15.0, ttl / 4))
            try:
                await self.reap_idle()
            except Exception:
                # A failure here must not kill the loop; the next tick retries
                # and the alternative is a core spinning until the next restart.
                log.exception("idle reaper failed")

    async def close_thread(self, thread_id: str) -> None:
        runner = self._live.pop(thread_id, None)
        if runner is not None:
            self.store.touch(thread_id, session_id=runner.state.session_id, activity=False)
            await runner.close()
        self._logs.pop(thread_id, None)

    async def delete(self, thread_id: str) -> None:
        if self.store.get_thread(thread_id) is None:
            raise UnknownThread(thread_id)
        await self.close_thread(thread_id)
        self.store.delete_thread(thread_id)

    async def purge_expired(self) -> list[str]:
        cutoff = (datetime.now(UTC) - timedelta(days=30)).isoformat(timespec="milliseconds")
        purged = []
        async with self.activity_lock, self._lock:
            for row in self.store.expired_threads(cutoff):
                current = self.store.get_thread(row.thread_id)
                if current is not None and current.last_active_at > cutoff:
                    continue
                row = current or row
                runner = self._live.get(row.thread_id)
                if runner and runner.busy:
                    continue
                if self.artifacts.upload_lock.locked() or self.artifacts.thread_active(
                    row.thread_id
                ):
                    continue
                try:
                    self.store.mark_deleting(row.thread_id)
                    await self.close_thread(row.thread_id)
                    if row.session_id:
                        await self.runtime.delete_thread(row.session_id)
                    self.artifacts.purge_thread(row.thread_id)
                    self.store.purge_thread(row.thread_id)
                    purged.append(row.thread_id)
                    log.info("deleted expired thread %s", row.thread_id)
                except Exception:
                    log.exception("expired thread deletion failed: %s", row.thread_id)
        return purged

    async def purge_forever(self) -> None:
        while True:
            try:
                await self.purge_expired()
            except Exception:
                log.exception("thread cleanup failed")
            await asyncio.sleep(3600)

    async def shutdown(self) -> None:
        for task in list(self._cleanups):
            task.cancel()
        if self._cleanups:
            await asyncio.gather(*self._cleanups, return_exceptions=True)
        for thread_id in list(self._live):
            with contextlib.suppress(Exception):
                await self.close_thread(thread_id)
        await self.runtime.close()
        self.artifacts.close()

    # -- input -----------------------------------------------------------

    async def send(
        self,
        thread_id: str,
        text: str,
        attachments: Sequence[Attachment] = (),
        capabilities: Sequence[str] = (),
    ) -> int | None:
        row = self.store.get_thread(thread_id)
        if row is not None and not row.interactive:
            raise ValueError("一次性报告会话不支持继续回复")
        runner = await self.runner(thread_id)
        prompt = await asyncio.to_thread(self._stash, runner, text, attachments)
        position = (
            await runner.send(prompt, capabilities=capabilities)
            if capabilities
            else await runner.send(prompt)
        )
        self.store.touch(
            thread_id,
            session_id=runner.state.session_id,
            summary=runner.state.summary,
        )
        return position

    def _stash(
        self, runner: ThreadRunner, text: str, attachments: Sequence[Attachment]
    ) -> str | list[dict]:
        """Persist attachments and include native image inputs."""
        if not attachments:
            return text

        inbox = runner.scratch / "inbox" / runner.thread_id
        if not inbox.resolve().is_relative_to(self.settings.workspace.resolve()):
            raise ValueError(f"路径超出工作区：{inbox}")
        inbox.mkdir(parents=True, exist_ok=True)
        lines: list[str] = []
        images = []
        for item in attachments:
            path = inbox / (secrets.token_hex(4) + _suffix(item.mime))
            if item.path is None:
                path.write_bytes(item.data)
            else:
                if shutil.disk_usage(inbox).free < item.path.stat().st_size:
                    raise OSError("工作区磁盘空间不足")
                temporary = path.with_suffix(path.suffix + ".part")
                try:
                    shutil.copyfile(item.path, temporary)
                    temporary.replace(path)
                finally:
                    temporary.unlink(missing_ok=True)
            if item.mime.startswith("image/"):
                images.append({"type": "localImage", "path": str(path)})
            kind = "图片" if item.mime.startswith("image/") else "文件"
            named = f" {item.name}" if item.name else ""
            lines.append(f"[用户发来{kind}{named}]：{path}")
        # Below the caption, not above it: the first line becomes the thread's
        # summary, and a file path is a poor name for a conversation.
        return [{"type": "text", "text": "\n".join([*([text] if text else []), *lines])}, *images]

    def event_log(self, thread_id: str) -> EventLog | None:
        return self._logs.get(thread_id)

    def status(self, thread_id: str) -> ThreadStatus:
        runner = self._live.get(thread_id)
        return runner.state.status if runner else ThreadStatus.IDLE

    def is_live(self, thread_id: str) -> bool:
        return thread_id in self._live

    # -- recovery --------------------------------------------------------

    def recover(self) -> list[str]:
        """Persist interrupted work before serving clients."""
        for row in self.artifacts.list("outgoing"):
            if not row["published"] and self.store.get_thread(row["thread"]):
                if not self.store.has_artifact(row["id"]):
                    self._record(row["thread"], EventType.FILE, json.loads(row["metadata"]))
                self.artifacts.published(row["id"])
        for request in self.store.interrupt_requests():
            self._record(
                request["thread"],
                EventType.ERROR,
                {
                    "code": "message_uncertain",
                    "request_id": request["id"],
                    "message": "进程重启，消息交接结果不确定；请检查会话后重新发送。",
                },
            )
        self.store.interrupt_reports()
        self.artifacts.cleanup()
        recovered: list[str] = []
        for row in self.store.active_threads():
            status = self.store.last_status(row.thread_id)
            if status is None or status == str(ThreadStatus.IDLE):
                continue

            self._record(
                row.thread_id,
                EventType.ERROR,
                {"code": "interrupted", "message": "服务重启中断了上次任务，未自动重试。"},
            )
            self._record(
                row.thread_id,
                EventType.THREAD_STATUS,
                {"status": str(ThreadStatus.IDLE), "background_agents": 0},
            )
            recovered.append(row.thread_id)

        return recovered

    def _record(self, thread_id: str, type_: EventType, data: dict) -> None:
        """Append straight to the store, outside any EventLog.

        Nothing is subscribed at this point and nothing should be started to
        make it so; the id continues the thread's sequence, which is where a
        later `EventLog` picks it up from anyway.
        """
        event = Event(type=type_, thread_id=thread_id, data=data)
        self.store.append_event(event.with_id(self.store.last_event_id(thread_id) + 1))


def _suffix(mime: str) -> str:
    """The extension to store an attachment under, from its mime type.

    Not from the sender's filename, because the extension is what decides
    whether the CLI reads the file as an image at all, and that call should
    not be theirs to make. `.bin` when the mime says nothing: read as bytes,
    which is the honest answer for something nobody described.
    """
    return mimetypes.guess_extension(mime) or ".bin"
