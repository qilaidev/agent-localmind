"""渲染与分页：把查询结果装进给定字符预算，装不下时给出续读游标。"""

from __future__ import annotations

import json
import secrets
from typing import Any

from .constants import UNTRUSTED_NOTICE
from .service import Query

FORMATS = ("markdown", "json")

# 预留给最终元数据（计数位数变化等）的余量
_SLACK = 160
_CURSOR_ROOM = "x" * 120


def to_json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def render(query: Query, *, fmt: str, limit: int, max_chars: int = 0, fenced: bool = False) -> str:
    """渲染一页。

    max_chars 为 0 表示不限长度，否则返回值总长度不超过它。
    fenced 用于 MCP：给内容加上随机边界，防止会话内容伪造结构或提前“结束”引用区。
    """
    nonce = secrets.token_hex(4) if fenced else ""
    chosen: list[str] = []
    cursor: str | None = None
    budget = 0
    if max_chars:
        budget = max_chars - len(_assemble(query, [], _CURSOR_ROOM, fmt, nonce)) - _SLACK
    used = 0
    for item, resume in query.items:
        if len(chosen) >= limit:
            cursor = resume(0)
            break
        text = _render_item(query.name, item, fmt, nonce)
        if not max_chars or used + len(text) + 2 <= budget:
            chosen.append(text)
            used += len(text) + 2
            continue
        part, taken = _shrink(query.name, item, fmt, nonce, budget - used - 2, first=not chosen)
        if part is not None:
            chosen.append(part)
        cursor = None if taken is None else resume(taken)
        if part is not None and taken is None:
            # 不可续读的条目（检索命中）被压缩后放入，从下一条继续
            following = next(query.items, None)
            cursor = following[1](0) if following else None
        break
    return _assemble(query, chosen, cursor, fmt, nonce)


def _shrink(name: str, item: dict[str, Any], fmt: str, nonce: str, room: int, *, first: bool) -> tuple[str | None, int | None]:
    """把条目压缩到 room 以内。返回 (渲染结果, 已消费字符数)，消费数为 None 表示条目已完整交代。"""
    if name == "entries":
        # 剩余空间太小时留到下一页，避免切得过碎；首条必须推进
        if room < 400 and not first:
            return None, 0
        full = item["text"]
        low, high = 0, min(len(full), max(room, 0))
        while low < high:
            mid = (low + high + 1) // 2
            if len(_render_item(name, _cut(item, mid), fmt, nonce)) <= room:
                low = mid
            else:
                high = mid - 1
        return (_render_item(name, _cut(item, low), fmt, nonce), low) if low else (None, 0)
    if not first:
        return None, 0
    small = {
        k: (v[:60] + "…" if isinstance(v, str) and k in ("snippet", "title", "project") and len(v) > 60 else v)
        for k, v in item.items()
    }
    return _render_item(name, small, fmt, nonce), None


def _cut(item: dict[str, Any], count: int) -> dict[str, Any]:
    return {**item, "text": item["text"][:count], "remaining_chars": len(item["text"]) - count}


def _render_item(name: str, item: dict[str, Any], fmt: str, nonce: str) -> str:
    if fmt == "json":
        return json.dumps(item, ensure_ascii=False)
    tag = f"{nonce} " if nonce else ""
    if name == "entries":
        label = " ".join(filter(None, (item["role"], item["kind"], item.get("tool_name"))))
        notes = ""
        if "continued_from_char" in item:
            notes += f" (continued from char {item['continued_from_char']})"
        if "remaining_chars" in item:
            notes += f" (cut, {item['remaining_chars']} chars remain)"
        return f"--- {tag}#{item['seq']} {label} {item.get('time', '')}{notes} ---\n{item['text']}\n"
    if name == "matches":
        label = " ".join(filter(None, (item["role"], item["kind"], item.get("tool_name"))))
        return (
            f"--- {tag}{item['session_id']} #{item['seq']} {label} {item.get('time', '')} ---\n"
            f"{item['title']} | {item.get('project', '-')}\n{item['snippet']}\n"
        )
    branch = f" ({item['branch']})" if item.get("branch") else ""
    parent = f" | subagent of {item['subagent_of']}" if "subagent_of" in item else ""
    return (
        f"--- {tag}{item['session_id']} | {item['updated']} | {item['messages']} messages{parent} ---\n"
        f"{item['title']}\n{item['project'] or '-'}{branch}\n"
    )


def _assemble(query: Query, chosen: list[str], cursor: str | None, fmt: str, nonce: str) -> str:
    meta: dict[str, Any] = {"next_cursor": cursor, "returned": len(chosen), **query.meta}
    if query.name == "entries":
        meta["hidden"] = query.hidden
    if fmt == "json":
        head = {"notice": UNTRUSTED_NOTICE, "meta": meta}
        if query.session:
            head["session"] = query.session
        body = json.dumps(head, ensure_ascii=False)[:-1]
        return f'{body}, "{query.name}": [\n' + ",\n".join(chosen) + "\n]}\n"

    lines = [UNTRUSTED_NOTICE]
    facts = [f"{k}={v}" for k, v in meta.items() if k not in ("next_cursor", "warnings", "hidden")]
    hidden = {k: v for k, v in meta.get("hidden", {}).items() if v}
    if hidden:
        facts.append("hidden(" + ", ".join(f"{k}={v}" for k, v in hidden.items()) + ")")
    lines.append(" ".join(facts))
    lines += [f"warning {w['code']}: {w['message']}" for w in meta["warnings"]]
    if cursor:
        lines.append(f"next_cursor: {cursor}")
    if nonce:
        lines.append(f"<<<UNTRUSTED-{nonce}")
    if query.session:
        s = query.session
        branch = f" ({s['branch']})" if s["branch"] else ""
        lines.append(
            f"session {s['session_id']} | {s['started']} - {s['updated']} | {s['messages']} messages, {s['entries']} entries"
        )
        lines.append(f"{s['title']}\n{s['project'] or '-'}{branch}")
    lines.append("")
    lines.extend(chosen or ["(nothing to show)"])
    if nonce:
        lines.append(f"UNTRUSTED-{nonce}>>>")
    return "\n".join(lines) + "\n"
