"""Reuse completed QueryPie sessions without sharing an active window."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path

from filelock import FileLock, Timeout
from sqlit.shared.core.store import CONFIG_DIR

from .client import OpenedSession


def _path(origin: str, name: str, engine: str, input_db: str) -> Path:
    key = json.dumps([origin, name, engine, input_db], ensure_ascii=False)
    digest = hashlib.sha256(key.encode()).hexdigest()
    return CONFIG_DIR / "querypie" / "sessions" / f"{digest}.json"


class SessionLease:
    def __init__(self, path: Path, lock: FileLock):
        self.path = path
        self.lock = lock

    @classmethod
    def acquire(cls, origin: str, name: str, engine: str, input_db: str):
        path = _path(origin, name, engine, input_db)
        try:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        except OSError:
            return None
        lock = FileLock(str(path.with_suffix(".lock")), timeout=0, mode=0o600)
        try:
            lock.acquire()
        except (OSError, Timeout):
            return None
        return cls(path, lock)

    def load(self, auth_digest: str, name: str) -> tuple[OpenedSession, str] | None:
        try:
            data = json.loads(self.path.read_text())
            if data["auth_digest"] != auth_digest or data["connection_name"] != name:
                return None
            if not all(
                isinstance(data[field], str) and data[field]
                for field in ("session", "instance_uuid", "window_id")
            ):
                return None
            if not isinstance(data["db"], str) or type(data["db_type"]) is not int:
                return None
            return (
                OpenedSession(
                    data["session"],
                    data["db"],
                    data["instance_uuid"],
                    data["db_type"],
                    data["connection_name"],
                ),
                data["window_id"],
            )
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def save(self, opened: OpenedSession, auth_digest: str, window_id: str) -> None:
        data = {
            "auth_digest": auth_digest,
            "connection_name": opened.connection_name,
            "session": opened.session,
            "db": opened.db,
            "instance_uuid": opened.instance_uuid,
            "db_type": opened.db_type,
            "window_id": window_id,
        }
        fd, temporary = tempfile.mkstemp(dir=self.path.parent, prefix=".session-", suffix=".json")
        try:
            with os.fdopen(fd, "w") as output:
                json.dump(data, output)
            os.chmod(temporary, 0o600)
            os.replace(temporary, self.path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def invalidate(self) -> None:
        self.path.unlink(missing_ok=True)

    def release(self) -> None:
        self.lock.release()
