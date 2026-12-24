---
name: plan-check
description: >-
  Cross-vendor read-only critique of an implementation plan, RFC, spec,
  architecture/methodology doc, incident postmortem, or research prompt using
  local Codex CLI (gpt-6.3-astra) and built-in Gemini 4 Neon (XHigh) by default
  (preserving Claude Opus 5.5 quota; pass --backends codex,opus,gemini for
  critical/irreversible plans). Use before coding high-risk changes or when
  the user asks for /plan-check.
---

# Plan Check (`/plan-check`)

Stress-test an implementation plan, RFC, spec, architecture/methodology document, incident postmortem, or research prompt strictly **read-only** across **Codex** (`gpt-6.3-astra`, OpenAI) and **Gemini 4 Neon (XHigh)** (Google) by default — conserving **Claude Opus 5.5 (High)** quota for irreversible/critical escalations (`--backends codex,opus,gemini`).

## When to use / When NOT to use

- **Use** before coding non-trivial changes, or to critique non-git prose/docs (RFCs, postmortems, methodology docs, research prompts) passed via `--plan-file -`.
- **When NOT to use**:
  - Do **NOT** run more than **2 passes** on the same plan (see **Max 2 Passes** below).
  - Do **NOT** mix `/grill-me` + `/plan-check` or `/swarm` + `/plan-check` in the same prompt — finish drafting the plan first, then run `/plan-check`.
  - Do **NOT** use for git code diffs (use `/cross-review`) or full post-implementation test/lint/log audits (use `/final-review`).

## Max 2 Passes (Anti-Perfection-Loop Rule)

- **Pass 1**: full critique (`codex,gemini` by default; `codex,opus,gemini` for critical/irreversible plans).
- **Pass 2 (optional & final)**: ONLY if Pass 1 found real `P0`/`P1` blockers and you revised the plan, run with `--recheck --focus "Verify fixes for: <fixed P0/P1 list>"` (always on `codex,gemini`).
- **Hard stop**: NEVER loop 3–6× chasing `safe_to_ship`. After Pass 2, either proceed to execution (if real blockers are closed) or escalate the single remaining disputed item to the user.

## Rules

- **Anti-recursion**: Never run this skill when `ADVERSARIAL_COUNCIL_NESTED=1` or `ADVERSARIAL_COUNCIL_DISABLE=1` is set, when executing inside a reviewer prompt (`[ADVERSARIAL-COUNCIL-REVIEWER]`), inside configured external orchestrator harnesses (`ADVERSARIAL_COUNCIL_HARNESS_VARS`), or inside a Swarm worker.
- **Exit code handling**: `exit 2` means blocked by recursion/harness/unsafe-lock guard; `exit 3` (`busy: true`, with `busy_reason` and `holders`) means all concurrency slots (`default: 3`) are busy or a deploy barrier is active — wait/retry or report busy, NEVER treat `exit 3` as a pass.
- **Quota handling (`QUOTA_EXHAUSTED`)**: If a backend fails with `QUOTA_EXHAUSTED`, report it explicitly and proceed with surviving backends (for `opus`, use `--backends codex,gemini`).
- **Strict read-only**: Never modify repository files or the plan file during this check.
- **Output language**: Present the final verdict matching the user's language.

## Procedure

1. **Choose the input** (plan-mode safe):
   - **Preferred (no temp-file writes needed, works in read-only plan mode)**: pass `--plan-file -` with a stdin heredoc (`<<'EOF' ... EOF`) containing the exact plan, postmortem, doc, or research prompt text.
   - Or pass an existing file path via `--plan-file /path/to/doc.md`.
2. **Run the parallel CLI runner**:
   ```bash
   python3 ~/.gemini/config/plugins/adversarial-council/scripts/council_runner.py plan-check \
     --plan-file - \
     --repo "<active-repo-or-cwd>" <<'EOF'
   <exact plan or document text>
   EOF
   ```
   - Optional flags:
     - `--recheck` for Pass 2 convergence mode (verify prior P0/P1 fixes and regressions only; do not invent new scope), optionally paired with `--prior-summary <pass1_run_dir>/summary.json`.
     - `--backends codex,opus,gemini` to add Claude Opus (via `agy` by default, or `--opus-provider claude-cli` to use local Claude Code CLI) for critical/irreversible plans (DB/storage/network migrations, auth/security, prod deploys). Always use `codex,gemini` for `--recheck`.
     - `--codex-model <slug>` to override the default `gpt-6.3-astra` (empty string uses config default).
     - `--codex-reasoning <effort>` to override the default `high` (env: `ADVERSARIAL_COUNCIL_CODEX_REASONING`).
     - `--gemini-model <slug>` to override the default `gemini-4-neon-xhigh`.
     - `--focus "<risk area>"` if the user names specific concerns.
     - `--timeout 540` (default per-backend timeout) and `--total-timeout 720` (default `timeout + 180`).
     - `--max-concurrent <N>` to override the concurrency slot pool size (`1..16`, default `3`; env: `ADVERSARIAL_COUNCIL_MAX_CONCURRENT`).
     - `--no-semantic-merge` to disable fast `gemini-helium-low` clustering; `--no-prune` to skip `/tmp` pruning; `--no-worktree-check` to skip the pre/post read-only working-tree invariance check.
3. **Verify disputed findings**:
   - Reviewers batch fast read-only reads/grep (AT MOST 8–10 tool calls, no test suites/slow shell or `memory_*` handoffs) and consolidate symptoms by root cause without dropping any real `P0`/`P1` blocker; consensus is computed by independent vendor family (never self-confirming).
   - For any **lone** or surprising `P0`/`P1` finding (and whenever `Verdict basis` notes lone-only `do_not_ship`), quickly read the referenced repository file/config read-only to confirm whether it is real or a false positive. Mark unverified claims clearly.
4. **Report compactly in chat** (match the user's language):
   - Overall verdict (`safe_to_ship` / `ship_after_fixes` / `do_not_ship`), counts (`P0`–`P3`), and any `Verdict basis` note for lone-only `do_not_ship`.
   - Note explicitly if `partial: true`, `QUOTA_EXHAUSTED`, or `verdict: "error"` (0 succeeded).
   - Group findings from most to least severe, tagging each as `[Codex + Opus + Gemini]`, `[Codex + Opus]`, `[только Codex]`, etc., with exact location, concrete failure scenario, and suggested fix.
   - Include a short **Simplicity / YAGNI** section from the reviewers' `simplicity_counterfactual` notes distinguishing `cut/defer now` vs `keep as-is` (always read `simplicity_counterfactual`, since Codex rarely tags findings with `category="yagni"`).
   - Link the raw report path (`<run_dir>/report.md`). Do not edit any files.
