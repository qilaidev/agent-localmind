"""Gemini CLI 与 Antigravity：目前只探测文件数量，不读取内容。

- Gemini CLI 的会话在 `~/.gemini/tmp/<项目>/chats/`。它是可回滚、可打补丁的事件流
  （`$set`、`$patch`、`$rewindTo`），需要重放才能还原对话，尚未用真实数据验证过。
- Antigravity 的会话是 `~/.gemini/antigravity*/conversations/` 下的 protobuf 或 SQLite 文件，没有公开格式说明。

要支持时，实现一个 SessionParser，在 `sources/__init__.py` 登记，并把名称加入 `config.SUPPORTED_SOURCES`。
"""

from __future__ import annotations

from pathlib import Path

from ..constants import home

_PATTERNS = {
    "gemini_cli_files": ("tmp/*/chats/*.json", "tmp/*/chats/*.jsonl"),
    "antigravity_files": ("antigravity*/conversations/*.pb", "antigravity*/conversations/*.db"),
}


def detect_gemini(root: Path | None = None) -> dict[str, int]:
    """统计疑似会话文件的数量，供 doctor 提示“存在但未支持”。"""
    base = root or home() / ".gemini"
    return {name: sum(1 for p in patterns for _ in base.glob(p)) for name, patterns in _PATTERNS.items()}
