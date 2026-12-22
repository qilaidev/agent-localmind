"""环境自检。只输出计数和状态，不输出会话内容、标题、会话 ID 或项目名。"""

from __future__ import annotations

import platform
import re
import sqlite3
import stat
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

from . import __version__
from .config import AppConfig
from .constants import home
from .index import index_files
from .sources import PARSERS, detect_gemini
from .sources.base import ScanStats, discover, iter_lines, open_session, zstd_backend

# 只有形如类型标识的名称才会显示，防止异常数据把内容带进输出
_TYPE_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_/-]{0,60}$|^\(no type\)$")


def _tilde(path: Path) -> str:
    try:
        return "~/" + path.relative_to(home()).as_posix()
    except ValueError:
        return str(path)


def _fts5_available() -> bool:
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE VIRTUAL TABLE t USING fts5(a, content='', tokenize='ascii')")
        return True
    except sqlite3.Error:
        return False
    finally:
        conn.close()


def _safe_names(counter: Counter[str]) -> dict[str, int]:
    out: Counter[str] = Counter()
    for name, count in counter.items():
        out[name if _TYPE_NAME.match(name) else "(other)"] += count
    return dict(sorted(out.items(), key=lambda kv: (-kv[1], kv[0])))


def run_doctor(cfg: AppConfig, *, deep: bool = False) -> dict[str, Any]:
    decoder = zstd_backend()
    problems: list[str] = []
    fts5 = _fts5_available()
    if not fts5:
        problems.append("SQLite in this Python build has no FTS5 support.")

    sources: dict[str, Any] = {}
    for source in cfg.sources:
        stats = ScanStats()
        roots = cfg.roots(source)
        files = [f for root in roots if root.is_dir() for f in discover(source, root, stats)]
        info: dict[str, Any] = {
            "directories": [{"path": _tilde(r), "exists": r.is_dir()} for r in roots],
            "session_files": stats.files,
            "bytes": stats.bytes,
            "compressed_files": stats.compressed,
            "symlinks_skipped": stats.symlinks_skipped,
            "unreadable_dirs": stats.unreadable_dirs,
        }
        if stats.compressed and decoder is None:
            problems.append(f"{stats.compressed} compressed {source} sessions need a zstd decoder.")
        if deep:
            info["content"] = _deep(source, files, cfg, decoder is not None)
        sources[source] = info
    if not any(d["exists"] for s in sources.values() for d in s["directories"]):
        problems.append("No session directory found.")

    indexes = [p for p in index_files(cfg.index_dir) if p.name.endswith(".sqlite3")]
    loose = sum(1 for p in index_files(cfg.index_dir) if stat.S_IMODE(p.lstat().st_mode) & 0o077)
    if loose:
        problems.append(f"{loose} index files are readable by other users. Run `agent-localmind clean`.")
    return {
        "ok": not problems,
        "problems": problems,
        "version": __version__,
        "python": platform.python_version(),
        "platform": sys.platform,
        "sqlite": sqlite3.sqlite_version,
        "fts5": fts5,
        "zstd_decoder": decoder,
        "config": {
            "origin": cfg.origin,
            "include_projects": len(cfg.include_projects),
            "exclude_projects": len(cfg.exclude_projects),
        },
        "sources": sources,
        "unsupported": detect_gemini(),
        "index": {
            "directory": _tilde(cfg.index_dir),
            "files": len(indexes),
            "bytes": sum(p.lstat().st_size for p in index_files(cfg.index_dir)),
        },
    }


def _deep(source: str, files: list[Any], cfg: AppConfig, can_decode: bool) -> dict[str, Any]:
    """逐个解析全部会话并计数，用来确认解析器能否识别本机的数据格式。"""
    began = time.monotonic()
    totals: Counter[str] = Counter()
    kinds: Counter[str] = Counter()
    records: Counter[str] = Counter()
    unknown: Counter[str] = Counter()
    for f in files:
        if f.compressed and not can_decode:
            totals["skipped_compressed"] += 1
            continue
        parser = PARSERS[source](f.path)
        try:
            with open_session(f) as fh:
                for raw, _offset in iter_lines(fh):
                    kinds.update(e.kind for e in parser.feed(raw))
        except Exception:
            totals["unreadable"] += 1
            continue
        records += parser.records
        unknown += parser.unrecognized
        totals["malformed_lines"] += parser.malformed
        verdict = cfg.verdict(parser.state.cwd, parser.state.seen_cwds)
        if verdict != "ok":
            totals["excluded_by_config"] += 1
        elif not parser.state.next_seq:
            totals["without_conversation"] += 1
        else:
            totals["subagent_sessions" if parser.state.is_subagent else "sessions"] += 1
            totals["without_project"] += parser.state.cwd is None
    return {
        **{k: totals[k] for k in ("sessions", "subagent_sessions", "without_conversation", "excluded_by_config")},
        **{k: totals[k] for k in ("without_project", "unreadable", "skipped_compressed", "malformed_lines")},
        "entries": dict(sorted(kinds.items())),
        "records": sum(records.values()),
        "unrecognized_records": _safe_names(unknown),
        "seconds": round(time.monotonic() - began, 1),
    }
