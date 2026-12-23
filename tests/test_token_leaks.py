import ast
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "skills" / "token-leaks" / "scripts" / "token_leaks.py"
RULES = ROOT / "skills" / "token-leaks" / "rules"
SPEC = importlib.util.spec_from_file_location("token_leaks", SCRIPT)
token_leaks = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(token_leaks)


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
        self.assertEqual(report["totals"]["claude"]["uncached_input"], 164800)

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
        self.assertEqual(startup["saving_per_10k_trimmed"]["tokens"], 10000 * startup["calls"])
        _, output = self.run_cli(["--sample"])
        self.assertIn("tokens carried", output)
        self.assertIn("not what you can save", " ".join(output.split()))

    def test_script_has_no_network_or_subprocess_imports(self):
        tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        self.assertTrue({"subprocess", "socket", "urllib", "http", "requests"}.isdisjoint(imported))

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
