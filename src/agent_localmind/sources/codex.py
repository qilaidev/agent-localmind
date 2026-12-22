"""Codex：`~/.codex/sessions/YYYY/MM/DD/rollout-<时间>-<会话 ID>.jsonl`，较旧的会话会被压缩成 `.jsonl.zst`。

对话以 `response_item` 为准。`event_msg` 是同一内容的界面事件副本，收录会产生重复。
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any, ClassVar

from ..textutil import clean_text, one_line
from .base import Entry, SessionParser, render_value

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

_IGNORED_RECORDS = frozenset(
    {
        "event_msg", "world_state", "token_usage_record", "retained_context", "security_risk_score",
        "dynamic_tools_updated", "inter_agent_communication_metadata", "realtime_item",
    }
)  # fmt: skip
_IGNORED_ITEMS = frozenset(
    {
        "additional_tools", "compaction", "compaction_summary", "compaction_trigger", "configuration_update",
        "context_compaction", "ghost_snapshot", "other", "tool_search_output",
    }
)  # fmt: skip
_ITEM_TYPES = frozenset(
    {
        "message", "agent_message", "reasoning", "function_call", "function_call_output", "custom_tool_call",
        "custom_tool_call_output", "local_shell_call", "web_search_call", "tool_search_call", "image_generation_call",
    }
)  # fmt: skip

# 行首就能判断类型的记录直接跳过，不必解析可能很大的 JSON
_FAST = re.compile(rb'^\{"timestamp":"[^"]{1,40}",(?:"ordinal":\d+,)?"type":"([a-z_]+)"')
_FAST_SKIP = frozenset(name.encode() for name in _IGNORED_RECORDS)

# Codex 以 user 角色注入的上下文，标签名取自其公开源码
_INJECTED = re.compile(
    r"^\s*(?:# AGENTS\.md instructions|<(?:INSTRUCTIONS|agent_message_board_notification|apps_instructions"
    r"|budget_reminder|catalog_apps_instructions|codex_internal_context|collaboration_mode|command_sessions"
    r"|content_filter_guidance|context_window|context_window_guidance|current_time_reminder|current_time_unavailable"
    r"|environment_context|environments_instructions|external_\w+|goal_context|guardian_context_omission"
    r"|image_resize_notice|managed_developer_instructions|model_catalog|model_catalog_change|model_instructions"
    r"|model_switch|multi_agent_mode|permissions instructions|persistent_mode|personality_spec|plugins_instructions"
    r"|realtime_conversation|realtime_delegation|recommended_plugins|rollout_budget|skill|skills_instructions"
    r"|subagent_notification|thread_defaults|tools|turn_aborted|user_instructions|user_shell_command"
    r"|user_verification_notice)\b)"
)
_CWD_TAG = re.compile(r"<cwd>([^<]+)</cwd>")


class CodexParser(SessionParser):
    source: ClassVar[str] = "codex"

    @classmethod
    def session_id_from_path(cls, path: Path) -> str:
        found = _UUID.findall(path.name)
        return found[-1] if found else super().session_id_from_path(path)

    def _skip_fast(self, line: bytes) -> bool:
        m = _FAST.match(line)
        if m and m.group(1) in _FAST_SKIP:
            self.records[m.group(1).decode()] += 1
            return True
        return False

    def _parse(self, record: dict[str, Any]) -> Iterator[Entry]:
        kind, payload = record.get("type"), record.get("payload")
        ts = self._ts(record)
        if isinstance(kind, str) and isinstance(payload, dict):
            self.records[kind] += 1
            if kind == "session_meta":
                self._session_meta(payload)
            elif kind == "turn_context":
                self._saw_cwd(payload.get("cwd"))
            elif kind == "response_item":
                yield from self._item(ts, payload)
            elif kind == "compacted":
                if isinstance(payload.get("message"), str):
                    yield self._entry(ts, "system", "meta", payload["message"])
            elif kind == "inter_agent_communication":
                yield self._entry(ts, "agent", "text", _content_text(payload.get("content")))
            elif kind not in _IGNORED_RECORDS:
                self.unrecognized[kind] += 1
        elif isinstance(kind, str) and kind in _ITEM_TYPES | _IGNORED_ITEMS:
            # 2025 年早期格式：没有外层信封，每行直接是一个条目
            self.records["response_item"] += 1
            yield from self._item(ts, record)
        elif kind is None and "id" in record and "timestamp" in record:
            self.records["session_meta"] += 1
            self._session_meta(record)
        elif "record_type" in record:
            self.records["state"] += 1
        else:
            self.unrecognized[kind if isinstance(kind, str) else "(no type)"] += 1

    def _session_meta(self, meta: dict[str, Any]) -> None:
        self._saw_cwd(meta.get("cwd"))
        st = self.state
        # 分叉会话会带上父会话的 session_meta，只认第一条
        if st.meta_seen:
            return
        st.meta_seen = True
        if isinstance(meta.get("id"), str) and _UUID.fullmatch(meta["id"]):
            st.session_id = meta["id"]
        git = meta.get("git")
        if isinstance(git, dict):
            self._saw_branch(git.get("branch"))
        source = meta.get("source")
        if isinstance(source, dict) and "subagent" in source or source == "subagent":
            st.is_subagent = True
            detail = source["subagent"] if isinstance(source, dict) else None
            spawn = detail.get("thread_spawn") if isinstance(detail, dict) else None
            nested = spawn.get("parent_thread_id") if isinstance(spawn, dict) else None
            parent = meta.get("parent_thread_id") or nested
            st.parent_id = one_line(clean_text(parent), 120) if isinstance(parent, str) else ""

    def _item(self, ts: int, item: dict[str, Any]) -> Iterator[Entry]:
        kind = item.get("type")
        if not isinstance(kind, str):
            self.unrecognized["response_item/(no type)"] += 1
        elif kind == "message":
            yield from self._message(ts, item)
        elif kind == "agent_message":
            yield self._entry(ts, "agent", "text", _content_text(item.get("content")))
        elif kind == "reasoning":
            text = "\n\n".join(filter(None, (_content_text(item.get("summary")), _content_text(item.get("content")))))
            yield self._entry(ts, "assistant", "thinking", text)
        elif kind in ("function_call", "custom_tool_call", "tool_search_call"):
            name = str(item.get("name") or kind)
            args = item.get("input") if kind == "custom_tool_call" else _parse_args(item.get("arguments"))
            self._saw_workdir(args)
            text = render_value(args) if args is not None else ""
            yield self._entry(ts, "assistant", "tool_call", text or name, name)
        elif kind == "local_shell_call":
            action = item.get("action")
            command = action.get("command") if isinstance(action, dict) else None
            self._saw_workdir(action)
            text = " ".join(map(str, command)) if isinstance(command, list) else render_value(action)
            yield self._entry(ts, "assistant", "tool_call", text, "local_shell")
        elif kind == "web_search_call":
            action = item.get("action")
            yield self._entry(ts, "assistant", "tool_call", render_value(action) if action else "", "web_search")
        elif kind == "image_generation_call":
            yield self._entry(ts, "assistant", "tool_call", str(item.get("revised_prompt") or "[image]"), "image_generation")
        elif kind in ("function_call_output", "custom_tool_call_output"):
            yield self._entry(ts, "tool", "tool_result", _output_text(item.get("output")))
        elif kind not in _IGNORED_ITEMS:
            self.unrecognized[f"response_item/{kind}"] += 1

    def _saw_workdir(self, args: object) -> None:
        """单条命令可以指定自己的工作目录，排除规则也要考虑它。相对路径以会话目录为基准。"""
        for key in ("workdir", "cwd", "working_directory") if isinstance(args, dict) else ():
            path = args.get(key)
            if isinstance(path, str) and path:
                full = os.path.normpath(os.path.join(self.state.cwd or "", path))
                if os.path.isabs(full):
                    self._saw_cwd(full, primary=False)

    def _message(self, ts: int, item: dict[str, Any]) -> Iterator[Entry]:
        role = item.get("role")
        content = item.get("content")
        parts = [{"text": content}] if isinstance(content, str) else content
        body: list[str] = []
        for part in parts if isinstance(parts, list) else []:
            if not isinstance(part, dict):
                continue
            text = part.get("text")
            if not isinstance(text, str):
                body.append(_marker(part))
            elif role == "user" and _INJECTED.match(text):
                for cwd in _CWD_TAG.findall(text):
                    self._saw_cwd(cwd.strip())
                yield self._entry(ts, "user", "meta", text)
            else:
                body.append(text)
        if body:
            known = role if role in ("user", "assistant") else "system"
            yield self._entry(ts, known, "text" if known != "system" else "meta", "\n".join(body))


def _marker(part: dict[str, Any]) -> str:
    """图片、音频等内容只留类型标记。"""
    return f"[{str(part.get('type', 'attachment')).removeprefix('input_')[:40]}]"


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join(p["text"] for p in content if isinstance(p, dict) and isinstance(p.get("text"), str))


def _parse_args(args: Any) -> Any:
    """函数参数是 JSON 字符串，解析失败时保留原文。"""
    if not isinstance(args, str):
        return args
    try:
        parsed = json.loads(args)
    except (ValueError, RecursionError):
        return args
    return parsed if isinstance(parsed, (dict, list)) else args


def _output_text(output: Any) -> str:
    if isinstance(output, str):
        if output.startswith('{"output"'):
            try:
                inner = json.loads(output).get("output")
            except (ValueError, RecursionError, AttributeError):
                return output
            return inner if isinstance(inner, str) else output
        return output
    if isinstance(output, dict):
        return _output_text(output.get("content") or output.get("output"))
    if isinstance(output, list):
        return "\n".join(p["text"] if isinstance(p.get("text"), str) else _marker(p) for p in output if isinstance(p, dict))
    return ""
