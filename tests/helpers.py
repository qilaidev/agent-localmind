"""测试公用设施：临时 HOME 隔离与合成会话夹具。

所有测试必须继承 IsolatedCase。它会清空环境变量并把 HOME 指向临时目录，
因此测试代码没有途径接触真实的 ~/.claude 或 ~/.codex。
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from agent_localmind import cli

SRC = Path(__file__).resolve().parent.parent / "src"

CLAUDE_ID = "11111111-aaaa-4bbb-8ccc-000000000001"
CLAUDE_ID_2 = "22222222-aaaa-4bbb-8ccc-000000000002"
CODEX_ID = "33333333-aaaa-4bbb-8ccc-000000000003"


class IsolatedCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve() / "home"
        self.home.mkdir()
        self.env = {"HOME": str(self.home), "USERPROFILE": str(self.home), "PATH": os.environ.get("PATH", ""), "TZ": "UTC"}
        patcher = mock.patch.dict(os.environ, self.env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.assertEqual(os.path.expanduser("~"), str(self.home))
        self.claude_root = self.home / ".claude" / "projects"
        self.codex_root = self.home / ".codex" / "sessions"

    # ---- 夹具 ----

    def write_lines(self, path: Path, records: list[Any], *, append: bool = False) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a" if append else "w", encoding="utf-8") as fh:
            for r in records:
                fh.write((r if isinstance(r, str) else json.dumps(r, ensure_ascii=False, separators=(",", ":"))) + "\n")
        return path

    def claude(self, records: list[Any], *, session: str = CLAUDE_ID, folder: str = "-work-alpha", append: bool = False) -> Path:
        return self.write_lines(self.claude_root / folder / f"{session}.jsonl", records, append=append)

    def codex(self, records: list[Any], *, session: str = CODEX_ID, cwd: str | None = "/work/beta", source: Any = "cli") -> Path:
        meta = {"id": session, "cwd": cwd, "source": source, "git": {"branch": "main"}, "timestamp": "2026-03-01T00:00:00Z"}
        head = {"timestamp": "2026-03-01T00:00:00.000Z", "type": "session_meta", "payload": meta}
        path = self.codex_root / "2026" / "03" / "01" / f"rollout-2026-03-01T00-00-00-{session}.jsonl"
        return self.write_lines(path, [head, *records])

    def config(self, data: Any, name: str = "config.json") -> Path:
        path = self.home / name
        path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
        return path

    # ---- 运行 CLI ----

    def run_cli(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def run_json(self, *args: str) -> dict[str, Any]:
        code, out, err = self.run_cli(*args, "--format", "json")
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def spawn(self, *args: str, stdin: bytes = b"", env: dict[str, str] | None = None) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            [sys.executable, "-m", "agent_localmind", *args],
            input=stdin,
            capture_output=True,
            env={**self.env, "PYTHONPATH": str(SRC), **(env or {})},
            timeout=60,
            check=False,
        )


def user(text: Any, ts: str = "2026-03-01T10:00:00.000Z", **extra: Any) -> dict[str, Any]:
    base = {"type": "user", "cwd": "/work/alpha", "gitBranch": "dev", "timestamp": ts, "isSidechain": False}
    return {**base, "message": {"role": "user", "content": text}, **extra}


def assistant(blocks: Any, ts: str = "2026-03-01T10:00:05.000Z", **extra: Any) -> dict[str, Any]:
    if isinstance(blocks, str):
        blocks = [{"type": "text", "text": blocks}]
    base = {"type": "assistant", "cwd": "/work/alpha", "gitBranch": "dev", "timestamp": ts, "isSidechain": False}
    return {**base, "message": {"role": "assistant", "content": blocks}, **extra}


def codex_item(payload: dict[str, Any], ts: str = "2026-03-01T11:00:00.000Z") -> dict[str, Any]:
    return {"timestamp": ts, "type": "response_item", "payload": payload}


def codex_message(role: str, text: str, ts: str = "2026-03-01T11:00:00.000Z") -> dict[str, Any]:
    kind = "output_text" if role == "assistant" else "input_text"
    return codex_item({"type": "message", "role": role, "content": [{"type": kind, "text": text}]}, ts)
