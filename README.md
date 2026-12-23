# Agent LocalMind

只读检索本机 AI 编程会话的命令行工具和 MCP 服务。它把 Claude Code 和 Codex 的历史会话放进同一个本地索引，你或者你的 AI 助手可以直接问“上次那个限流是怎么改的”。

[![CI](https://github.com/qilaidev/agent-localmind/actions/workflows/ci.yml/badge.svg)](https://github.com/qilaidev/agent-localmind/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB.svg)](https://www.python.org/)
[![MCP](https://img.shields.io/badge/MCP-stdio%20read--only-6E56CF.svg)](#接入-mcp)

**简体中文** | [English](README.en.md) | [llms.txt](llms.txt) | [SKILL.md](skills/agent-localmind/SKILL.md) | [LICENSE](LICENSE)

- 同时检索 Claude Code 和 Codex，也可以按工具、项目目录和时间过滤
- 支持多关键词同时匹配，中文两字词甚至单字都能搜到
- 自动读取 Codex 压缩过的旧会话（`.jsonl.zst`）
- 提供三个只读 MCP 工具，返回长度有上限，可以用游标续读
- 默认遮盖 API Key、令牌、私钥和密码
- 纯 Python 标准库实现，没有运行时依赖，不发起网络请求

需要 Python 3.10 或更高版本。支持 macOS 和 Linux，未在 Windows 上测试。

## 安装

项目尚未发布到 PyPI。先克隆仓库，然后在仓库目录中运行：

```bash
uv tool install .
```

也可以不安装，直接试用：

```bash
uvx --from . agent-localmind doctor
```

`doctor` 只输出文件数、字节数等计数。加上 `--deep` 会解析全部会话，统计各类记录的数量，同样不显示会话内容、标题和项目名。

## 命令行

```bash
# 最近一周在某个项目里的会话
agent-localmind sessions --project ~/code/shop --since 7d

# 两个关键词必须出现在同一条消息里
agent-localmind search 限流 令牌桶

# 只搜 Codex，并包含工具调用和工具输出
agent-localmind search 迁移 --source codex --scope all

# 从搜索结果给出的编号开始读
agent-localmind show codex:0199a1b2 --from-seq 42
```

| 命令 | 作用 |
| --- | --- |
| `doctor [--deep]` | 检查环境，只输出计数 |
| `sessions` | 按最近活动时间列出会话 |
| `search 关键词…` | 检索消息，新的在前 |
| `show 会话ID` | 按顺序读取一个会话，ID 可以只写开头几位 |
| `clean` | 删除本地索引 |
| `mcp-serve` | 启动 MCP stdio 服务 |

常用选项：

- `--project` 的值含斜杠时按目录匹配，包括子目录。不含斜杠时按路径中的文字匹配。
- `--since` 和 `--until` 接受 `30m`、`12h`、`7d`、`2w`、日期或 ISO 时间。
- `--format json` 输出 JSON，适合脚本和 AI 助手使用。
- 结果没有显示完时会给出 `next_cursor`。保持其他参数不变，加上 `--cursor` 即可继续。
- `show` 默认只显示对话正文。`--tools` 显示工具调用和输出，`--thinking` 显示推理过程，`--injected` 显示工具自动注入的上下文。

首次检索要建立索引，会话较多时可能需要几分钟。之后只处理新增内容。

### 匹配规则

不区分大小写和全半角，忽略标点和空格差异。中文按连续的字匹配，英文按单词开头匹配，因此 `auth` 能找到 `authentication`，但 `cation` 找不到。需要匹配完整短语时，在引号里再加一层双引号，例如 `search '"rate limit"'`。一次最多 20 个关键词、500 个字符。

## 接入 MCP

Claude Code：

```bash
claude mcp add agent-localmind -- agent-localmind mcp-serve
```

Codex，写入 `~/.codex/config.toml`：

```toml
[mcp_servers.agent-localmind]
command = "agent-localmind"
args = ["mcp-serve"]
```

其他客户端使用同样的命令和参数。

| 工具 | 作用 |
| --- | --- |
| `agent_search_sessions` | 按关键词检索消息 |
| `agent_list_sessions` | 列出会话 |
| `agent_read_session` | 从指定位置读取一个会话 |

- 单次返回默认不超过 20,000 个字符，可以用 `max_chars` 在 4,000 到 60,000 之间调整。超出部分通过 `next_cursor` 续读，过长的单条消息也会分段返回。
- 每次调用最多用约 15 秒更新索引。没处理完时会返回 `INDEX_INCOMPLETE` 警告，再次调用会接着处理。
- 协议版本支持 2024-11-05、2025-03-26、2025-06-18、2025-11-25 和 2026-07-28。

## 限定检索范围

默认检索全部会话。要排除某些项目，创建 `~/.config/agent-localmind/config.json`：

```json
{
  "exclude_projects": ["~/work/client-a"]
}
```

| 配置项 | 说明 |
| --- | --- |
| `sources` | 启用的工具，默认 `["claude", "codex"]` |
| `include_projects` | 只检索从这些目录启动的会话 |
| `exclude_projects` | 排除进入过这些目录的会话，包括 Codex 单条命令指定的工作目录。优先于 `include_projects` |
| `claude_dirs` | Claude Code 的 `projects` 目录，默认按 `CLAUDE_CONFIG_DIR` 或 `~/.claude/projects` |
| `codex_dirs` | Codex 的 `sessions` 目录，默认按 `CODEX_HOME` 或 `~/.codex/sessions` |
| `index_dir` | 索引存放目录 |

也可以用 `--config 路径` 或环境变量 `AGENT_LOCALMIND_CONFIG` 指定配置文件。指定的文件不存在、内容有误或含有不认识的配置项时，程序会报错退出，不会改用默认的全量范围。MCP 服务运行期间，正在使用的配置文件被删除后，每次调用都会报错。默认位置的配置确实不需要时，删除后重启服务即可。

目录规则包含其子目录，不支持 `*` 和 `?` 通配符。

设置了包含或排除规则后，无法确定所属目录的会话也会被排除。会话有新内容时，要等全部核对完才会重新出现在结果里。规则只看记录下来的工作目录，不分析命令文本。如果某个会话在命令里用 `cd` 进入被排除的项目，或用完整路径读取其中的文件，这部分内容仍可能被搜到。

缩小范围后请运行一次 `agent-localmind clean`，清除按旧范围建立的索引。

## 隐私与安全

**只读。** 程序不会修改会话文件，也没有任何联网代码。唯一写入的是索引文件，位于 `~/Library/Caches/agent-localmind`（macOS）或 `~/.cache/agent-localmind`（Linux），权限为 0600。源会话删除后，下次检索时索引中的对应内容也会删除。SQLite 低于 3.42 时，已删除内容的词条可能残留在索引文件里，运行 `agent-localmind clean` 可以彻底清除。

**脱敏是尽力而为。** 程序先遮盖识别到的凭证，再写入索引和输出结果。它靠规则识别常见格式，不能保证找出所有敏感信息，格式特殊的密码仍可能漏过。分享输出前请自行检查。命令行的 `show --no-redact` 可以查看原文，MCP 没有这个选项。

**会话内容不可信。** 历史记录里可能有网页、日志和他人代码，其中可能夹带针对 AI 的指令。MCP 返回的内容都附有说明。默认的 Markdown 格式还会把内容放在每次随机生成的边界标记之间，JSON 格式没有边界标记，靠字段和转义区分。这些措施不能完全防止提示注入。不要让 AI 助手根据检索到的内容自动执行敏感操作。

检索结果会进入你所用 AI 助手的上下文，并可能发送给它的模型服务商。

## 已知限制

- 工具调用和工具输出只索引每条的前 2,000 个字符。用 `show --tools` 可以读到完整内容。
- 图片和附件只保留类型标记。
- Codex 的 `.jsonl.zst` 需要解压支持：Python 3.14 自带，其他版本可安装系统的 `zstd` 命令，或安装时加上可选依赖 `uv tool install '.[zstd]'`。缺少时会给出警告并跳过这些会话。
- 不包含 `~/.codex/archived_sessions` 中已归档的会话。
- 分叉或续接的会话会保留重复的历史消息，搜索时可能出现多次。
- 会话文件的格式由各工具自行决定，升级后可能变化。`doctor --deep` 会列出无法识别的记录类型及数量。

### 暂不支持 Gemini CLI 和 Antigravity

`doctor` 会统计这两个工具的文件数量，但不会读取内容。Gemini CLI 的会话是需要重放的事件流，还没有用真实数据验证。Antigravity 使用没有公开说明的二进制格式。代码中已预留接口，见 [`sources/gemini.py`](src/agent_localmind/sources/gemini.py)。

## 开发

```bash
PYTHONPATH=src python3 -m unittest discover -s tests
```

测试只使用合成数据，并把 HOME 指向临时目录，不会读取真实会话。提交问题时请不要附上真实的会话记录。

## 相关项目

- [wechat-localmind](https://github.com/qilaidev/wechat-localmind)：只读提取本机微信聊天记录
- [whatsapp-localmind](https://github.com/qilaidev/whatsapp-localmind)：只读提取 Mac 上的 WhatsApp 聊天记录

## 许可证

[MIT](LICENSE)
