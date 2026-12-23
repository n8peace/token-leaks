# token-leaks

Find the usage your AI coding agent is wasting, and what to change. (It is about wasted tokens, not leaked passwords or API keys. It does not scan for secrets.) Works on your own Claude Code and Codex CLI logs. No account, no network calls, no paid service, and no packages to install. Needs Python 3.9 or newer.

## First result in two minutes

```sh
git clone https://github.com/n8peace/token-leaks
cd token-leaks
python3 skills/token-leaks/scripts/token_leaks.py --days 7
```

No logs yet, or want to look first? Add `--sample` to run it on made-up data.

A week of light use takes seconds. Heavy logs (many gigabytes) can take a few minutes.

## Use it as a skill

```sh
# Claude Code
mkdir -p ~/.claude/skills && cp -R skills/token-leaks ~/.claude/skills/
# Codex CLI
mkdir -p ~/.agents/skills && cp -R skills/token-leaks ~/.agents/skills/
```

Then ask your agent: "Where are my tokens going?"

## What it looks for

| Finding | What it means | Kind |
|---|---|---|
| Long context | Every turn re-reads history past 150,000 tokens. | Estimate |
| Cache rebuilds | Context that was cached earlier was not read from cache, after a pause or a model change. | Measured, cause inferred |
| Startup context | Everything sent on the first turn (instructions, tools, skills, and your first message), re-read on every turn. | Estimate |
| Large tool results | One big output that stays in context for the rest of the session. | Estimate |
| Duplicate results | The same call returning the same thing again. | Estimate |
| Polling | Turns spent only waiting or checking. | Measured, classification is a heuristic |
| Repeated failures | The same call failing again with the same error. | Measured |
| Premium model on read-only subagents | Search and read work on the most expensive model. | Estimate |

Startup context and long context are totals carried, not amounts you can save; the report says so, and shows what cutting the first 10,000 tokens of startup would have saved. Evidence is grouped by session.

Findings are ranked by estimated API list price, because a cached token costs far less than a fresh one. Use `--sort tokens` to rank by raw tokens. **Findings overlap. Do not add them up.**

## Options

| Flag | Does |
|---|---|
| `--days N`, `--since`, `--until` | Time window (default 30 days, UTC). `--until` stops at 00:00 UTC on that date, so that day is not included. |
| `--exclude TEXT` | Drop any log whose path or working folder contains TEXT (repeatable) |
| `--top N`, `--sort cost\|tokens` | Shorten or reorder |
| `--long-context N` | Change the 150,000 token line |
| `--json` | Machine readable output |
| `--claude-dir`, `--codex-dir` | Logs somewhere else (`CLAUDE_CONFIG_DIR` and `CODEX_HOME` are honored) |
| `--show-names` | Add project, file, and MCP tool names |
| `--sample` | Run on the bundled made-up data |

A dollar figure marked "at least" includes some cases from a model with no price file.

## Privacy

Everything runs on your machine. The tool opens only `.jsonl` and `.jsonl.zst` log files under the Claude projects folder, the Codex sessions folder, and the Codex `archived_sessions` folder next to it, plus its own rule files. Compressed logs are read with Python's own zstd support (3.14 and newer), or the `zstandard` package if you have it. Failing both, it runs your installed `zstd` command, the only program it ever starts, with fixed arguments, the log's path, and no shell. Decompressed text stays in memory and is never written to disk. By default the report contains no prompt text, file contents, commands, paths, project names, or people's names: only counts, dates, model ids (a name with no price file that does not follow a public naming pattern shows as "other"), built-in tool names, a short list of common command names (such as `git` or `grep`), and the first 8 characters of session ids. Check any report before you share it, above all with `--show-names`.

## Models and prices

Each model has one file in [`skills/token-leaks/rules/`](skills/token-leaks/rules), with its prices, cache lifetime, official source, and the date checked. A new model means a new file. A model with no file is still counted in tokens and shown as not priced. Prices change, so check the date.

## Limits

- Codex compresses older logs (`.jsonl.zst`). Reading them needs Python 3.14 or newer, the `zstandard` package, or the `zstd` command. With none, the report says how many were left out, and its totals are lower by that much.
- A session kept plain and compressed, or in both `sessions` and `archived_sessions`, is counted once. A damaged or cut-off compressed log is skipped and counted.
- Polling catches only turns where every tool call is a plain wait: `sleep`, a wait tool, or checking a running command with no input. A status check such as `ls`, `tail`, or `ps`, a sleep after another command, or a check through an MCP tool is missed.
- The premium subagent check flags only subagents that used nothing but read and search tools. One shell or MCP call hides it, so Codex subagents, which read through the shell, are never flagged.
- Codex cost may read low. Its logs do not record cache writes, which some models bill above the input price.
- Rows that cannot be read are skipped, and the report says how many.
- Dollar figures are estimates at published standard API list prices. They are not your bill, and subscription plans are billed differently. Fast, batch, priority, and regional pricing are not applied.
- Size of tool output is estimated as characters divided by 4. Images are not counted.
- The thresholds (150,000, 20,000, and 5,000 tokens) are judgment calls, not provider rules.
- A long session or a big startup context is sometimes the right choice. Read the finding, then decide.
- The logs are an internal format of each tool and can change without notice.

## Test

```sh
python3 -m unittest discover -s tests
```

MIT license.
