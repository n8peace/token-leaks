#!/usr/bin/env python3
"""Find avoidable token use in local Claude Code and Codex CLI logs."""

import argparse
import contextlib
import datetime as dt
import hashlib
import io
import json
import os
import re
import shutil
import statistics
import subprocess
import textwrap
from pathlib import Path


TRIM_STEP = 10000
MAX_NUMBER = 10 ** 12
TEXT_BLOCKS = ("text", "input_text", "output_text")
# Public model id shapes. Anything else is shown only if it has a price file.
PUBLIC_MODEL_RE = re.compile(
    r"claude-(?:(?:opus|sonnet|haiku|fable|mythos)(?:-\d{1,2}){1,2}|\d(?:-\d)?-(?:opus|sonnet|haiku))(?:-\d{8})?"
    r"|gpt-\d{1,2}(?:\.\d{1,2})?o?(?:-(?:mini|nano|pro|max|codex|sol|terra|luna|astra)){0,3}(?:-\d{4}-\d{2}-\d{2})?"
    r"|codex-(?:auto-review|mini-latest)")
HEX_RE = re.compile(r"^[0-9a-fA-F-]{8,}$")
BUILTINS = {
    "Bash", "Read", "Grep", "Glob", "Edit", "Write", "Agent", "Task", "WebFetch",
    "WebSearch", "exec", "wait", "sleep", "wait_agent", "spawn_agent", "send_message",
}
READ_ONLY = {"Read", "Grep", "Glob", "LS", "WebFetch", "WebSearch"}
COMMANDS = {
    "git", "cat", "grep", "rg", "sed", "find", "ls", "npm", "pnpm", "python",
    "python3", "pytest", "node", "curl", "gh", "xcodebuild", "swift", "cargo", "go",
    "make", "docker", "sleep", "tail", "head",
}
FINDING_INFO = {
    "long_context": ("Long contexts", "Every response re-reads the whole history, and this is the part past the line.",
                     "Use /clear between unrelated tasks (Codex: /new), and /compact in the middle of a long one."),
    "cache_rebuild": ("Cache rebuilds", "Context that was cached earlier was not read from cache, so it was paid for at a higher rate. "
                      "Codex logs do not record cache writes, so for Codex this rests on cached input counts alone.",
                      "Pick the model before you start, not midway. After a long break, start fresh with /clear "
                      "or /new instead of resuming a big thread."),
    "startup_context": ("Startup context", "A thread's first turn (instructions, tools, skills, and your first message), re-read on every turn.",
                        "Run /context (Claude Code) to see what loads. Trim CLAUDE.md or AGENTS.md, and turn off "
                        "MCP servers, plugins, and skills you do not use."),
    "large_results": ("Large tool results", "A big tool output stayed in context and was re-read on later turns.",
                      "Ask for less: read line ranges, pipe long output through grep or tail, or hand the search "
                      "to a subagent."),
    "duplicate_results": ("Duplicate tool results", "The same call returned the same sizable result again.",
                          "Tell your agent not to re-read files that have not changed, and /compact less often "
                          "mid-task if it re-reads afterward."),
    "polling": ("Waiting and polling", "Turns that existed only to wait, each re-reading the whole context.",
                "Run long commands in the background and act on the completion notice, or wait once with a long "
                "timeout."),
    "retry_loops": ("Repeated failures", "The same call failed again with the same inputs and the same error.",
                    "Add a standing instruction: after a failure, read the error and change something before "
                    "retrying."),
    "premium_model_subagents": ("Premium read-only subagents", "Top-tier subagents that only searched and read.",
                                "Set a cheaper model on search and read subagents (the model field in the agent "
                                "definition, or ask for one when delegating)."),
}

def number(value, default=0):
    """Return a safe nonnegative integer."""
    if isinstance(value, bool):
        return default
    try:
        result = int(value)
        return default if result > MAX_NUMBER else max(0, result)
    except (TypeError, ValueError, OverflowError):
        return default

def parse_time(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc)
    except (ValueError, OverflowError):
        return None

def digest(value):
    if not isinstance(value, str):
        value = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(value.encode("utf-8", "replace")).hexdigest()

def text_chars(value):
    if isinstance(value, str):
        return len(value)
    if isinstance(value, list):
        return sum(len(item.get("text", "")) for item in value
                   if isinstance(item, dict) and item.get("type") in TEXT_BLOCKS
                   and isinstance(item.get("text"), str))
    return 0

def session_label(value):
    value = value if isinstance(value, str) else ""
    if HEX_RE.fullmatch(value):
        return value.replace("-", "")[:8].lower()
    return digest(value)[:8]

def safe_model(value, priced=False):
    if isinstance(value, str) and (priced or PUBLIC_MODEL_RE.fullmatch(value)):
        return value
    return "other"

def load_rules(directory):
    rules = []
    by_id = {}
    try:
        paths = sorted(Path(directory).glob("*.json"))
    except (OSError, TypeError):
        paths = []
    for path in paths:
        try:
            with path.open(encoding="utf-8") as handle:
                rule = json.load(handle)
            if not isinstance(rule, dict) or not isinstance(rule.get("match"), str):
                continue
            prices = rule.get("prices_usd_per_mtok")
            if not isinstance(prices, dict):
                continue
            rules.append(rule)
            if isinstance(rule.get("id"), str):
                by_id[rule["id"]] = rule
        except (OSError, ValueError, RecursionError):
            continue
    return rules, by_id

def rule_for(model, rules):
    if not isinstance(model, str):
        return None
    for rule in rules:
        match = rule["match"]
        if model == match or re.fullmatch(re.escape(match) + r"-\d{8}", model):
            return rule
    return None

def prices_for(call):
    rule = call.get("rule")
    if not rule:
        return None
    prices = rule["prices_usd_per_mtok"]
    long_prompt = rule.get("long_prompt")
    if isinstance(long_prompt, dict) and call["context"] > number(long_prompt.get("above_input_tokens")):
        candidate = long_prompt.get("prices_usd_per_mtok")
        if isinstance(candidate, dict):
            prices = candidate
    return prices

def price(call, counts=None, prices=None):
    prices = prices or prices_for(call)
    if not prices:
        return None
    counts = counts or call
    total = (
        number(counts.get("uncached")) * float(prices.get("input", 0))
        + number(counts.get("cache_read")) * float(prices.get("cache_read", 0))
        + number(counts.get("write_short")) * float(prices.get("cache_write", 0))
        + number(counts.get("write_long")) * float(prices.get("cache_write_long", 0))
        + number(counts.get("output")) * float(prices.get("output", 0))
    )
    return total / 1_000_000

def input_price(call):
    prices = prices_for(call)
    if not prices or not call["context"]:
        return None
    weighted = (
        call["uncached"] * float(prices.get("input", 0))
        + call["cache_read"] * float(prices.get("cache_read", 0))
        + call["write_short"] * float(prices.get("cache_write", 0))
        + call["write_long"] * float(prices.get("cache_write_long", 0))
    )
    return weighted / call["context"] / 1_000_000

def normalized_call(tool, thread, session, subagent, model, timestamp, usage, tools):
    uncached = number(usage.get("uncached"))
    cache_read = number(usage.get("cache_read"))
    write_short = number(usage.get("write_short"))
    write_long = number(usage.get("write_long"))
    output = number(usage.get("output"))
    return {
        "tool": tool, "thread": thread, "session": session, "subagent": bool(subagent),
        "model": model if isinstance(model, str) else "", "timestamp": timestamp,
        "uncached": uncached, "cache_read": cache_read, "write_short": write_short,
        "write_long": write_long, "output": output,
        "context": uncached + cache_read + write_short + write_long,
        "tools": tools, "cwd": "", "inherited": False, "epoch": 0,
    }

class DamagedLog(Exception):
    """A compressed log that is corrupt or cut off."""

def zstd_reader():
    """How .zst files can be read here: built in, the zstandard package, the zstd command, or not."""
    try:
        from compression import zstd  # Python 3.14 and newer
        return "builtin", zstd
    except ImportError:
        pass
    try:
        import zstandard
        return "package", zstandard
    except ImportError:
        pass
    command = shutil.which("zstd")
    return ("command", command) if command else (None, None)

def package_chunks(zstandard, path):
    """Decompressed pieces from the zstandard package, failing if the file stops mid frame."""
    with open(path, "rb") as handle:
        stream, open_frame = zstandard.ZstdDecompressor().decompressobj(), False
        while True:
            data = handle.read(65536)
            if not data:
                break
            while data:
                yield stream.decompress(data)
                data, open_frame = b"", True
                if stream.eof:
                    data, open_frame = stream.unused_data, False
                    stream = zstandard.ZstdDecompressor().decompressobj()
        if open_frame:
            raise DamagedLog()

def split_lines(chunks):
    pieces = []
    for chunk in chunks:
        if b"\n" not in chunk:
            pieces.append(chunk)
            continue
        lines = b"".join(pieces + [chunk]).split(b"\n")
        pieces = [lines.pop()]
        for line in lines:
            yield line.decode("utf-8", "replace") + "\n"
    tail = b"".join(pieces)
    if tail:
        yield tail.decode("utf-8", "replace")

def command_lines(command, path):
    """Stream through the installed zstd command: fixed arguments, no shell, nothing written to disk."""
    process = subprocess.Popen([command, "-d", "-q", "-c", "--", str(path)], stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        with io.TextIOWrapper(process.stdout, encoding="utf-8", errors="replace") as text:
            yield from text
        if process.wait() != 0:
            raise DamagedLog()
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()
        process.stdout.close()

def compressed_lines(path):
    kind, tool = zstd_reader()
    try:
        if kind == "builtin":
            with tool.open(path, "rt", encoding="utf-8", errors="replace") as handle:
                yield from handle
        elif kind == "package":
            yield from split_lines(package_chunks(tool, path))
        elif kind == "command":
            yield from command_lines(tool, path)
        else:
            raise DamagedLog()
    except Exception:  # each reader has its own error types
        raise DamagedLog() from None

@contextlib.contextmanager
def open_log(path):
    """Lines of a plain or compressed log, streamed."""
    if path.suffix != ".zst":
        with path.open(encoding="utf-8", errors="replace") as handle:
            yield handle
        return
    lines = compressed_lines(path)
    try:
        yield lines
    finally:
        lines.close()

def first_timestamp(path):
    try:
        with open_log(path) as handle:
            for line in handle:
                if '"timestamp"' not in line:
                    continue
                try:
                    value = json.loads(line).get("timestamp")
                except (ValueError, RecursionError, AttributeError):
                    continue
                parsed = parse_time(value)
                if parsed:
                    return parsed
    except (OSError, DamagedLog):
        pass
    return dt.datetime.max.replace(tzinfo=dt.timezone.utc)

def eligible_files(directory, since, sample, compressed):
    try:
        paths = list(Path(directory).rglob("*.jsonl"))
        if compressed:
            paths += Path(directory).rglob("*.jsonl.zst")
    except (OSError, TypeError):
        return []
    result = []
    for path in paths:
        try:
            if path.is_symlink():
                continue
            if not sample and since and dt.datetime.fromtimestamp(
                    path.stat().st_mtime, dt.timezone.utc) < since:
                continue
        except OSError:
            continue
        result.append(path)
    return sorted(result, key=lambda item: (first_timestamp(item), str(item)))

def codex_directories(directory):
    """The sessions folder, plus the archived one that sits next to it."""
    path = Path(directory)
    return [path, path.parent / "archived_sessions"] if path.name == "sessions" else [path]

def compressed_count(directories, since, sample, excludes):
    """With no way to read them, count the compressed logs in the window that have no plain copy."""
    count = 0
    for directory in directories:
        for path in Path(directory).rglob("*.jsonl.zst"):
            try:
                if path.with_suffix("").exists() or any(term in str(path).lower() for term in excludes):
                    continue
                if not sample and since and dt.datetime.fromtimestamp(
                        path.stat().st_mtime, dt.timezone.utc) < since:
                    continue
            except OSError:
                continue
            count += 1
    return count

def check_ids(*values):
    """Raise for an id or name that is not plain text, so the row is skipped."""
    if any(value is not None and not isinstance(value, str) for value in values):
        raise TypeError("id or name is not text")

def make_tool(call_id, name, raw_input, kind=""):
    check_ids(call_id, name)
    raw = raw_input if isinstance(raw_input, str) else json.dumps(
        raw_input, sort_keys=True, separators=(",", ":"), default=str)
    waiting = waiting_tool(name, raw, kind)
    command_word = ""
    target_name = ""
    parsed_input = raw_input if isinstance(raw_input, dict) else None
    if parsed_input is None:
        try:
            candidate = json.loads(raw)
            parsed_input = candidate if isinstance(candidate, dict) else None
        except (ValueError, RecursionError):
            pass
    if name == "Bash":
        command = parsed_input.get("command", "") if parsed_input else raw
        first = command.strip().split(None, 1)[0] if isinstance(command, str) and command.strip() else ""
        command_word = first if first in COMMANDS else ""
    if name == "Read" and parsed_input:
        target = parsed_input.get("file_path") or parsed_input.get("path")
        if isinstance(target, str):
            target_name = os.path.basename(target)
    return {
        "id": call_id if isinstance(call_id, str) else digest(raw)[:16],
        "name": name if isinstance(name, str) else "", "input_hash": digest(raw),
        "input_chars": len(raw), "command_word": command_word, "target_name": target_name,
        "result_chars": 0, "result_hash": "", "is_error": False, "waiting": waiting,
    }

def waiting_tool(name, raw, kind=""):
    if name in {"TaskOutput", "BashOutput", "wait", "sleep", "wait_agent"}:
        return True
    if name == "Bash":
        command = ""
        try:
            parsed = json.loads(raw)
            command = parsed.get("command", "") if isinstance(parsed, dict) else ""
            command = command if isinstance(command, str) else ""
        except (ValueError, RecursionError):
            command = raw
        command = command.strip().lower()
        return command.startswith("sleep ") or (
            (command.startswith("until ") or command.startswith("while ")) and "sleep" in command)
    if name == "exec":
        used = re.findall(r"tools\.([A-Za-z_][A-Za-z0-9_]*)\s*\(", raw)
        if not used or any(tool not in {"write_stdin", "exec_command"} for tool in used):
            return False
        if re.search(r"chars[\"']?\s*:\s*(?:\"[^\"]|'[^']|`[^`])", raw):
            return False
        commands = re.findall(r"cmd[\"']?\s*:\s*[\"'`]\s*([^\"'`]*)", raw)
        if len(commands) != used.count("exec_command"):
            return False
        return all(command.lower().startswith("sleep ") for command in commands)
    return False

def claude_file(path, excludes):
    calls, results, compactions, cwds = [], {}, [], set()
    by_key = {}
    forked = False
    skipped = 0
    with open_log(path) as handle:
        for line in handle:
            if not any(marker in line for marker in (
                    '"assistant"', '"user"', '"compact_boundary"', '"forkedSkill"', '"cwd"')):
                continue
            try:
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise TypeError("row is not an object")
                cwd = row.get("cwd")
                if isinstance(cwd, str):
                    cwds.add(cwd)
                row_type = row.get("type")
                forked = forked or bool(
                    row.get("forkedSkill") or row.get("isCompactSummary") and not by_key)
                timestamp = parse_time(row.get("timestamp"))
                session = row.get("sessionId") if isinstance(row.get("sessionId"), str) else ""
                agent = row.get("agentId") if isinstance(row.get("agentId"), str) else ""
                thread = session + ":" + agent
                if row_type == "system" and row.get("subtype") == "compact_boundary":
                    compactions.append((thread, timestamp))
                elif row_type == "user":
                    message = row.get("message")
                    content = message.get("content") if isinstance(message, dict) else None
                    if not isinstance(content, list):
                        continue
                    for block in content:
                        if not isinstance(block, dict) or block.get("type") != "tool_result":
                            continue
                        call_id = block.get("tool_use_id")
                        check_ids(call_id)
                        if call_id is None:
                            continue
                        chars = text_chars(block.get("content"))
                        result_value = block.get("content")
                        results[call_id] = (chars, digest(result_value), bool(block.get("is_error")))
                elif row_type == "assistant":
                    message = row.get("message")
                    if not isinstance(message, dict) or message.get("model") == "<synthetic>":
                        continue
                    usage = message.get("usage")
                    if not isinstance(usage, dict):
                        continue
                    creation = usage.get("cache_creation")
                    creation = creation if isinstance(creation, dict) else {}
                    amounts = {
                        "uncached": number(usage.get("input_tokens")),
                        "cache_read": number(usage.get("cache_read_input_tokens")),
                        "write_short": number(creation.get("ephemeral_5m_input_tokens")),
                        "write_long": number(creation.get("ephemeral_1h_input_tokens")),
                        "output": number(usage.get("output_tokens")),
                    }
                    if not amounts["write_short"] and not amounts["write_long"]:
                        amounts["write_short"] = number(usage.get("cache_creation_input_tokens"))
                    if not any(amounts.values()):
                        continue
                    check_ids(message.get("id"), row.get("requestId"), message.get("model"))
                    key = (message.get("id"), row.get("requestId"))
                    if key == (None, None):
                        key = ("missing", row.get("timestamp"), digest(usage))
                    blocks = message.get("content")
                    tools = []
                    if isinstance(blocks, list):
                        for block in blocks:
                            if isinstance(block, dict) and block.get("type") == "tool_use":
                                tools.append(make_tool(block.get("id"), block.get("name"), block.get("input")))
                    if key not in by_key:
                        call = normalized_call("claude", thread, session, bool(agent),
                                               message.get("model"), timestamp, amounts, tools)
                        call["cwd"] = cwd if isinstance(cwd, str) else ""
                        call["dedupe"] = key
                        call["position"] = len(calls)
                        calls.append(call)
                        by_key[key] = call
                    else:
                        call = by_key[key]
                        known = {item["id"] for item in call["tools"]}
                        call["tools"].extend(item for item in tools if item["id"] not in known)
                        if sum(amounts.values()) > call["context"] + call["output"]:
                            replacement = normalized_call("claude", thread, session, bool(agent),
                                                          message.get("model"), timestamp, amounts, call["tools"])
                            replacement.update({"cwd": call["cwd"], "dedupe": key, "position": call["position"]})
                            calls[call["position"]] = replacement
                            by_key[key] = replacement
            except Exception:  # one odd row must never stop the report
                skipped += 1
    target_text = str(path).lower() + "\n" + "\n".join(cwds).lower()
    if any(term in target_text for term in excludes):
        return {"excluded": True}
    for call in calls:
        call["inherited"] = forked
    return {"excluded": False, "calls": calls, "results": results,
            "compactions": compactions, "cwds": cwds, "skipped": skipped}

def output_head(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list) and value and isinstance(value[0], dict):
        return str(value[0].get("text", ""))
    return ""

def output_body(value):
    """The output without the "Script completed, wall time" header."""
    if isinstance(value, list):
        return value[1:] if output_head(value).startswith("Script ") else value
    if isinstance(value, str) and value.startswith("Script ") and "Output:" in value:
        return value.split("Output:", 1)[1]
    return value

def codex_usage(raw):
    if not isinstance(raw, dict):
        return None
    inputs = number(raw.get("input_tokens"))
    cached = number(raw.get("cached_input_tokens"))
    writes = number(raw.get("cache_write_input_tokens"))
    return {"uncached": max(0, inputs - cached - writes), "cache_read": cached,
            "write_short": writes, "write_long": 0, "output": number(raw.get("output_tokens"))}

def codex_file(path, excludes):
    records, legacy, results, compactions, cwds = [], [], {}, [], set()
    meta, model, pending, legacy_pending = None, "", [], []
    previous_total = object()
    skipped = 0
    with open_log(path) as handle:
        for line in handle:
            if not any(marker in line for marker in (
                    '"session_meta"', '"turn_context"', '"token_usage_record"',
                    '"token_count"', '"response_item"', '"compacted"', '"cwd"')):
                continue
            try:
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise TypeError("row is not an object")
                timestamp = parse_time(row.get("timestamp"))
                row_type, payload = row.get("type"), row.get("payload")
                payload = payload if isinstance(payload, dict) else {}
                if row_type == "session_meta" and meta is None:
                    meta = payload
                    if isinstance(payload.get("cwd"), str):
                        cwds.add(payload["cwd"])
                elif row_type == "turn_context":
                    if isinstance(payload.get("model"), str):
                        model = payload["model"]
                    if isinstance(payload.get("cwd"), str):
                        cwds.add(payload["cwd"])
                elif row_type == "compacted":
                    compactions.append(timestamp)
                elif row_type == "response_item":
                    kind = payload.get("type")
                    if kind in {"custom_tool_call", "function_call"}:
                        raw = payload.get("input") if kind == "custom_tool_call" else payload.get("arguments")
                        made = make_tool(payload.get("call_id"), payload.get("name"), raw, kind)
                        pending.append(made)
                        legacy_pending.append(made)
                    elif kind in {"custom_tool_call_output", "function_call_output"}:
                        call_id = payload.get("call_id")
                        output = payload.get("output")
                        check_ids(call_id)
                        if call_id is not None:
                            results[call_id] = (text_chars(output), digest(output_body(output)),
                                                output_head(output).startswith("Script failed"))
                elif row_type == "token_usage_record":
                    usage = codex_usage(payload.get("usage"))
                    if usage:
                        check_ids(payload.get("response_id"), payload.get("model"))
                        record_id = payload.get("response_id")
                        if not isinstance(record_id, str):
                            record_id = ("missing", row.get("timestamp"), digest(payload.get("usage")))
                        records.append((timestamp, record_id,
                                        payload.get("model") or model, usage, pending))
                        pending = []
                elif row_type == "event_msg" and payload.get("type") == "token_count":
                    info = payload.get("info")
                    if not isinstance(info, dict):
                        continue
                    total = info.get("total_token_usage")
                    last = info.get("last_token_usage")
                    total_value = total.get("total_tokens") if isinstance(total, dict) else None
                    if total_value is not None and not isinstance(total_value, int):
                        raise TypeError("token total is not a number")
                    if total_value == previous_total:
                        continue
                    previous_total = total_value
                    usage = codex_usage(last)
                    if usage:
                        legacy.append((timestamp, ("legacy", timestamp, total_value), model, usage, legacy_pending))
                        legacy_pending = []
            except Exception:  # one odd row must never stop the report
                skipped += 1
    target_text = str(path).lower() + "\n" + "\n".join(cwds).lower()
    if any(term in target_text for term in excludes):
        return {"excluded": True}
    meta = meta or {}
    session = meta.get("id") or meta.get("session_id") or digest(str(path))[:16]
    session = session if isinstance(session, str) else digest(str(session))[:16]
    source = meta.get("source")
    subagent = isinstance(source, dict) and "subagent" in source
    selected = records if records else legacy
    calls = []
    for timestamp, key, item_model, usage, tools in selected:
        call = normalized_call("codex", session, session, subagent, item_model,
                               timestamp, usage, list(tools))
        call["cwd"] = next(iter(cwds), "")
        call["dedupe"] = key
        call["inherited"] = bool(meta.get("forked_from_id"))
        calls.append(call)
    return {"excluded": False, "calls": calls, "results": results,
            "compactions": [(session, value) for value in compactions], "cwds": cwds,
            "skipped": skipped}

def collect(args, since):
    calls, compactions = [], []
    seen_calls, seen_tools = {}, set()
    files_read = files_excluded = skipped = 0
    codex_dirs = codex_directories(args.codex_dir)
    sources = [(args.claude_dir, claude_file)] + [(item, codex_file) for item in codex_dirs]
    excludes = [item.lower() for item in args.exclude]
    readable = zstd_reader()[0] is not None
    compressed = 0 if readable else compressed_count(
        [args.claude_dir] + codex_dirs, since, args.sample, excludes)
    damaged = 0
    codex_names = set()
    for directory, parser in sources:
        for path in eligible_files(directory, since, args.sample, readable):
            try:
                parsed = parser(path, excludes)
            except DamagedLog:
                damaged += 1
                continue
            except OSError:
                continue
            if not parsed:
                continue
            if parsed["excluded"]:
                files_excluded += 1
                continue
            # One Codex session can sit plain, compressed, or archived: count it once.
            name = path.name[:-4] if path.suffix == ".zst" else path.name
            if parser is not codex_file or name not in codex_names:
                files_read += 1
            if parser is codex_file:
                codex_names.add(name)
            skipped += parsed["skipped"]
            compactions.extend(parsed["compactions"])
            for call in parsed["calls"]:
                for item in call["tools"]:
                    result = parsed["results"].get(item["id"])
                    if result:
                        item["result_chars"], item["result_hash"], item["is_error"] = result
            # A file that replays earlier calls is a resume or fork of another thread.
            replayed = any((call["tool"], call.get("dedupe")) in seen_calls for call in parsed["calls"])
            for call in parsed["calls"]:
                key = (call["tool"], call.get("dedupe"))
                existing = seen_calls.get(key)
                if existing is None:
                    call["inherited"] = call["inherited"] or replayed
                    unique_tools = []
                    for item in call["tools"]:
                        tool_key = (call["tool"], item["id"], item["input_hash"])
                        if tool_key not in seen_tools:
                            seen_tools.add(tool_key)
                            unique_tools.append(item)
                    call["tools"] = unique_tools
                    seen_calls[key] = call
                    calls.append(call)
                else:
                    known = {item["id"]: item for item in existing["tools"]}
                    for item in call["tools"]:
                        mine = known.get(item["id"])
                        if mine is None:
                            existing["tools"].append(item)
                        elif not mine["result_hash"]:
                            for field in ("result_chars", "result_hash", "is_error"):
                                mine[field] = item[field]
                    if call["context"] + call["output"] > existing["context"] + existing["output"]:
                        kept_tools = existing["tools"]
                        owner = {key: existing[key] for key in (
                            "tool", "thread", "session", "subagent", "timestamp", "cwd")}
                        existing.update(call)
                        existing.update(owner)
                        existing["tools"] = kept_tools
    return calls, compactions, files_read, files_excluded, {
        "skipped_rows": skipped, "compressed_logs_not_read": compressed,
        "damaged_compressed_logs": damaged}

def prepare(calls, compactions, rules):
    markers = {}
    for thread, timestamp in compactions:
        if timestamp:
            markers.setdefault(thread, []).append(timestamp)
    threads = {}
    for call in calls:
        call["rule"] = rule_for(call["model"], rules)
        threads.setdefault(call["thread"], []).append(call)
    for thread_calls in threads.values():
        thread_calls.sort(key=lambda call: call["timestamp"] or dt.datetime.min.replace(tzinfo=dt.timezone.utc))
        for call in thread_calls:
            call["epoch"] = sum(1 for value in markers.get(call["thread"], [])
                                if call["timestamp"] and value and value < call["timestamp"])
    return threads

def evidence(call, **values):
    row = {"tool": call["tool"], "session": session_label(call["session"]),
           "date": call["timestamp"].date().isoformat() if call["timestamp"] else "unknown",
           "model": safe_model(call["model"], bool(call.get("rule")))}
    if call.get("show_names") and call.get("cwd"):
        row["project"] = os.path.basename(call["cwd"].rstrip(os.sep))
    row.update(values)
    row["_priced"] = bool(call.get("rule"))
    row["_key"] = (call["tool"], call["session"])
    return row

def group_by_session(rows):
    """One evidence row per session: total tokens and cases, plus the peak or usual detail."""
    groups = {}
    for row in rows:
        groups.setdefault(row.pop("_key"), []).append(row)
    result = []
    for members in groups.values():
        dates = sorted(member["date"] for member in members)
        top = max(members, key=lambda member: member.get("tokens", 0))
        merged = {"tool": top["tool"], "session": top["session"], "date": dates[0],
                  "last_date": dates[-1], "model": top["model"], "cases": len(members),
                  "tokens": sum(member.get("tokens", 0) for member in members)}
        for key, value in top.items():
            if key in merged:
                continue
            if isinstance(value, int):
                merged["max_" + key] = max(member.get(key, 0) for member in members)
            else:
                values = [member[key] for member in members if key in member]
                merged[key] = max(sorted(set(values)), key=values.count)
        result.append(merged)
    return sorted(result, key=lambda row: row["tokens"], reverse=True)

def add_finding(findings, finding_id, basis, rows, tokens, usd, items=None, detail=None, extra=None):
    if not rows:
        return
    title, meaning, fix = FINDING_INFO[finding_id]
    unpriced = sum(1 for row in rows if not row.get("_priced", True))
    for row in rows:
        row.pop("_priced", None)
    cases = len(rows) if items is None else items
    sessions = group_by_session(rows)
    findings.append({
        "id": finding_id, "title": title, "basis": basis,
        "calls": cases, "tokens": int(round(tokens)), "sessions": len(sessions),
        "usd": usd if usd else None, "unpriced_cases": unpriced, "meaning": meaning, "fix": fix,
        "evidence": sessions[:5],
        **({"detail": detail} if detail else {}),
        **(extra or {}),
    })

def analyze(calls, threads, start, until, threshold, rules_by_id):
    for call in calls:
        call["in_window"] = bool(call["timestamp"]) and start <= call["timestamp"] < until
    window_calls = [call for call in calls if call["in_window"]]
    findings = []
    rows, total_tokens, total_usd = [], 0, 0.0
    for call in window_calls:
        excess = max(0, call["context"] - threshold)
        per_token = input_price(call)
        if excess:
            rows.append(evidence(call, tokens=excess, context=call["context"]))
            total_tokens += excess
            total_usd += excess * per_token if per_token is not None else 0
    add_finding(findings, "long_context", "estimate", rows, total_tokens,
                total_usd, extra={"carried_note": (
                    "This is the total carried past the line, not what you can save. Some of that history "
                    "is needed, and /clear or /compact has its own cost. The logs cannot show how much is "
                    "savable.")})

    rows, total_tokens, total_usd, causes = [], 0, 0.0, {}
    for thread_calls in threads.values():
        long_cache = cached_before = False
        for previous, current in zip(thread_calls, thread_calls[1:]):
            long_cache = long_cache or bool(previous["write_long"])
            cached_before = cached_before or bool(
                previous["cache_read"] or previous["write_short"] or previous["write_long"])
            if not cached_before:
                continue
            if not current["in_window"] or previous["epoch"] != current["epoch"]:
                continue
            written = current["write_short"] + current["write_long"] + current["uncached"]
            if not (previous["context"] >= 20000 and current["context"] >= .7 * previous["context"]
                    and current["cache_read"] < .5 * previous["context"]
                    and written > .5 * previous["context"]):
                continue
            tokens = min(previous["context"] - current["cache_read"], written)
            cause = "unknown"
            gap = (current["timestamp"] - previous["timestamp"]).total_seconds() if (
                current["timestamp"] and previous["timestamp"]) else 0
            if current["model"] != previous["model"]:
                cause = "model changed"
            elif previous.get("rule") and gap > (3600 if long_cache else number(
                    previous["rule"].get("cache_ttl_seconds"))):
                cause = "idle longer than cache lifetime"
            causes[cause] = causes.get(cause, 0) + 1
            prices = prices_for(current)
            if prices:
                read_price = float(prices.get("cache_read", 0))
                left = tokens
                for field, price_key in (("write_long", "cache_write_long"), ("write_short", "cache_write"),
                                         ("uncached", "input")):
                    part = min(left, current[field])
                    total_usd += part * (float(prices.get(price_key, 0)) - read_price) / 1_000_000
                    left -= part
            total_tokens += tokens
            rows.append(evidence(current, tokens=tokens, cause=cause))
    detail = ", ".join(f"{key}: {value}" for key, value in sorted(causes.items()))
    add_finding(findings, "cache_rebuild", "measured", rows, total_tokens,
                total_usd, detail=detail)

    rows, total_tokens, total_usd = [], 0, 0.0
    baselines = {}
    saved_tokens, saved_usd = 0, 0.0
    for thread_calls in threads.values():
        if not thread_calls:
            continue
        baseline = thread_calls[0]["context"]
        # Resumed and forked threads inherit history, so their first call is not a startup.
        if thread_calls[0]["inherited"] or baseline > threshold:
            continue
        first = thread_calls[0]
        group = f"{first['tool'].capitalize()} {'subagent' if first['subagent'] else 'main'}"
        baselines.setdefault(group, []).append(baseline)
        for call in thread_calls:
            if not call["in_window"]:
                continue
            trimmed = min(baseline, TRIM_STEP)
            saved_tokens += trimmed
            saved_usd += trimmed * (input_price(call) or 0)
            excess = max(0, min(call["context"], baseline) - 20000)
            if excess:
                per_token = input_price(call)
                if per_token is not None:
                    total_usd += excess * per_token
                total_tokens += excess
                rows.append(evidence(call, tokens=excess, baseline=baseline))
    medians = [f"{group} median first call: {int(statistics.median(values)):,} ({len(values):,} threads)"
               for group, values in sorted(baselines.items())]
    add_finding(findings, "startup_context", "estimate", rows, total_tokens,
                total_usd, detail=", ".join(medians),
                extra={"carried_note": (
                    "This is the total carried above 20,000 tokens, not what you can save. Most setups "
                    "need some of it."),
                    "saving_per_10k_trimmed": {"tokens": int(saved_tokens), "usd": saved_usd or None}})

    result_findings(calls, threads, window_calls, findings)
    polling_and_retries(threads, window_calls, findings)
    premium_subagents(threads, window_calls, findings, rules_by_id)
    return findings, window_calls

def entry_price(call, prices):
    """Price of new text entering context, matching how this thread's tool writes its cache."""
    if call["write_long"]:
        return float(prices.get("cache_write_long", 0))
    if call["write_short"] or call["tool"] == "claude":
        return float(prices.get("cache_write", 0))
    return float(prices.get("input", 0))

def result_findings(calls, threads, window_calls, findings):
    large_rows, duplicate_rows = [], []
    large_tokens = duplicate_tokens = 0
    large_usd = duplicate_usd = 0.0
    for thread_calls in threads.values():
        seen = {}
        remaining = {}
        later_counts = []
        for call in reversed(thread_calls):
            later_counts.append(remaining.get(call["epoch"], 0))
            remaining[call["epoch"]] = later_counts[-1] + 1
        later_counts.reverse()
        for index, call in enumerate(thread_calls):
            for tool in call["tools"]:
                estimated = tool["result_chars"] / 4
                later = later_counts[index]
                prices = prices_for(call)
                if estimated > 5000 and later and call["in_window"]:
                    excess = estimated - 5000
                    tokens = excess * later
                    usd = None
                    if prices:
                        usd = excess * (entry_price(call, prices)
                                        + (later - 1) * float(prices.get("cache_read", 0))) / 1_000_000
                        large_usd += usd
                    large_tokens += tokens
                    row = evidence(call, tokens=round(tokens),
                                   tool_kind=tool_kind(tool, call.get("show_names", False)))
                    if call.get("show_names") and tool.get("target_name"):
                        row["target"] = tool["target_name"]
                    large_rows.append(row)
                key = (call["epoch"], tool["name"], tool["input_hash"], tool["result_hash"])
                if estimated >= 500 and tool["result_hash"] and key in seen and later and call["in_window"]:
                    tokens = estimated * later
                    if prices:
                        duplicate_usd += estimated * (
                            entry_price(call, prices)
                            + (later - 1) * float(prices.get("cache_read", 0))) / 1_000_000
                    duplicate_tokens += tokens
                    row = evidence(call, tokens=round(tokens),
                                   tool_kind=tool_kind(tool, call.get("show_names", False)))
                    if call.get("show_names") and tool.get("target_name"):
                        row["target"] = tool["target_name"]
                    duplicate_rows.append(row)
                if tool["result_hash"]:
                    seen[key] = call
    add_finding(findings, "large_results", "estimate", large_rows, large_tokens,
                large_usd, items=len(large_rows))
    add_finding(findings, "duplicate_results", "estimate", duplicate_rows, duplicate_tokens,
                duplicate_usd, items=len(duplicate_rows))

def polling_and_retries(threads, window_calls, findings):
    polling_rows, retry_rows = [], []
    polling_tokens = retry_tokens = 0
    polling_usd = retry_usd = 0.0
    for thread_calls in threads.values():
        failed = set()
        for index, call in enumerate(thread_calls[:-1]):
            next_call = thread_calls[index + 1]
            if next_call["epoch"] != call["epoch"]:
                failed.clear()
                continue
            if call["tools"] and all(item["waiting"] for item in call["tools"]) and next_call["in_window"]:
                tokens = next_call["context"] + next_call["output"]
                cost = price(next_call)
                if cost is not None:
                    polling_usd += cost
                polling_tokens += tokens
                polling_rows.append(evidence(next_call, tokens=tokens))
            for tool in call["tools"]:
                key = (call["epoch"], tool["name"], tool["input_hash"], tool["result_hash"])
                if tool["is_error"] and key in failed and next_call["in_window"]:
                    tokens = next_call["context"] + next_call["output"]
                    cost = price(next_call)
                    if cost is not None:
                        retry_usd += cost
                    retry_tokens += tokens
                    retry_rows.append(evidence(
                        next_call, tokens=tokens,
                        tool_kind=tool_kind(tool, next_call.get("show_names", False))))
                if tool["is_error"]:
                    failed.add(key)
    add_finding(findings, "polling", "measured", polling_rows, polling_tokens,
                polling_usd)
    add_finding(findings, "retry_loops", "measured", retry_rows, retry_tokens,
                retry_usd)

def premium_subagents(threads, window_calls, findings, rules_by_id):
    rows, total_tokens, total_usd = [], 0, 0.0
    details = set()
    for thread_calls in threads.values():
        selected = [call for call in thread_calls if call["in_window"]]
        if not selected or not selected[0]["subagent"]:
            continue
        rule = selected[0].get("rule")
        tools = [tool for call in selected for tool in call["tools"]]
        if not rule or rule.get("tier") != "top" or not tools or not all(
                tool["name"] in READ_ONLY for tool in tools):
            continue
        cheaper_id = rule.get("cheaper_model_to_try")
        cheaper = rules_by_id.get(cheaper_id)
        tokens = sum(call["context"] + call["output"] for call in selected)
        savings = 0.0
        if cheaper:
            details.add(str(cheaper_id))
            for call in selected:
                actual = price(call)
                alternative = price(call, prices=cheaper.get("prices_usd_per_mtok"))
                if actual is not None and alternative is not None:
                    savings += actual - alternative
        total_tokens += tokens
        total_usd += savings
        rows.append(evidence(selected[0], tokens=tokens, cheaper_model=safe_model(cheaper_id, bool(cheaper))))
    detail = "Assumes the cheaper model needs the same tokens, which is unproven."
    if details:
        detail += " Suggested: " + ", ".join(sorted(details)) + "."
    add_finding(findings, "premium_model_subagents", "estimate", rows, total_tokens,
                total_usd, items=len(rows), detail=detail)

def tool_kind(tool, show_names=False):
    name = tool.get("name", "")
    if name.startswith("mcp__"):
        return name if show_names else "MCP tool"
    shown = name if name in BUILTINS else "other tool"
    if shown == "Bash" and tool.get("command_word"):
        shown += " " + tool["command_word"]
    return shown

def totals(window_calls):
    result = {}
    for tool in ("claude", "codex"):
        selected = [call for call in window_calls if call["tool"] == tool]
        result[tool] = {
            "calls": len(selected), "uncached_input": sum(c["uncached"] for c in selected),
            "cache_write": sum(c["write_short"] + c["write_long"] for c in selected),
            "cache_read": sum(c["cache_read"] for c in selected),
            "output": sum(c["output"] for c in selected),
        }
    priced = [call for call in window_calls if price(call) is not None]
    return result, sum(price(call) or 0 for call in window_calls), len(priced)

def display_evidence(row):
    dates = row["date"] if row["date"] == row["last_date"] else f"{row['date']} to {row['last_date']}"
    extras = [f"{row['tokens']:,} tokens", f"cases: {row['cases']:,}"]
    for key, value in row.items():
        if key not in {"tool", "session", "date", "last_date", "model", "tokens", "cases"}:
            label = key.replace("_", " ")
            extras.append(f"{label} {value:,}" if isinstance(value, int) else f"{label} {value}")
    return f"{row['tool']} {row['session']} {dates} {row['model']}; " + ", ".join(extras)

def money(value):
    return f"${value:,.2f}" if value >= 1 or value == 0 else f"${value:.4f}"

def render_text(report, args):
    notes = []
    if report["skipped_rows"]:
        notes.append(f"Skipped {report['skipped_rows']:,} rows that could not be read.")
    if report["compressed_logs_not_read"]:
        notes.append(f"{report['compressed_logs_not_read']:,} compressed logs (.jsonl.zst) were not read, "
                     "so these numbers leave them out.")
        notes.append("To read them, use Python 3.14 or newer, or install the zstd command or the "
                     "zstandard package.")
    if report["damaged_compressed_logs"]:
        notes.append(f"{report['damaged_compressed_logs']:,} compressed logs were damaged or cut off "
                     "and were skipped.")
    if report["files_read"] == 0 and report["files_excluded"]:
        return "\n".join([f"All {report['files_excluded']:,} logs found were excluded by --exclude. "
                          "Nothing is left to report."] + notes)
    if report["files_read"] == 0:
        return "\n".join(notes + ["No readable logs were found in the configured Claude Code projects directory or "
                "Codex sessions directory.\n"
                "Try --sample to see a report made from invented sample data."])
    window = ("SAMPLE (made-up data)" if args.sample else
              f"{report['window']['since']} to {report['window']['until']} UTC")
    lines = [f"Token leaks report: {window}",
             f"Files read: {report['files_read']}; files excluded: {report['files_excluded']}"]
    if args.show_names:
        lines.append("WARNING: --show-names is on, so this report contains names.")
    lines.extend(notes)
    for tool, item in report["totals"].items():
        lines.append(f"{tool.capitalize()}: {item['calls']:,} calls; {item['uncached_input']:,} uncached input; "
                     f"{item['cache_write']:,} cache write; {item['cache_read']:,} cache read; {item['output']:,} output")
    lines.extend([
        f"Estimated list price: {money(report['estimated_list_price_usd'])}; "
        f"{int(report['priced_call_share'] * 1000) / 10}% of calls priced",
        "Dollar figures are estimates at published API list prices, not your bill. Subscription plans are billed differently.",
        "Findings are ordered by size. Some are totals carried, which is more than you can save.",
    ])
    for index, finding in enumerate(report["findings"], 1):
        dollars = "not priced" if finding["usd"] is None else money(finding["usd"])
        if finding["usd"] is not None and finding["unpriced_cases"]:
            dollars = "at least " + dollars
        unit = "tokens carried" if "carried_note" in finding else "tokens"
        lines.extend(["", f"{index}. {finding['title']}: {finding['tokens']:,} {unit}, {dollars} ({finding['basis']}, cases: {finding['calls']:,})",
                      f"   Meaning: {finding['meaning']}", f"   Fix: {finding['fix']}"])
        if "carried_note" in finding:
            lines.append("   Not all waste: " + finding["carried_note"])
        saving = finding.get("saving_per_10k_trimmed")
        if saving:
            worth = f" (about {money(saving['usd'])})" if saving["usd"] else ""
            lines.append(f"   Saving: cutting the first 10,000 tokens from the first turn would have saved about "
                         f"{saving['tokens']:,} tokens{worth} in this window, assuming the same turns.")
        if finding.get("detail"):
            lines.append("   Note: " + finding["detail"])
        for row in finding["evidence"][:3]:
            lines.append("   Session: " + display_evidence(row))
    lines.extend(["", "Findings overlap (one token can appear in several). Do not add them up."])
    if report["not_priced_models"]:
        lines.append("Not priced models: " + ", ".join(report["not_priced_models"]) + ". Their tokens are included.")
    wrapped = []
    for line in lines:
        indent = line[:len(line) - len(line.lstrip())]
        wrapped.extend(textwrap.wrap(line, width=96, subsequent_indent=indent,
                                     break_long_words=False, break_on_hyphens=False) or [""])
    return "\n".join(wrapped)

def build_parser():
    script_dir = Path(__file__).resolve().parent
    skill_dir = script_dir.parent
    parser = argparse.ArgumentParser(description="Find wasted tokens in Claude Code and Codex logs.")
    add = parser.add_argument
    add("--days", type=int, default=30, help="look back this many days (default 30)")
    add("--since", help="start date, YYYY-MM-DD, from 00:00 UTC (overrides --days)")
    add("--until", help="end date, YYYY-MM-DD, stops at 00:00 UTC so that day is not included")
    add("--claude-dir", default=os.path.join(
        os.environ.get("CLAUDE_CONFIG_DIR", os.path.expanduser("~/.claude")), "projects"),
        help="Claude Code projects folder")
    add("--codex-dir", default=os.path.join(
        os.environ.get("CODEX_HOME", os.path.expanduser("~/.codex")), "sessions"),
        help="Codex sessions folder (archived_sessions next to it is read too)")
    add("--exclude", action="append", default=[], metavar="TEXT",
        help="drop any log whose path or working folder contains TEXT (repeatable)")
    add("--json", action="store_true", help="print JSON instead of text")
    add("--sort", choices=("cost", "tokens"), default="cost",
        help="order findings by estimated list price (default) or raw tokens")
    add("--top", type=int, metavar="N", help="show only the first N findings")
    add("--show-names", action="store_true", help="include project, file, and MCP tool names")
    add("--rules", default=str(skill_dir / "rules"), help="folder of model price files")
    add("--sample", action="store_true", help="run on the bundled made-up data")
    add("--long-context", type=int, default=150000, metavar="N",
        help="context size that counts as long (default 150000)")
    parser.set_defaults(sample_dir=str(skill_dir / "sample"))
    return parser

def date_arg(value, label):
    try:
        return dt.datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=dt.timezone.utc)
    except ValueError:
        raise ValueError(f"{label} must use YYYY-MM-DD")

def run(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    now = dt.datetime.now(dt.timezone.utc)
    try:
        until = date_arg(args.until, "--until") if args.until else now
        since = date_arg(args.since, "--since") if args.since else until - dt.timedelta(days=max(0, args.days))
    except OverflowError:
        parser.error("--days is too large")
    except ValueError as error:
        parser.error(str(error))
    if since >= until:
        parser.error("the start of the window must be before the end")
    if args.sample:
        args.claude_dir = str(Path(args.sample_dir) / "claude")
        args.codex_dir = str(Path(args.sample_dir) / "codex")
        since = dt.datetime.min.replace(tzinfo=dt.timezone.utc)
        until = dt.datetime.max.replace(tzinfo=dt.timezone.utc)
    rules, rules_by_id = load_rules(args.rules)
    calls, compactions, files_read, files_excluded, unread = collect(args, since)
    for call in calls:
        call["show_names"] = args.show_names
    threads = prepare(calls, compactions, rules)
    findings, window_calls = analyze(calls, threads, since, until, max(0, args.long_context), rules_by_id)
    findings.sort(key=lambda item: (item["usd"] is not None, item["usd"] or 0, item["tokens"]), reverse=True)
    if args.sort == "tokens":
        findings.sort(key=lambda item: item["tokens"], reverse=True)
    if args.top is not None:
        findings = findings[:max(0, args.top)]
    tool_totals, list_price, priced_count = totals(window_calls)
    unknown = sorted({safe_model(call["model"]) for call in window_calls if not call["rule"]})
    report = {
        "window": {"since": since.date().isoformat(), "until": until.date().isoformat()},
        "files_read": files_read, "files_excluded": files_excluded,
        "totals": tool_totals, "estimated_list_price_usd": list_price,
        "priced_call_share": priced_count / len(window_calls) if window_calls else 0,
        "findings": findings, "not_priced_models": unknown, **unread,
    }
    if args.show_names:
        report["privacy_warning"] = "This report contains names because --show-names is on."
    output = json.dumps(report, indent=2, sort_keys=True) if args.json else render_text(report, args)
    print(output)
    return report

if __name__ == "__main__":
    run()
