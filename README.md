# Adversarial Council (`v2.5.0`)

Cross-vendor, strictly read-only plan/doc critique, fast git diff review, evidence-first post-implementation audit (`/final-review`), blind 3-model council, and native Antigravity Swarm attack-defense war-room.

Powered by **Codex CLI** (`gpt-6.3-astra`), **Gemini 4 Carbon / Neon & Gemini Helium** via Antigravity (`agy`), and **Claude Opus 5.5** via `agy` (optional `--no-opus` profile for Gemini-only accounts).

---

## Quick Install (1 Command)

**Standard (Codex + Claude Opus 5.5 + Gemini):**

```bash
curl -fsSL https://raw.githubusercontent.com/dakaribeckerer-art/adversarial-council/main/install.sh | bash
```

**Gemini + Codex only (accounts without Claude Opus 5.5):**

```bash
curl -fsSL https://raw.githubusercontent.com/dakaribeckerer-art/adversarial-council/main/install.sh | bash -s -- --no-opus
```

**Inspect first, then install:**

```bash
git clone https://github.com/dakaribeckerer-art/adversarial-council.git
bash adversarial-council/install.sh
```

> `install.sh` runs unit tests before replacing any existing install, creates a backup tarball in `~/.cache/`, acquires an exclusive non-blocking `fcntl.flock` deploy barrier on `~/.cache/adversarial-council/active.lock` via Python (works on macOS and Linux, failing closed with `exit 3` if any review slot is active), rolls back automatically on failure, and finishes with `council_runner.py doctor`.

---

## Quick Install (1 Prompt in Antigravity)

Paste this into any Antigravity chat:

```text
Install the adversarial-council plugin from https://github.com/dakaribeckerer-art/adversarial-council into ~/.gemini/config/plugins/adversarial-council. Clone it into a temporary directory, check `agy models` (use `--no-opus` if `claude-opus-5-5-high` is unavailable), run `bash install.sh`, verify with `council_runner.py doctor` and `agy plugins list`, remove the temporary clone, and report the installed version and available backends.
```

---

## Prerequisites

- **Antigravity CLI (`agy`)** installed and authenticated (`agy models` lists required models)
- **Codex CLI (`codex`)** installed and authenticated (`codex login status`)
- **Python 3.9+** (stdlib only — zero pip dependencies)
- **`git`**

---

## 5-Second Command Selector

| Situation | Use | Avoid |
| --- | --- | --- |
| Plan, RFC, postmortem, architecture doc, or research prompt (no git diff) | `/plan-check` (max 2 passes; `--recheck` on Pass 2) | `/cross-review` (git code only) |
| Fast mid-task / pre-commit git diff check (no tests) | `/cross-review` (max 2 passes; `--recheck` on Pass 2) | `/final-review` (heavier, includes Opus + tests) |
| **Everything is implemented** — check tests, linters, logs, logic bugs, inconsistencies, hallucinations, minor bugs | `/final-review` (auto scope + non-git support + conditional `gemini-helium-medium` collector + 3-vendor + zero-Opus Stage 2) | `/war-room` or `/cross-review` |
| High-stakes 3-vendor sign-off on a concrete draft or diff | `/blind-council` | Mixing with `/grill-me` or running on a 1-line idea |
| Contested trade-offs or competing hypotheses | `/war-room` | Routine "is it done?" audits |

## Slash Commands

| Command | Mode | Default Reviewers | Typical Worst-Case | Output |
| --- | --- | --- | --- | --- |
| `/plan-check` | Plan / RFC / postmortem / architecture / research doc critique (`--plan-file -`) | `codex` (`gpt-6.3-astra`, `effort=high`) + `Gemini 4 Neon (XHigh)` (add `--backends codex,opus,gemini` for irreversible plans) | ~4–9 min (max `720s`) | Compact verdict in chat + raw report in `/tmp/adversarial-council-*` |
| `/cross-review` | Fast defect-first **git code** review (`--uncommitted`, `--base`, `--commit`, `--files`) | `codex` (`gpt-6.3-astra`, `effort=high`) + `Gemini 4 Neon (XHigh)` (add `--backends codex,opus,gemini` for critical/security changes) | ~4–9 min (max `720s`) | Compact verdict in chat + raw report in `/tmp/adversarial-council-*` |
| `/final-review` | Evidence-first post-implementation audit (auto git scope or non-git static snapshot, syntax, AST/comment anti-hallucination scan, linters/typecheckers, canonical `./scripts/verify.sh` / `./bin/verify` or safe local tests, redacted logs) | Conditional `gemini-helium-medium` collector + `codex` (`effort=xhigh` Pass 1; `high` on `--recheck`/syntax failures) + `Claude Opus 5.5 (High)` + `Gemini 4 Carbon (High)` + zero-Opus Stage 2 (`codex (high) <-> gemini-4-neon-medium`) | ~8–15 min (max budget `~23 min`: `300s` checks + `15s` logs + `1080s` LLM) | Structured report in chat + `checks.json`, `evidence.md`, `report.md` |
| `/blind-council` | Blind parallel review across 3 model families + Stage 2 cross-exam of lone `P0`/`P1` findings | `codex` (`gpt-6.3-astra`, `effort=xhigh` Pass 1; `high` `--recheck`) + `Claude Opus 5.5 (High)` + `Gemini 4 Neon (XHigh)` | ~8–15 min (max `1080s`) | Full Markdown artifact + short verdict in chat |
| `/war-room` | Multi-round attack-defense debate in native Antigravity Swarm (max 2 rounds, 3rd only for disputed `P0`/`P1`) | `@attacker-opus` + `@attacker-codex` (stateful `codex-turn`) vs `@defender` (`Gemini 4 Neon XHigh`) | Interactive | Full Markdown artifact + escalated decisions in chat |

## Key Guarantees

- **Strict read-only & isolated `CODEX_HOME`**: Every reviewer runs strictly read-only, enforced by a bounded pre/post working-tree snapshot invariance guard across `plan-check`, `code-review`, `blind-council`, and `final-review` (`read_only_violation` floors verdict at `do_not_ship`; incomplete snapshot caps `safe_to_ship` at `ship_after_fixes`; opt-out `--no-worktree-check`). Stateless reviews (`plan-check`, `code-review`, `blind-council`, `final-review` Stage 1 & Stage 2) run Codex inside a dedicated per-invocation `<run_dir>/codex-home-<label>/` (`0700`, `config.toml` `0600`, cleaned up on exit) with zero MCP servers, plugins, apps (`apps = false`), hooks, notify scripts, or global `AGENTS.md` — eliminating concurrent `config.toml` overwrites and Codex SQLite lock contention. Stateful `codex-turn` sessions receive pinned per-session directories under `~/.cache/adversarial-council/codex-sessions/` indexed by `thread_id`. Custom `model_provider` entries with `env_key` resolve credentials from environment or static user shell profiles and omit `auth.json` symlinks (preventing accidental ChatGPT login fallback); standard OAuth logins symlink `auth.json` and reconcile newer same-account rotated credentials back to `~/.codex/auth.json` safely on exit (concurrent OAuth refresh at token expiry remains a residual risk compared to stateless `env_key` auth). Sensitive files (`.env`, `.env.*`, `*.pem`, `*.key`, etc.) are filtered out from tracked diffs and snapshots, and outbound diffs, stats, commit logs, repo guidelines, Stage 2 excerpts, and Codex outputs/errors undergo secret & opaque-key redaction. Antigravity reviewers run in real `--mode plan` (emergency fallback: `ADVERSARIAL_COUNCIL_AGY_DISABLE_SLASH=1`).
- **Evidence-first `/final-review` & trust boundary**: Automated checks (`ast.parse`, JSON, `bash -n`, diff-scoped stub/silent-except/debug/empty-test scan, check-only linters/typecheckers, canonical `./scripts/verify.sh` / `./bin/verify` gate or safe local unit tests with `.venv/bin` on `PATH`, redacted log slicing) run **once** before LLM stages start (and after capturing the initial working-tree snapshot). Hard check failures (`syntax`, `verify`, `repo-check`, `tests`) floor the verdict at `do_not_ship`; soft lint/typecheck failures and zero-executed test suites (`0 tests ran` or all tests skipped with `exit 0`) lift `safe_to_ship` to `ship_after_fixes`. Historical `--commit` and dirty `--scope head` skip check/test working-tree verdict floors while still enforcing the read-only worktree invariance guard unless `--no-worktree-check` is passed. Local repo checks execute without an OS container sandbox and are intended for trusted git repositories; pass `--no-checks` on untrusted repositories.
- **Opus & Gemini quota conservation**: Routine `/plan-check`, `/cross-review`, and `--recheck` passes run on `codex,gemini` (0% Opus quota). `final-review` auto-skips Opus (and lowers Codex from `xhigh` to `high`) only when `syntax` checks fail (force with `--backends codex,opus,gemini`); failing tests or verify gates still run all 3 vendors while flooring the verdict at `do_not_ship`. Stage 2 routes to non-Opus peers first (`codex <-> gemini-4-neon-medium`, `opus -> codex + gemini`), invoking `claude-opus-5-5-medium` only as fallback or to corroborate a single-peer refutation of a lone `P0`.
- **Optional local Claude Code CLI (`claude-cli`) provider for `opus`**: By default, `opus` runs via Antigravity (`agy`). To route `opus` reviews through your local authenticated Claude Code subscription (`claude -p --safe-mode --restricted --strict-mcp-config --no-session-persistence --permission-mode plan --permission-prompts none --tools Read,Glob,Grep`) and conserve Antigravity Claude quota, pass `--opus-provider claude-cli`, set `ADVERSARIAL_COUNCIL_OPUS_PROVIDER=claude-cli`, or add `{"opus_provider": "claude-cli"}` to `host_config.json` (model/effort overrides: `--claude-model`, `--claude-effort`, `ADVERSARIAL_COUNCIL_CLAUDE_MODEL`, `ADVERSARIAL_COUNCIL_CLAUDE_EFFORT`; ambient `ANTHROPIC_API_KEY` is stripped unless `ADVERSARIAL_COUNCIL_CLAUDE_ALLOW_API_KEY=1` is set).
- **Optional no-Opus host profile**: Install with `--no-opus`, write `{"opus_available": false}` to `host_config.json`, or set `ADVERSARIAL_COUNCIL_DISABLE_OPUS=1`. Commands automatically default to `codex,gemini` and `doctor` checks only the 5 required Gemini models.
- **3-layer anti-loop protection**:
  1. Env guard (`exit 2`): `ADVERSARIAL_COUNCIL_NESTED=1` or `ADVERSARIAL_COUNCIL_DISABLE=1`.
  2. Configurable external harness guard (`exit 2`): set comma-separated env var names in `ADVERSARIAL_COUNCIL_HARNESS_VARS` or `harness_env_vars` in `host_config.json` (override: `--allow-nested-harness`).
  3. Bounded multi-session `flock` slot pool (`default: 3`, configurable `1..16` via `--max-concurrent`, `ADVERSARIAL_COUNCIL_MAX_CONCURRENT`, or `host_config.json["max_concurrent"]`) under `~/.cache/adversarial-council/locks/` (`coordinator.lock` + `slot-0..N-1.lock` + atomic `slot-*.meta.json`), paired with a shared `LOCK_SH` deploy barrier on `active.lock` (`install.sh` acquires `LOCK_EX`), single-repo exclusion for `final-review` (by git toplevel), and single-thread exclusion for stateful `codex-turn` (`exit 3`, `busy: true` with `busy_reason` and `holders: [...]`; emergency override: `--no-global-lock`). Never treat `exit 3` as a passing review.
- **Manual-only rule templates**:
  - `templates/rules.standard.md` (`manual-only`): strictly manual invocation, zero auto-triggering.
  - `templates/rules.no-opus.md` (`manual-only-no-opus`): strictly manual invocation for Gemini + Codex hosts (`opus_available: false`).
- **Safe `/tmp` lifecycle & `stats`**: Run directories are created `0700` with atomic `summary.json` publication; safe pruning is serialized via `locks/prune.lock`, protects all active `run_dir` and `session_home` paths across live slots, keeps the newest 30 dirs per bucket, and deletes owned, non-symlink recognized run dirs and expired `codex-sessions/` > 7 days old (opt-out `--no-prune`).

## CLI Examples & Environment Variables

```bash
# Check environment, logins, isolated CODEX_HOME, lock, rules variant, schemas, and models
python3 ~/.gemini/config/plugins/adversarial-council/scripts/council_runner.py doctor

# Evidence-first post-implementation audit
python3 ~/.gemini/config/plugins/adversarial-council/scripts/council_runner.py final-review \
  --repo /path/to/repo --spec-file /path/to/spec.md

# Pass 2 recheck (defaults to codex,gemini, loads prior P0/P1 blockers)
python3 ~/.gemini/config/plugins/adversarial-council/scripts/council_runner.py final-review \
  --repo /path/to/repo --spec-file /path/to/spec.md --recheck --prior-summary /tmp/.../summary.json

# Plan / doc check via stdin
python3 ~/.gemini/config/plugins/adversarial-council/scripts/council_runner.py plan-check \
  --plan-file - --repo /path/to/repo <<'EOF'
# Plan draft
EOF

# Token, latency, and quota summary
python3 ~/.gemini/config/plugins/adversarial-council/scripts/council_runner.py stats --days 7

# Environment overrides:
#   ADVERSARIAL_COUNCIL_TIMEOUT=540
#   ADVERSARIAL_COUNCIL_DEEP_TIMEOUT=780
#   ADVERSARIAL_COUNCIL_CODEX_REASONING=xhigh
#   ADVERSARIAL_COUNCIL_FINAL_REVIEW_GEMINI_MODEL=gemini-4-carbon-high
#   ADVERSARIAL_COUNCIL_GEMINI_MODEL=gemini-4-neon-xhigh
#   ADVERSARIAL_COUNCIL_DISABLE_OPUS=1
#   ADVERSARIAL_COUNCIL_OPUS_PROVIDER=claude-cli
#   ADVERSARIAL_COUNCIL_CLAUDE_MODEL=opus
#   ADVERSARIAL_COUNCIL_CLAUDE_EFFORT=high
#   ADVERSARIAL_COUNCIL_MAX_CONCURRENT=3
#   ADVERSARIAL_COUNCIL_HARNESS_VARS=MY_HARNESS_RUN_ID,OTHER_ORCH_ACTIVE
```

## Uninstall

```bash
curl -fsSL https://raw.githubusercontent.com/dakaribeckerer-art/adversarial-council/main/install.sh | bash -s -- --uninstall
```

## License

[MIT](LICENSE)
