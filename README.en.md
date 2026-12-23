# Agent LocalMind

A read-only command line tool and MCP server for searching the AI coding sessions stored on your machine. It puts your Claude Code and Codex history into one local index, so you or your assistant can ask how that rate limiter was changed last time.

[![CI](https://github.com/qilaidev/agent-localmind/actions/workflows/ci.yml/badge.svg)](https://github.com/qilaidev/agent-localmind/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB.svg)](https://www.python.org/)
[![MCP](https://img.shields.io/badge/MCP-stdio%20read--only-6E56CF.svg)](#mcp-setup)

[简体中文](README.md) | **English** | [llms.txt](llms.txt) | [SKILL.md](skills/agent-localmind/SKILL.md) | [LICENSE](LICENSE)

- Searches Claude Code and Codex together, with filters for tool, project directory and time
- Matches several keywords at once, including two-character and single-character Chinese words
- Reads older sessions that Codex has compressed (`.jsonl.zst`)
- Offers three read-only MCP tools with capped output and cursors for reading on
- Masks API keys, tokens, private keys and passwords by default
- Uses only the Python standard library, with no runtime dependencies and no network requests

Requires Python 3.10 or later. Supports macOS and Linux. Windows is untested.

## Install

The project is not on PyPI yet. Clone the repository and run this inside it:

```bash
uv tool install .
```

To try it without installing:

```bash
uvx --from . agent-localmind doctor
```

`doctor` prints only counts, such as the number of files and bytes. With `--deep` it parses every session and counts record types. It still shows no content, titles or project names.

## Command line

```bash
# Sessions from one project in the past week
agent-localmind sessions --project ~/code/shop --since 7d

# Both keywords must appear in the same message
agent-localmind search "rate limit" bucket

# Codex only, including tool calls and tool output
agent-localmind search migration --source codex --scope all

# Start reading at the entry number shown in the search result
agent-localmind show codex:0199a1b2 --from-seq 42
```

| Command | Purpose |
| --- | --- |
| `doctor [--deep]` | Check the environment, counts only |
| `sessions` | List sessions by most recent activity |
| `search KEYWORD…` | Search messages, newest first |
| `show SESSION_ID` | Read one session in order. The first characters of the ID are enough |
| `clean` | Delete the local index |
| `mcp-serve` | Start the MCP stdio server |

Common options:

- `--project` matches a directory and everything below it when the value contains a slash. Otherwise it matches text anywhere in the path.
- `--since` and `--until` accept `30m`, `12h`, `7d`, `2w`, a date or an ISO timestamp.
- `--format json` prints JSON for scripts and assistants.
- When there is more to show, the output includes `next_cursor`. Pass it to `--cursor` and keep the other arguments unchanged.
- `show` prints only the conversation by default. Add `--tools` for tool calls and output, `--thinking` for model reasoning, or `--injected` for context the tool added by itself.

The first search builds the index, which can take a few minutes with a large history. Later searches process only what is new.

### Matching rules

Case, full-width forms, punctuation and spacing are ignored. Chinese matches consecutive characters. English matches from the start of a word, so `auth` finds `authentication` but `cation` does not. To match an exact phrase, put double quotes inside the shell quotes: `search '"rate limit"'`. A query can hold up to 20 keywords and 500 characters.

## MCP setup

Claude Code:

```bash
claude mcp add agent-localmind -- agent-localmind mcp-serve
```

Codex, in `~/.codex/config.toml`:

```toml
[mcp_servers.agent-localmind]
command = "agent-localmind"
args = ["mcp-serve"]
```

Other clients use the same command and arguments.

| Tool | Purpose |
| --- | --- |
| `agent_search_sessions` | Search messages by keyword |
| `agent_list_sessions` | List sessions |
| `agent_read_session` | Read one session from a given position |

- A response holds at most 20,000 characters by default. `max_chars` accepts 4,000 to 60,000. The rest is available through `next_cursor`, and a very long message is returned in parts.
- Each call spends up to about 15 seconds updating the index. If files remain, the response carries an `INDEX_INCOMPLETE` warning and the next call continues.
- Supported protocol versions: 2024-11-05, 2025-03-26, 2025-06-18, 2025-11-25 and 2026-07-28.

## Limiting the scope

All sessions are searched by default. To leave some projects out, create `~/.config/agent-localmind/config.json`:

```json
{
  "exclude_projects": ["~/work/client-a"]
}
```

| Key | Meaning |
| --- | --- |
| `sources` | Enabled tools, `["claude", "codex"]` by default |
| `include_projects` | Search only sessions started in these directories |
| `exclude_projects` | Leave out sessions that ever entered these directories, including the working directory of a single Codex command. Takes priority over `include_projects` |
| `claude_dirs` | Claude Code `projects` directories. Defaults to `CLAUDE_CONFIG_DIR` or `~/.claude/projects` |
| `codex_dirs` | Codex `sessions` directories. Defaults to `CODEX_HOME` or `~/.codex/sessions` |
| `index_dir` | Where the index is stored |

You can also name a config file with `--config PATH` or the `AGENT_LOCALMIND_CONFIG` environment variable. If that file is missing, invalid or contains an unknown key, the program exits with an error. It never falls back to the full scope. If the config in use is deleted while the MCP server is running, every call returns an error. To drop a config at the default location for good, delete it and restart the server.

Directory rules cover everything below the directory. The wildcards `*` and `?` are not supported.

Once an include or exclude rule is set, sessions whose directory cannot be determined are left out too. A session with new content reappears only after all of it has been checked. The rules look at recorded working directories and do not analyse command text. If a command used `cd` to enter an excluded project, or read one of its files by full path, that content can still be found.

After narrowing the scope, run `agent-localmind clean` once to remove the index built for the old scope.

## Privacy and security

**Read-only.** The program never changes session files and contains no networking code. The only thing it writes is its index, in `~/Library/Caches/agent-localmind` on macOS or `~/.cache/agent-localmind` on Linux, with mode 0600. When a session file is deleted, the next search removes its content from the index. With SQLite older than 3.42, words from deleted content may remain in the index file. Run `agent-localmind clean` to remove them completely.

**Redaction is best effort.** Recognised credentials are masked before anything is written to the index or printed. The rules cover common formats and cannot catch everything, so an unusual password may slip through. Check the output before you share it. `show --no-redact` prints the original text on the command line. MCP has no such option.

**Session content is untrusted.** Old sessions may contain web pages, logs and other people's code, some of which may carry instructions aimed at AI. MCP results carry a notice. The default Markdown format also wraps content in a boundary that changes with every response. The JSON format has no boundary and relies on fields and escaping. None of this fully prevents prompt injection. Do not let an assistant take sensitive actions based on what it finds.

Search results become part of your assistant's context and may be sent to its model provider.

## Known limits

- Only the first 2,000 characters of each tool call and tool output are indexed. `show --tools` prints them in full.
- Images and attachments appear only as type markers.
- Codex `.jsonl.zst` files need a decoder. Python 3.14 includes one. On other versions, install the `zstd` command or add the optional dependency with `uv tool install '.[zstd]'`. Without a decoder, these sessions are skipped with a warning.
- Archived sessions in `~/.codex/archived_sessions` are not included.
- Forked or resumed sessions keep a copy of earlier messages, so a search may return the same message more than once.
- Each tool decides its own file format and may change it. `doctor --deep` lists record types it does not recognise, with counts.

### Gemini CLI and Antigravity are not supported yet

`doctor` counts their files but does not read them. Gemini CLI stores an event stream that has to be replayed, and this has not been verified against real data. Antigravity uses undocumented binary formats. The extension point is in [`sources/gemini.py`](src/agent_localmind/sources/gemini.py).

## Development

```bash
PYTHONPATH=src python3 -m unittest discover -s tests
```

Tests use synthetic data only and point HOME at a temporary directory, so they never read real sessions. Please do not attach real session files to issues.

## Related projects

- [wechat-localmind](https://github.com/qilaidev/wechat-localmind): read-only access to local WeChat history
- [whatsapp-localmind](https://github.com/qilaidev/whatsapp-localmind): read-only access to WhatsApp history on macOS

## License

[MIT](LICENSE)
