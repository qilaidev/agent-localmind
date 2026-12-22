"""查询层：列出、检索和读取会话。CLI 与 MCP 共用。"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import AppConfig, _norm, is_under
from .constants import SNIPPET_CHARS, TITLE_CHARS
from .errors import EnvOrPermissionError, ResourceNotFoundError, UsageError
from .index import RefreshReport, open_index, refresh
from .redact import redact
from .sources import PARSERS
from .sources.base import SessionFile, iter_lines, open_session
from .textutil import build_match, format_ms, make_snippet, one_line, parse_when, split_keywords

SOURCES = ("all", "claude", "codex")
SCOPES = ("text", "tools", "all")

_REF = re.compile(r"^(?:(claude|codex):)?(.{1,120}?)(?:@([0-9a-f]{6}))?$")
_MIN_PREFIX = 4

# (条目, 生成“从该条目第 n 个字符继续”游标的函数)
Item = tuple[dict[str, Any], Callable[[int], str]]
Progress = Callable[[int, int], None]


@dataclass
class Query:
    """一次查询的结果流。items 惰性产出，由渲染层决定取多少。"""

    name: str
    meta: dict[str, Any]
    items: Iterator[Item]
    session: dict[str, Any] | None = None
    hidden: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class Filters:
    source: str = "all"
    project: str | None = None
    since: str | None = None
    until: str | None = None
    include_subagents: bool = False


@dataclass(frozen=True)
class Runtime:
    """刷新索引时的运行参数。"""

    budget: float | None = None
    progress: Progress | None = None


# ---- 游标 ----


def _fingerprint(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:10]


def _encode_cursor(kind: str, mark: str, position: list[int]) -> str:
    raw = json.dumps([kind, mark, *position], separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_cursor(cursor: str | None, kind: str, mark: str, size: int) -> list[int] | None:
    if not cursor:
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        got_kind, got_mark, *position = data
        valid = len(position) == size and all(type(p) is int and 0 <= p < 2**63 for p in position)
    except (ValueError, TypeError) as exc:
        raise UsageError("Invalid cursor.", "INVALID_CURSOR") from exc
    if got_kind != kind or not valid:
        raise UsageError("Invalid cursor.", "INVALID_CURSOR")
    if got_mark != mark:
        raise UsageError("Cursor belongs to a different query. Repeat the original arguments with it.", "INVALID_CURSOR")
    return position


# ---- 会话筛选 ----


def _project_matcher(value: str | None) -> Callable[[str | None], bool]:
    """含路径分隔符时按目录前缀匹配，否则按项目路径的子串匹配。"""
    if value is None:
        return lambda _p: True
    value = value.strip()
    if not value:
        raise UsageError("Project filter is empty.")
    if value.startswith("~") or "/" in value or value in (".", ".."):
        root = Path(value).expanduser().absolute()
        cfg = AppConfig(include_projects=(str(root), str(root.resolve())))
        return lambda p: p is not None and is_under(p, cfg._include)
    needle = _norm(value).casefold()
    return lambda p: p is not None and needle in _norm(p).casefold()


def _duplicated(conn: sqlite3.Connection) -> set[tuple[str, str]]:
    rows = conn.execute("SELECT source, session_id FROM files WHERE status='ok' GROUP BY source, session_id HAVING count(*) > 1")
    return {(r[0], r[1]) for r in rows}


def _display_id(row: sqlite3.Row, dup: set[tuple[str, str]]) -> str:
    """同一会话 ID 可能对应多个文件（分段记录、不同项目目录），此时附加路径指纹来区分。"""
    base = f"{row['source']}:{row['session_id']}"
    return f"{base}@{_path_tag(row)}" if (row["source"], row["session_id"]) in dup else base


def _path_tag(row: sqlite3.Row) -> str:
    return hashlib.sha256(row["key"].encode("utf-8", "surrogateescape")).hexdigest()[:6]


def _select_files(conn: sqlite3.Connection, f: Filters) -> dict[int, sqlite3.Row]:
    if f.source not in SOURCES:
        raise UsageError(f"Unknown source {f.source!r}. Use one of: {', '.join(SOURCES)}.")
    match = _project_matcher(f.project)
    return {
        r["id"]: r
        for r in conn.execute("SELECT * FROM files WHERE status='ok'")
        if (f.source == "all" or r["source"] == f.source)
        and (f.include_subagents or not r["is_subagent"])
        and match(r["project"])
    }


def _describe(row: sqlite3.Row, dup: set[tuple[str, str]]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "session_id": _display_id(row, dup),
        "title": one_line(row["title"], TITLE_CHARS) or "(untitled)",
        "project": one_line(row["project"], 300) if row["project"] else None,
        "branch": one_line(row["branch"], 100) or None,
        "started": format_ms(row["started"]),
        "updated": format_ms(row["updated"]),
        "messages": row["messages"],
        "entries": row["entries"],
    }
    if row["is_subagent"]:
        out["subagent_of"] = one_line(row["parent_id"], 120) or "unknown"
    return out


def _resolve(conn: sqlite3.Connection, ref: str) -> sqlite3.Row:
    m = _REF.match(ref.strip())
    if not m:
        raise UsageError(f"Invalid session id {one_line(ref, 80)!r}. Use an id from the session list, or its first characters.")
    source, prefix, tag = m.groups()
    rows = [
        r
        for r in conn.execute("SELECT * FROM files WHERE status='ok' AND substr(session_id, 1, ?)=?", (len(prefix), prefix))
        if (source is None or r["source"] == source) and (tag is None or _path_tag(r) == tag)
    ]
    exact = [r for r in rows if r["session_id"] == prefix]
    if not exact and len(prefix) < _MIN_PREFIX:
        raise UsageError(f"Session id prefix {prefix!r} is too short. Give at least {_MIN_PREFIX} characters.")
    rows = exact or rows
    if not rows:
        raise ResourceNotFoundError(f"No session matches {one_line(ref, 80)!r} within the configured scope.")
    if len(rows) > 1:
        dup = _duplicated(conn)
        names = ", ".join(_display_id(r, dup) for r in rows[:8])
        raise UsageError(f"{len(rows)} sessions match {one_line(ref, 80)!r}: {names}", "AMBIGUOUS_SESSION")
    return rows[0]


# ---- 三个查询 ----


def list_sessions(conn: sqlite3.Connection, cfg: AppConfig, f: Filters, cursor: str | None, rt: Runtime) -> Query:
    since, until = parse_when(f.since), parse_when(f.until, end_of_day=True)
    mark = _fingerprint(f.source, f.project, f.since, f.until, f.include_subagents)
    start = _decode_cursor(cursor, "l", mark, 2)
    report = refresh(conn, cfg, budget=rt.budget, progress=rt.progress)
    dup = _duplicated(conn)
    rows = [
        r
        for r in _select_files(conn, f).values()
        if (since is None or r["updated"] >= since) and (until is None or r["started"] <= until)
    ]
    rows.sort(key=lambda r: (r["updated"], r["id"]), reverse=True)

    def items() -> Iterator[Item]:
        for r in rows:
            position = [r["updated"], r["id"]]
            if start is None or position <= start:
                yield _describe(r, dup), lambda _n, p=position: _encode_cursor("l", mark, p)

    return Query("sessions", {"total": len(rows), "warnings": report.warnings()}, items())


def search(
    conn: sqlite3.Connection,
    cfg: AppConfig,
    query: str,
    f: Filters,
    *,
    scope: str,
    session: str | None,
    cursor: str | None,
    rt: Runtime,
) -> Query:
    if scope not in SCOPES:
        raise UsageError(f"Unknown scope {scope!r}. Use one of: {', '.join(SCOPES)}.")
    keywords = split_keywords(query)
    match = build_match(keywords)
    since, until = parse_when(f.since), parse_when(f.until, end_of_day=True)
    mark = _fingerprint(query, scope, session, f.source, f.project, f.since, f.until, f.include_subagents)
    start = _decode_cursor(cursor, "s", mark, 3)
    report = refresh(conn, cfg, budget=rt.budget, progress=rt.progress, prefer=_prefer(session))
    dup = _duplicated(conn)
    if session is not None:
        row = _resolve(conn, session)
        files = {row["id"]: row}
    else:
        files = _select_files(conn, f)

    sql = (
        "SELECT e.file_id, e.seq, e.ts, e.role, e.kind, e.tool_name, e.text FROM fts"
        " JOIN entries e ON e.id = fts.rowid WHERE fts MATCH ? AND e.file_id IN (SELECT value FROM json_each(?))"
    )
    params: list[Any] = [match, json.dumps(list(files))]
    if scope != "all":
        sql += " AND e.kind = 'text'" if scope == "text" else " AND e.kind != 'text'"
    if since is not None:
        sql += " AND e.ts >= ?"
        params.append(since)
    if until is not None:
        sql += " AND e.ts <= ?"
        params.append(until)
    if start is not None:
        sql += " AND (e.ts, e.file_id, e.seq) <= (?, ?, ?)"
        params.extend(start)
    sql += " ORDER BY e.ts DESC, e.file_id DESC, e.seq DESC"

    def items() -> Iterator[Item]:
        for r in conn.execute(sql, params):
            row = files[r["file_id"]]
            item = {
                "session_id": _display_id(row, dup),
                "seq": r["seq"],
                "time": format_ms(r["ts"]),
                "role": r["role"],
                "kind": r["kind"],
                "tool_name": r["tool_name"] or None,
                "project": one_line(row["project"], 300) if row["project"] else None,
                "title": one_line(row["title"], TITLE_CHARS) or "(untitled)",
                "snippet": make_snippet(r["text"], keywords, SNIPPET_CHARS),
            }
            position = [r["ts"], r["file_id"], r["seq"]]
            yield {k: v for k, v in item.items() if v is not None}, lambda _n, p=position: _encode_cursor("s", mark, p)

    return Query("matches", {"scope": scope, "warnings": report.warnings()}, items())


def _prefer(session: str | None) -> str | None:
    m = _REF.match(session.strip()) if session else None
    return m.group(2) if m else None


def read_session(
    conn: sqlite3.Connection,
    cfg: AppConfig,
    ref: str,
    *,
    from_seq: int = 0,
    tools: bool = False,
    thinking: bool = False,
    injected: bool = False,
    raw: bool = False,
    cursor: str | None = None,
    rt: Runtime,
) -> Query:
    mark = _fingerprint(ref, tools, thinking, injected, raw)
    start = _decode_cursor(cursor, "r", mark, 2) or [max(0, from_seq), 0]
    report: RefreshReport = refresh(conn, cfg, budget=rt.budget, progress=rt.progress, prefer=_prefer(ref))
    row = _resolve(conn, ref)
    wanted = {"text"}
    wanted |= {"tool_call", "tool_result"} if tools else set()
    wanted |= {"thinking"} if thinking else set()
    wanted |= {"meta"} if injected else set()
    hidden = dict.fromkeys(("tool_call", "tool_result", "thinking", "meta"), 0)

    def items() -> Iterator[Item]:
        path = Path(row["path"])
        file = SessionFile(row["source"], path, row["key"], row["size"], row["mtime_ns"], bool(row["compressed"]))
        parser = PARSERS[row["source"]](path)
        # 有范围规则时只读到索引核对过的位置，之后追加的内容可能已进入被排除的目录
        verified = row["offset"] if cfg.restricts_projects else None
        checked = 0
        try:
            with open_session(file) as fh:
                for line, offset in iter_lines(fh):
                    if verified is not None and offset > verified:
                        return
                    entries = parser.feed(line)
                    # 文件也可能在索引之后被整体改写，再核对一遍目录
                    if len(parser.state.seen_cwds) != checked:
                        checked = len(parser.state.seen_cwds)
                        if cfg.verdict(parser.state.cwd, parser.state.seen_cwds) == "denied":
                            return
                    for e in entries:
                        if e.seq < start[0]:
                            continue
                        if e.kind not in wanted:
                            hidden[e.kind] += 1
                            continue
                        text = e.text if raw else redact(e.text)
                        skip = start[1] if e.seq == start[0] else 0
                        item = {
                            "seq": e.seq,
                            "time": format_ms(e.ts),
                            "role": e.role,
                            "kind": e.kind,
                            "tool_name": one_line(e.tool_name, 100) or None,
                            "text": text[skip:],
                        }
                        if skip:
                            item["continued_from_char"] = skip
                        clean = {k: v for k, v in item.items() if v is not None}
                        yield clean, lambda n, s=e.seq, base=skip: _encode_cursor("r", mark, [s, base + n])
        except OSError as exc:
            raise EnvOrPermissionError(f"Cannot read session file: {exc.strerror or exc}") from exc

    meta = {"redacted": not raw, "warnings": report.warnings()}
    return Query("entries", meta, items(), _describe(row, _duplicated(conn)), hidden)


__all__ = ["Filters", "Query", "Runtime", "list_sessions", "open_index", "read_session", "search"]
