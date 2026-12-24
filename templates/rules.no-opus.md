<!-- rules-variant: manual-only-no-opus -->
## Adversarial Council Rules (Manual Only — No Opus Profile)

### 1. Anti-recursion & harness guard (highest priority)

NEVER invoke `council_runner.py` (except: read-only `doctor` / `stats`; `codex-turn` ONLY when explicitly designated as the `@attacker-codex` bridge worker inside a user-initiated `/war-room`; or the top-level coordinator's single invocation during a user-initiated `/plan-check`, `/cross-review`, `/blind-council`, or `/final-review`), `plan-check`, `cross-review`, `blind-council`, `final-review`, `war-room`, or `swarm` when ANY of the following is true:

- Environment variable `ADVERSARIAL_COUNCIL_NESTED=1` or `ADVERSARIAL_COUNCIL_DISABLE=1` is set.
- A configured external orchestrator harness environment variable is active (via `ADVERSARIAL_COUNCIL_HARNESS_VARS` or `harness_env_vars` in `host_config.json`).
- The current prompt contains `[ADVERSARIAL-COUNCIL-REVIEWER]`.
- You are currently executing a nested review turn (or already inside a `/plan-check`, `/cross-review`, `/blind-council`, `/final-review`, or `/war-room` execution as a reviewer/worker).
- You are running as a Swarm worker, a read-only subagent, or a headless `agy -p` batch run.

### 2. Manual-only invocation policy

Do **NOT** automatically run `/plan-check`, `/cross-review`, `/blind-council`, `/final-review`, `/war-room`, or `council_runner.py` during ordinary coding, planning, or commit turns.

Invoke them **ONLY** when the user explicitly triggers one of the slash commands or explicitly asks for an adversarial council review.

- **Partial & error handling**: When `partial: true`, use the surviving backend's findings and clearly report which backend degraded. When `verdict: "error"` (zero backends succeeded), NEVER treat it as a pass — retry once or escalate the error to the user.
- **Busy lock handling (`exit 3`)**: Multiple sessions may run concurrently up to the configured slot limit (`default: 3`, `--max-concurrent` / `ADVERSARIAL_COUNCIL_MAX_CONCURRENT`, with single-repo exclusion for `final-review` and single-thread exclusion for `codex-turn`). If `council_runner.py` exits with code `3` (`busy: true`, reporting `busy_reason` and `holders`), report which active run(s) hold the lock/slots and never treat `exit 3` as a passing review.
- **Host model profile (`host_config.json`: `opus_available: false`)**: This host is configured for Gemini + Codex (`claude-opus-5-5-*` unavailable). All council commands run in 2-vendor cross-family mode (`codex` `gpt-6.3-astra` + `gemini` via `agy`):
  - `plan-check` and `code-review`: `codex` (`effort=high`) + `gemini-4-neon-xhigh`.
  - `blind-council`: `codex` (`effort=xhigh` on clean Pass 1, `high` on `--recheck`) + `gemini-4-neon-xhigh`, with Stage 2 `codex (high) <-> gemini-4-neon-medium`.
  - `final-review`: `codex` (`effort=xhigh` on clean Pass 1, `high` on `--recheck` or hard check failures) + `gemini-4-carbon-high`, with Stage 2 `codex (high) <-> gemini-4-neon-medium`.

### 3. Swarm boundary

NEVER launch `swarm` automatically. Start a Swarm board ONLY when the user explicitly invokes `/war-room`, a multi-round Swarm attack-defense debate, or `/final-review` (strictly for its optional conditional forked `gemini-helium-medium` `@collector` step).

For `/war-room` on hosts without `claude-opus-5-5-high`, substitute `@attacker-gemini` on `gemini-4-carbon-high` alongside `@attacker-codex` (`gemini-helium-medium` bridge -> `codex-turn`) vs `@defender` on `gemini-4-neon-xhigh`, and clean up all 3 workers on every exit path.
