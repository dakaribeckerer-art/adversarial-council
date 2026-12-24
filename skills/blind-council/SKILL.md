---
name: blind-council
description: >-
  Run a blind parallel review across 3 independent model families (local Codex
  gpt-6.3-astra, built-in Claude Opus 5.5 High, and built-in Gemini 4 Neon
  XHigh) with automatic Stage 2 cross-examination of lone P0/P1 findings to
  filter hallucinations. Covers code diffs, plans, RFCs, architecture docs,
  incident postmortems, and research prompts (--plan-file -). Strictly
  read-only. Use when the user asks for /blind-council or a 3-model council
  review.
---

# Blind Council (`/blind-council`)

Run a **blind 3-vendor parallel council** across OpenAI (**Codex**), Anthropic (**Claude Opus 5.5 High**), and Google (**Gemini 4 Neon XHigh**), followed by automatic **Stage 2 cross-examination** of lone `P0`/`P1` findings to separate real blind spots from single-model hallucinations.

## When to use / When NOT to use

- **Use** for high-stakes final sign-off on a concrete artifact: code diff, implementation plan, RFC, incident postmortem, architecture/methodology doc, or research prompt (`--plan-file -`).
- **When NOT to use**:
  - Do **NOT** run without a concrete draft, document, diff, or gathered evidence (not for a vague 1-line idea).
  - Do **NOT** mix `/grill-me` + `/blind-council` in the same prompt — finish `/grill-me` and produce a concrete draft first, then call `/blind-council`.
  - Do **NOT** use for iterative fix rechecks (use `/plan-check --recheck`, `/cross-review --recheck`, or `/final-review --recheck` on `codex,gemini` to conserve Opus quota).
  - For thorough post-implementation checks with automated tests, linters, and logs, prefer `/final-review`.

## Rules

- **Anti-recursion**: Never run this skill when `ADVERSARIAL_COUNCIL_NESTED=1` or `ADVERSARIAL_COUNCIL_DISABLE=1` is set, when executing inside a reviewer prompt (`[ADVERSARIAL-COUNCIL-REVIEWER]`), inside configured external orchestrator harnesses (`ADVERSARIAL_COUNCIL_HARNESS_VARS`), or inside a Swarm worker.
- **Exit code handling**: `exit 2` means blocked by recursion/harness/unsafe-lock guard; `exit 3` (`busy: true`, with `busy_reason` and `holders`) means all concurrency slots (`default: 3`) are busy or a deploy barrier is active — wait/retry or report busy, NEVER treat `exit 3` as a pass.
- **Quota handling (`QUOTA_EXHAUSTED`)**: If `opus` hits `QUOTA_EXHAUSTED`, report it explicitly and rely on surviving `codex + gemini` results without looping (rerun with `--backends codex,gemini` until quota resets).
- **Strict read-only**: Never modify repository files or plans during the council.
- **Output language**: Match the user's language in the final report and chat summary.

## Procedure

1. **Prepare the target**:
   - For a plan/RFC/architecture doc/postmortem/research prompt: pass `--plan-file -` via stdin heredoc (`<<'EOF' ... EOF`, plan-mode safe) or an existing file path.
   - For code changes: pass `--uncommitted` (default), `--base <branch>`, `--commit <sha>`, or `--files ...`.
2. **Run the 3-vendor runner**:
   ```bash
   # For a plan / postmortem / architecture doc:
   python3 ~/.gemini/config/plugins/adversarial-council/scripts/council_runner.py blind-council \
     --plan-file - \
     --repo "<active-repo-or-cwd>" <<'EOF'
   <exact plan or document text>
   EOF

   # Or for code changes:
   python3 ~/.gemini/config/plugins/adversarial-council/scripts/council_runner.py blind-council \
     --repo "<active-repo-or-cwd>" \
     --uncommitted
   ```
   - Optional flags: `--recheck` (Pass 2 convergence mode — defaults to `codex,gemini` unless `--backends` is explicitly passed), `--prior-summary <run_dir>/summary.json` (loads prior active `P0`/`P1` blockers for `--recheck`), `--backends codex,opus,gemini` (default all 3 on Pass 1), `--opus-provider agy|claude-cli`, `--claude-model <slug>`, `--claude-effort <level>`, `--codex-model <slug>` (default `gpt-6.3-astra`), `--codex-reasoning <effort>` (default `xhigh` on Pass 1, `high` on `--recheck` & Stage 2), `--gemini-model <slug>` (default `gemini-4-neon-xhigh`), `--stage2-gemini-model <slug>` (default `gemini-4-neon-medium`), `--no-cross-exam`, `--no-semantic-merge`, `--no-prune`, `--no-worktree-check`, `--max-concurrent <N>` (default `3`), `--focus "<area>"`, `--timeout 780`, `--total-timeout 1080`.
   - Stage 1 executes all reviewers blindly in parallel (consolidating symptoms by root cause without dropping any `P0`/`P1` blocker), then freezes content-hash group IDs after deterministic + optional `gemini-helium-low` clustering.
   - Stage 2 routes each single-family `P0`/`P1` finding to non-Opus independent peers first (`codex <-> gemini-4-neon-medium`, `opus -> codex + gemini`; `claude-opus-5-5-medium` runs only as fallback or to corroborate a single-peer refutation of a lone `P0`). A lone finding is marked `refuted` only when every assigned examiner answered `refuted`.
3. **Act as Chairman**:
   - Verify any `needs_human`, lone-only `Verdict basis`, or contested high-severity finding against actual files in `<cwd>` read-only.
   - Build a consensus table:
     - **3/3 (Unanimous)**
     - **2/3 (Majority)**
     - **1/3 (Lone)** — clearly split into *Confirmed by cross-exam*, *Filtered/refuted as hallucination*, and *Needs human check*.
4. **Save full artifact & reply briefly**:
   - Write the complete council protocol (raw per-vendor verdict summary, consensus table, Stage 2 cross-exam rationale, Simplicity/YAGNI (plan) or DRY/consolidation (diff) synthesis, concrete fix checklist, and link to `<run_dir>/report.md`) to `<Artifact Directory>/blind-council-<slug>.md` (`UserFacing: true`, `RequestFeedback: false`).
   - Post a concise verdict in chat (matching the user's language) pointing to the artifact, flagging any `QUOTA_EXHAUSTED` / `partial` degradation, and calling out any decisions needing user input.
