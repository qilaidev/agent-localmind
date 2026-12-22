"""会话解析的公共接口与文件读取。"""

from __future__ import annotations

import importlib
import json
import os
import re
import shutil
import subprocess
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, ClassVar

from ..constants import TITLE_CHARS
from ..redact import is_sensitive_key, redact_head
from ..textutil import clean_text, one_line, to_ms

# text：对话正文；meta：工具注入的上下文、系统提示、压缩摘要等，默认不显示也不索引
_MARKER_ONLY = re.compile(r"^(?:\[\w+\]\s*)+$")
KINDS = ("text", "tool_call", "tool_result", "thinking", "meta")


@dataclass
class Entry:
    """会话里的一个片段。seq 由解析顺序决定，索引和实时读取得到的编号一致。"""

    seq: int
    ts: int
    role: str
    kind: str
    text: str
    tool_name: str = ""


@dataclass
class SessionState:
    """会话元数据，同时是增量解析的断点，会以 JSON 存进索引，因此标题必须先脱敏。"""

    session_id: str = ""
    cwd: str | None = None
    seen_cwds: list[str] = field(default_factory=list)
    current_cwd: str = ""
    branch: str = ""
    custom_title: str = ""
    ai_title: str = ""
    first_user: str = ""
    started: int = 0
    updated: int = 0
    is_subagent: bool = False
    parent_id: str = ""
    next_seq: int = 0
    messages: int = 0
    meta_seen: bool = False

    @property
    def title(self) -> str:
        return self.custom_title or self.ai_title or self.first_user

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)

    @classmethod
    def from_json(cls, raw: str) -> SessionState:
        return cls(**json.loads(raw))


class SessionParser:
    """逐行解析一个会话文件。子类只需实现 `_parse`。"""

    source: ClassVar[str] = ""

    def __init__(self, path: Path, state: SessionState | None = None) -> None:
        self.path = path
        self.state = state or SessionState(session_id=self.session_id_from_path(path))
        # 仅供 doctor 统计
        self.records: Counter[str] = Counter()
        self.unrecognized: Counter[str] = Counter()
        self.malformed = 0

    @classmethod
    def session_id_from_path(cls, path: Path) -> str:
        return one_line(clean_text(path.name.split(".jsonl", 1)[0]), 120)

    def feed(self, raw: bytes) -> list[Entry]:
        """解析一行，坏行只计数，不中断整个会话。"""
        line = raw.strip()
        if not line or self._skip_fast(line):
            return []
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            self.malformed += 1
            return []
        if not isinstance(record, dict):
            self.malformed += 1
            return []
        seq = self.state.next_seq
        try:
            return [e for e in self._parse(record) if e.text]
        except Exception:
            # 字段类型出乎意料时只丢弃这一行，并恢复编号，保证索引与实时读取一致
            self.state.next_seq = seq
            self.malformed += 1
            return []

    def _skip_fast(self, line: bytes) -> bool:
        """子类可在解析 JSON 之前跳过确定无用的行。"""
        return False

    def _parse(self, record: dict[str, Any]) -> Iterator[Entry]:
        raise NotImplementedError

    # ---- 子类使用的辅助方法 ----

    def _entry(self, ts: int, role: str, kind: str, text: str, tool_name: str = "") -> Entry:
        st = self.state
        text = clean_text(text).strip("\n")
        entry = Entry(st.next_seq, ts, role, kind, text if text.strip() else "", clean_text(tool_name)[:100])
        if not entry.text:
            return entry
        st.next_seq += 1
        if ts:
            st.started = min(st.started or ts, ts)
            st.updated = max(st.updated, ts)
        if kind == "text":
            st.messages += 1
            if role == "user" and not st.first_user and not _MARKER_ONLY.match(entry.text):
                st.first_user = self._title(entry.text)
        return entry

    def _title(self, text: str) -> str:
        return one_line(redact_head(clean_text(text[:20_000]), 2000), TITLE_CHARS)

    def _saw_cwd(self, cwd: object, *, primary: bool = True) -> None:
        """记录会话进入过的目录。primary 为 False 时只用于排除判断，不作为会话的项目目录。"""
        if not isinstance(cwd, str) or not cwd:
            return
        cwd = clean_text(cwd)
        st = self.state
        if primary:
            st.current_cwd = cwd
            if st.cwd is None:
                st.cwd = cwd
        if cwd not in st.seen_cwds:
            st.seen_cwds.append(cwd)

    def _saw_branch(self, branch: object) -> None:
        if isinstance(branch, str):
            self.state.branch = one_line(clean_text(branch), 100)

    @staticmethod
    def _ts(record: dict[str, Any]) -> int:
        return to_ms(record.get("timestamp"))


_MAX_DEPTH = 20


def render_value(value: Any, indent: int = 0) -> str:
    """把工具参数渲染成可读、可检索的文本。

    不直接输出 JSON，因为转义后的 `\\n` 会和下一个单词粘在一起，导致搜不到。
    """
    if indent > _MAX_DEPTH:
        return "…"
    pad = "  " * indent
    if isinstance(value, dict):
        lines = []
        for k, v in value.items():
            if isinstance(v, str) and is_sensitive_key(str(k)):
                lines.append(f"{pad}{k}: {json.dumps(v, ensure_ascii=False)}")
            elif isinstance(v, list) and v and all(isinstance(i, str) for i in v) and is_sensitive_key(str(k)):
                lines += [f"{pad}{k}: {json.dumps(i, ensure_ascii=False)}" for i in v]
            elif isinstance(v, (dict, list)) and v:
                lines.append(f"{pad}{k}:\n{render_value(v, indent + 1)}")
            elif isinstance(v, str) and "\n" in v:
                lines.append(f"{pad}{k}:\n{v}")
            else:
                lines.append(f"{pad}{k}: {render_value(v)}")
        return "\n".join(lines)
    if isinstance(value, list):
        return "\n".join(
            f"{pad}-\n{render_value(v, indent + 1)}" if isinstance(v, (dict, list)) and v else f"{pad}- {render_value(v)}"
            for v in value
        )
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


# ---- 文件发现与读取 ----


@dataclass(frozen=True)
class SessionFile:
    source: str
    path: Path  # 实际文件
    key: str  # 逻辑路径，压缩与未压缩共用
    size: int
    mtime_ns: int
    compressed: bool


@dataclass
class ScanStats:
    files: int = 0
    bytes: int = 0
    compressed: int = 0
    symlinks_skipped: int = 0
    unreadable_dirs: int = 0


def discover(source: str, root: Path, stats: ScanStats | None = None) -> list[SessionFile]:
    """递归查找会话文件，不跟随目录内的符号链接。同一会话同时存在两种形态时取未压缩的。"""
    stats = stats if stats is not None else ScanStats()
    found: dict[str, SessionFile] = {}
    pending = [str(root)]
    while pending:
        directory = pending.pop()
        try:
            entries = list(os.scandir(directory))
        except OSError:
            stats.unreadable_dirs += 1
            continue
        for item in entries:
            name = item.name
            is_session = name.endswith((".jsonl", ".jsonl.zst"))
            if item.is_symlink():
                stats.symlinks_skipped += is_session or os.path.isdir(item.path)
                continue
            if item.is_dir(follow_symlinks=False):
                pending.append(item.path)
                continue
            if not is_session or not item.is_file(follow_symlinks=False):
                continue
            try:
                info = item.stat(follow_symlinks=False)
            except OSError:
                continue
            compressed = name.endswith(".zst")
            key = item.path[:-4] if compressed else item.path
            if compressed and key in found:
                continue
            found[key] = SessionFile(source, Path(item.path), key, info.st_size, info.st_mtime_ns, compressed)
    for f in found.values():
        stats.files += 1
        stats.bytes += f.size
        stats.compressed += f.compressed
    return list(found.values())


def zstd_backend() -> str | None:
    """可用的 zstd 解压方式。Codex 会把较旧的会话压缩成 .jsonl.zst。

    不使用 zstandard 包：它遇到被截断的文件不报错，会悄悄丢掉后半段。
    """
    for name in ("compression.zstd", "backports.zstd"):
        try:
            importlib.import_module(name)
            return name
        except ImportError:
            continue
    return "zstd" if shutil.which("zstd") else None


@contextmanager
def _open_zstd(path: Path) -> Iterator[BinaryIO]:
    backend = zstd_backend()
    if backend is None:
        raise OSError("no zstd decoder available")
    if backend == "zstd":
        # 参数以列表传递，不经过 shell；-- 之后的路径不会被当成选项
        proc = subprocess.Popen(
            [shutil.which("zstd") or "zstd", "-dcq", "--", str(path)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        assert proc.stdout is not None
        finished = False
        try:
            yield proc.stdout  # type: ignore[misc]
            finished = not proc.stdout.read(1)
        finally:
            if not finished:
                proc.kill()
            proc.stdout.close()
            code = proc.wait()
        if finished and code != 0:
            raise OSError(f"zstd exited with status {code}")
        return
    module = importlib.import_module(backend)
    try:
        with module.open(path, "rb") as fh:
            yield fh
    except (module.ZstdError, EOFError) as exc:
        raise OSError(f"zstd decode failed: {exc}") from exc


@contextmanager
def open_session(file: SessionFile) -> Iterator[BinaryIO]:
    """以只读方式打开会话，压缩文件会边读边解压。解压出错时在退出上下文时抛出 OSError。"""
    if file.compressed:
        with _open_zstd(file.path) as fh:
            yield fh
    else:
        with open(file.path, "rb") as fh:
            yield fh


def iter_lines(fh: BinaryIO, offset: int = 0) -> Iterator[tuple[bytes, int]]:
    """逐行产出 (内容, 该行之后的偏移)。

    末行没有换行符时，若已是完整 JSON 就照常返回，否则视为仍在写入，留给下次。
    """
    for raw in fh:
        if not raw.endswith(b"\n"):
            try:
                json.loads(raw)
            except (ValueError, RecursionError):
                return
        offset += len(raw)
        yield raw, offset
