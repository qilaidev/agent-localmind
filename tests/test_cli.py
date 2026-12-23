"""CLI 行为：检索、分页、范围控制、索引维护与退出码。"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
import unicodedata
import unittest
from pathlib import Path
from unittest import mock

from helpers import CLAUDE_ID, CLAUDE_ID_2, CODEX_ID, IsolatedCase, assistant, codex_item, codex_message, user

from agent_localmind import cli, config, index, service
from agent_localmind.config import AppConfig

SECRET = "gh" + "p_" + "Zx9Qw8Er7Ty6Ui5Op4As3Df2Gh1Jk0LmNbVc"


class CliCase(IsolatedCase):
    def index_dir(self) -> Path:
        return AppConfig().index_dir

    def snippets(self, *args: str) -> list[str]:
        return [m["snippet"] for m in self.run_json("search", *args)["matches"]]

    def ids(self, *args: str) -> list[str]:
        return [s["session_id"] for s in self.run_json("sessions", *args)["sessions"]]


class Search(CliCase):
    def setUp(self) -> None:
        super().setUp()
        self.claude(
            [
                user("数据库迁移方案要先评审", "2026-03-01T10:00:00Z"),
                assistant("可以用 Python 写迁移脚本，参考 user_profile 表", "2026-03-01T10:01:00Z"),
                assistant([{"type": "tool_use", "name": "Bash", "input": {"command": "pytest -k 限流"}}], "2026-03-01T10:02:00Z"),
            ]
        )
        self.codex(
            [
                codex_message("user", "给接口加限流，先不动数据库", "2026-03-02T10:00:00Z"),
                codex_message("assistant", "ＡＰＩ 限流完成。Authentication 模块未改", "2026-03-02T10:01:00Z"),
            ]
        )

    def test_two_character_chinese_words(self) -> None:
        self.assertEqual(len(self.snippets("限流")), 2)
        self.assertEqual(len(self.snippets("迁移")), 2)
        self.assertEqual(len(self.snippets("评")), 1)
        self.assertEqual(self.snippets("移迁"), [])

    def test_keywords_are_combined_with_and(self) -> None:
        self.assertEqual(len(self.snippets("数据库")), 2)
        self.assertEqual(len(self.snippets("数据库", "迁移")), 1)
        self.assertEqual(self.snippets("数据库 不存在的词"), [])

    def test_latin_matching(self) -> None:
        self.assertEqual(len(self.snippets("PYTHON")), 1)
        self.assertEqual(len(self.snippets("auth")), 1)
        self.assertEqual(len(self.snippets("api")), 1)
        self.assertEqual(len(self.snippets("user_profile")), 1)
        self.assertEqual(self.snippets("entication"), [])
        self.assertEqual(len(self.snippets("Python写")), 1)
        self.assertEqual(len(self.snippets('"Python 写"')), 1)

    def test_query_syntax_characters_are_literal(self) -> None:
        for query in ('数据库" OR "x', "NEAR(a b)", "body:x", "a*", "x AND", "-数据库"):
            with self.subTest(query=query):
                code, _, err = self.run_cli("search", "--", query)
                self.assertEqual(code, 0, err)
        code, _, err = self.run_cli("search", "--", "->")
        self.assertEqual((code, json.loads(err)["error_code"]), (1, "INVALID_ARGUMENTS"))

    def test_scope_covers_tool_calls_only_on_request(self) -> None:
        self.assertEqual(self.snippets("pytest"), [])
        self.assertEqual(len(self.snippets("pytest", "--scope", "tools")), 1)
        self.assertEqual(len(self.snippets("限流", "--scope", "all")), 3)

    def test_filters(self) -> None:
        self.assertEqual(len(self.snippets("限流", "--source", "claude")), 0)
        self.assertEqual(len(self.snippets("数据库", "--project", "/work/alpha")), 1)
        self.assertEqual(len(self.snippets("数据库", "--project", "BETA")), 1)
        self.assertEqual(len(self.snippets("数据库", "--project", "/work/al")), 0)
        self.assertEqual(len(self.snippets("数据库", "--since", "2026-03-02")), 1)
        self.assertEqual(len(self.snippets("数据库", "--until", "2026-03-01")), 1)
        self.assertEqual(len(self.snippets("数据库", "--session", CODEX_ID[:8])), 1)

    def test_order_and_cursor(self) -> None:
        full = self.run_json("search", "限流", "--scope", "all")["matches"]
        self.assertEqual([m["time"][:10] for m in full], ["2026-03-02", "2026-03-02", "2026-03-01"])
        got, cursor = [], None
        for _ in range(5):
            page = self.run_json("search", "限流", "--scope", "all", "--limit", "1", *(["--cursor", cursor] if cursor else []))
            got += page["matches"]
            cursor = page["meta"]["next_cursor"]
            if not cursor:
                break
        self.assertEqual(got, full)

    def test_cursor_is_bound_to_its_query(self) -> None:
        cursor = self.run_json("search", "限流", "--limit", "1")["meta"]["next_cursor"]
        for args in (("search", "数据库", "--cursor", cursor), ("sessions", "--cursor", cursor), ("sessions", "--cursor", "%%%")):
            code, _, err = self.run_cli(*args)
            self.assertEqual((code, json.loads(err)["error_code"]), (1, "INVALID_CURSOR"))


class Sessions(CliCase):
    def test_list_and_filters(self) -> None:
        self.claude([user("甲", "2026-01-01T00:00:00Z")])
        self.claude([user("乙", "2026-01-05T00:00:00Z", cwd="/work/gamma")], session=CLAUDE_ID_2, folder="-work-gamma")
        self.codex([codex_message("user", "丙", "2026-03-02T00:00:00Z")])
        self.assertEqual(self.ids(), [f"codex:{CODEX_ID}", f"claude:{CLAUDE_ID_2}", f"claude:{CLAUDE_ID}"])
        self.assertEqual(self.ids("--source", "codex"), [f"codex:{CODEX_ID}"])
        self.assertEqual(self.ids("--project", "/work/gamma"), [f"claude:{CLAUDE_ID_2}"])
        self.assertEqual(self.ids("--since", "2026-01-02", "--until", "2026-01-31"), [f"claude:{CLAUDE_ID_2}"])
        first = self.run_json("sessions", "--limit", "2")
        self.assertEqual(first["meta"]["total"], 3)
        rest = self.run_json("sessions", "--limit", "2", "--cursor", first["meta"]["next_cursor"])
        self.assertEqual([s["title"] for s in first["sessions"] + rest["sessions"]], ["丙", "乙", "甲"])

    def test_subagents_and_non_conversation_files_are_hidden(self) -> None:
        self.claude([user("主会话")])
        sub = self.claude_root / "-work-alpha" / CLAUDE_ID / "subagents" / "agent-a1.jsonl"
        self.write_lines(sub, [user("子任务", isSidechain=True)])
        self.write_lines(self.claude_root / "-work-alpha" / "journal.jsonl", [{"type": "progress"}])
        self.assertEqual(self.ids(), [f"claude:{CLAUDE_ID}"])
        listed = self.run_json("sessions", "--include-subagents")["sessions"]
        self.assertEqual({s.get("subagent_of") for s in listed}, {None, CLAUDE_ID})

    def test_same_id_in_two_projects_can_be_told_apart(self) -> None:
        self.claude([user("甲", "2026-01-01T00:00:00Z")])
        self.claude([user("乙", "2026-01-02T00:00:00Z", cwd="/work/b")], folder="-work-b")
        ids = self.ids()
        self.assertEqual(len(set(ids)), 2)
        code, _, err = self.run_cli("show", CLAUDE_ID)
        self.assertEqual((code, json.loads(err)["error_code"]), (1, "AMBIGUOUS_SESSION"))
        self.assertEqual(self.run_json("show", ids[0])["entries"][0]["text"], "乙")


class Show(CliCase):
    def test_default_hides_tools_and_reports_them(self) -> None:
        self.claude(
            [
                user("看看目录"),
                assistant([{"type": "tool_use", "name": "Bash", "input": {"command": "ls"}}]),
                user([{"type": "tool_result", "content": "a.py"}]),
                assistant("只有一个文件"),
            ]
        )
        page = self.run_json("show", CLAUDE_ID)
        self.assertEqual([e["seq"] for e in page["entries"]], [0, 3])
        self.assertEqual((page["meta"]["hidden"]["tool_call"], page["meta"]["hidden"]["tool_result"]), (1, 1))
        page = self.run_json("show", CLAUDE_ID, "--tools", "--from-seq", "1", "--limit", "2")
        self.assertEqual([e["seq"] for e in page["entries"]], [1, 2])
        page = self.run_json(
            "show", CLAUDE_ID, "--tools", "--from-seq", "1", "--limit", "2", "--cursor", page["meta"]["next_cursor"]
        )
        self.assertEqual([e["seq"] for e in page["entries"]], [3])

    def test_search_hit_seq_matches_show(self) -> None:
        self.claude([user("一"), {"type": "ai-title", "aiTitle": "x"}, assistant("二"), user("  "), assistant("目标在这")])
        hit = self.run_json("search", "目标")["matches"][0]
        shown = self.run_json("show", hit["session_id"], "--from-seq", str(hit["seq"]))["entries"][0]
        self.assertEqual(shown["text"], "目标在这")

    def test_listed_ids_can_always_be_opened(self) -> None:
        for sid in ("my session", "abc", "会话"):
            self.claude([user("词")], session=sid)
        for sid in self.ids():
            self.assertEqual(self.run_cli("show", sid)[0], 0, sid)

    def test_unknown_and_malformed_ids(self) -> None:
        self.claude([user("x")])
        for missing in ("deadbeef", "../../etc/passwd", "claude:%%%%", "a'b\"cd"):
            self.assertEqual(self.run_cli("show", missing)[0], 4, missing)
        for bad in ("", "ab", "claude:%", "a\nbcd"):
            self.assertEqual(self.run_cli("show", bad)[0], 1, bad)


class Redaction(CliCase):
    def test_secrets_never_reach_output_or_index(self) -> None:
        self.claude(
            [
                user(f"我的令牌 {SECRET} 请保存"),
                {"type": "ai-title", "aiTitle": f"标题 {SECRET}"},
                assistant(
                    [{"type": "tool_use", "name": "Bash", "input": {"command": f"export T={SECRET}", "password": "two words"}}]
                ),
                user([{"type": "tool_result", "content": "x" * 1990 + " " + SECRET}]),
            ]
        )
        for args in (("sessions",), ("search", "令牌"), ("search", "export", "--scope", "tools"), ("show", CLAUDE_ID, "--tools")):
            for fmt in ("md", "json"):
                out = self.run_cli(*args, "--format", fmt)[1]
                self.assertNotIn(SECRET[:12], out)
                self.assertNotIn("two words", out)
        blob = b"".join(p.read_bytes() for p in self.index_dir().iterdir())
        self.assertNotIn(SECRET[:12].encode(), blob)
        self.assertNotIn(SECRET[4:16].lower().encode(), blob)
        self.assertNotIn(b"two words", blob)
        self.assertIn(SECRET, self.run_cli("show", CLAUDE_ID, "--no-redact")[1])

    def test_secret_is_not_leaked_by_page_or_snippet_cuts(self) -> None:
        self.claude([user("词" + "填" * 150 + SECRET + "充" * 5000)])
        self.assertNotIn(SECRET[:8], self.run_cli("search", "词", "--format", "json")[1])
        cursor, seen = None, ""
        while True:
            page = self.run_json("show", CLAUDE_ID, "--max-chars", "4000", *(["--cursor", cursor] if cursor else []))
            seen += "".join(e["text"] for e in page["entries"])
            cursor = page["meta"]["next_cursor"]
            if not cursor:
                break
        self.assertEqual(seen, "词" + "填" * 150 + "[REDACTED:git_token]" + "充" * 5000)


class Config(CliCase):
    def setUp(self) -> None:
        super().setUp()
        self.claude([user("公开内容")])
        self.claude([user("机密内容", cwd="/work/secret/app")], session=CLAUDE_ID_2, folder="-work-secret-app")

    def assert_config_error(self, *args: str, code: str = "INVALID_CONFIG") -> None:
        for command in (("sessions",), ("search", "内容"), ("show", CLAUDE_ID), ("doctor",), ("clean",), ("mcp-serve",)):
            status, out, err = self.run_cli(*command, *args)
            self.assertEqual((status, out), (1, ""), command)
            self.assertEqual(json.loads(err)["error_code"], code)

    def test_missing_explicit_config_is_an_error(self) -> None:
        self.assert_config_error("--config", str(self.home / "nope.json"), code="CONFIG_NOT_FOUND")
        self.assert_config_error("--config", str(self.home), code="CONFIG_NOT_FOUND")
        with mock.patch.dict(os.environ, {"AGENT_LOCALMIND_CONFIG": str(self.home / "nope.json")}):
            self.assert_config_error(code="CONFIG_NOT_FOUND")
        self.assert_config_error("--config", "")
        self.assertFalse(self.index_dir().exists())

    def test_invalid_config_is_an_error(self) -> None:
        for bad in ("{", "[]", {"exclude_project": ["/x"]}, {"exclude_projects": "/x"}, {"exclude_projects": ["rel"]},
                    {"sources": []}, {"sources": ["gemini"]}, {"include_projects": []}, {"index_dir": 5}):  # fmt: skip
            with self.subTest(bad=bad):
                self.assert_config_error("--config", str(self.config(bad)))

    def test_broken_default_config_is_an_error(self) -> None:
        path = self.home / ".config" / "agent-localmind" / "config.json"
        path.parent.mkdir(parents=True)
        path.write_text("{")
        self.assert_config_error()
        path.unlink()
        path.symlink_to(self.home / "gone.json")
        self.assert_config_error()

    def test_wildcards_are_rejected_instead_of_silently_matching_nothing(self) -> None:
        for bad in ("/work/*", "/work/secre?"):
            self.assert_config_error("--config", str(self.config({"exclude_projects": [bad]})))

    def test_default_config_location_is_fixed(self) -> None:
        path = self.home / ".config" / "agent-localmind" / "config.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"exclude_projects": ["/work/secret"]}))
        self.assertEqual(len(self.ids()), 1)
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.home / "xdg")}):
            self.assertEqual(len(self.ids()), 1, "环境变量不应让排除规则失效")
        if os.geteuid() != 0:
            path.parent.chmod(0)
            self.addCleanup(path.parent.chmod, 0o700)
            self.assert_config_error()

    def test_exclusion_applies_everywhere(self) -> None:
        self.assertEqual(len(self.ids()), 2)
        cfg = ("--config", str(self.config({"exclude_projects": ["/work/secret"]})))
        self.assertEqual(self.ids(*cfg), [f"claude:{CLAUDE_ID}"])
        self.assertEqual(self.snippets("内容", *cfg), ["公开内容"])
        self.assertEqual(self.run_cli("show", CLAUDE_ID_2, *cfg)[0], 4)
        path = AppConfig.load(cfg[1]).index_path()
        self.assertNotIn("机密".encode(), path.read_bytes())
        only = ("--config", str(self.config({"include_projects": ["/work/secret"]}, "b.json")))
        self.assertEqual(self.ids(*only), [f"claude:{CLAUDE_ID_2}"])

    def test_session_that_enters_excluded_directory_is_removed(self) -> None:
        cfg = ("--config", str(self.config({"exclude_projects": ["/work/secret"]})))
        self.assertEqual(self.ids(*cfg), [f"claude:{CLAUDE_ID}"])
        self.claude([assistant("继续", cwd="/work/secret/app")], append=True)
        self.assertEqual(self.ids(*cfg), [])
        self.assertEqual(self.snippets("公开", *cfg), [])
        self.claude([assistant("又回来了", cwd="/work/alpha")], append=True)
        self.assertEqual(self.ids(*cfg), [])

    def test_unknown_project_is_excluded_until_known(self) -> None:
        cfg = ("--config", str(self.config({"exclude_projects": ["/work/secret"]})))
        sid = "44444444-aaaa-4bbb-8ccc-000000000004"
        self.claude([user("没有目录", cwd=None)], session=sid)
        self.assertNotIn(f"claude:{sid}", self.ids(*cfg))
        self.claude([user("有目录了")], session=sid, append=True)
        self.assertIn(f"claude:{sid}", self.ids(*cfg))
        self.assertEqual(len(self.snippets("目录", *cfg)), 2)

    def test_exclusion_ignores_unicode_normalization(self) -> None:
        nfc, nfd = (unicodedata.normalize(form, "/work/プロジェクト-café") for form in ("NFC", "NFD"))
        self.assertNotEqual(nfc, nfd)
        for i, (rule, cwd) in enumerate(((nfc, nfd), (nfd, nfc))):
            sid = f"{i:08d}-aaaa-4bbb-8ccc-000000000009"
            self.claude([user("规范化机密", cwd=cwd)], session=sid)
            cfg = ("--config", str(self.config({"exclude_projects": [rule]}, f"{i}.json")))
            self.assertEqual(self.snippets("规范化", *cfg), [])
            self.assertEqual(len(self.ids("--project", rule)), i + 1)

    def test_codex_command_directory_counts_as_visited(self) -> None:
        cfg = ("--config", str(self.config({"exclude_projects": ["/work/secret"]})))
        shell = {"type": "local_shell_call", "action": {"command": ["cat"], "working_directory": "/work/secret"}}
        calls = [shell]
        for key, value in (("workdir", "/work/secret/app"), ("cwd", "/work/secret"), ("workdir", "../secret")):
            args = json.dumps({"cmd": "cat plan.md", key: value})
            calls.append({"type": "function_call", "name": "exec_command", "arguments": args, "call_id": "1"})
        for call in calls:
            with self.subTest(call=call):
                self.codex([codex_item(call), codex_item({"type": "function_call_output", "call_id": "1", "output": "机密计划"})])
                self.assertEqual(self.snippets("机密计划", "--scope", "all", *cfg), [])
                self.assertEqual(len(self.snippets("机密计划", "--scope", "all")), 1)

    def test_relative_command_directory_follows_the_current_directory(self) -> None:
        cfg = ("--config", str(self.config({"exclude_projects": ["/work/deep/secret"]})))
        turn = {"type": "turn_context", "payload": {"cwd": "/work/deep/app"}}
        args = json.dumps({"cmd": "cat plan.md", "workdir": "../secret"})
        call = codex_item({"type": "function_call", "name": "exec_command", "arguments": args})
        self.codex([turn, codex_message("user", "机密计划")])
        self.assertEqual(len(self.snippets("机密计划", *cfg)), 1)
        # 增量解析也要记得当前目录
        path = self.codex_root / "2026" / "03" / "01" / f"rollout-2026-03-01T00-00-00-{CODEX_ID}.jsonl"
        self.write_lines(path, [call], append=True)
        self.assertEqual(self.snippets("机密计划", *cfg), [])

    def test_unresolvable_command_directory_is_excluded(self) -> None:
        cfg = ("--config", str(self.config({"exclude_projects": ["/work/secret"]})))
        args = json.dumps({"cmd": "cat plan.md", "workdir": "../secret"})
        call = codex_item({"type": "function_call", "name": "exec_command", "arguments": args})
        context = codex_message("user", "<environment_context>\n<cwd>/work/beta</cwd>\n</environment_context>")
        self.codex([call, context, codex_message("user", "机密计划")], cwd=None)
        self.assertEqual(self.snippets("机密计划", *cfg), [])
        self.assertEqual(len(self.snippets("机密计划")), 1)

    def test_session_is_hidden_until_completely_checked(self) -> None:
        filler = [assistant("填充") for _ in range(40)]
        self.claude([user("前半段机密"), *filler, user("后面", cwd="/work/secret")])
        cfg = AppConfig.load(self.config({"exclude_projects": ["/work/secret"]}))
        with index.open_index(cfg) as conn:
            pending = 1
            while pending:
                pending = index.refresh(conn, cfg, budget=0).pending
                visible = conn.execute("SELECT session_id FROM files WHERE status='ok'").fetchall()
                self.assertEqual([r[0] for r in visible], [])
        self.assertNotIn("前半段".encode(), cfg.index_path().read_bytes())

    def test_appended_session_is_hidden_until_checked_again(self) -> None:
        cfg = AppConfig.load(self.config({"exclude_projects": ["/work/secret"]}))
        with index.open_index(cfg) as conn:
            index.refresh(conn, cfg)
            self.claude([user("进入", cwd="/work/secret")], append=True)
            self.codex([codex_message("user", "更新的会话")])
            # 时间用完，追加过的会话还没有核对
            self.assertEqual(index.refresh(conn, cfg, budget=0).pending, 2)
            self.assertEqual(conn.execute("SELECT session_id FROM files WHERE status='ok'").fetchall(), [])
            index.refresh(conn, cfg)
            visible = [r[0] for r in conn.execute("SELECT session_id FROM files WHERE status='ok'")]
            self.assertEqual(visible, [CODEX_ID])

    def test_show_stops_where_the_scope_check_stopped(self) -> None:
        cfg = AppConfig.load(self.config({"exclude_projects": ["/work/secret"]}))
        with index.open_index(cfg) as conn:
            index.refresh(conn, cfg)
            self.claude([user("刚追加的机密", cwd="/work/secret")], append=True)
            with mock.patch.object(service, "refresh", return_value=index.RefreshReport()):
                page = service.read_session(conn, cfg, CLAUDE_ID, rt=service.Runtime())
        self.assertEqual([item["text"] for item, _ in page.items], ["公开内容"])

    def test_append_during_concurrent_refresh_cannot_bypass_exclusion(self) -> None:
        cfg = AppConfig.load(self.config({"exclude_projects": ["/work/secret"]}))
        real = index.iter_lines
        fired = []

        def other_process() -> None:
            with index.open_index(cfg) as conn:
                index.refresh(conn, cfg)

        def slow(fh, offset=0):
            yield from real(fh, offset)
            if not fired:
                # 第一个进程读完但还没提交时，会话进入排除目录，并由另一个进程处理完
                fired.append(1)
                self.claude([user("进入", cwd="/work/secret")], append=True)
                t = threading.Thread(target=other_process)
                t.start()
                t.join()

        shutil.rmtree(self.claude_root / "-work-secret-app")
        for first in ("首次索引", "增量索引"):
            with self.subTest(first):
                self.claude([user("公开内容")])
                if first == "增量索引":
                    other_process()
                    self.claude([user("第二段")], append=True)
                fired.clear()
                with mock.patch.object(index, "iter_lines", slow):
                    other_process()
                self.assertTrue(fired)
                self.assertEqual(self.ids("--config", str(self.home / "config.json")), [])

    def test_similar_prefix_is_not_the_same_directory(self) -> None:
        cfg = ("--config", str(self.config({"exclude_projects": ["/work/sec"]})))
        self.assertEqual(len(self.ids(*cfg)), 2)

    @unittest.skipUnless(sys.platform == "darwin", "仅 macOS 默认不区分大小写")
    def test_exclusion_ignores_case_on_macos(self) -> None:
        self.assertEqual(len(self.ids("--config", str(self.config({"exclude_projects": ["/Work/SECRET"]})))), 1)

    def test_missing_configured_directory_is_an_error(self) -> None:
        cfg = str(self.config({"claude_dirs": [str(self.home / "gone")]}))
        self.assertEqual(self.run_cli("sessions", "--config", cfg)[0], 2)

    def test_no_data_directory(self) -> None:
        shutil.rmtree(self.home / ".claude")
        self.assertEqual(self.run_cli("sessions")[0], 2)
        self.assertFalse(self.index_dir().exists(), "不应留下空索引")

    def test_tool_environment_variables(self) -> None:
        moved = self.home / "elsewhere"
        shutil.move(self.home / ".claude", moved)
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(moved)}):
            self.assertEqual(len(self.ids()), 2)


class IndexMaintenance(CliCase):
    def rows(self, sql: str) -> list[tuple]:
        conn = sqlite3.connect(AppConfig().index_path())
        try:
            return conn.execute(sql).fetchall()
        finally:
            conn.close()

    def check_fts(self) -> None:
        """FTS 表与正文表的行必须一一对应，否则会命中已删除的内容。"""
        conn = sqlite3.connect(AppConfig().index_path())
        try:
            conn.execute("INSERT INTO fts(fts) VALUES('integrity-check')")
            docs = {r[0] for r in conn.execute("SELECT id FROM fts_docsize")}
            self.assertEqual(docs, {r[0] for r in conn.execute("SELECT id FROM entries")})
        finally:
            conn.close()

    def test_append_is_incremental(self) -> None:
        self.claude([user("第一条")])
        self.assertEqual(len(self.snippets("第一条")), 1)
        with mock.patch.object(index, "iter_lines", wraps=index.iter_lines) as spy:
            self.snippets("第一条")
            self.assertEqual(spy.call_count, 0)
            self.claude([assistant("第二条")], append=True)
            self.assertEqual(len(self.snippets("第二条")), 1)
            self.assertGreater(spy.call_args.args[1], 0)
        self.assertEqual(len(self.snippets("第一条")), 1)
        self.assertEqual(self.rows("SELECT seq FROM entries ORDER BY seq"), [(0,), (1,)])
        self.check_fts()

    def test_rewrite_truncate_and_delete(self) -> None:
        path = self.claude([user("旧内容"), user("保留")])
        self.assertEqual(len(self.snippets("旧内容")), 1)
        self.claude([user("新内容"), user("保留"), user("更多")])
        self.assertEqual((self.snippets("旧内容"), len(self.snippets("新内容"))), ([], 1))
        self.claude([user("短")])
        self.assertEqual((self.snippets("新内容"), len(self.snippets("短"))), ([], 1))
        self.check_fts()
        self.codex([codex_message("user", "别的")])
        path.unlink()
        self.assertEqual(self.snippets("短"), [])
        self.assertEqual(self.rows("SELECT count(*) FROM entries"), [(1,)])
        self.check_fts()

    def test_same_length_rewrite_in_the_middle(self) -> None:
        pad = [assistant("填充" * 400) for _ in range(5)]
        path = self.claude([*pad, user("中段 zebrafish"), *pad])
        self.assertEqual(len(self.snippets("zebrafish")), 1)
        path.write_bytes(path.read_bytes().replace(b"zebrafish", b"butterfly"))
        os.utime(path, (2_000_000_000, 2_000_000_000))
        self.assertEqual((self.snippets("zebrafish"), len(self.snippets("butterfly"))), ([], 1))
        self.check_fts()

    def test_rewrite_while_reading_is_noticed_next_time(self) -> None:
        self.claude([user(f"旧内容 {i}") for i in range(40)])
        real, fired = index.iter_lines, []

        def rewritten(fh, offset=0):
            yield from real(fh, offset)
            if not fired:
                fired.append(1)
                self.claude([user(f"新内容 {i} 更长的一行") for i in range(60)])

        with mock.patch.object(index, "iter_lines", rewritten):
            self.ids()
        self.assertEqual((len(self.snippets("新内容", "--limit", "100")), self.snippets("旧内容")), (60, []))
        self.check_fts()

    def test_deleted_text_does_not_stay_in_the_file(self) -> None:
        path = self.claude([user("residualmarker " + "y" * 50)])
        self.codex([codex_message("user", "别的")])
        self.assertEqual(len(self.snippets("residualmarker")), 1)
        path.unlink()
        self.assertEqual(self.snippets("residualmarker"), [])
        left = b"".join(p.read_bytes() for p in self.index_dir().iterdir())
        # 3.42 以下的 SQLite 不能立即抹掉 FTS 词条，正文表仍然必须清除
        marker = b"residualmarker" if sqlite3.sqlite_version_info >= (3, 42) else b"residualmarker yyy"
        self.assertNotIn(marker, left)

    def test_index_is_not_shared_between_unicode_versions(self) -> None:
        before = AppConfig().index_path()
        with mock.patch.object(config.unicodedata, "unidata_version", "99.0.0"):
            self.assertNotEqual(AppConfig().index_path(), before)

    def test_one_bad_file_does_not_block_the_others(self) -> None:
        self.claude([user("正常会话")])
        deep = '{"a":' * 5000 + "1" + "}" * 5000
        call = json.dumps(assistant([{"type": "tool_use", "name": "x", "input": "DEEP"}]))
        odd = [
            call.replace('"DEEP"', deep),
            user("词", ts="0001-01-01T00:00:00Z"),
            user("词", ts="9999-12-31T23:59:59Z"),
            '{"type":"user","cwd":"/work/\\ud800x","gitBranch":"\\ud800x","message":{"role":"user","content":"代理字符"}}',
            {"type": ["x"]},
            {"type": "user", "message": 5, "cwd": 3},
            user("最后一条"),
        ]
        self.claude(odd, session=CLAUDE_ID_2)
        for zone in ("UTC", "America/New_York", "Asia/Shanghai"):
            with self.subTest(zone=zone):
                r = self.spawn("search", "正常", "--format", "json", env={"TZ": zone})
                self.assertEqual((r.returncode, len(json.loads(r.stdout)["matches"])), (0, 1), r.stderr)
                self.assertEqual(self.spawn("sessions", env={"TZ": zone}).returncode, 0)
        self.assertEqual(len(self.snippets("最后一条")), 1)
        self.assertEqual(self.run_cli("doctor", "--deep")[0], 0)

    def test_parser_crash_is_limited_to_one_file(self) -> None:
        self.claude([user("正常会话")])
        self.codex([codex_message("user", "会触发异常")])
        with mock.patch.dict(index.PARSERS, {"codex": mock.Mock(side_effect=RuntimeError)}):
            page = self.run_json("search", "会")
        self.assertEqual([m["snippet"] for m in page["matches"]], ["正常会话"])
        self.assertEqual(page["meta"]["warnings"][0]["code"], "READ_FAILED")
        self.assertEqual(len(self.snippets("异常")), 1)

    def test_half_written_line_is_picked_up_later(self) -> None:
        path = self.claude([user("完整")])
        line = json.dumps(assistant("半行内容")).encode()
        with open(path, "ab") as fh:
            fh.write(line[:40])
        self.assertEqual(len(self.snippets("完整")), 1)
        with open(path, "ab") as fh:
            fh.write(line[40:] + b"\n")
        self.assertEqual(len(self.snippets("半行")), 1)

    def test_chunked_and_time_limited_indexing_give_the_same_result(self) -> None:
        self.claude([user(f"第{i}条记录") for i in range(300)])
        self.codex([codex_message("user", f"第{i}条记录") for i in range(300)])
        with mock.patch.object(index, "_CHUNK_BYTES", 500):
            self.assertEqual(len(self.run_json("search", "记录", "--limit", "1000")["matches"]), 600)
        self.check_fts()
        self.run_cli("clean")
        cfg = AppConfig()
        with index.open_index(cfg) as conn:
            for calls in range(1, 2000):  # noqa: B007
                report = index.refresh(conn, cfg, budget=0)
                if not report.pending:
                    break
                self.assertEqual(report.warnings()[0]["code"], "INDEX_INCOMPLETE")
        self.assertGreater(calls, 1)
        self.assertEqual(self.rows("SELECT count(*), count(DISTINCT file_id) FROM entries"), [(600, 2)])
        self.check_fts()

    def test_compressed_codex_sessions(self) -> None:
        if not shutil.which("zstd"):
            self.skipTest("需要 zstd 命令来生成夹具")
        path = self.codex([codex_message("user", "压缩前后都能搜到")])
        self.assertEqual(len(self.snippets("压缩")), 1)
        subprocess.run(["zstd", "-q", "--rm", str(path)], check=True)
        self.assertEqual(len(self.snippets("压缩")), 1)
        self.assertEqual(self.run_json("show", CODEX_ID)["entries"][0]["text"], "压缩前后都能搜到")
        self.check_fts()
        self.run_cli("clean")
        with mock.patch.object(index, "zstd_backend", return_value=None):
            page = self.run_json("search", "压缩")
        self.assertEqual((page["matches"], page["meta"]["warnings"][0]["code"]), ([], "ZSTD_UNAVAILABLE"))

    def test_truncated_archive_is_not_marked_complete(self) -> None:
        if not shutil.which("zstd"):
            self.skipTest("需要 zstd 命令来生成夹具")
        path = self.codex([codex_message("user", f"压缩内容 {i} {os.urandom(2000).hex()}") for i in range(300)])
        subprocess.run(["zstd", "-q", "--rm", str(path)], check=True)
        packed = path.with_name(path.name + ".zst")
        whole = packed.read_bytes()
        packed.write_bytes(whole[: len(whole) * 2 // 3])
        for _ in range(2):
            page = self.run_json("search", "压缩内容", "--limit", "1000")
            self.assertEqual(page["meta"]["warnings"][0]["code"], "READ_FAILED")
        packed.write_bytes(whole)
        self.assertEqual(len(self.snippets("压缩内容", "--limit", "1000")), 300)

    def test_unreadable_file_is_reported_not_fatal(self) -> None:
        if os.geteuid() == 0:
            self.skipTest("root 不受权限限制")
        path = self.claude([user("读不到")])
        self.codex([codex_message("user", "读得到")])
        path.chmod(0)
        self.addCleanup(path.chmod, 0o600)
        page = self.run_json("sessions")
        self.assertEqual((len(page["sessions"]), page["meta"]["warnings"][0]["code"]), (1, "READ_FAILED"))

    def test_permissions(self) -> None:
        old = os.umask(0)
        self.addCleanup(os.umask, old)
        self.claude([user("x")])
        cfg = AppConfig()
        with index.open_index(cfg) as conn:
            index.refresh(conn, cfg)
            names = {p.name.rsplit("sqlite3", 1)[1] for p in cfg.index_dir.iterdir()}
            self.assertEqual(names, {"", "-wal", "-shm"})
            for p in cfg.index_dir.iterdir():
                self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600, p.name)
        self.assertEqual(stat.S_IMODE(cfg.index_dir.stat().st_mode), 0o700)
        cfg.index_path().chmod(0o644)
        self.run_cli("sessions")
        self.assertEqual(stat.S_IMODE(cfg.index_path().stat().st_mode), 0o600)

    def test_index_path_must_not_be_a_symlink(self) -> None:
        self.claude([user("x")])
        victim = self.home / "victim.txt"
        victim.write_text("重要")
        cfg = AppConfig()
        cfg.index_dir.mkdir(parents=True)
        cfg.index_path().symlink_to(victim)
        self.assertEqual(self.run_cli("sessions")[0], 2)
        self.assertEqual(victim.read_text(), "重要")

    def test_clean_only_removes_own_files(self) -> None:
        folder = self.home / "shared"
        folder.mkdir()
        (folder / "notes.sqlite3").write_text("用户文件")
        cfg = ("--config", str(self.config({"index_dir": str(folder)})))
        self.claude([user("x")])
        self.run_cli("sessions", *cfg)
        self.assertEqual(json.loads(self.run_cli("clean", *cfg)[1])["removed_files"], 1)
        self.assertEqual([p.name for p in folder.iterdir()], ["notes.sqlite3"])
        self.assertEqual(json.loads(self.run_cli("clean", *cfg)[1]), {"removed_files": 0, "freed_bytes": 0})

    def test_corrupt_index_suggests_clean(self) -> None:
        self.claude([user("x")])
        self.run_cli("sessions")
        AppConfig().index_path().write_bytes(b"not a database" * 1000)
        code, _, err = self.run_cli("sessions")
        self.assertEqual(code, 5)
        self.assertIn("agent-localmind clean", json.loads(err)["message"])
        self.run_cli("clean")
        self.assertEqual(self.run_cli("sessions")[0], 0)

    def test_outdated_index_versions_are_removed(self) -> None:
        self.claude([user("x")])
        self.index_dir().mkdir(parents=True)
        old = self.index_dir() / "index-v0-0123456789ab.sqlite3"
        old.write_text("旧")
        self.run_cli("sessions")
        self.assertFalse(old.exists())

    def test_first_open_waits_for_other_processes(self) -> None:
        # 多个进程同时切换 WAL 时，SQLite 会立即报 locked。真实竞争难以稳定重现，这里只验证重试
        locked = sqlite3.OperationalError("database is locked")
        conn = mock.Mock()
        conn.execute.side_effect = [locked, locked, None]
        index._enable_wal(conn)
        self.assertEqual(conn.execute.call_count, 3)
        conn.execute.side_effect = sqlite3.OperationalError("disk I/O error")
        with self.assertRaises(sqlite3.OperationalError):
            index._enable_wal(conn)
        self.assertEqual(conn.execute.call_count, 4)

    def test_concurrent_processes(self) -> None:
        for i in range(12):
            self.claude([user(f"并发 {i} {j}") for j in range(60)], session=f"{i:08d}-aaaa-4bbb-8ccc-000000000001")
        results = []

        def work() -> None:
            results.append(self.spawn("search", "并发", "--limit", "5000", "--format", "json"))

        threads = [threading.Thread(target=work) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        for r in results:
            self.assertEqual(r.returncode, 0, r.stderr.decode())
        self.assertEqual(self.rows("SELECT count(*) FROM entries"), [(720,)])
        self.assertEqual(len(self.run_json("search", "并发", "--limit", "5000")["matches"]), 720)
        self.check_fts()


class Doctor(CliCase):
    def test_reports_counts_without_content(self) -> None:
        self.claude([user("绝密标题"), {"type": "brand-new"}, {"type": "内容混进类型名"}], folder="-work-hidden-project")
        self.codex([codex_message("user", "另一段"), codex_item({"type": "message", "role": "user", "content": []})])
        pb = self.home / ".gemini" / "antigravity" / "conversations" / "x.pb"
        pb.parent.mkdir(parents=True)
        pb.write_bytes(b"\x00")
        for args in (("doctor",), ("doctor", "--deep")):
            code, out, err = self.run_cli(*args)
            self.assertEqual(code, 0, err)
            for leaked in ("绝密", "另一段", "hidden", "/work", CLAUDE_ID, CODEX_ID, "混进", str(self.home)):
                self.assertNotIn(leaked, out)
        data = json.loads(out)
        self.assertTrue(data["ok"])
        self.assertEqual(data["sources"]["claude"]["content"]["sessions"], 1)
        self.assertEqual(data["sources"]["claude"]["content"]["unrecognized_records"], {"(other)": 1, "brand-new": 1})
        self.assertEqual(data["unsupported"]["antigravity_files"], 1)
        self.assertFalse(self.index_dir().exists(), "doctor 不应建立索引")

    def test_missing_directories(self) -> None:
        data = json.loads(self.run_cli("doctor")[1])
        self.assertFalse(data["ok"])


class Process(CliCase):
    def test_source_files_are_never_modified(self) -> None:
        paths = [self.claude([user("x")]), self.codex([codex_message("user", "y")])]
        before = [(p.read_bytes(), p.stat().st_mtime_ns) for p in paths]
        for args in (("doctor", "--deep"), ("sessions",), ("search", "x"), ("show", CLAUDE_ID), ("clean",)):
            self.assertEqual(self.run_cli(*args)[0], 0)
        self.assertEqual([(p.read_bytes(), p.stat().st_mtime_ns) for p in paths], before)

    def test_ascii_locale(self) -> None:
        self.claude([user("中文输出", cwd="/work/项目")])
        self.claude([user("中文机密", cwd="/work/机密")], session=CLAUDE_ID_2)
        cfg = self.config({"exclude_projects": ["/work/机密"]}, name="配置.json")
        # 只设 LC_ALL=C 是容器和定时任务的常见环境，后一种会让文件系统编码退回 ASCII
        for extra in ({}, {"PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0"}):
            for project in ("项目", "/work/项目"):
                args = ("search", "中文", "--project", project, "--config", str(cfg))
                r = self.spawn(*args, env={"LC_ALL": "C", **extra})
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertIn("中文输出", r.stdout.decode("utf-8"))
            r = self.spawn("search", "机密", "--config", str(cfg), env={"LC_ALL": "C", **extra})
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertNotIn("中文机密", r.stdout.decode("utf-8"))

    def test_ascii_filesystem_encoding_restarts_in_utf8_mode(self) -> None:
        orig = ["python", "-m", "agent_localmind", "search", "\udce4\udcb8\udcad"]
        with (
            mock.patch.object(cli.sys, "getfilesystemencoding", return_value="ascii"),
            mock.patch.object(cli.sys, "orig_argv", orig),
            mock.patch.object(cli.os, "execv", side_effect=SystemExit) as execv,
        ):
            with self.assertRaises(SystemExit):
                cli.main()
            execv.assert_called_once_with(sys.executable, [sys.executable, "-X", "utf8", *orig[1:]])
            execv.reset_mock()
            self.assertEqual(self.run_cli("doctor")[0], 0)
            execv.assert_not_called()

    def test_usage_errors(self) -> None:
        self.claude([user("x")])
        for args in (
            (),
            ("nope",),
            ("sessions", "--limit", "0"),
            ("sessions", "--since", "someday"),
            ("show", "x", "--max-chars", "5"),
        ):
            r = self.spawn(*args)
            self.assertEqual((r.returncode, r.stdout), (1, b""), args)
            self.assertEqual(json.loads(r.stderr)["exit_code"], 1)
        self.assertEqual(self.spawn("--version").returncode, 0)

    def test_closed_pipe_is_not_an_error(self) -> None:
        self.claude([user("长" * 200_000)])
        cmd = f'"{sys.executable}" -m agent_localmind show {CLAUDE_ID} | head -c 10 >/dev/null; exit ${{PIPESTATUS[0]}}'
        env = {**self.env, "PYTHONPATH": os.environ.get("PYTHONPATH") or str(Path(index.__file__).parents[1])}
        r = subprocess.run(["bash", "-c", cmd], env=env, capture_output=True, timeout=60, check=False)
        self.assertEqual((r.returncode, r.stderr), (0, b""))


if __name__ == "__main__":
    unittest.main()
