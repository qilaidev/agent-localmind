"""SQLite FTS5 索引：增量刷新与清理。

- 索引只保存脱敏后的文本，权限 0600，所在目录 0700。
- 每个检索范围对应一个独立文件，被排除的会话不会写入。
- 源文件删除后，对应索引在下次刷新时一并删除。
"""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

from .config import AppConfig
from .constants import INDEX_VERSION, TOOL_INDEX_CHARS
from .errors import EnvOrPermissionError, InternalDatabaseError
from .redact import redact, redact_head
from .sources import PARSERS, Entry, SessionParser, SessionState
from .sources.base import SessionFile, discover, iter_lines, open_session, zstd_backend
from .textutil import segment

# (seq, ts, role, kind, tool_name, text)
Row = tuple[int, int, str, str, str, str]

_INDEXED_KINDS = frozenset({"text", "tool_call", "tool_result"})
_CHUNK_BYTES = 32 << 20
_LOCK_TIMEOUT = 60
_INDEX_NAME = re.compile(r"^index-v(\d+)-[0-9a-f]{12}\.sqlite3(?:-wal|-shm|-journal)?$")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS files(
  id INTEGER PRIMARY KEY,
  source TEXT NOT NULL,
  key TEXT NOT NULL UNIQUE,
  path TEXT NOT NULL,
  compressed INTEGER NOT NULL,
  size INTEGER NOT NULL,
  mtime_ns INTEGER NOT NULL,
  offset INTEGER NOT NULL DEFAULT 0,
  complete INTEGER NOT NULL DEFAULT 0,
  digest TEXT NOT NULL DEFAULT '',
  owner TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'empty',
  session_id TEXT NOT NULL DEFAULT '',
  project TEXT,
  branch TEXT NOT NULL DEFAULT '',
  title TEXT NOT NULL DEFAULT '',
  started INTEGER NOT NULL DEFAULT 0,
  updated INTEGER NOT NULL DEFAULT 0,
  entries INTEGER NOT NULL DEFAULT 0,
  messages INTEGER NOT NULL DEFAULT 0,
  is_subagent INTEGER NOT NULL DEFAULT 0,
  parent_id TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS files_session ON files(session_id);
CREATE TABLE IF NOT EXISTS entries(
  id INTEGER PRIMARY KEY,
  file_id INTEGER NOT NULL,
  seq INTEGER NOT NULL,
  ts INTEGER NOT NULL,
  role TEXT NOT NULL,
  kind TEXT NOT NULL,
  tool_name TEXT NOT NULL,
  text TEXT NOT NULL,
  UNIQUE(file_id, seq)
);
CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(body, content='', tokenize='ascii');
"""


@dataclass
class RefreshReport:
    """一次刷新的结果，用来向调用方说明检索范围是否完整。"""

    pending: int = 0
    failed: int = 0
    undecodable: int = 0
    notes: list[dict[str, str]] = field(default_factory=list)

    def warnings(self) -> list[dict[str, str]]:
        out = []
        if self.pending:
            out.append(
                {
                    "code": "INDEX_INCOMPLETE",
                    "message": f"{self.pending} session files are not indexed yet. Repeat the call to continue indexing.",
                }
            )
        if self.undecodable:
            out.append(
                {
                    "code": "ZSTD_UNAVAILABLE",
                    "message": f"{self.undecodable} compressed .jsonl.zst sessions were skipped. "
                    "Install the zstd command, use Python 3.14+, or install agent-localmind[zstd].",
                }
            )
        if self.failed:
            out.append({"code": "READ_FAILED", "message": f"{self.failed} session files could not be read."})
        return out + self.notes


def _secure_create(path: Path) -> None:
    """先以 0600 创建空文件再交给 SQLite，WAL 和 SHM 会继承同样的权限。"""
    if not path.parent.is_dir():
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        os.chmod(path.parent, 0o700)
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
    finally:
        os.close(fd)


@contextmanager
def open_index(cfg: AppConfig) -> Iterator[sqlite3.Connection]:
    # 没有任何数据目录时直接报错，不留下空索引
    _existing_roots(cfg)
    path = cfg.index_path()
    try:
        _secure_create(path)
    except OSError as exc:
        raise EnvOrPermissionError(f"Cannot create index file {path}: {exc.strerror}") from exc
    _drop_outdated(path.parent)
    conn = None
    try:
        conn = sqlite3.connect(path, timeout=_LOCK_TIMEOUT, isolation_level=None)
        conn.row_factory = sqlite3.Row
        _enable_wal(conn)
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA secure_delete=ON")
        conn.executescript(_SCHEMA)
        _enable_fts_secure_delete(conn)
        yield conn
    except sqlite3.Error as exc:
        raise InternalDatabaseError(
            f"Index error: {exc}. The index is disposable, run `agent-localmind clean` and retry."
        ) from exc
    finally:
        if conn is not None:
            conn.close()


def _enable_wal(conn: sqlite3.Connection) -> None:
    """切换到 WAL。多个进程同时首次打开时，SQLite 会立即报 locked 而不等待，需要自己重试。"""
    give_up = time.monotonic() + _LOCK_TIMEOUT
    while True:
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) or time.monotonic() > give_up:
                raise
            time.sleep(0.02)


def _enable_fts_secure_delete(conn: sqlite3.Connection) -> None:
    """让 FTS 删除时直接抹掉旧词条。SQLite 3.42 以下没有这个选项，旧词条会保留到后续合并。"""
    if (
        sqlite3.sqlite_version_info >= (3, 42)
        and not conn.execute("SELECT 1 FROM fts_config WHERE k='secure-delete' AND v=1").fetchone()
    ):
        conn.execute("INSERT INTO fts(fts, rank) VALUES('secure-delete', 1)")


def _drop_outdated(directory: Path) -> None:
    for item in directory.iterdir():
        m = _INDEX_NAME.match(item.name)
        if m and int(m.group(1)) != INDEX_VERSION:
            item.unlink(missing_ok=True)


def index_files(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    return sorted(p for p in directory.iterdir() if _INDEX_NAME.match(p.name) and not p.is_dir())


def clean(directory: Path) -> dict[str, int]:
    """删除索引目录下由本工具生成的索引文件，其他文件不动。"""
    removed = freed = 0
    for path in index_files(directory):
        size = path.lstat().st_size
        path.unlink(missing_ok=True)
        removed, freed = removed + 1, freed + size
    return {"removed_files": removed, "freed_bytes": freed}


def _existing_roots(cfg: AppConfig) -> list[tuple[str, Path]]:
    roots = [(s, root) for s in cfg.sources for root in cfg.roots(s)]
    existing = [(s, root) for s, root in roots if root.is_dir()]
    if not existing:
        raise EnvOrPermissionError("No session directory found: " + ", ".join(str(r) for _, r in roots))
    return existing


def discover_all(cfg: AppConfig) -> list[SessionFile]:
    files: list[SessionFile] = []
    seen: set[str] = set()
    for source, root in _existing_roots(cfg):
        for f in discover(source, root):
            if f.key not in seen:
                seen.add(f.key)
                files.append(f)
    return files


def refresh(
    conn: sqlite3.Connection,
    cfg: AppConfig,
    *,
    budget: float | None = None,
    prefer: str | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> RefreshReport:
    """把索引更新到与源文件一致。

    budget 限制耗时（秒），超时后剩余文件计入 pending。优先处理文件名含 prefer 的文件，其次是最近修改的。
    """
    report = RefreshReport()
    files = discover_all(cfg)
    known = {r["key"]: r for r in conn.execute("SELECT id, key, size, mtime_ns, compressed, complete FROM files")}
    _forget_missing(conn, known, {f.key for f in files})

    changed = [f for f in files if not _up_to_date(known.get(f.key), f)]
    if cfg.restricts_projects:
        _hide_until_verified(conn, changed)
    can_decode = zstd_backend() is not None
    stale = [f for f in changed if can_decode or not f.compressed]
    report.undecodable = len(changed) - len(stale)
    stale.sort(key=lambda f: (not (prefer and prefer in f.path.name), -f.mtime_ns))

    deadline = None if budget is None else time.monotonic() + budget
    lost: list[tuple[SessionFile, float]] = []
    for i, f in enumerate(stale):
        if progress:
            progress(i, len(stale))
        # 至少处理一个文件，保证反复调用总能推进
        if i and deadline is not None and time.monotonic() > deadline:
            report.pending += len(stale) - i
            break
        began = time.monotonic()
        outcome = _try_index(conn, cfg, f, deadline)
        report.pending += outcome == "pending"
        report.failed += outcome == "failed"
        if outcome == "lost":
            lost.append((f, time.monotonic() - began))
    for f, spent in lost:
        # 先等接手的进程做完，马上抢回来只会让双方反复重做
        _wait_for_other(conn, f, spent, deadline)
        report.pending += _try_index(conn, cfg, f, deadline) != "done"
    if progress:
        progress(len(stale), len(stale))
    return report


def _up_to_date(row: sqlite3.Row | None, f: SessionFile) -> bool:
    if row is None or not row["complete"]:
        return False
    return (row["size"], row["mtime_ns"], bool(row["compressed"])) == (f.size, f.mtime_ns, f.compressed)


def _wait_for_other(conn: sqlite3.Connection, f: SessionFile, spent: float, deadline: float | None) -> None:
    """等其他进程处理完 f。对方做的是同样的工作，所需时间按自己用过的时间估计。"""
    give_up = time.monotonic() + 1 + 2 * spent
    if deadline is not None:
        give_up = min(give_up, deadline)
    while time.monotonic() < give_up:
        row = conn.execute("SELECT complete FROM files WHERE key=?", (f.key,)).fetchone()
        if row is None or row["complete"]:
            return
        time.sleep(0.02)


def _hide_until_verified(conn: sqlite3.Connection, changed: list[SessionFile]) -> None:
    """有范围规则时，先隐藏发生变化的会话。它们可能刚进入被排除的目录，核对完才能重新可见。"""
    with _write(conn):
        conn.executemany(
            "UPDATE files SET status='partial', complete=0 WHERE key=? AND status='ok'"
            " AND NOT (complete AND size=? AND mtime_ns=?)",
            [(f.key, f.size, f.mtime_ns) for f in changed],
        )


def _forget_missing(conn: sqlite3.Connection, known: dict[str, sqlite3.Row], present: set[str]) -> None:
    gone = [r["id"] for key, r in known.items() if key not in present]
    if not gone:
        return
    with _write(conn):
        for file_id in gone:
            _delete_entries(conn, file_id)
            conn.execute("DELETE FROM files WHERE id=?", (file_id,))


@contextmanager
def _write(conn: sqlite3.Connection) -> Iterator[None]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def _delete_entries(conn: sqlite3.Connection, file_id: int) -> None:
    # 无内容 FTS 表删除时必须提供写入时的原文，分词结果是确定的，可以重新算出
    rows = conn.execute("SELECT id, text FROM entries WHERE file_id=?", (file_id,)).fetchall()
    conn.executemany("INSERT INTO fts(fts, rowid, body) VALUES('delete', ?, ?)", ((r["id"], segment(r["text"])) for r in rows))
    conn.execute("DELETE FROM entries WHERE file_id=?", (file_id,))


def _try_index(conn: sqlite3.Connection, cfg: AppConfig, f: SessionFile, deadline: float | None) -> str:
    """索引单个文件。一个文件出错不影响其他文件，数据库错误除外。"""
    try:
        return _index_file(conn, cfg, f, deadline)
    except sqlite3.Error:
        raise
    except Exception:
        # 保留 complete=0，下次重试
        return "failed"


def _index_file(conn: sqlite3.Connection, cfg: AppConfig, f: SessionFile, deadline: float | None) -> str:
    """返回 done、pending（时间用完）或 lost（被其他进程接手）。"""
    owner = secrets.token_hex(8)
    with _write(conn):
        conn.execute(
            "INSERT OR IGNORE INTO files(source, key, path, compressed, size, mtime_ns) VALUES(?,?,?,?,?,?)",
            (f.source, f.key, str(f.path), f.compressed, f.size, f.mtime_ns),
        )
        row = conn.execute("SELECT * FROM files WHERE key=?", (f.key,)).fetchone()
        if _up_to_date(row, f):
            return "done"
        conn.execute(
            "UPDATE files SET owner=?, path=?, compressed=?, size=?, mtime_ns=?, complete=0 WHERE id=?",
            (owner, str(f.path), f.compressed, f.size, f.mtime_ns, row["id"]),
        )

    saved = SessionState.from_json(row["state"]) if row["offset"] else None
    settled = False
    if saved is not None and row["status"] == "excluded":
        # 进入过排除目录的会话不会因为追加内容而恢复；只是还没看到工作目录的，内容没有入库，需要从头解析
        settled = cfg.verdict(saved.cwd, saved.seen_cwds) == "denied"
        saved = saved if settled else None

    if saved is not None:
        with open_session(f) as fh:
            digest = _hash_prefix(fh, row["offset"])
            if digest is not None and digest.hexdigest() == row["digest"]:
                if settled:
                    with _write(conn):
                        conn.execute("UPDATE files SET complete=1 WHERE id=? AND owner=?", (row["id"], owner))
                    return "done"
                job = _Job(conn, cfg, f, row["id"], owner, PARSERS[f.source](f.path, saved), digest, row["offset"], fresh=False)
                outcome = job.run(fh, deadline)
            else:
                outcome = "rewritten"
        if outcome != "rewritten":
            return job.finish() if outcome == "read" else outcome
    with open_session(f) as fh:
        job = _Job(conn, cfg, f, row["id"], owner, PARSERS[f.source](f.path), hashlib.sha256(), 0, fresh=True)
        outcome = job.run(fh, deadline)
    # 解压进程正常退出、确认内容完整之后，才标记为已完成
    return job.finish() if outcome == "read" else outcome


def _hash_prefix(fh: BinaryIO, size: int) -> hashlib._Hash | None:
    """计算已索引部分的摘要，与上次一致才能从断点继续。读完后 fh 正好停在断点处。"""
    digest = hashlib.sha256()
    while size > 0:
        chunk = fh.read(min(size, 1 << 20))
        if not chunk:
            return None
        digest.update(chunk)
        size -= len(chunk)
    return digest


@dataclass
class _Job:
    """单个文件的一次解析。摘要按实际读到的字节累计，不会与入库内容脱节。"""

    conn: sqlite3.Connection
    cfg: AppConfig
    f: SessionFile
    file_id: int
    owner: str
    parser: SessionParser
    digest: hashlib._Hash
    offset: int
    fresh: bool
    rows: list[Row] = field(default_factory=list)

    def run(self, fh: BinaryIO, deadline: float | None) -> str:
        """分批解析并提交，读到文件末尾返回 read，最后一批留给 finish。"""
        start = self.offset
        for raw, offset in iter_lines(fh, self.offset):
            self.digest.update(raw)
            self.offset = offset
            self.rows.extend(_to_row(e) for e in self.parser.feed(raw) if e.kind in _INDEXED_KINDS)
            late = deadline is not None and time.monotonic() > deadline
            if late or offset - start >= _CHUNK_BYTES:
                start = offset
                if not self._commit(done=False):
                    return "lost"
                if late:
                    return "pending"
        return "read"

    def finish(self) -> str:
        return "done" if self._commit(done=True) else "lost"

    def _commit(self, *, done: bool) -> bool:
        with _write(self.conn):
            mine = self.conn.execute("SELECT 1 FROM files WHERE id=? AND owner=?", (self.file_id, self.owner)).fetchone()
            if mine is None:
                return False
            if self.fresh:
                _delete_entries(self.conn, self.file_id)
                self.fresh = False
            self._store(done)
        return True

    def _store(self, done: bool) -> None:
        st = self.parser.state
        verdict = self.cfg.verdict(st.cwd, st.seen_cwds)
        if verdict == "ok":
            for row in self.rows:
                cur = self.conn.execute(
                    "INSERT INTO entries(file_id, seq, ts, role, kind, tool_name, text) VALUES(?,?,?,?,?,?,?)",
                    (self.file_id, *row),
                )
                self.conn.execute("INSERT INTO fts(rowid, body) VALUES(?,?)", (cur.lastrowid, segment(row[5])))
            status = "ok" if st.next_seq else "empty"
            if status == "ok" and not done and self.cfg.restricts_projects:
                # 后半段可能进入被排除的目录，读完之前不参与查询
                status = "partial"
            visible = st
        else:
            _delete_entries(self.conn, self.file_id)
            status = "excluded"
            # 只保留判断范围所需的目录，不留标题等内容
            visible = SessionState(cwd=st.cwd, seen_cwds=st.seen_cwds)
        if verdict != "unknown":
            # 还没看到工作目录时先留在内存里，确认在范围内才入库
            self.rows = []
        fallback = self.f.mtime_ns // 1_000_000
        self.conn.execute(
            "UPDATE files SET offset=?, complete=?, digest=?, status=?, session_id=?, project=?, branch=?, title=?, started=?,"
            " updated=?, entries=?, messages=?, is_subagent=?, parent_id=?, state=? WHERE id=?",
            (
                self.offset, done, self.digest.hexdigest(), status, visible.session_id,
                visible.cwd if status != "excluded" else None, visible.branch, visible.title, visible.started or fallback,
                visible.updated or fallback, visible.next_seq, visible.messages, visible.is_subagent, visible.parent_id,
                visible.to_json(), self.file_id,
            ),
        )  # fmt: skip


def _to_row(e: Entry) -> Row:
    text = redact(e.text) if e.kind == "text" else redact_head(e.text, TOOL_INDEX_CHARS)
    return e.seq, e.ts, e.role, e.kind, e.tool_name, text
