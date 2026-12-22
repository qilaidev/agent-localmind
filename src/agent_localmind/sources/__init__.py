"""数据源注册表。新增工具时实现 SessionParser 并在这里登记。"""

from __future__ import annotations

from .base import Entry, SessionParser, SessionState
from .claude import ClaudeParser
from .codex import CodexParser
from .gemini import detect_gemini

PARSERS: dict[str, type[SessionParser]] = {"claude": ClaudeParser, "codex": CodexParser}

__all__ = ["PARSERS", "ClaudeParser", "CodexParser", "Entry", "SessionParser", "SessionState", "detect_gemini"]
