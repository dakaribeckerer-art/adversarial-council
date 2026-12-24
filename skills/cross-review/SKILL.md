---
name: cross-review
description: >-
  Fast, defect-first, strictly read-only cross-vendor review of GIT code diffs
  (uncommitted changes, base branch diff, commit, or specific files) using local
  Codex CLI and Gemini 4 Neon (XHigh) by default (preserving Claude Opus 5.5
  quota; pass --backends codex,opus,gemini for critical/security changes). For
  non-git docs/plans use /plan-check; for full post-implementation audits with
  tests, linters, and logs use /final-review. Respects REVIEW.md, AGENTS.md,
  and CLAUDE.md.
---

# Cross Review (`/cross-review`)

Run a fast, defect-first, strictly **read-only** code review of **git code/config changes** across **Codex** (`gpt-6.3-astra`, OpenAI) and **Gemini 4 Neon (XHigh)** (Google) by default — conserving **Claude Opus 5.5 (High)** quota for critical/security changes (`--backends codex,opus,gemini`).

## When to use / When NOT to use

- **Use** for fast mid-task or pre-commit checks on git diffs (`--uncommitted`, `--base`, `--commit`, `--files`) without running tests or linters.
- **When NOT to use**:
  - Do **NOT** use for non-git prose, plans, RFCs, postmortems, or research prompts — use `/plan-check` or `/blind-council --plan-file -`.
  - Do **NOT** use for thorough post-implementation acceptance checks involving tests, linters, logs, hallucinations, and minor bugs — use `/final-review`.
  - **Max 2 passes**: Pass 1 full diff review; Pass 2 optional `--recheck --focus "Verify fixes for: <prior P0/P1 list>"` (always on `codex,gemini`). Never loop 3+ times chasing `safe_to_ship`.

## Rules

- **Anti-recursion**: Never run this skill when `ADVERSARIAL_COUNCIL_NESTED=1` or `ADVERSARIAL_COUNCIL_DISABLE=1` is set, when executing inside a reviewer prompt (`[ADVERSARIAL-COUNCIL-REVIEWER]`), inside configured external orchestrator harnesses (`ADVERSARIAL_COUNCIL_HARNESS_VARS`), or inside a Swarm worker.
- **Exit code handling**: `exit 2` means blocked by recursion/harness/unsafe-lock guard; `exit 3` (`busy: true`, with `busy_reason` and `holders`) means all concurrency slots (`default: 3`) are busy or a deploy barrier is active — wait/retry or report busy, NEVER treat `exit 3` as a pass.
- **Quota handling (`QUOTA_EXHAUSTED`)**: Report exhausted quota explicitly and proceed with surviving backends (`--backends codex,gemini` if `opus` is exhausted).
- **Strict read-only**: Do not modify code, run deploy scripts, or commit changes during review.
- **Output language**: Present the final verdict matching the user's language.

## Procedure

1. **Determine the git review target**:
   - Uncommitted work (default): `--uncommitted`
   - Branch diff against a base branch: `--base <branch>` (uses `git merge-base HEAD <branch>`)
   - Single commit: `--commit <sha>`
   - Specific files: `--files path1 path2`
2. **Run the parallel CLI runner**:
   ```bash
   python3 ~/.gemini/config/plugins/adversarial-council/scripts/council_runner.py code-review \
     --repo "<active-repo-or-cwd>" \
     --uncommitted
   ```
   - Optional flags: `--recheck` (Pass 2 convergence mode — verify prior P0/P1 fixes and regressions only), `--prior-summary <pass1_run_dir>/summary.json`, `--backends codex,opus,gemini` (add Opus for critical/security changes; keep `codex,gemini` for `--recheck`), `--opus-provider agy|claude-cli`, `--claude-model <slug>`, `--claude-effort <level>`, `--codex-model <slug>` (default `gpt-6.3-astra`), `--codex-reasoning <effort>` (default `high`), `--gemini-model <slug>` (default `gemini-4-neon-xhigh`), `--focus "<area>"`, `--max-concurrent <N>` (default `3`), `--timeout 540` (default), `--total-timeout 720`, `--no-semantic-merge`, `--no-prune`, `--no-worktree-check`.
   - The runner automatically reads `REVIEW.md`, `AGENTS.md`, and `CLAUDE.md` from the repository root, collects `-U5` diff context while excluding noisy lockfile/minified blobs from the diff body, and runs free mechanical pre-checks (conflict markers, private key headers, large change count).
3. **Spot-check findings**:
   - Reviewers consolidate symptoms by root cause without dropping any real `P0`/`P1` blocker; consensus is computed by independent vendor family.
   - Read the cited `path:line` snippets in the repository to verify every `P0`/`P1` (and any surprising lone finding, especially when `Verdict basis` notes lone-only `do_not_ship`) before reporting. Filter out clear hallucinations and note any discrepancy.
4. **Report compactly in chat** (match the user's language):
   - Verdict (`safe_to_ship` / `ship_after_fixes` / `do_not_ship`), severity counts (`P0`–`P3`), and any `Verdict basis` note.
   - Mention any `mechanical_warnings`, `truncated: true`, `QUOTA_EXHAUSTED`, or `partial: true` degradation.
   - List findings from most to least severe, tagged `[Codex + Opus + Gemini]`, `[Codex + Opus]`, or `[только Codex]` / `[только Opus]` / `[только Gemini]`, citing `path:line`, concrete failure scenario, verified evidence, and suggested fix.
   - Include a brief **Simplicity / YAGNI** note focusing on DRY/AHA duplication, dead pass-through layers, or unrequested diff scope creep with `path:line` evidence.
   - Include the path to `<run_dir>/report.md`. Never edit files.
