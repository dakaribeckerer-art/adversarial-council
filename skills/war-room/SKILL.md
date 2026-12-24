---
name: war-room
description: >-
  Run a multi-round attack-defense debate in native Antigravity Swarm
  (`@attacker-opus` on Claude Opus 5.5 High + `@attacker-codex` stateful bridge
  to local Codex CLI vs `@defender` on Gemini 4 Neon XHigh) with the coordinator
  acting as Arbiter. Strictly read-only. Use ONLY when explicitly invoked via
  /war-room or when the user explicitly requests a Swarm attack-defense debate.
---

# War Room (`/war-room`)

Run a structured, strictly **read-only** multi-round **attack <-> defense <-> arbiter** debate inside the native Antigravity **Swarm** board (Board / Members / Graph).

This skill **explicitly instructs you to call the `swarm` tool** to create and orchestrate the debate board.

## Strict Guardrails

- **When to use / When NOT to use**:
  - **Use** for contested architectural trade-offs, competing incident hypotheses, or tough design/security debates where live `attack <-> defense` rebuttal adds value.
  - **When NOT to use**: Do **NOT** run `/war-room` for routine "is it done?" or post-implementation verification audits — use `/final-review` (tests/linters/logs + 3-vendor + Stage 2) or `/cross-review` (fast diff check).
- **Never auto-trigger**: Only run when the user explicitly requests `/war-room` or a Swarm debate.
- **Anti-recursion**: Never run inside a nested review turn (`ADVERSARIAL_COUNCIL_NESTED=1`, `ADVERSARIAL_COUNCIL_DISABLE=1`, configured external orchestrator harnesses via `ADVERSARIAL_COUNCIL_HARNESS_VARS`, or prompt containing `[ADVERSARIAL-COUNCIL-REVIEWER]`) or as a Swarm worker.
- **Full read-only for every member**: Neither `@attacker-opus`, `@attacker-codex`, `@defender`, nor the coordinator may edit repository files or plan files during the debate. Proposals are text/diff snippets only.
- **Hard round cap**: Default **2 rounds**. Allow **Round 3** ONLY if at least one `P0` or `P1` remains `STILL_DISPUTED`. Hard stop after Round 3 and escalate unresolved items to the user.

## Preparation

1. Create a workspace directory in `/tmp`: `/tmp/adversarial-council-warroom-<short-id>/`.
2. Write the complete target into `/tmp/adversarial-council-warroom-<short-id>/target.md` (the plan/RFC/architecture text, OR `git diff` + `git status`, plus user focus areas and relevant excerpts from `REVIEW.md`/`AGENTS.md`).
3. Set the swarm title:
   ```
   swarm(action="title", title="War-Room: <short topic>")
   ```

## Roster Setup (`workspace: "inherit"` for all)

Spawn these 3 workers in parallel. Keep all briefs clear, read-only, and explicit about messaging `@coordinator` in Round 1 (so Round 1 attacks stay blind to each other):

1. **`attacker-opus`** (`model: "claude-opus-5-5-high"`):
   - Role: Red-Team attacker on built-in Claude Opus 5.5 (High).
   - Instructions: Read `/tmp/adversarial-council-warroom-<id>/target.md` and inspect real files in `<cwd>` **strictly read-only** (never edit files, never run destructive commands).
   - In Round 1, post ONLY to `@coordinator` (blind from Codex): up to **6** highest-impact root-cause findings numbered `O1..O6` with severity (`P0`–`P3`), category, exact location (`path:line` or plan section), concrete failure scenario, verified evidence, suggested fix, and one **Simplicity / YAGNI** challenge.
   - Wait for `@coordinator` to wake you for Round 2.

2. **`attacker-codex`** (`model: "gemini-helium-medium"`):
   - Role: Lightweight bridge worker invoking stateful local Codex (`gpt-6.3-astra`, isolated `CODEX_HOME`). Calling `council_runner.py codex-turn` ONLY as this designated bridge worker inside a user-initiated `/war-room` is explicitly permitted.
   - Instructions: You are a faithful bridge to Codex CLI — never edit files, never invent findings of your own.
   - In Round 1: write a concise attack prompt referencing `/tmp/adversarial-council-warroom-<id>/target.md` and `<cwd>` (requesting up to **6** highest-impact root-cause findings) to `/tmp/adversarial-council-warroom-<id>/codex_r1.txt`, then execute:
     ```bash
     python3 ~/.gemini/config/plugins/adversarial-council/scripts/council_runner.py codex-turn \
       --repo "<cwd>" \
       --prompt-file /tmp/adversarial-council-warroom-<id>/codex_r1.txt
     ```
     If `codex-turn` exits with `3` (`busy: true`, e.g. all concurrency slots occupied or same `thread_id` locked), wait ~10s and retry once; if still `busy` or errored, post `CODEX_DEGRADED` with the error to `@coordinator` instead of hanging. Record the returned `thread_id` (each session gets its own isolated `CODEX_HOME` under `~/.cache/adversarial-council/codex-sessions/`). Post to `@coordinator` (blind from Opus): the `thread_id` and Codex's verbatim structured findings numbered `C1..C6` + Codex's `simplicity_counterfactual`.
   - In Round 2 (and optional Round 3): if `thread_id` is missing, degrade gracefully without calling `codex-turn`; otherwise write `@defender`'s counter-arguments for the disputed items to `codex_r2.txt` (or `codex_r3.txt`), call `council_runner.py codex-turn --repo "<cwd>" --thread-id "<thread_id>" --no-schema --prompt-file ...`, and post Codex's verbatim rebuttal to `@coordinator` using statuses `ACCEPT_REFUTATION`, `ACCEPT_FIX`, or `STILL_DISPUTED`.

3. **`defender`** (`model: "gemini-4-neon-xhigh"`):
   - Role: Blue-Team defender on Gemini 4 Neon (XHigh).
   - Instructions: Strictly **read-only** (never edit repository files or the target plan). Wait on the board until `@coordinator` sends the combined Round 1 attack matrix (`O1...`, `C1...`).
   - For EVERY single finding, respond with exact file/line/plan evidence using exactly one verdict:
     - `REFUTE` — factual proof that the scenario cannot happen or is already mitigated.
     - `CONCEDE` — acknowledge the issue and propose the minimal concrete fix / plan diff (text only).
   - Post your response addressed to `@coordinator`.

## Coordinator Round Protocol (Arbiter)

- **Round 1 (Blind Dual Attack -> Defense)**:
  - Wait until both `@attacker-opus` and `@attacker-codex` have posted their Round 1 reports.
  - Combine them into a clean numbered attack matrix and instruct `@defender` to respond to every item (`REFUTE` or `CONCEDE`).
- **Round 2 (Targeted Rebuttal)**:
  - Forward `@defender`'s responses to `@attacker-opus` and `@attacker-codex` in parallel.
  - Ask each attacker to evaluate ONLY items they raised that were `REFUTE`d or given a `CONCEDE` fix proposal, returning `ACCEPT_REFUTATION`, `ACCEPT_FIX`, or `STILL_DISPUTED` with one concise reason per item.
- **Round 3 (Optional Tie-Breaker)**:
  - Run ONLY if at least one `P0` or `P1` item remains `STILL_DISPUTED` after Round 2.
  - Ask `@defender` for one final narrowing response, then ask the disputing attacker(s) for a final stance. Hard stop after Round 3.

## Finalization

1. Clean up **all** successfully spawned workers on every exit path (including timeout, cancellation, or attacker degradation):
   ```
   swarm(action="kill", name="attacker-opus")
   swarm(action="kill", name="attacker-codex")
   swarm(action="kill", name="defender")
   ```
2. Write the full debate protocol to a conversation artifact at `<Artifact Directory>/war-room-<slug>.md` (`UserFacing: true`, `RequestFeedback: false`), containing:
   - Executive verdict (`safe_to_ship` / `ship_after_fixes` / `do_not_ship`) and counts.
   - Final attack-defense matrix (ID, author, severity, status, winning argument, proposed fix).
   - Simplicity / YAGNI synthesis.
   - Any unresolved `STILL_DISPUTED` trade-offs escalated for human decision.
3. Reply concisely in chat (matching the user's language) linking to the artifact and highlighting only key open decisions. Do not re-summarize the entire artifact.
