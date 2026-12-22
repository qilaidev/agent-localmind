"""输出脱敏：识别常见密钥、令牌、私钥和密码写法。

这是尽力而为的规则匹配，不能保证找出所有敏感信息。规则宁可多遮，不可漏遮。
调用方必须先脱敏再截断，否则被切开的密钥会漏过规则。只需要开头一段时用 redact_head。
"""

from __future__ import annotations

import re
from collections.abc import Callable

_MARK = "[REDACTED:"


def _label(name: str) -> str:
    return f"{_MARK}{name}]"


# 这些值只是类型名、占位符或变量引用，不是真实凭证
_PLACEHOLDER = re.compile(
    r"^(?:\*+|x{3,}|\.{3,}|…+|<[^<>]*>|(?-i:\$[A-Z_][A-Z0-9_]*|\$[a-z_]+)|\$\{[\w.]+\}|\{\{(?:[^{}]*\}\})?|%\(?\w*\)?s"
    r"|null|none|nil|undefined|true|false|string|str|number|int|integer|bool|boolean|bytes|object|any"
    r"|optional\S*|required|your[-_]\S*)[\],;:)}|?]*$",
    re.IGNORECASE,
)
_CODE_CALL = re.compile(r"^(?:await|new)$|^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*\(")
_CODE_REF = re.compile(
    r"^(?:self|this|os|process|request|req|config|settings|env|args|options|props|ctx|secrets)(?:\?)?[.\[]"
    r"|^[A-Za-z_]+(?:\.[A-Za-z_]+)+[\],;:)}]*$"
)
_PLAIN_WORD = re.compile(r"^[a-z_]{1,19}[\],;:)}]*$")
_SMALL_NUMBER = re.compile(r"^\d{1,8}[\],;:)}]*$")

# 命中任一提示词才执行对应正则，保证大文本也够快
Rule = tuple[tuple[str, ...], re.Pattern[str], Callable[[re.Match[str]], str]]

# 带引号的值，长度不设上限。找不到结束引号时取到行尾，三引号取到全文末尾，不能只遮开头。
# 例外是引号后面紧跟空白或分隔符，例如 echo "token="; ls，那其实是外层字符串的结束引号。
_QUOTED = (
    r"\"{3}[^\"]*(?:\"(?!\"\")[^\"]*)*(?:\"{3}|\Z)"
    r"|'{3}[^']*(?:'(?!'')[^']*)*(?:'{3}|\Z)"
    r"|\"[^\"\\\n]*(?:\\.[^\"\\\n]*)*\""
    r"|'[^'\\\n]*(?:\\.[^'\\\n]*)*'"
    r"|\\{1,3}\"[^\\\n]*(?:\\(?!\\{0,2}\")[^\\\n]*)*\\{1,3}\""
    r"|(?:[\"']|\\{1,3}\")(?![\s;,)&|\]}>\\\"'])[^\n]*"
)
# 没有引号时取到空白为止
_VALUE = r"(" + _QUOTED + r"|(?![-\"'\\])[^\s\"',}]+|[\"'][^\s\"']+)"

# 已经遮盖过的值，或者只有标点、没有实际内容
_MASKED = re.compile(r"(?:\[REDACTED:\w+\])?[\],;:)}|?&]*")


def _is_harmless(value: str) -> bool:
    """已经遮盖过，或者只是占位符。占位符都很短，长文本一律不算。"""
    return bool(_MASKED.fullmatch(value)) or (len(value) <= 128 and bool(_PLACEHOLDER.match(value)))


def _split_quotes(value: str) -> tuple[str, str, str]:
    """拆出引号（含转义引号），返回 (左, 内容, 右)。"""
    left = re.match(r"\\{0,3}[\"'`]?", value)
    head = left.group(0) if left and left.group(0)[-1:] in "\"'`" else ""
    core = value[len(head) :]
    if head and core.endswith(head):
        return head, core[: -len(head)], head
    return head, core, ""


# ---- 私钥 ----

_PEM_BEGIN = re.compile(r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----")
_PEM_END = re.compile(r"-----END [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----")
# 先跳过 Version、Proc-Type 之类的头部行，再取编码内容
_PEM_BODY = re.compile(r"(?:(?:\s|\\[nr]){1,8}[A-Za-z][A-Za-z-]{1,20}: [^\n\\]{0,200})*[A-Za-z0-9+/=\s\\:,→|-]*")
_PEM_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=\\→| \t\n")
_PEM_SPAN = 20_000


def _redact_pem(text: str) -> str:
    """遮盖 PEM 私钥，包括只剩开头或只剩结尾的残段。"""
    out: list[str] = []
    pos = 0
    end_mark = _PEM_END.search(text)
    while True:
        begin = _PEM_BEGIN.search(text, pos)
        if end_mark and end_mark.start() < pos:
            end_mark = _PEM_END.search(text, pos)
        if begin and (end_mark is None or begin.start() < end_mark.start()):
            start = begin.start()
            if end_mark and end_mark.start() - begin.end() <= _PEM_SPAN:
                stop = end_mark.end()
            else:
                body = _PEM_BODY.match(text, begin.end())
                stop = body.end() if body else begin.end()
        elif end_mark:
            start, floor = end_mark.start(), max(pos, end_mark.start() - _PEM_SPAN)
            while start > floor and text[start - 1] in _PEM_CHARS:
                start -= 1
            stop = end_mark.end()
        else:
            break
        out += [text[pos:start], _label("private_key")]
        pos = stop
    return "".join(out) + text[pos:]


# ---- 固定格式的令牌，区分大小写 ----


def _fixed(name: str) -> Callable[[re.Match[str]], str]:
    return lambda _m: _label(name)


_NOT_WORD = r"(?<![A-Za-z0-9])"

_TOKEN_RULES: list[Rule] = [
    (("AGE-SECRET-KEY-",), re.compile(r"AGE-SECRET-KEY-1[A-Z0-9]{20,}"), _fixed("private_key")),
    # 左边界必须严格，否则连续的 eyJeyJ… 会让匹配耗时按平方增长
    (("eyJ",), re.compile(r"(?<![\w-])eyJ[\w-]{8,}\.[\w-]{8,}(?:\.[\w-]*){0,3}"), _fixed("jwt")),
    (("sk-",), re.compile(_NOT_WORD + r"sk-[\w-]{16,}"), _fixed("api_key")),
    (
        ("k_live_", "k_test_", "whsec_"),
        re.compile(_NOT_WORD + r"(?:[srp]k_(?:live|test)|whsec)_[A-Za-z0-9+/=]{12,}"),
        _fixed("api_key"),
    ),
    (
        ("ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_", "glpat-"),
        re.compile(r"(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,}|glpat-[\w.-]{16,})"),
        _fixed("git_token"),
    ),
    (
        ("AKIA", "ASIA", "LTAI", "AKID"),
        re.compile(_NOT_WORD + r"(?:A(?:KI|SI)A[A-Z0-9]{16}(?![A-Z0-9])|(?:LTAI|AKID)[A-Za-z0-9]{12,}(?![A-Za-z0-9]))"),
        _fixed("cloud_key"),
    ),
    (
        ("AIza", "ya29.", "GOCSPX-", "1//0"),
        re.compile(r"(?:AIza[\w-]{30,}|ya29\.[\w.-]{20,}|GOCSPX-[\w-]{16,}|(?<!\d)1//0[\w-]{20,})"),
        _fixed("google_key"),
    ),
    (("xox", "xapp-"), re.compile(_NOT_WORD + r"(?:xox[a-z]|xapp)-[\w-]{10,}"), _fixed("slack_token")),
    (
        ("hooks.slack.com/", "/api/webhooks/"),
        re.compile(r"(?:hooks\.slack\.com/(?:services|workflows)/|/api/webhooks/)[\w/-]{12,}"),
        _fixed("webhook"),
    ),
    ((":AA",), re.compile(r"(?<!\d)\d{8,10}:AA[\w-]{30,}"), _fixed("telegram_token")),
    (
        (
            "npm_", "pypi-", "hf_", "gsk_", "xai-", "r8_", "dop_v1_", "tvly-", "pplx-", "lin_api_", "ntn_", "shp", "dapi",
            "SG.", "dckr_", "nvapi-", "hvs.", "hvb.",
        ),
        re.compile(
            _NOT_WORD
            + r"(?:npm_[A-Za-z0-9]{30,}|pypi-[\w-]{40,}|hf_[A-Za-z0-9]{24,}|gsk_[A-Za-z0-9]{24,}|xai-[A-Za-z0-9]{24,}"
            r"|r8_[A-Za-z0-9]{24,}|dop_v1_[a-f0-9]{32,}|tvly-[\w-]{16,}|pplx-[A-Za-z0-9]{24,}|lin_api_[A-Za-z0-9]{24,}"
            r"|ntn_[A-Za-z0-9]{24,}|shp(?:at|ca|pa|ss)_[A-Fa-f0-9]{24,}|dapi[a-f0-9]{32}|SG\.[\w-]{16,}\.[\w-]{16,}"
            r"|dckr_(?:pat|oat)_[\w-]{16,}|nvapi-[\w-]{20,}|hv[sb]\.[\w-]{20,})"
        ),
        _fixed("api_key"),
    ),
]  # fmt: skip


# ---- 依赖上下文的写法，不区分大小写，提示词用小写 ----


def _keep_prefix(name: str) -> Callable[[re.Match[str]], str]:
    """分组 1 原样保留，分组 2 的内容替换掉，引号保留。"""

    def repl(m: re.Match[str]) -> str:
        head, core, tail = _split_quotes(m.group(2))
        if not core or _is_harmless(core):
            return m.group(0)
        return f"{m.group(1)}{head}{_label(name)}{tail}{m.group(0)[m.end(2) - m.start() :]}"

    return repl


def _ctx(hints: tuple[str, ...], pattern: str, name: str) -> Rule:
    return hints, re.compile(pattern, re.IGNORECASE), _keep_prefix(name)


_SECRET_WORD = r"(?:password|passwd|passphrase|pwd|secret|token|key|credential)"
_HAS_SYMBOL = r"(?=[^\s|]{0,200}[\d!@#$%^&*])"

_CONTEXT_RULES: list[Rule] = [
    _ctx(
        ("authorization",),
        r"(authorization[\"'\\]{0,4}\s{0,4}[:=]\s{0,4}[\"'`\\]{0,4}(?:(?:bearer|basic|token|digest|apikey)\s+)?)([^\"'`\\\n]+)",
        "authorization",
    ),
    _ctx(("bearer",), r"(bearer\s+)([\w.~+/=-]{16,})", "bearer_token"),
    _ctx(
        ("cookie",),
        r"(cookie[\"'\\]{0,4}\s{0,4}:\s{0,4}[\"'`\\]{0,4})([^\"'`\\\n=]{1,200}=[^\"'`\\\n]*)",
        "cookie",
    ),
    _ctx(
        ("curl",),
        r"(\bcurl\b[^\n]{0,400}?\s(?:-b|--cookie)[\s=]+)"
        r"(\"[^\"\n]*=[^\"\n]*\"|'[^'\n]*=[^'\n]*'|[^\s\"'=]+=\S+)",
        "cookie",
    ),
    _ctx(("://",), r"(://[^\s/@:\"'\[]{0,256}:)([^\s/\"']{1,512})(?=@)", "url_password"),
    _ctx(("://",), r"(://)([\w.-]{20,512})(?=@)", "url_token"),
    _ctx(
        ("=",),
        r"([?&][\w-]{0,40}(?:token|key|secret|password|passwd|pwd|signature|credential|sig|auth)=)([^&\s#\"'<>\\]{6,})",
        "url_param",
    ),
    _ctx(
        ("--",),
        r"(--(?:[\w-]{0,30}-)?(?:password|passwd|pass|token|secret|api-?key|access-?key)\s+)" + _VALUE,
        "cli_secret",
    ),
    _ctx(("sshpass",), r"(sshpass\s+-p\s*)" + _VALUE, "cli_secret"),
    _ctx(("mysql",), r"(mysql\w*\b[^\n|;]{0,200}?\s-p)" + _VALUE, "cli_secret"),
    _ctx(("redis-cli",), r"(redis-cli\b[^\n|;]{0,200}?\s-a\s+)" + _VALUE, "cli_secret"),
    _ctx(("login",), r"(\b(?:docker|podman|helm|az|oc)\b[^\n|;]{0,40}?\slogin\b[^\n|;]{0,200}?\s-p\s+)" + _VALUE, "cli_secret"),
    _ctx(("-u", "--user"), r"(\s(?:-u|--user|--proxy-user)[\s=]*[\"'][^:\"'\n/]{1,100}:)([^\"'\n]+)", "cli_secret"),
    _ctx(
        ("-u ", "--user", "--proxy-user"),
        r"(\s(?:-u\s+|--(?:proxy-)?user[\s=]+)[^\s:\"'/]{1,100}:)(?!\d+(?:\s|$))([^\s\"']+)",
        "cli_secret",
    ),
    _ctx(("curl",), r"(\bcurl\b[^\n|;]{0,400}?\s-u\s{0,3}[^\s:\"'/]{1,100}:)([^\s\"']+)", "cli_secret"),
    _ctx(
        (" is",),
        r"((?:password|token|passcode|secret|api key)\s+is\s*:?\s+[\"'`*]{0,3})(" + _HAS_SYMBOL + r"\S{4,})",
        "password",
    ),
    _ctx(
        ("密码", "口令", "密钥", "令牌", "私钥", "验证码"),
        r"((?:密码|口令|密钥|令牌|私钥|验证码)\*{0,3}\s*(?:(?:是|为|改成|改为|设为|设置为)\s*[:：=]?|[:：=]|(?<=\s)(?=[!-~]*\d))\s*[“「『\"'`*]{0,3})"
        r"([!-~]{4,})",
        "password",
    ),
    _ctx(
        ("mnemonic", "seed phrase", "seed_phrase", "助记词"),
        r"((?:mnemonic|seed[ _]phrase|助记词)[\"'\\]{0,4}\s{0,4}(?:[:：=]|是|为)\s{0,4}[\"'`\\]{0,4})([a-z]+(?:\s+[a-z]+){5,30})",
        "mnemonic",
    ),
    # 名称和值分开写：Kubernetes、docker-compose 和各类云平台的环境变量清单
    _ctx(
        ("value",),
        r"(name[\"'\\]{0,4}\s{0,4}[:=]\s{0,4}[\"'\\]{0,4}[\w.-]{0,60}" + _SECRET_WORD
        + r"s?[\w.-]{0,30}[\"'\\]{0,4}\s{0,4},?\s{0,40}"
        r"[\"'\\]{0,4}value[\"'\\]{0,4}\s{0,4}[:=]\s{0,4})" + _VALUE,
        "secret",
    ),
    _ctx(("</",), r"(<[\w:-]{0,30}" + _SECRET_WORD + r">)([^<\n]{1,512})(?=</)", "secret"),
    _ctx(("login",), r"(\blogin\s+\S{1,200}\s+password\s+)(\S+)", "password"),
    _ctx(("auth",), r"([\"']auth\\{0,3}[\"']\s{0,4}:\s{0,4}\\{0,3}[\"'])([A-Za-z0-9+/=]{12,})", "authorization"),
    _ctx(
        ("|",),
        r"(\|[ \t*`]{0,6}[\w \t-]{0,30}(?:" + _SECRET_WORD + r"|密码|口令|密钥|令牌)[ \t*`]{0,6}\|[ \t*`]{0,6})"
        r"(" + _HAS_SYMBOL + r"[!-{}~]{4,})",
        "secret",
    ),
    _ctx(
        ("|\n", ">\n", "|-\n", ">-\n", "|+\n", ">+\n"),
        r"(" + _SECRET_WORD + r"[\"']?:[ \t]{0,4}[|>][+-]?\n)([ \t]+\S[^\n]*(?:\n[ \t]+\S[^\n]*)*)",
        "secret",
    ),
]  # fmt: skip


# ---- 键值写法 ----

# 键名以敏感词结尾（或带环境后缀），后接 : = == := =>，兼容 JSON、转义 JSON、环境变量、YAML 和 Markdown 加粗。
# 开头的首字母断言不改变含义，只让正则引擎快速跳过无关位置。
_ASSIGNMENT = re.compile(
    r"(?=[AaCcDdEeLlMmPpSsTtK_])(?P<key>(?:password|passwd|passphrase|passcode|pass(?<=[_-]pass)|pwd|secret|token|credentials?"
    r"|(?:api|access|secret|private|encryption|signing|account|auth|license|master|service|deploy)[_-]?key(?:[_-]?id)?"
    r"|connection[_-]?string|(?<![A-Za-z0-9])_auth|(?-i:KEY(?<=[A-Z0-9]_KEY)))"
    r"(?:[_-](?:base|prod|production|dev|staging|test|live|old|new|primary|secondary|main|backup|default|v?\d{1,3})(?![A-Za-z0-9])"
    r"|(?-i:(?<=[A-Z])_[A-Z0-9_]{1,24}))?)"
    r"(?P<sep>(?:\\{0,3}[\"'`])?\]?\*{0,3}\s{0,4}(?:[!=]==?|:=|=>|[:=：])\s{0,4}\*{0,3}\s{0,2})"
    r"(?P<value>" + _QUOTED + r"|`[^`\n]*`|`(?![\s;,)&|\]}>`])[^\n]*"
    r"|(?:\\{0,3}[\"'`])?(?:[^\s\"'`]|[\"'`](?=\w))+)",
    re.IGNORECASE,
)
_ASSIGN_HINTS = ("pass", "pwd", "secret", "token", "credential", "key", "connection", "_auth")


def _sub_assignment(m: re.Match[str]) -> str:
    key, sep, value = m.group("key"), m.group("sep"), m.group("value")
    head, core, tail = _split_quotes(value)
    if not core or _is_harmless(core):
        return m.group(0)
    low = key.lower()
    is_password = "pass" in low or "pwd" in low
    if key == "PWD" and core[0] in "/~":
        return m.group(0)
    if key.startswith("KEY") and len(core) < 16:
        # 单独的 *_KEY 含义太宽，较短的值多半是普通标识
        return m.group(0)
    if not is_password and not head:
        if _CODE_CALL.match(core) or _CODE_REF.match(core):
            return m.group(0)
        if "secret" not in low and (_PLAIN_WORD.match(core) or _SMALL_NUMBER.match(core)):
            return m.group(0)
    return f"{key}{sep}{head}{_label('password' if is_password else 'secret')}{tail}"


def redact(text: str) -> str:
    """返回脱敏后的文本。重复调用结果不变。"""
    if not text:
        return text
    if "PRIVATE KEY" in text:
        text = _redact_pem(text)
    for hints, pattern, repl in _TOKEN_RULES:
        if any(h in text for h in hints):
            text = pattern.sub(repl, text)
    low = text.lower()
    for hints, pattern, repl in _CONTEXT_RULES:
        if any(h in low for h in hints):
            text = pattern.sub(repl, text)
    if any(h in low for h in _ASSIGN_HINTS):
        text = _ASSIGNMENT.sub(_sub_assignment, text)
    return text


# 截断点附近的凭证可能残缺而无法识别，因此多读一段，再丢掉脱敏结果的末尾
_GUARD = 2048


def redact_head(text: str, limit: int) -> str:
    """返回脱敏后的前 limit 个字符，不必处理整段超长文本。"""
    window = limit + 2 * _GUARD
    while len(text) > window:
        out = redact(text[:window])[:-_GUARD]
        if len(out) >= limit:
            return out[:limit]
        # 遮盖长私钥后内容变短，不够 limit 个字符，扩大范围重来
        window *= 2
    return redact(text)[:limit]


_SENSITIVE_KEY = re.compile(
    r"(?:password|passwd|passphrase|passcode|[_-]pass|pwd|secret|token|credentials?|key|authorization|cookie|auth)$",
    re.IGNORECASE,
)


def is_sensitive_key(name: str) -> bool:
    """键名是否像凭证字段。渲染工具参数时据此给值加引号，避免含空格的密码只遮一半。"""
    return bool(_SENSITIVE_KEY.search(name))
