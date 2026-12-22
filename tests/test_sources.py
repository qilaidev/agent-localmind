"""Claude Code 与 Codex 的格式解析。"""

from __future__ import annotations

import json
import shutil
import unittest
from pathlib import Path
from unittest import mock

from helpers import CODEX_ID, IsolatedCase, assistant, codex_item, codex_message, user

from agent_localmind.sources import ClaudeParser, CodexParser
from agent_localmind.sources import base as sources_base
from agent_localmind.sources.base import discover, iter_lines, open_session, render_value


def parse(parser, records):
    out = []
    for r in records:
        out += parser.feed(json.dumps(r, separators=(",", ":")).encode())
    return out


class ClaudeFormat(IsolatedCase):
    def parse(self, *records, path="/x/-work/abc.jsonl"):
        self.parser = ClaudeParser(Path(path))
        return parse(self.parser, records)

    def test_roles_kinds_and_metadata(self) -> None:
        got = self.parse(
            {"type": "file-history-snapshot", "snapshot": {}},
            user("修复登录"),
            assistant(
                [
                    {"type": "thinking", "thinking": "先看代码", "signature": "x"},
                    {"type": "text", "text": "好的"},
                    {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls\npwd", "timeout": 5}},
                ]
            ),
            user(
                [{"type": "tool_result", "tool_use_id": "t1", "content": [{"type": "text", "text": "a.py"}, {"type": "image"}]}]
            ),
        )
        self.assertEqual([(e.seq, e.role, e.kind) for e in got], [
            (0, "user", "text"), (1, "assistant", "thinking"), (2, "assistant", "text"),
            (3, "assistant", "tool_call"), (4, "tool", "tool_result"),
        ])  # fmt: skip
        self.assertEqual(got[3].tool_name, "Bash")
        self.assertIn("command:\nls\npwd", got[3].text)
        self.assertEqual(got[4].text, "a.py\n[image]")
        st = self.parser.state
        self.assertEqual((st.cwd, st.branch, st.title, st.messages), ("/work/alpha", "dev", "修复登录", 2))
        self.assertFalse(self.parser.unrecognized)

    def test_injected_content_is_not_user_text(self) -> None:
        got = self.parse(
            user("内部说明", isMeta=True),
            user("压缩摘要", isCompactSummary=True),
            user("<system-reminder>规则</system-reminder>"),
            user("<local-command-stdout>ok</local-command-stdout>"),
            user("<command-name>/clear</command-name>\n<command-args></command-args>"),
            user("<command-name>/review</command-name>\n<command-args>看看这个改动</command-args>"),
            user("真正的问题<system-reminder>规则</system-reminder>"),
        )
        self.assertEqual([e.kind for e in got], ["meta"] * 5 + ["text"] * 2)
        self.assertEqual([e.text for e in got[-2:]], ["/review 看看这个改动", "真正的问题"])

    def test_queued_message_and_titles(self) -> None:
        queued = {"type": "attachment", "attachment": {"type": "queued_command", "prompt": "顺便改下 README"}}
        got = self.parse(
            user("第一句"),
            {"type": "queue-operation", "operation": "enqueue", "content": "顺便改下 README"},
            queued,
            {"type": "ai-title", "aiTitle": "自动标题"},
            {"type": "custom-title", "customTitle": "我的标题"},
            {"type": "ai-title", "aiTitle": "又一个自动标题"},
        )
        self.assertEqual([e.text for e in got], ["第一句", "顺便改下 README"])
        self.assertEqual(self.parser.state.title, "我的标题")

    def test_subagents(self) -> None:
        self.parse(user("子任务", isSidechain=True), path="/x/-work/parent-id/subagents/agent-a1b2.jsonl")
        self.assertTrue(self.parser.state.is_subagent)
        self.assertEqual(self.parser.state.parent_id, "parent-id")
        got = self.parse(user("子任务", isSidechain=True), user("主任务"))
        self.assertEqual([e.role for e in got], ["subagent", "user"])
        self.assertEqual(self.parser.state.title, "主任务")

    def test_bad_lines_do_not_stop_parsing(self) -> None:
        parser = ClaudeParser(Path("/x/a.jsonl"))
        for line in (b"{broken", b"[]", b'"x"', b"", b'{"type": 5}', b'{"type":"brand-new"}', b'{"type":"user","message":null}'):
            self.assertEqual(parser.feed(line), [])
        self.assertEqual(parser.malformed, 3)
        self.assertEqual(dict(parser.unrecognized), {"(no type)": 1, "brand-new": 1})
        self.assertEqual(len(parser.feed(json.dumps(user("还能用")).encode())), 1)

    def test_control_characters_are_removed(self) -> None:
        got = self.parse(user("a\x1b[31mred\x1b[0m\x07 \u202eb \ud800 c\r\nd"))
        self.assertEqual(got[0].text, "ared b \ufffd c\nd")


class CodexFormat(IsolatedCase):
    def parse(self, *records):
        self.parser = CodexParser(Path(f"/x/rollout-2026-03-01T00-00-00-{CODEX_ID}.jsonl"))
        return parse(self.parser, records)

    def test_current_format(self) -> None:
        meta = {"id": CODEX_ID, "cwd": "/work/beta", "git": {"branch": "main"}, "source": "cli"}
        got = self.parse(
            {"timestamp": "2026-03-01T00:00:00Z", "type": "session_meta", "payload": meta},
            codex_message("developer", "系统规则"),
            codex_message("user", "<environment_context>\n<cwd>/work/beta</cwd></environment_context>"),
            codex_message("user", "加个限流"),
            {
                "timestamp": "2026-03-01T00:00:01Z",
                "type": "event_msg",
                "payload": {"type": "user_message", "message": "加个限流"},
            },
            codex_item({"type": "reasoning", "summary": [{"type": "summary_text", "text": "想一想"}], "encrypted_content": "zz"}),
            codex_item({"type": "function_call", "name": "shell", "arguments": '{"command":["ls","-la"]}', "call_id": "c"}),
            codex_item(
                {"type": "function_call_output", "call_id": "c", "output": '{"output":"a.py\\n","metadata":{"exit_code":0}}'}
            ),
            codex_item({"type": "custom_tool_call", "name": "apply_patch", "input": "*** Begin Patch", "call_id": "d"}),
            codex_item({"type": "local_shell_call", "action": {"type": "exec", "command": ["git", "status"]}}),
            codex_item({"type": "web_search_call", "action": {"type": "search", "query": "令牌桶"}}),
            codex_message("assistant", "完成"),
        )
        self.assertEqual([e.kind for e in got], [
            "meta", "meta", "text", "thinking", "tool_call", "tool_result", "tool_call", "tool_call", "tool_call", "text",
        ])  # fmt: skip
        self.assertEqual(got[5].text, "a.py")
        self.assertEqual(got[7].text, "git status")
        st = self.parser.state
        self.assertEqual((st.session_id, st.cwd, st.branch, st.title), (CODEX_ID, "/work/beta", "main", "加个限流"))
        self.assertFalse(self.parser.unrecognized)

    def test_early_format_without_envelope(self) -> None:
        got = self.parse(
            {"id": CODEX_ID, "timestamp": "2025-06-01T00:00:00Z", "instructions": None},
            {"record_type": "state"},
            {"type": "message", "role": "user", "content": [
                {"type": "input_text", "text": "<environment_context><cwd>/old/project</cwd></environment_context>"}]},
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "旧格式"}]},
        )  # fmt: skip
        self.assertEqual([(e.kind, e.role) for e in got], [("meta", "user"), ("text", "user")])
        self.assertEqual(self.parser.state.cwd, "/old/project")

    def test_forked_session_keeps_its_own_identity(self) -> None:
        def meta(sid, source):
            payload = {"id": sid, "cwd": "/w", "source": source}
            return {"timestamp": "2026-03-01T00:00:00Z", "type": "session_meta", "payload": payload}

        spawn = {"subagent": {"thread_spawn": {"parent_thread_id": "p-1", "depth": 1}}}
        self.parse(meta(CODEX_ID, spawn), meta("99999999-aaaa-4bbb-8ccc-000000000009", "cli"))
        st = self.parser.state
        self.assertEqual((st.session_id, st.is_subagent, st.parent_id), (CODEX_ID, True, "p-1"))


class Files(IsolatedCase):
    def test_discover_skips_symlinks_and_prefers_plain_file(self) -> None:
        outside = self.write_lines(self.home / "outside" / "secret.jsonl", [user("外部")])
        plain = self.claude([user("a")])
        plain.with_name(plain.name + ".zst").write_bytes(b"stale")
        (plain.parent / "link.jsonl").symlink_to(outside)
        (plain.parent / "dir").symlink_to(outside.parent, target_is_directory=True)
        (plain.parent / "note.txt").write_text("x")
        stats = sources_base.ScanStats()
        self.assertEqual([f.path for f in discover("claude", self.claude_root, stats)], [plain])
        self.assertEqual((stats.files, stats.symlinks_skipped, stats.compressed), (1, 2, 0))

    def test_incomplete_last_line_is_left_for_later(self) -> None:
        path = self.home / "a.jsonl"
        path.write_bytes(b'{"a":1}\n{"b":2')
        with open(path, "rb") as fh:
            self.assertEqual(list(iter_lines(fh)), [(b'{"a":1}\n', 8)])
        path.write_bytes(b'{"a":1}\n{"b":2}')
        with open(path, "rb") as fh:
            self.assertEqual([o for _, o in iter_lines(fh)], [8, 15])

    def test_every_available_zstd_backend(self) -> None:
        if not shutil.which("zstd"):
            self.skipTest("需要 zstd 命令来生成夹具")
        import importlib.util
        import subprocess

        path = self.codex([codex_message("user", f"第 {i} 条") for i in range(500)])
        expected = path.read_bytes()
        subprocess.run(["zstd", "-q", "--rm", str(path)], check=True)
        (file,) = discover("codex", self.codex_root)
        self.assertTrue(file.compressed)
        backends = ["zstd"]
        for name in ("compression.zstd", "backports.zstd"):
            top = name.split(".")[0]
            if importlib.util.find_spec(top) and importlib.util.find_spec(name):
                backends.append(name)
        for backend in backends:
            with self.subTest(backend=backend), mock.patch.object(sources_base, "zstd_backend", return_value=backend):
                with open_session(file) as fh:
                    self.assertEqual(b"".join(fh), expected)
                broken = path.with_name("broken.jsonl.zst")
                broken.write_bytes(file.path.read_bytes()[:-20])
                bad = sources_base.SessionFile("codex", broken, "k", 1, 1, True)
                with self.assertRaises(OSError), open_session(bad) as fh:
                    list(fh)


class Rendering(unittest.TestCase):
    def test_tool_arguments_stay_searchable_and_quoted(self) -> None:
        text = render_value({"file": "a.py", "edits": [{"old": "x\ny"}], "password": "two words", "n": 1})
        self.assertIn("file: a.py", text)
        self.assertIn("old:\nx\ny", text)
        self.assertIn('password: "two words"', text)
        listed = render_value({"api_token": ["one two", "three"], "names": ["x y"]})
        self.assertIn('api_token: "one two"\napi_token: "three"', listed)
        self.assertIn("- x y", listed)


if __name__ == "__main__":
    unittest.main()
