"""命令行入口。"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Callable
from typing import Any

from . import __version__
from .config import AppConfig
from .constants import (
    DEFAULT_LIMIT,
    DEFAULT_READ_LIMIT,
    ENV_CONFIG,
    EXIT_INTERNAL_DB_ERROR,
    EXIT_SUCCESS,
    EXIT_USAGE_ERROR,
    MAX_READ_LIMIT,
)
from .doctor import run_doctor
from .errors import AgentLocalMindError, UsageError
from .formatter import render, to_json
from .index import clean
from .mcp_server import serve
from .service import SCOPES, SOURCES, Filters, Runtime, list_sessions, open_index, read_session, search


class _Parser(argparse.ArgumentParser):
    """参数错误统一走 UsageError，退出码为 1。"""

    def error(self, message: str) -> None:  # type: ignore[override]
        raise UsageError(message)


def _positive(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        number = 0
    if number < 1:
        raise argparse.ArgumentTypeError(f"expected a positive integer, got {value!r}")
    return number


def _non_negative(value: str) -> int:
    return 0 if value == "0" else _positive(value)


def _build_parser() -> argparse.ArgumentParser:
    common = _Parser(add_help=False)
    common.add_argument(
        "--config",
        metavar="PATH",
        help=f"Config file. Must exist when given (also read from ${ENV_CONFIG}).",
    )
    output = _Parser(add_help=False)
    output.add_argument("--format", choices=("md", "json"), default="md", help="Output format (default: md).")
    output.add_argument("--max-chars", type=_non_negative, default=0, help="Cap the output size, 0 means no cap.")
    output.add_argument("--cursor", help="Continue from a previous next_cursor. Keep the other arguments unchanged.")

    filters = _Parser(add_help=False)
    filters.add_argument("--source", choices=SOURCES, default="all", help="Only sessions from this tool.")
    filters.add_argument("--project", help="Directory prefix (contains a slash) or a substring of the project path.")
    filters.add_argument("--since", help="30m, 12h, 7d, 2w, YYYY-MM-DD or an ISO timestamp.")
    filters.add_argument("--until", help="Same formats as --since. A plain date includes that whole day.")
    filters.add_argument("--include-subagents", action="store_true", help="Also include sub-agent sessions.")
    filters.add_argument("--limit", type=_positive, default=DEFAULT_LIMIT, help=f"Items per page (default: {DEFAULT_LIMIT}).")

    parser = _Parser(prog="agent-localmind", description="Read-only search over local Claude Code and Codex sessions.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    p = sub.add_parser("doctor", parents=[common], help="Check the environment. Prints counts only.")
    p.add_argument("--deep", action="store_true", help="Parse every session and count record types.")

    sub.add_parser("sessions", parents=[common, filters, output], help="List sessions, most recent first.")

    p = sub.add_parser("search", parents=[common, filters, output], help="Search messages. All keywords must match.")
    p.add_argument("query", nargs="+", help="Keywords. Use '\"two words\"' for an exact phrase.")
    p.add_argument("--scope", choices=SCOPES, default="text", help="Conversation text, tool calls and output, or all.")
    p.add_argument("--session", metavar="ID", help="Search inside one session.")

    p = sub.add_parser("show", parents=[common, output], help="Read one session.")
    p.add_argument("session", help="Session id or its first characters.")
    p.add_argument("--from-seq", type=_non_negative, default=0, help="Start at this entry number.")
    p.add_argument("--tools", action="store_true", help="Include tool calls and tool output.")
    p.add_argument("--thinking", action="store_true", help="Include model reasoning.")
    p.add_argument("--injected", action="store_true", help="Include context injected by the tool itself.")
    p.add_argument(
        "--limit", type=_positive, default=DEFAULT_READ_LIMIT, help=f"Entries per page (default: {DEFAULT_READ_LIMIT})."
    )
    p.add_argument("--no-redact", action="store_true", help="Print secrets as recorded.")

    sub.add_parser("clean", parents=[common], help="Delete the local index files.")
    sub.add_parser("mcp-serve", parents=[common], help="Run the read-only MCP server on stdio.")
    return parser


def _progress() -> Callable[[int, int], None] | None:
    """首次建索引可能要几分钟，在终端里显示进度。"""
    if not sys.stderr.isatty():
        return None
    began = time.monotonic()
    shown = False

    def report(done: int, total: int) -> None:
        nonlocal shown
        if done < total and time.monotonic() - began > 0.5:
            shown = True
            print(f"\rIndexing {done}/{total}", end="", file=sys.stderr, flush=True)
        elif done == total and shown:
            print("\r\x1b[K", end="", file=sys.stderr, flush=True)

    return report


def _run(args: argparse.Namespace) -> str:
    cfg = AppConfig.load(args.config)
    if args.command == "doctor":
        return to_json(run_doctor(cfg, deep=args.deep))
    if args.command == "clean":
        return to_json(clean(cfg.index_dir))

    rt = Runtime(progress=_progress())
    fmt = "json" if args.format == "json" else "markdown"
    with open_index(cfg) as conn:
        if args.command == "show":
            query = read_session(
                conn,
                cfg,
                args.session,
                from_seq=args.from_seq,
                tools=args.tools,
                thinking=args.thinking,
                injected=args.injected,
                raw=args.no_redact,
                cursor=args.cursor,
                rt=rt,
            )
            return render(query, fmt=fmt, limit=min(args.limit, MAX_READ_LIMIT), max_chars=_cap(args.max_chars))
        filters = Filters(args.source, args.project, args.since, args.until, args.include_subagents)
        if args.command == "sessions":
            query = list_sessions(conn, cfg, filters, args.cursor, rt)
        else:
            query = search(
                conn,
                cfg,
                " ".join(args.query),
                filters,
                scope=args.scope,
                session=args.session,
                cursor=args.cursor,
                rt=rt,
            )
        return render(query, fmt=fmt, limit=args.limit, max_chars=_cap(args.max_chars))


def _cap(value: int) -> int:
    if value and value < 4000:
        raise UsageError("--max-chars must be 0 or at least 4000.")
    return value


def _utf8_streams() -> None:
    """避免 LANG=C 等环境下输出中文时报错。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure:
            reconfigure(encoding="utf-8", errors="replace")


def _ensure_utf8_mode() -> None:
    """文件系统编码是 ASCII 时，中文参数、路径和 HOME 都会解码错误，换用 UTF-8 模式重新启动。

    LC_ALL=C 时 Python 会自动启用该模式，只有再设置 PYTHONUTF8=0 才会走到这里。
    """
    if sys.getfilesystemencoding() == "ascii" and sys.executable:
        os.execv(sys.executable, [sys.executable, "-X", "utf8", *sys.orig_argv[1:]])


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        _ensure_utf8_mode()
    _utf8_streams()
    try:
        args = _build_parser().parse_args(argv)
        if args.command == "mcp-serve":
            return serve(args.config)
        sys.stdout.write(_run(args))
        sys.stdout.flush()
        return EXIT_SUCCESS
    except AgentLocalMindError as exc:
        _print_error(exc.to_dict())
        return exc.exit_code
    except BrokenPipeError:
        # 下游（如 head）提前关闭管道，属于正常结束
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return EXIT_SUCCESS
    except KeyboardInterrupt:
        return 130
    except Exception as exc:  # 不输出异常详情，其中可能带有会话内容
        _print_error({"error_code": "INTERNAL_ERROR", "exit_code": EXIT_INTERNAL_DB_ERROR, "message": type(exc).__name__})
        return EXIT_INTERNAL_DB_ERROR


def _print_error(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False), file=sys.stderr)


__all__ = ["EXIT_USAGE_ERROR", "main"]
