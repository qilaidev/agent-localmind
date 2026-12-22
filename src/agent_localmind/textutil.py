"""文本清洗、分词与时间解析。"""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timedelta, timezone

from .errors import UsageError

_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]{0,4096}(?:\x07|\x1b\\)|[@-Z\\-_])")
# 控制字符与双向覆盖字符会篡改终端显示，统一移除
_CONTROL = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")
_SURROGATE = re.compile("[\ud800-\udfff]")

_CJK = "\u3040-\u30ff\u31f0-\u31ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff\U00020000-\U0003ffff"
_TOKEN = re.compile(f"[{_CJK}]|[^\\W_{_CJK}]+")
_CJK_CHAR = re.compile(f"[{_CJK}]")
# 超长串（base64 等）只保留前缀，查询时做同样截断
_MAX_TOKEN = 64

_MAX_QUERY_CHARS = 500
_MAX_KEYWORDS = 20

_QUERY_PART = re.compile(r'"([^"]*)"|(\S+)')


def clean_text(text: str) -> str:
    """去掉 ANSI 转义、控制字符和孤立代理项，统一换行。"""
    if "\r" in text:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    if "\x1b" in text:
        text = _ANSI.sub("", text)
    text = _CONTROL.sub("", text)
    return _SURROGATE.sub("\ufffd", text)


def one_line(text: str, limit: int) -> str:
    """压成一行并截断。"""
    text = " ".join(text[: limit * 8].split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def tokenize(text: str) -> list[str]:
    """汉字、假名、谚文逐字切分，其他文字按词切分，不区分大小写和全半角。"""
    norm = unicodedata.normalize("NFKC", text).casefold()
    return [t[:_MAX_TOKEN] for t in _TOKEN.findall(norm)]


def segment(text: str) -> str:
    """生成写入 FTS5 的分词文本。相同输入必须得到相同输出，删除索引行时要靠它。"""
    return " ".join(tokenize(text))


def split_keywords(query: str) -> list[str]:
    """按空白拆成多个关键词，双引号内作为一个短语。"""
    words = [(a or b).strip() for a, b in _QUERY_PART.findall(query)]
    words = [w for w in words if w]
    if not words:
        raise UsageError("Search query is empty.")
    if len(query) > _MAX_QUERY_CHARS or len(words) > _MAX_KEYWORDS:
        raise UsageError(f"Search query is too long. Use at most {_MAX_KEYWORDS} keywords and {_MAX_QUERY_CHARS} characters.")
    return words


def build_match(keywords: list[str]) -> str:
    """把关键词转成 FTS5 查询：词内按短语匹配，词间 AND，拉丁词按前缀匹配。"""
    parts = []
    for word in keywords:
        toks = tokenize(word)
        if not toks:
            raise UsageError(f"Keyword {word!r} has no searchable letters, digits or CJK characters.")
        prefix = "*" if len(toks[-1]) > 1 and not _CJK_CHAR.match(toks[-1]) else ""
        parts.append(f'"{" ".join(toks)}"{prefix}')
    return " AND ".join(parts)


def find_keyword(text: str, keyword: str) -> tuple[int, int] | None:
    """在原文中定位关键词，标点差异用宽松匹配兜底。"""
    toks = tokenize(keyword)
    if not toks:
        return None
    pattern = r"[\W_]{0,8}".join(re.escape(t) for t in toks)
    m = re.search(pattern, text, re.IGNORECASE)
    return (m.start(), m.end()) if m else None


def make_snippet(text: str, keywords: list[str], width: int) -> str:
    """截取首个命中附近的片段。text 必须是已经脱敏的全文，不能先截断再脱敏。"""
    spans = [s for s in (find_keyword(text, k) for k in keywords) if s]
    start = max(0, min(s[0] for s in spans) - width // 3) if spans else 0
    piece = text[start : start + width]
    out = " ".join(piece.split())
    return ("…" if start > 0 else "") + out + ("…" if start + width < len(text) else "")


_ISO = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.(\d{1,9}))?)?\s*(Z|[+-]\d{2}:?\d{2})?)?$")
_RELATIVE = re.compile(r"^(\d{1,6})([mhdw])$")


def parse_iso(value: str, *, end_of_day: bool = False) -> datetime | None:
    """解析 ISO 8601。没有时区时按本地时区处理。"""
    m = _ISO.match(value.strip())
    if not m:
        return None
    y, mo, d, h, mi, s, frac, tz = m.groups()
    try:
        micro = int((frac or "0")[:6].ljust(6, "0"))
        dt = datetime(int(y), int(mo), int(d), int(h or 0), int(mi or 0), int(s or 0), micro)
        if h is None and end_of_day:
            dt += timedelta(days=1) - timedelta(milliseconds=1)
        if tz is None:
            return dt.astimezone()
        if tz == "Z":
            return dt.replace(tzinfo=timezone.utc)
        sign = -1 if tz[0] == "-" else 1
        digits = tz[1:].replace(":", "")
        offset = timedelta(hours=int(digits[:2]), minutes=int(digits[2:]))
        return dt.replace(tzinfo=timezone(sign * offset))
    except (ValueError, OverflowError, OSError):
        return None


def to_ms(value: object) -> int:
    """会话记录里的时间戳转毫秒，无法识别时返回 0。"""
    if not isinstance(value, str):
        return 0
    dt = parse_iso(value)
    # 明显错误的年份会让排序、游标和时间显示出问题，按未知处理
    return int(dt.timestamp() * 1000) if dt and 2000 <= dt.year < 2200 else 0


def parse_when(value: str | None, *, end_of_day: bool = False) -> int | None:
    """解析 --since / --until：`30m`、`12h`、`7d`、`2w`、日期或 ISO 时间。"""
    if value is None:
        return None
    text = value.strip()
    m = _RELATIVE.match(text)
    if m:
        minutes = int(m.group(1)) * {"m": 1, "h": 60, "d": 1440, "w": 10080}[m.group(2)]
        return int(datetime.now(timezone.utc).timestamp() * 1000) - minutes * 60_000
    dt = parse_iso(text, end_of_day=end_of_day)
    if dt is None or not 1970 < dt.year < 9999:
        raise UsageError(f"Invalid time {value!r}. Use 30m, 12h, 7d, 2w, YYYY-MM-DD or an ISO 8601 timestamp.")
    return int(dt.timestamp() * 1000)


def format_ms(ms: int | None) -> str | None:
    """毫秒转本地时区 ISO 时间，精确到秒。"""
    if not ms:
        return None
    return datetime.fromtimestamp(ms / 1000).astimezone().isoformat(timespec="seconds")
