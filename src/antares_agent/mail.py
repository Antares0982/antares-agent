from __future__ import annotations

import json
import socket
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class MailSession:
    session_id: str
    directory: Path


class MailClient:
    def __init__(self, path: Path):
        self.path = path

    def _call(self, payload: dict) -> dict:
        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(8)
            connection.connect(str(self.path))
            connection.sendall(json.dumps(payload).encode() + b"\n")
            with connection.makefile("rb") as stream:
                line = stream.readline(65537)
        if len(line) > 65536 or not line.endswith(b"\n"):
            raise RuntimeError("邮件控制服务返回无效响应")
        value = json.loads(line)
        if value.get("error"):
            raise RuntimeError(f"邮件会话不可用：{value['error']}")
        return value

    def open(self, thread_id: str) -> MailSession:
        value = self._call({"op": "open", "thread_id": thread_id})
        session_id = value.get("session_id")
        directory = value.get("dir")
        if (
            not isinstance(session_id, str)
            or not session_id
            or not isinstance(directory, str)
            or not directory
        ):
            raise RuntimeError("邮件控制服务返回不完整会话")
        return MailSession(session_id, Path(directory))

    def close(self, session_id: str) -> None:
        self._call({"op": "close", "session_id": session_id})
