"""配置加载与检索范围控制。

配置决定哪些会话可以被读取，所以任何读不懂的内容都直接报错，不猜测，也不回退到默认的全量范围。
"""

from __future__ import annotations

import functools
import hashlib
import json
import os
import sys
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .constants import ENV_CONFIG, INDEX_VERSION, default_config_path, default_index_dir, home
from .errors import EnvOrPermissionError, UsageError

SUPPORTED_SOURCES = ("claude", "codex")
_LIST_KEYS = ("sources", "claude_dirs", "codex_dirs", "include_projects", "exclude_projects")
_KNOWN_KEYS = {*_LIST_KEYS, "index_dir"}


def _norm(path: str) -> str:
    """统一大小写和 Unicode 形式后再比较。

    macOS 的文件系统通常不区分大小写，返回的文件名也可能是分解形式（NFD），与手写配置不同。
    """
    path = unicodedata.normalize("NFC", path.rstrip("/\\") or path)
    return path.casefold() if sys.platform in ("darwin", "win32") else path


def _variants(path: str) -> set[str]:
    return {_norm(path), _norm(os.path.realpath(path))}


def is_under(path: str, roots: tuple[str, ...]) -> bool:
    """path 是否等于或位于任一目录之下，按路径分段比较。"""
    return any(p == r or p.startswith(r.rstrip("/") + "/") for p in _variants(path) for r in roots)


def _expand(value: str, key: str) -> str:
    if "*" in value or "?" in value:
        raise UsageError(f"Config key '{key}' does not support wildcards, got {value!r}. Use a directory.", "INVALID_CONFIG")
    path = os.path.expanduser(value)
    if not os.path.isabs(path):
        raise UsageError(f"Config key '{key}' needs absolute or ~ paths, got {value!r}.", "INVALID_CONFIG")
    return os.path.normpath(path)


@dataclass(frozen=True)
class AppConfig:
    sources: tuple[str, ...] = SUPPORTED_SOURCES
    claude_dirs: tuple[str, ...] = ()
    codex_dirs: tuple[str, ...] = ()
    include_projects: tuple[str, ...] = ()
    exclude_projects: tuple[str, ...] = ()
    index_dir: Path = field(default_factory=default_index_dir)
    origin: str = "default"  # default | file | explicit

    @classmethod
    def load(cls, explicit: str | os.PathLike[str] | None = None) -> AppConfig:
        """显式路径（--config 或环境变量）不存在时报错，只有默认位置允许缺省。"""
        env_path = os.environ.get(ENV_CONFIG)
        given = explicit if explicit is not None else env_path
        if given is not None:
            if not os.fspath(given).strip():
                raise UsageError("Config path is empty.", "INVALID_CONFIG")
            path = Path(os.path.expanduser(os.fspath(given)))
            if not path.is_file():
                raise UsageError(
                    f"Config file not found: {path}. Refusing to fall back to the default full scope.",
                    "CONFIG_NOT_FOUND",
                )
            return cls._from_file(path, "explicit")
        path = default_config_path()
        try:
            os.lstat(path)
        except (FileNotFoundError, NotADirectoryError):
            return cls()
        except OSError as exc:
            # 没有权限不等于没有配置
            raise UsageError(f"Cannot access config {path}: {exc.strerror}", "INVALID_CONFIG") from exc
        return cls._from_file(path, "file")

    @classmethod
    def _from_file(cls, path: Path, origin: str) -> AppConfig:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise UsageError(f"Cannot read config {path}: {exc}", "INVALID_CONFIG") from exc
        if not isinstance(raw, dict):
            raise UsageError(f"Config {path} must be a JSON object.", "INVALID_CONFIG")
        return cls._from_dict(raw, origin)

    @classmethod
    def _from_dict(cls, raw: dict[str, Any], origin: str) -> AppConfig:
        # 拼错的键（例如 exclude_project）若被忽略，会悄悄放宽范围
        unknown = sorted(set(raw) - _KNOWN_KEYS)
        if unknown:
            raise UsageError(f"Unknown config keys: {', '.join(unknown)}.", "INVALID_CONFIG")
        values: dict[str, Any] = {"origin": origin}
        for key in _LIST_KEYS:
            if key not in raw:
                continue
            items = raw[key]
            if not isinstance(items, list) or not all(isinstance(i, str) and i.strip() for i in items):
                raise UsageError(f"Config key '{key}' must be a list of non-empty strings.", "INVALID_CONFIG")
            if not items and key != "exclude_projects":
                raise UsageError(f"Config key '{key}' must not be empty. Remove it to use the default.", "INVALID_CONFIG")
            values[key] = tuple(items if key == "sources" else (_expand(i, key) for i in items))
        bad = [s for s in values.get("sources", ()) if s not in SUPPORTED_SOURCES]
        if bad:
            raise UsageError(
                f"Unsupported sources: {', '.join(bad)}. Supported: {', '.join(SUPPORTED_SOURCES)}.", "INVALID_CONFIG"
            )
        if "index_dir" in raw:
            if not isinstance(raw["index_dir"], str) or not raw["index_dir"].strip():
                raise UsageError("Config key 'index_dir' must be a path string.", "INVALID_CONFIG")
            values["index_dir"] = Path(_expand(raw["index_dir"], "index_dir"))
        return cls(**values)

    def roots(self, source: str) -> list[Path]:
        """数据目录：配置优先，其次是各工具自己的环境变量，最后是默认位置。"""
        given = self.claude_dirs if source == "claude" else self.codex_dirs
        if given:
            missing = [d for d in given if not os.path.isdir(d)]
            if missing:
                raise EnvOrPermissionError(f"Configured {source} directory does not exist: {', '.join(missing)}")
            return [Path(d) for d in given]
        if source == "claude":
            base = os.environ.get("CLAUDE_CONFIG_DIR")
            return [Path(os.path.expanduser(base)) / "projects" if base else home() / ".claude" / "projects"]
        base = os.environ.get("CODEX_HOME")
        return [Path(os.path.expanduser(base)) / "sessions" if base else home() / ".codex" / "sessions"]

    @property
    def restricts_projects(self) -> bool:
        return bool(self.include_projects or self.exclude_projects)

    @functools.cached_property
    def _include(self) -> tuple[str, ...]:
        return tuple(sorted({v for p in self.include_projects for v in _variants(p)}))

    @functools.cached_property
    def _exclude(self) -> tuple[str, ...]:
        return tuple(sorted({v for p in self.exclude_projects for v in _variants(p)}))

    def verdict(self, primary: str | None, seen: list[str]) -> str:
        """判断会话是否在范围内。

        返回 ok、denied（确定排除）或 unknown（还没看到工作目录，按排除处理）。
        排除规则看会话进入过的所有目录，包含规则只看起始目录。
        """
        if not self.restricts_projects:
            return "ok"
        # 无法还原成绝对路径的目录可能就在排除范围内
        if self._exclude and any(not os.path.isabs(c) or is_under(c, self._exclude) for c in seen):
            return "denied"
        if primary is None:
            return "unknown"
        if self._include and not is_under(primary, self._include):
            return "denied"
        return "ok"

    def scope_id(self) -> str:
        """范围指纹。不同范围使用不同索引文件，范围外的内容不会进入同一个库。"""
        payload = {
            "sources": sorted(self.sources),
            "roots": {s: [str(p) for p in self.roots(s)] for s in self.sources},
            "include": self._include,
            "exclude": self._exclude,
            # 分词依赖 Python 自带的 Unicode 数据。版本不同时分词可能不同，共用索引会损坏 FTS
            "unicode": unicodedata.unidata_version,
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:12]

    def index_path(self) -> Path:
        return self.index_dir / f"index-v{INDEX_VERSION}-{self.scope_id()}.sqlite3"
