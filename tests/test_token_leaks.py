import ast
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "skills" / "token-leaks" / "scripts" / "token_leaks.py"
RULES = ROOT / "skills" / "token-leaks" / "rules"
SPEC = importlib.util.spec_from_file_location("token_leaks", SCRIPT)
token_leaks = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(token_leaks)


def builtin_zstd():
    try:
        from compression import zstd
        return zstd
    except ImportError:
        return None


ZSTD_COMMAND = shutil.which("zstd")


def compress(data):
    """Make a real .zst with whatever this machine has, for the reader tests."""
    if builtin_zstd():
        return builtin_zstd().compress(data)
    return subprocess.run([ZSTD_COMMAND, "-q", "-c"], input=data, stdout=subprocess.PIPE, check=True).stdout


class FakeZstandard:
    """Stands in for the zstandard package, which may not be installed. Same decompressobj shape."""

    class ZstdDecompressor:
        def decompressobj(self):
            return builtin_zstd().ZstdDecompressor()


class TokenLeaksTests(unittest.TestCase):
    def run_cli(self, arguments):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            report = token_leaks.run(arguments)
        return report, output.getvalue()

    def write_jsonl(self, path, rows, malformed=False):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as handle:
            if malformed:
                handle.write("SAMPLE malformed line\n[]\n")
            for row in rows:
                row["sample"] = "SAMPLE invented data"
                handle.write(json.dumps(row) + "\n")

    def custom_args(self, root):
        return [
            "--claude-dir", str(root / "claude"),
            "--codex-dir", str(root / "codex"),
            "--rules", str(RULES),
            "--since", "2020-01-01", "--until", "2030-01-01", "--json",
        ]

    def claude_call(self, message_id="message-SAMPLE", request_id="request-SAMPLE",
                    tokens=100, timestamp="2026-02-01T00:00:00Z"):
        return {
            "type": "assistant", "timestamp": timestamp, "cwd": "/SAMPLE/project",
            "sessionId": "dddddddd-1111-2222-3333-444444444444",
            "requestId": request_id,
            "message": {
                "id": message_id, "model": "claude-sonnet-5-6",
                "content": [{"type": "text", "text": "SAMPLE prompt"}],
                "usage": {
                    "input_tokens": tokens, "cache_read_input_tokens": 0,
                    "cache_creation_input_tokens": 0, "output_tokens": 10,
                    "cache_creation": {
                        "ephemeral_5m_input_tokens": 0,
                        "ephemeral_1h_input_tokens": 0,
                    },
                },
            },
        }

    def test_sample_triggers_every_finding_with_exact_key_totals(self):
        report, _ = self.run_cli(["--sample", "--json"])
        findings = {item["id"]: item for item in report["findings"]}
        self.assertEqual(set(findings), {
            "long_context", "cache_rebuild", "startup_context", "large_results",
            "duplicate_results", "polling", "retry_loops", "premium_model_subagents",
        })
        self.assertEqual(findings["long_context"]["tokens"], 10000)
        self.assertEqual(findings["cache_rebuild"]["tokens"], 30000)
        self.assertEqual(findings["polling"]["tokens"], 1000)
        self.assertEqual(report["totals"]["claude"]["calls"], 8)
        self.assertEqual(report["totals"]["claude"]["uncached_input"], 134800)
        self.assertEqual(report["totals"]["claude"]["cache_write"], 60000)

    def test_default_output_hides_invented_secrets(self):
        _, output = self.run_cli(["--sample"])
        self.assertNotIn("SAMPLE-SECRET", output)
        self.assertNotIn("SAMPLE-SECRET-project", output)
        self.assertNotIn("SAMPLE-SECRET.txt", output)
        self.assertNotIn("git SAMPLE-SECRET", output)
        self.assertIn("Dollar figures are estimates", output)
        self.assertLessEqual(max(map(len, output.splitlines())), 96)

    def test_show_names_warns_and_reveals_only_requested_names(self):
        _, output = self.run_cli(["--sample", "--show-names"])
        self.assertIn("WARNING: --show-names", output)
        self.assertIn("SAMPLE-SECRET-project", output)
        self.assertIn("SAMPLE-SECRET.txt", output)

    def test_repeated_claude_lines_in_and_across_files_count_once(self):
        with tempfile.TemporaryDirectory(prefix="SAMPLE-token-leaks-") as temporary:
            root = Path(temporary)
            call = self.claude_call(tokens=123)
            self.write_jsonl(root / "claude" / "one.jsonl", [call, call.copy()])
            larger_copy = self.claude_call(tokens=456)
            self.write_jsonl(root / "claude" / "two.jsonl", [larger_copy])
            report, _ = self.run_cli(self.custom_args(root))
            self.assertEqual(report["totals"]["claude"]["calls"], 1)
            self.assertEqual(report["totals"]["claude"]["uncached_input"], 456)

    def test_codex_repeated_token_count_and_cached_tokens(self):
        with tempfile.TemporaryDirectory(prefix="SAMPLE-token-leaks-") as temporary:
            root = Path(temporary)
            base = {"input_tokens": 100, "cached_input_tokens": 40,
                    "cache_write_input_tokens": 10, "output_tokens": 5, "total_tokens": 105}
            rows = [
                {"timestamp": "2026-02-01T00:00:00Z", "type": "session_meta",
                 "payload": {"id": "eeeeeeee-1111-2222-3333-444444444444", "cwd": "/SAMPLE/codex"}},
                {"timestamp": "2026-02-01T00:00:01Z", "type": "turn_context",
                 "payload": {"model": "gpt-6-sol", "cwd": "/SAMPLE/codex"}},
                {"timestamp": "2026-02-01T00:00:02Z", "type": "event_msg",
                 "payload": {"type": "token_count", "info": {
                     "total_token_usage": {"total_tokens": 105}, "last_token_usage": base}}},
                {"timestamp": "2026-02-01T00:00:03Z", "type": "event_msg",
                 "payload": {"type": "token_count", "info": {
                     "total_token_usage": {"total_tokens": 105}, "last_token_usage": base}}},
                {"timestamp": "2026-02-01T00:00:04Z", "type": "event_msg",
                 "payload": {"type": "token_count", "info": {
                     "total_token_usage": {"total_tokens": 210}, "last_token_usage": base}}},
            ]
            self.write_jsonl(root / "codex" / "session.jsonl", rows)
            report, _ = self.run_cli(self.custom_args(root))
            totals = report["totals"]["codex"]
            self.assertEqual(totals["calls"], 2)
            self.assertEqual(totals["uncached_input"], 100)
            self.assertEqual(totals["cache_read"], 80)
            self.assertEqual(totals["cache_write"], 20)

    def test_token_usage_record_is_preferred(self):
        report, _ = self.run_cli(["--sample", "--json"])
        totals = report["totals"]["codex"]
        self.assertEqual(totals["calls"], 1)
        self.assertEqual(totals["uncached_input"], 50)
        self.assertEqual(totals["cache_read"], 40)
        self.assertEqual(totals["cache_write"], 10)
        self.assertEqual(totals["output"], 10)

    def test_forked_codex_replay_is_deduplicated(self):
        with tempfile.TemporaryDirectory(prefix="SAMPLE-token-leaks-") as temporary:
            root = Path(temporary)
            usage = {"input_tokens": 100, "cached_input_tokens": 0,
                     "cache_write_input_tokens": 0, "output_tokens": 10, "total_tokens": 110}
            parent_meta = {"timestamp": "2026-02-01T00:00:00Z", "type": "session_meta",
                           "payload": {"id": "ffffffff-1111-2222-3333-444444444444", "cwd": "/SAMPLE"}}
            record = {"timestamp": "2026-02-01T00:00:01Z", "type": "token_usage_record",
                      "payload": {"response_id": "same-response-SAMPLE", "model": "gpt-6-sol", "usage": usage}}
            child_meta = {"timestamp": "2026-02-02T00:00:00Z", "type": "session_meta",
                          "payload": {"id": "11111111-2222-3333-4444-555555555555", "cwd": "/SAMPLE",
                                      "thread_source": "fork"}}
            self.write_jsonl(root / "codex" / "parent.jsonl", [parent_meta, record])
            self.write_jsonl(root / "codex" / "child.jsonl", [child_meta, parent_meta, record])
            report, _ = self.run_cli(self.custom_args(root))
            self.assertEqual(report["totals"]["codex"]["calls"], 1)

    def test_exclude_drops_whole_files_by_path_or_cwd(self):
        report, _ = self.run_cli(["--sample", "--exclude", "sample-secret", "--json"])
        self.assertEqual(report["files_excluded"], 3)
        self.assertEqual(report["files_read"], 1)
        self.assertEqual(report["totals"]["claude"]["calls"], 1)
        self.assertEqual(report["totals"]["codex"]["calls"], 0)

    def test_unknown_model_tokens_are_counted_but_not_priced(self):
        report, _ = self.run_cli(["--sample", "--json"])
        self.assertIn("other", report["not_priced_models"])
        self.assertEqual(report["totals"]["codex"]["calls"], 1)
        self.assertLess(report["priced_call_share"], 1)

    def test_new_rule_file_is_loaded_without_code_changes(self):
        with tempfile.TemporaryDirectory(prefix="SAMPLE-token-leaks-") as temporary:
            rule_dir = Path(temporary)
            rule = {
                "id": "gpt-sample-1", "match": "gpt-sample-1", "provider": "openai",
                "tier": "small", "prices_usd_per_mtok": {
                    "input": 1, "cache_read": .1, "cache_write": 1.25,
                    "cache_write_long": 2.5, "output": 5,
                },
                "cache_ttl_seconds": 1800, "cheaper_model_to_try": None, "long_prompt": None,
            }
            (rule_dir / "new.json").write_text(json.dumps(rule), encoding="utf-8")
            rules, by_id = token_leaks.load_rules(rule_dir)
            self.assertEqual(token_leaks.rule_for("gpt-sample-1-20260201", rules)["id"], "gpt-sample-1")
            self.assertIn("gpt-sample-1", by_id)

    def test_malformed_lines_and_unexpected_types_do_not_crash(self):
        with tempfile.TemporaryDirectory(prefix="SAMPLE-token-leaks-") as temporary:
            root = Path(temporary)
            self.write_jsonl(root / "claude" / "broken.jsonl", [
                {"type": "assistant", "timestamp": ["SAMPLE"], "message": "SAMPLE"},
                self.claude_call(tokens=77),
            ], malformed=True)
            self.write_jsonl(root / "codex" / "broken.jsonl", [
                {"timestamp": "SAMPLE", "type": "event_msg", "payload": []},
            ], malformed=True)
            report, _ = self.run_cli(self.custom_args(root))
            self.assertEqual(report["totals"]["claude"]["calls"], 1)
            self.assertEqual(report["totals"]["claude"]["uncached_input"], 77)

    def test_polling_needs_every_tool_to_be_a_wait(self):
        waits = token_leaks.waiting_tool
        self.assertTrue(waits("exec", "tools.exec_command({cmd:'sleep 30'})"))
        self.assertTrue(waits("exec", 'tools.write_stdin({session_id: 1, chars: ""})'))
        self.assertFalse(waits("exec", "tools.exec_command({cmd:'sleep 1'}); tools.apply_patch(x)"))
        self.assertFalse(waits("exec", "tools.write_stdin({session_id: 1, chars: 'y'})"))
        self.assertFalse(waits("Bash", '{"command": "cat SAMPLE"}'))

    def test_resumed_thread_is_not_counted_as_startup(self):
        with tempfile.TemporaryDirectory(prefix="SAMPLE-token-leaks-") as temporary:
            root = Path(temporary)
            original = self.claude_call(message_id="first-SAMPLE", tokens=30000)
            self.write_jsonl(root / "claude" / "original.jsonl", [original])
            resumed = self.claude_call(message_id="next-SAMPLE", tokens=90000,
                                       timestamp="2026-02-02T00:00:00Z")
            resumed["sessionId"] = "99999999-1111-2222-3333-444444444444"
            copied = dict(original, sessionId=resumed["sessionId"])
            self.write_jsonl(root / "claude" / "resumed.jsonl", [copied, resumed])
            report, _ = self.run_cli(self.custom_args(root))
            startup = [f for f in report["findings"] if f["id"] == "startup_context"]
            self.assertEqual(startup[0]["tokens"], 10000)

    def test_codex_duplicate_output_ignores_wall_time(self):
        def output(seconds):
            return [{"type": "input_text", "text": f"Script completed\nWall time {seconds}"},
                    {"type": "input_text", "text": "SAMPLE body"}]
        self.assertEqual(token_leaks.output_body(output(1)), token_leaks.output_body(output(2)))

    def test_old_cache_write_total_and_odd_bash_input(self):
        with tempfile.TemporaryDirectory(prefix="SAMPLE-token-leaks-") as temporary:
            root = Path(temporary)
            call = self.claude_call()
            del call["message"]["usage"]["cache_creation"]
            call["message"]["usage"]["cache_creation_input_tokens"] = 500
            call["message"]["content"] = [{"type": "tool_use", "id": "t", "name": "Bash",
                                           "input": {"command": []}}]
            self.write_jsonl(root / "claude" / "old.jsonl", [call])
            report, _ = self.run_cli(self.custom_args(root))
            self.assertEqual(report["totals"]["claude"]["cache_write"], 500)

    def test_evidence_is_grouped_by_session_and_carried_totals_say_so(self):
        report, _ = self.run_cli(["--sample", "--json"])
        for finding in report["findings"]:
            keys = [(row["tool"], row["session"]) for row in finding["evidence"]]
            self.assertEqual(len(keys), len(set(keys)), finding["id"])
        startup = next(f for f in report["findings"] if f["id"] == "startup_context")
        row = startup["evidence"][0]
        self.assertEqual(row["cases"], startup["calls"])
        self.assertEqual(row["tokens"], startup["tokens"])
        self.assertEqual(startup["saving_per_10k_trimmed"]["tokens"], 71100)  # 7 calls of 10,000, then 1,000 and 100
        _, output = self.run_cli(["--sample"])
        self.assertIn("tokens carried", output)
        self.assertIn("not what you can save", " ".join(output.split()))

    def codex_rows(self, output, later_calls):
        def record(number):
            return {"timestamp": f"2026-02-01T00:{number:02d}:00Z", "type": "token_usage_record",
                    "payload": {"response_id": f"r{number}", "model": "gpt-6-sol",
                                "usage": {"input_tokens": 100, "output_tokens": 1}}}
        rows = [{"timestamp": "2026-02-01T00:00:00Z", "type": "session_meta",
                 "payload": {"id": "abababab-1111-2222-3333-444444444444", "cwd": "/SAMPLE"}},
                {"timestamp": "2026-02-01T00:00:00Z", "type": "response_item",
                 "payload": {"type": "custom_tool_call", "call_id": "c1", "name": "exec",
                             "input": "SAMPLE"}},
                record(1),
                {"timestamp": "2026-02-01T00:01:30Z", "type": "response_item",
                 "payload": {"type": "custom_tool_call_output", "call_id": "c1", "output": output}}]
        return rows + [record(number) for number in range(2, 2 + later_calls)]

    def findings(self, root):
        report, _ = self.run_cli(self.custom_args(root))
        return report, {item["id"]: item for item in report["findings"]}

    def test_codex_input_text_output_is_counted(self):
        with tempfile.TemporaryDirectory(prefix="SAMPLE-token-leaks-") as temporary:
            root = Path(temporary)
            output = [{"type": "input_text", "text": "x" * 40000}]
            self.write_jsonl(root / "codex" / "a.jsonl", self.codex_rows(output, 3))
            _, found = self.findings(root)
            self.assertEqual(found["large_results"]["tokens"], 15000)

    def test_odd_rows_are_skipped_and_counted(self):
        with tempfile.TemporaryDirectory(prefix="SAMPLE-token-leaks-") as temporary:
            root = Path(temporary)
            bad = []
            for field, value in (("id", ["a"]), ("id", {"a": 1})):
                row = self.claude_call()
                row["message"][field] = value
                bad.append(json.dumps(row))
            row = self.claude_call()
            row["requestId"] = ["a"]
            bad.append(json.dumps(row))
            row = self.claude_call()
            row["message"]["content"] = [{"type": "tool_use", "id": "t", "name": ["a"], "input": {}}]
            bad.append(json.dumps(row))
            bad.append('{"type":"assistant","x":' + "[" * 100000 + "]" * 100000 + "}")
            bad.append('{"type":"assistant","x":' + "9" * 5000 + "}")
            bad.append('{"type":"assistant", broken')
            path = root / "claude" / "odd.jsonl"
            path.parent.mkdir(parents=True)
            path.write_text("\n".join(bad + [json.dumps(self.claude_call(tokens=7))]) + "\n")
            report, _ = self.run_cli(self.custom_args(root))
            self.assertEqual(report["totals"]["claude"]["uncached_input"], 7)
            # Python without a digit limit reads the big number and simply ignores that row.
            self.assertIn(report["skipped_rows"], (6, 7))
            _, output = self.run_cli(self.custom_args(root)[:-1])
            self.assertIn("rows that could not be read", output)

    def test_rebuild_needs_earlier_cache_activity_and_a_price_file_for_idle(self):
        def pair(first_write, model):
            first = self.claude_call(message_id="a", tokens=30000 - first_write)
            second = self.claude_call(message_id="b", tokens=30000, timestamp="2026-02-02T00:00:00Z")
            first["message"]["usage"]["cache_creation_input_tokens"] = first_write
            first["message"]["model"] = second["message"]["model"] = model
            return [first, second]
        for write, model, expected in ((0, "claude-sonnet-5-6", None),
                                       (30000, "claude-sonnet-5-6", "idle longer than cache lifetime: 1"),
                                       (30000, "claude-unlisted-9", "unknown: 1")):
            with tempfile.TemporaryDirectory(prefix="SAMPLE-token-leaks-") as temporary:
                root = Path(temporary)
                self.write_jsonl(root / "claude" / "a.jsonl", pair(write, model))
                _, found = self.findings(root)
                self.assertEqual(found.get("cache_rebuild", {}).get("detail"), expected)

    def test_trim_saving_for_a_small_setup(self):
        with tempfile.TemporaryDirectory(prefix="SAMPLE-token-leaks-") as temporary:
            root = Path(temporary)
            self.write_jsonl(root / "claude" / "a.jsonl", [
                self.claude_call(message_id=f"m{i}", tokens=22000,
                                 timestamp=f"2026-02-01T00:{i:02d}:00Z") for i in range(10)])
            _, found = self.findings(root)
            self.assertEqual(found["startup_context"]["saving_per_10k_trimmed"]["tokens"], 100000)

    def test_archived_sessions_count_once_and_compressed_logs_are_reported(self):
        with tempfile.TemporaryDirectory(prefix="SAMPLE-token-leaks-") as temporary:
            root = Path(temporary)
            rows = self.codex_rows("SAMPLE", 1)
            args = self.custom_args(root)
            args[args.index("--codex-dir") + 1] = str(root / "sessions")
            self.write_jsonl(root / "sessions" / "a.jsonl", rows)
            self.write_jsonl(root / "archived_sessions" / "a.jsonl", rows)
            other = self.codex_rows("SAMPLE", 0)
            other[0]["payload"]["id"] = "cdcdcdcd-1111-2222-3333-444444444444"
            other[2]["payload"]["response_id"] = "only-archived"
            self.write_jsonl(root / "archived_sessions" / "b.jsonl", other)
            (root / "sessions" / "old.jsonl.zst").write_bytes(b"SAMPLE")
            (root / "sessions" / "a.jsonl.zst").write_bytes(b"SAMPLE")  # has a plain copy
            with mock.patch.object(token_leaks, "zstd_reader", return_value=(None, None)):
                report, _ = self.run_cli(args)
            self.assertEqual(report["totals"]["codex"]["calls"], 3)
            self.assertEqual(report["compressed_logs_not_read"], 1)

    def test_only_public_or_priced_model_names_are_printed(self):
        key_like = "-".join(["gpt", "sk", "live", "abc" + "123" + "def" + "456"])  # made up, built here
        for name in (key_like, "claude-acme-internal", "gpt-4-acmecorp"):
            self.assertEqual(token_leaks.safe_model(name), "other", name)
        for name in ("claude-opus-5-6", "claude-3-5-sonnet-20241022", "gpt-6.3-astra", "gpt-4o-mini",
                     "codex-auto-review"):
            self.assertEqual(token_leaks.safe_model(name), name)
        self.assertEqual(token_leaks.safe_model("acme-model", priced=True), "acme-model")

    def test_small_cli_edges(self):
        _, output = self.run_cli(["--sample", "--exclude", "sample"])
        self.assertIn("excluded by --exclude", output)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
            token_leaks.run(["--days", "999999999999"])
        self.assertEqual(raised.exception.code, 2)
        for action in token_leaks.build_parser()._actions:
            self.assertTrue(action.help, action.dest)

    def readers(self):
        found = []
        if builtin_zstd():
            found.append(("builtin", builtin_zstd()))
            found.append(("package", FakeZstandard))
        if ZSTD_COMMAND:
            found.append(("command", ZSTD_COMMAND))
        return found

    def session_layout(self, root, places):
        rows = self.codex_rows([{"type": "input_text", "text": "x" * 40000}], 3)
        data = ("".join(json.dumps(row) + "\n" for row in rows)).encode()
        for place in places:
            path = root / place
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(compress(data) if place.endswith(".zst") else data)
        args = self.custom_args(root)
        args[args.index("--codex-dir") + 1] = str(root / "sessions")
        return args, data

    @unittest.skipUnless(builtin_zstd() or ZSTD_COMMAND, "no way to make a .zst here")
    def test_compressed_logs_read_the_same_with_every_reader(self):
        with tempfile.TemporaryDirectory(prefix="SAMPLE-token-leaks-") as temporary:
            args, _ = self.session_layout(Path(temporary), ["sessions/a.jsonl.zst"])
            for reader in self.readers():
                with mock.patch.object(token_leaks, "zstd_reader", return_value=reader):
                    report, _ = self.run_cli(args)
                self.assertEqual(report["totals"]["codex"]["calls"], 4, reader[0])
                found = {item["id"]: item for item in report["findings"]}
                self.assertEqual(found["large_results"]["tokens"], 15000, reader[0])
                self.assertEqual(report["damaged_compressed_logs"], 0, reader[0])

    @unittest.skipUnless(builtin_zstd() or ZSTD_COMMAND, "no way to make a .zst here")
    def test_one_session_in_several_places_counts_once(self):
        with tempfile.TemporaryDirectory(prefix="SAMPLE-token-leaks-") as temporary:
            args, _ = self.session_layout(Path(temporary), [
                "sessions/a.jsonl", "sessions/a.jsonl.zst",
                "archived_sessions/a.jsonl", "archived_sessions/a.jsonl.zst"])
            report, _ = self.run_cli(args)
            self.assertEqual(report["files_read"], 1)
            self.assertEqual(report["totals"]["codex"]["calls"], 4)
            found = {item["id"]: item for item in report["findings"]}
            self.assertEqual(found["large_results"]["tokens"], 15000)

    @unittest.skipUnless(builtin_zstd() or ZSTD_COMMAND, "no way to make a .zst here")
    def test_damaged_compressed_log_is_skipped_and_counted(self):
        with tempfile.TemporaryDirectory(prefix="SAMPLE-token-leaks-") as temporary:
            root = Path(temporary)
            args, data = self.session_layout(root, ["sessions/good.jsonl"])
            packed = compress(data)
            (root / "sessions" / "cut.jsonl.zst").write_bytes(packed[:len(packed) // 2])
            (root / "sessions" / "junk.jsonl.zst").write_bytes(b"SAMPLE not zstd at all")
            for reader in self.readers():
                with mock.patch.object(token_leaks, "zstd_reader", return_value=reader):
                    report, _ = self.run_cli(args)
                    _, output = self.run_cli(args[:-1])
                self.assertEqual(report["damaged_compressed_logs"], 2, reader[0])
                self.assertEqual(report["totals"]["codex"]["calls"], 4, reader[0])
                self.assertIn("damaged or cut off", output)

    def test_without_any_zstd_reader_the_report_says_how_to_fix_it(self):
        with tempfile.TemporaryDirectory(prefix="SAMPLE-token-leaks-") as temporary:
            root = Path(temporary)
            (root / "codex").mkdir()
            (root / "codex" / "old.jsonl.zst").write_bytes(b"SAMPLE")
            with mock.patch.object(token_leaks, "zstd_reader", return_value=(None, None)):
                report, _ = self.run_cli(self.custom_args(root))
                _, output = self.run_cli(self.custom_args(root)[:-1])
            self.assertEqual(report["compressed_logs_not_read"], 1)
            self.assertIn("To read them", output)

    def test_only_the_zstd_command_is_ever_run_and_never_through_a_shell(self):
        tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
        runs = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and getattr(node.func.value, "id", "") in ("subprocess", "os")
                and node.func.attr in ("Popen", "run", "call", "system", "popen", "check_output", "check_call")]
        self.assertEqual(len(runs), 1)
        self.assertIsInstance(runs[0].args[0], ast.List)
        self.assertNotIn("shell", [keyword.arg for keyword in runs[0].keywords])

    def test_script_has_no_network_imports(self):
        tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        self.assertTrue({"socket", "urllib", "http", "requests"}.isdisjoint(imported))

    def test_no_dash_characters_in_user_facing_files(self):
        paths = [SCRIPT, ROOT / "tests" / "test_token_leaks.py", ROOT / "README.md",
                 ROOT / "skills" / "token-leaks" / "SKILL.md"]
        paths.extend((ROOT / "skills" / "token-leaks" / "sample").rglob("*.jsonl"))
        for path in paths:
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("\N{EM DASH}", text, path)
            self.assertNotIn("\N{EN DASH}", text, path)


if __name__ == "__main__":
    unittest.main()
