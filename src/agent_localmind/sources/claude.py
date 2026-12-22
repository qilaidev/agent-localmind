"""Claude Code：`~/.claude/projects/<项目>/<会话 ID>.jsonl`，子代理在 `subagents/agent-*.jsonl`。"""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any, ClassVar

from ..textutil import clean_text, one_line
from .base import Entry, SessionParser, SessionState, render_value

# 已知但不含对话内容的记录。queue-operation 里的排队消息会另以 attachment 或 user 记录出现，不重复收录
_IGNORED = frozenset(
    {
        "agent-color", "agent-name", "agent-setting", "attribution-snapshot", "bridge-session", "content-replacement",
        "file-history-delta", "file-history-snapshot", "fork-context-ref", "last-prompt", "marble-origami-commit",
        "marble-origami-snapshot", "mode", "permission-mode", "pr-link", "progress", "queue-operation", "relocated",
        "speculation-accept", "summary", "tag", "task-summary", "worktree-state",
    }
)  # fmt: skip

_REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>\s*", re.DOTALL)
_COMMAND = re.compile(r"<command-name>\s*(/?[^<]*?)\s*</command-name>")
_COMMAND_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.DOTALL)
_BASH_INPUT = re.compile(r"^\s*<bash-input>(.*?)</bash-input>", re.DOTALL)
_INJECTED = re.compile(
    r"^\s*<(?:command-message|local-command-\w+|bash-std\w+|task-notification|system-reminder|user-memory-input"
    r"|teammate-message|ide_\w+)\b"
)


class ClaudeParser(SessionParser):
    source: ClassVar[str] = "claude"

    def __init__(self, path: Path, state: SessionState | None = None) -> None:
        super().__init__(path, state)
        if path.name.startswith("agent-"):
            self.state.is_subagent = True
            if path.parent.name == "subagents":
                self.state.parent_id = one_line(clean_text(path.parent.parent.name), 120)

    def _parse(self, record: dict[str, Any]) -> Iterator[Entry]:
        kind = record.get("type")
        if not isinstance(kind, str):
            self.unrecognized["(no type)"] += 1
            return
        self.records[kind] += 1
        st = self.state
        if kind in ("user", "assistant", "system", "attachment"):
            self._saw_cwd(record.get("cwd"))
            self._saw_branch(record.get("gitBranch"))
        if kind == "user":
            yield from self._user(record)
        elif kind == "assistant":
            yield from self._assistant(record)
        elif kind == "system":
            content = record.get("content")
            if isinstance(content, str):
                yield self._entry(self._ts(record), "system", "meta", content)
        elif kind == "attachment":
            yield from self._attachment(record)
        elif kind == "custom-title" and isinstance(record.get("customTitle"), str):
            st.custom_title = self._title(record["customTitle"])
        elif kind == "ai-title" and isinstance(record.get("aiTitle"), str):
            st.ai_title = self._title(record["aiTitle"])
        elif kind not in _IGNORED:
            self.unrecognized[kind] += 1

    def _speaker(self, record: dict[str, Any], role: str) -> str:
        # 旧版本把子代理对话写在主会话里，单独标记，避免误认成用户说的话
        return "subagent" if record.get("isSidechain") and not self.state.is_subagent else role

    def _user(self, record: dict[str, Any]) -> Iterator[Entry]:
        message = record.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        ts, role = self._ts(record), self._speaker(record, "user")
        forced_meta = bool(record.get("isMeta") or record.get("isCompactSummary"))
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
        for block in blocks if isinstance(blocks, list) else []:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text" and isinstance(block.get("text"), str):
                yield from self._user_text(ts, role, block["text"], forced_meta)
            elif btype == "tool_result":
                yield self._entry(ts, "tool", "tool_result", _flatten(block.get("content")))
            elif btype in ("image", "document"):
                yield self._entry(ts, role, "meta" if forced_meta else "text", f"[{btype}]")

    def _user_text(self, ts: int, role: str, text: str, forced_meta: bool) -> Iterator[Entry]:
        if forced_meta:
            yield self._entry(ts, role, "meta", text)
            return
        command = _COMMAND.search(text)
        if command and text.lstrip().startswith("<command-"):
            args = _COMMAND_ARGS.search(text)
            arg_text = args.group(1).strip() if args else ""
            yield self._entry(ts, role, "text" if arg_text else "meta", f"{command.group(1)} {arg_text}".strip())
            return
        shell = _BASH_INPUT.match(text)
        if shell:
            yield self._entry(ts, role, "text", f"! {shell.group(1)}")
            return
        body = _REMINDER.sub("", text)
        if not body.strip() or _INJECTED.match(body):
            yield self._entry(ts, role, "meta", text)
            return
        yield self._entry(ts, role, "text", body)

    def _assistant(self, record: dict[str, Any]) -> Iterator[Entry]:
        message = record.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        ts, role = self._ts(record), self._speaker(record, "assistant")
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
        for block in blocks if isinstance(blocks, list) else []:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text" and isinstance(block.get("text"), str):
                yield self._entry(ts, role, "text", block["text"])
            elif btype == "thinking" and isinstance(block.get("thinking"), str):
                yield self._entry(ts, role, "thinking", block["thinking"])
            elif btype in ("tool_use", "server_tool_use", "mcp_tool_use"):
                name = str(block.get("name") or "tool")
                yield self._entry(ts, role, "tool_call", render_value(block.get("input")) or name, name)
            elif isinstance(btype, str) and btype.endswith("tool_result"):
                yield self._entry(ts, "tool", "tool_result", _flatten(block.get("content")))

    def _attachment(self, record: dict[str, Any]) -> Iterator[Entry]:
        # 用户在模型工作期间追加的消息记录为 queued_command，其余附件都是工具注入的上下文
        item = record.get("attachment")
        if not isinstance(item, dict) or item.get("type") != "queued_command":
            return
        text = _flatten(item.get("prompt"))
        injected = item.get("isMeta") or item.get("commandMode") not in (None, "prompt")
        yield from self._user_text(self._ts(record), self._speaker(record, "user"), text, bool(injected))


def _flatten(content: Any) -> str:
    """把字符串或内容块列表合并成文本，图片等二进制内容只留标记。"""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        content = [content]
    if not isinstance(content, list):
        return ""
    parts = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict):
            if isinstance(block.get("text"), str):
                parts.append(block["text"])
            elif block.get("type") == "web_search_result":
                parts.append(f"{block.get('title', '')} {block.get('url', '')}")
            elif isinstance(block.get("type"), str):
                parts.append(f"[{block['type']}]")
    return "\n".join(parts)
