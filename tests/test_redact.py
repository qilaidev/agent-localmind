"""脱敏规则。所有凭证均为随手拼出的假值，按片段拼接，避免触发仓库的密钥扫描。"""

from __future__ import annotations

import time
import unittest

from agent_localmind.redact import redact, redact_head

FAKE = "Zx9Qw8Er7Ty6Ui5Op4As3Df2Gh1Jk0LmNbVcXz"
PEM = "-----BEGIN {0}PRIVATE KEY-----"
PEM_END = "-----END {0}PRIVATE KEY-----"


class RedactSecrets(unittest.TestCase):
    def assert_hidden(self, text: str, *secrets: str) -> None:
        out = redact(text)
        for s in secrets:
            self.assertNotIn(s, out, f"{text!r} -> {out!r}")
        self.assertIn("[REDACTED:", out)
        self.assertEqual(redact(out), out, "重复脱敏结果应不变")

    def test_known_token_formats(self) -> None:
        tokens = [
            "sk-" + "ant-api03-" + FAKE,
            "sk-" + "proj-" + FAKE,
            "gh" + "p_" + FAKE,
            "github" + "_pat_" + FAKE,
            "glpat" + "-" + FAKE[:20],
            "AK" + "IA" + "ABCDEFGHIJ234567",
            "AI" + "za" + FAKE[:35],
            "ya29" + "." + FAKE,
            "xox" + "b-" + "123456789012-" + FAKE[:24],
            "npm" + "_" + FAKE[:36],
            "hf" + "_" + FAKE[:34],
            "sk" + "_live_" + FAKE[:24],
            "SG" + "." + FAKE[:22] + "." + FAKE[:30],
            "123456789" + ":AA" + FAKE[:33],
            "dckr" + "_pat_" + FAKE[:27],
            "nv" + "api-" + FAKE,
            "hv" + "s." + FAKE[:24],
            "LT" + "AI" + FAKE[:20],
            "eyJ" + "hbGciOiJIUzI1NiJ9" + ".eyJ" + "zdWIiOiIxMjM0In0" + "." + FAKE,
        ]
        for token in tokens:
            with self.subTest(token=token[:8]):
                self.assert_hidden(f"请看 {token} 这个", token)
                self.assert_hidden(f'{{"x":"{token}"}}', token)

    def test_private_keys(self) -> None:
        for kind in ("", "RSA ", "OPENSSH ", "EC "):
            body = "\n".join([FAKE + FAKE[:20]] * 4)
            with self.subTest(kind=kind):
                self.assert_hidden(f"{PEM.format(kind)}\n{body}\n{PEM_END.format(kind)}\n尾部", FAKE)
                self.assert_hidden(f"{PEM.format(kind)}\\n{body.replace(chr(10), chr(92) + 'n')}\\n", FAKE)
                self.assert_hidden(f"{body}\n{PEM_END.format(kind)}\n尾部", FAKE)
        for header in ("Version: GnuPG v2.0.22 (GNU/Linux)", "Proc-Type: 4,ENCRYPTED\nDEK-Info: AES-128-CBC,0A1B2C"):
            with self.subTest(header=header):
                text = f"{PEM.format('')}\n{header}\n\n{FAKE}\n{FAKE}"
                self.assert_hidden(text, FAKE)
                self.assert_hidden(text.replace("\n", "\\n"), FAKE)
        out = redact(f"前文\n{PEM.format('')}\n{FAKE}\n{PEM_END.format('')}\n后文")
        self.assertTrue(out.startswith("前文") and out.endswith("后文"))

    def test_assignments(self) -> None:
        for text in (
            "password=Hunter2!",
            "password: Hunter2!",
            "DB_PASS=Hunter2!",
            "export DB_PASSWORD='Hunter2!'",
            '"password": "Hunter2!"',
            r"{\"password\": \"Hunter2!\"}",
            "**Password:** Hunter2!",
            "**Password**: Hunter2!",
            'os.environ["DB_PASSWORD"] = "Hunter2!"',
            "clientSecret => 'Hunter2!'",
            "SECRET_ACCESS_KEY=Hunter2!",
            "password := Hunter2!",
            "密码：Hunter2!",
            "数据库密码是 Hunter2!",
            "the password is Hunter2!",
            "password = 'Hunter2!",
            "密码是：Hunter2!",
            "密码为：Hunter2!",
            "**密码**：Hunter2!",
            "密码 Hunter2!",
            "The password is: Hunter2!",
            'if password == "Hunter2!":',
            "password !== 'Hunter2!'",
            "SECRET_KEY_BASE=Hunter2!",
            "DB_PASSWORD_PROD=Hunter2!",
            "API_KEY_2=Hunter2!",
            "db_password_prod: Hunter2!",
            "- name: DB_PASSWORD\n  value: Hunter2!",
            '{"name": "DB_PASSWORD", "value": "Hunter2!"}',
            r"{\"name\": \"API_TOKEN\", \"value\": \"Hunter2!\"}",
            "<password>Hunter2!</password>",
            "machine example.com login bob password Hunter2!",
            "| 密码 | Hunter2! |",
            "| **Password** | `Hunter2!` |",
            "password: |\n  Hunter2!\n  second-line\nnext: 1",
        ):
            with self.subTest(text=text):
                self.assert_hidden(text, "Hunter2!")

    def test_quoted_value_is_hidden_completely(self) -> None:
        self.assert_hidden('"password": "correct horse battery"', "correct", "horse", "battery")
        self.assert_hidden(r'"password": "ab\"cd ef"', "cd", "ef")
        self.assert_hidden(r"\"password\": \"correct horse\", \"b\": 1", "correct", "horse")
        self.assert_hidden("tool --password 'correct horse battery' run", "correct", "horse", "battery")
        self.assert_hidden("sshpass -p 'correct horse' ssh host", "correct", "horse")
        self.assert_hidden("DB_PASSWORD=ab'horse", "horse")
        self.assert_hidden("password: |\n  correct\n  horse\nnext: 1", "correct", "horse")

    def test_long_unclosed_and_nested_quotes(self) -> None:
        for size in (5, 700, 20_000):
            body = "a " * size + "horse battery"
            for text in (
                f'password="{body}" next',
                f"password='{body}' next",
                f"password=`{body}` next",
                rf"\"password\": \"{body}\", \"next\": 1",
                f'tool --password "{body}" next',
                f"- name: DB_PASSWORD\n  value: '{body}'\nnext",
            ):
                with self.subTest(size=size, text=text[:30]):
                    self.assert_hidden(text, "horse", "battery")
                    self.assertIn("next", redact(text))
            for text in (f'password="{body}', f"password='{body}", rf"\"password\": \"{body}", f'--password "{body}'):
                with self.subTest(size=size, text=text[:30]):
                    self.assert_hidden(text + "\n下一行", "horse", "battery")
                    self.assertTrue(redact(text + "\n下一行").endswith("\n下一行"))
        self.assert_hidden('password = """\nhorse\nbattery\n"""\nnext', "horse", "battery")
        self.assert_hidden("password = '''horse 'a' battery'''", "horse", "battery")
        self.assert_hidden('password = """horse\nbattery', "horse", "battery")
        self.assert_hidden('tool --password "ab\\"cd horse" run', "ab", "horse")
        # 值里有一部分先被其他规则遮盖时，剩余部分不能漏
        self.assert_hidden(f'password="gh{"p_"}{FAKE} horse battery"', "horse", "battery")
        self.assert_hidden('password="{{ x }} horse battery"', "horse", "battery")
        self.assertNotIn("horse", redact_head('password="' + "horse " * 3000 + '"', 2000))

    def test_closing_quote_after_key_does_not_hide_the_rest(self) -> None:
        for text in ('echo "token= "; ls src', 'read -p "Password: " value', 'password: ""\nnext', 'api_key="{{ vault.key }}"'):
            with self.subTest(text=text):
                self.assertEqual(redact(text), text)
        self.assertIn("ls src", redact('echo "token="; ls src'))

    def test_headers_urls_and_flags(self) -> None:
        for text in (
            f"Authorization: Bearer {FAKE}",
            f'curl -H "Authorization: Basic {FAKE}" https://example.com',
            f"-H 'x-api-key: {FAKE}'",
            f"Cookie: session={FAKE}; theme=dark",
            f"postgres://app:{FAKE}@db.example.com:5432/x",
            f"https://{FAKE}@github.com/a/b.git",
            f"https://example.com/cb?access_token={FAKE}&state=1",
            f"tool --api-key {FAKE} run",
            f"tool --password '{FAKE}' run",
            f"sshpass -p {FAKE} ssh host",
            f"mysql -uroot -p{FAKE} db",
            f"curl -u admin:{FAKE} https://example.com",
            f"curl -uadmin:{FAKE} https://example.com",
            f"curl --user=admin:{FAKE} https://example.com",
            f"curl -u 'admin:{FAKE}' https://example.com",
            f'curl -b "session={FAKE}" https://example.com',
            f"docker login -u bob -p {FAKE} registry.example.com",
            f"redis-cli -h db -a {FAKE} ping",
            f"APP_KEY=base64:{FAKE}=",
            f"ZHIPU_KEY={FAKE}",
            f"//registry.example.com/:_auth={FAKE}",
            f'"auths": {{"r.io": {{"auth": "{FAKE}"}}}}',
        ):
            with self.subTest(text=text[:40]):
                self.assert_hidden(text, FAKE)

    def test_numeric_password_and_shell_like_password(self) -> None:
        self.assert_hidden("curl -u admin:12345678 https://example.com", "12345678")
        self.assert_hidden("password: $ecretHunter2", "ecretHunter2")

    def test_password_with_at_sign_in_url(self) -> None:
        self.assert_hidden("mysql://root:p@ss@w0rd@db:3306/x", "p@ss", "w0rd")

    def test_keeps_ordinary_text(self) -> None:
        for text in (
            "把 token 数量控制在 4096 以内",
            "max_tokens: 4096",
            "token: string",
            "password: str | None = None",
            "const token = getToken(request)",
            "token = os.environ['API_TOKEN']",
            "API_KEY=${API_KEY}",
            "Authorization: <token>",
            "git commit 3f2a9c1d8e7b6a5f4c3d2e1f0a9b8c7d6e5f4a3b",
            "docker run -u 1000:1000 image",
            "PWD=/work/alpha",
            "忘记密码怎么办",
            "task-runner-with-a-very-long-kebab-name",
            "https://example.com/a?page=2&sort=asc",
            "| token | 说明 |",
            "| password | description |",
            "token == other.token",
            "MAX_TOKEN_COUNT=4096",
            "PRIMARY_KEY=id",
            "name: build\nvalue: 3",
            "the password is required",
            "<name>value</name>",
        ):
            with self.subTest(text=text):
                self.assertEqual(redact(text), text)

    def test_large_and_hostile_input_is_fast(self) -> None:
        samples = {
            "base64": "QUJD" * 250_000,
            "keywords": "password=" * 100_000,
            "quotes": "token='" * 100_000,
            "escaped": '\\"secret\\": \\"' * 60_000,
            "urls": "://a:" * 200_000,
            "flags": "--" + "a-" * 400_000,
            "begin": PEM.format("") * 20_000,
            "headers": PEM.format("") + "\nab: x" * 100_000 + "!",
            "query": "?a" * 400_000,
            "mysql": "mysql " * 100_000,
            "jwt": "eyJ" * 200_000,
            "curl": "curl -u" * 60_000,
            "names": "name: token " * 60_000,
            "tables": "| key " * 100_000,
            "xml": "<key>" * 100_000,
            "yaml": "key: |\n x\n" * 60_000,
            "zh": "密码 " * 100_000,
            "open_quotes": 'token="' * 60_000,
            "escaped_open": 'token=\\"a' * 60_000,
            "triple": 'token="""a' * 60_000,
            "backslashes": 'token="' + "\\" * 400_000,
            "placeholder": "token=your-" + ")" * 200_000 + "x",
            "cli": '--password " ' * 60_000,
        }
        for name, text in samples.items():
            with self.subTest(name=name):
                began = time.process_time()
                redact(text)
                self.assertLess(time.process_time() - began, 5)

    def test_head_does_not_expose_cut_secrets(self) -> None:
        # 前面的长私钥让脱敏后的文本大幅变短，原本在远处的截断点会落进保留范围
        pem = PEM.format("") + "\n" + (FAKE + "\n") * 120 + PEM_END.format("") + "\n"
        for secret in ("gh" + "p_" + FAKE, 'password="correct horse battery staple"', f"https://bob:{FAKE}@example.com"):
            for shift in range(0, 60, 3):
                window = 2000 + 2 * 2048
                filler = "填" * (window - len(pem) - 10 - shift)
                out = redact_head(pem + filler + " " + secret + "尾" * 9000, 2000)
                self.assertLessEqual(len(out), 2000)
                self.assertIn("填填填", out, "内容不应整段丢失")
                for leaked in (FAKE[:6], "correct", "horse", "battery"):
                    self.assertNotIn(leaked, out)
        self.assertEqual(redact_head("短文本", 2), "短文")


if __name__ == "__main__":
    unittest.main()
