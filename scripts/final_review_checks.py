#!/usr/bin/env python3
"""Deterministic, non-mutating verification engine for `/final-review`.

Collects live evidence once before parallel cross-vendor reviewers run:
  - Auto git scope detection (feature branch vs uncommitted vs HEAD)
  - In-memory syntax checks (Python, JSON, Shell, optional TOML/YAML)
  - Diff-scoped anti-hallucination & static red-flag scanning
  - Safe check-only linters / typecheckers (never --fix, never npx download)
  - Safe local unit tests with smart output parsing & anomaly detection
  - Bounded log slicing with repeat collapsing & secret redaction

Python 3.9+ stdlib only.
"""

from __future__ import annotations

import ast
import io
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time
import tokenize
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

MAX_EVIDENCE_BYTES = 30_000
MAX_LOG_BYTES = 20_000
MAX_LOG_READ_BYTES = 2 * 1024 * 1024
MAX_SPEC_BYTES = 12_000
MAX_STATIC_FILE_BYTES = 2 * 1024 * 1024
LOG_SLICE_TIMEOUT_SECONDS = 15
DEFAULT_LINT_TIMEOUT = 60
DEFAULT_TEST_TIMEOUT = 240
DEFAULT_CHECKS_TIMEOUT = 300
MAX_STATIC_HINTS = 30
MAX_CHECK_OUTPUT_CHARS = 4_000
MAX_LOG_TAIL_LINES = 40
LASTFAILED_MAX_AGE_SECONDS = 6 * 3600

SKIP_WALK_DIRS = frozenset({
    ".git", ".venv", "venv", "node_modules", "__pycache__", "vendor",
    "target", "dist", "build", ".pytest_cache", ".mypy_cache", ".ruff_cache",
})
SENSITIVE_FILE_NAMES = frozenset({".env", "id_rsa", "id_ed25519"})
SENSITIVE_SUFFIXES: Tuple[str, ...] = (".pem", ".key", ".p12", ".pfx")

FALLBACK_BIN_DIRS: Tuple[Path, ...] = (
    Path.home() / ".local" / "bin",
    Path.home() / ".npm-global" / "bin",
    Path("/opt/homebrew/bin"),
    Path("/usr/local/bin"),
)
VERIFY_GATE_CANDIDATES: Tuple[Tuple[str, ...], ...] = (
    ("scripts", "verify.sh"),
    ("bin", "verify"),
)

# Secret redaction patterns (order matters: complete PEM blocks, then bounded truncated PEM).
_PEM_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.DOTALL,
)
_PEM_TRUNCATED_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----(?:\r?\n[-+ ]?[A-Za-z0-9+/=\s]{1,120}){0,80}"
)
_AUTH_HEADER_RE = re.compile(
    r"(Authorization\s*[:=]\s*(?:Bearer|Basic|Token)\s+)([^\s\"']+)",
    re.IGNORECASE,
)
_JSON_SECRET_RE = re.compile(
    r"""(?i)"([A-Za-z0-9_-]*(?:api[_-]?key|access[_-]?token|auth[_-]?token|refresh[_-]?token|password|passwd|secret[_-]?key|client[_-]?secret)|[A-Za-z0-9_-]+_token|token)"(\s*:\s*)"([^"]+)" """[:-1]
)
_KV_SECRET_RE = re.compile(
    r"""(?i)\b([A-Za-z0-9_]*(?:api[_-]?key|access[_-]?token|auth[_-]?token|refresh[_-]?token|password|passwd|secret[_-]?key|client[_-]?secret)|[A-Za-z0-9]+_token|token)\b(\s*[:=]\s*)(["']?)([^\s"',;}{]+)\3"""
)
_URL_CRED_RE = re.compile(r"(https?://[^/\s:@]+:)[^/\s@]+(@)", re.IGNORECASE)
_KNOWN_TOKEN_RE = re.compile(
    r"\b(sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|gho_[A-Za-z0-9]{20,}|"
    r"xox[baprs]-[A-Za-z0-9-]{12,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{35})\b"
)

# Diff red-flag patterns.
_COMMENT_TODO_RE = re.compile(r"\b(?:TODO|FIXME|XXX|HACK)\b")
_STUB_MARKER_RE = re.compile(r"\b(TODO|FIXME|XXX|HACK)\b|NotImplementedError|raise\s+NotImplemented")
_DEBUG_MARKER_RE = re.compile(r"\bbreakpoint\s*\(|\bpdb\.set_trace\s*\(|\bconsole\.log\s*\(|\bdebugger\s*;")
_NONPY_DEBUG_RE = re.compile(r"\bconsole\.log\s*\(|\bdebugger\s*;")
_SKIP_DECORATOR_RE = re.compile(r"^\s*@(?:unittest\.skip|pytest\.mark\.skip|pytest\.mark\.xfail)\b")
_BARE_EXCEPT_RE = re.compile(r"^\s*except(?:\s+(?:Base)?Exception(?:\s+as\s+\w+)?)?\s*:")
_SWALLOW_BODY_RE = re.compile(r"^\s*(?:pass|\.\.\.|continue|return(?:\s+None)?)\s*(?:#.*)?$")
_CONFLICT_MARKER_RE = re.compile(r"^(?:<{7}\s|={7}$|>{7}\s)")
_HUNK_HEADER_RE = re.compile(r"^@@\s+-\d+(?:,\d+)?\s+\+(\d+)(?:,\d+)?\s+@@")

# Log signal line regex.
_LOG_SIGNAL_RE = re.compile(
    r"\b(?:ERROR|FATAL|CRITICAL|Traceback|Exception|WARN(?:ING)?|FAIL(?:ED|URE)?|"
    r"AssertionError|TypeError|KeyError|AttributeError|ValueError|NameError|"
    r"ImportError|SyntaxError)\b|HTTP(?:/[0-9.]+)?\s+[45]\d\d",
    re.IGNORECASE,
)

# Test output parsing regexes (anchored pytest summary with optional === borders).
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_PYTEST_SUMMARY_LINE_RE = re.compile(
    r"^\s*(?:=+\s*)?(?:\d+\s+(?:passed|failed|errors?|skipped|deselected|warnings?|xfailed|xpassed)(?:,\s*)?)+"
    r"(?:\s+in\s+[\d.]+s(?:\s*\([^)]*\))?)?(?:\s*=+)?\s*$",
    re.IGNORECASE,
)
_PYTEST_COUNT_TOKEN_RE = re.compile(
    r"\b(\d+)\s+(passed|failed|errors?|skipped|deselected|warnings?|xfailed|xpassed)\b",
    re.IGNORECASE,
)
_UNITTEST_RAN_RE = re.compile(r"^Ran\s+(\d+)\s+tests?\s+in\s+", re.MULTILINE)
_UNITTEST_STATUS_LINE_RE = re.compile(r"^\s*(OK|FAILED)(?:\s*\(([^)]*)\))?\s*$")
_UNITTEST_FAILED_RE = re.compile(r"\bfailures=(\d+)", re.IGNORECASE)
_UNITTEST_ERRORS_RE = re.compile(r"\berrors=(\d+)", re.IGNORECASE)
_UNITTEST_SKIPPED_RE = re.compile(r"\bskipped=(\d+)", re.IGNORECASE)
_GO_PASS_RE = re.compile(r"^---\s+PASS:\s+", re.MULTILINE)
_GO_FAIL_RE = re.compile(r"^---\s+FAIL:\s+", re.MULTILINE)
_GO_SKIP_RE = re.compile(r"^---\s+SKIP:\s+", re.MULTILINE)
_CARGO_RESULT_RE = re.compile(
    r"test result:\s+\w+\.\s+(\d+)\s+passed;\s+(\d+)\s+failed;\s+(\d+)\s+ignored"
)
_JEST_TESTS_LINE_RE = re.compile(r"^\s*Tests:.*$", re.MULTILINE | re.IGNORECASE)
_JEST_PASS_RE = re.compile(r"(\d+)\s+passed", re.IGNORECASE)
_JEST_FAIL_RE = re.compile(r"(\d+)\s+failed", re.IGNORECASE)
_JEST_SKIP_RE = re.compile(r"(\d+)\s+skipped", re.IGNORECASE)
_PYTEST_ZERO_LINE_RE = re.compile(
    r"^\s*(?:=+\s*)?(?:no tests ran(?:\s+in\s+[\d.]+s)?|collected\s+0\s+items(?:\s*/\s*0\s+errors?)?)(?:\s*=+)?\s*$",
    re.IGNORECASE | re.MULTILINE,
)


def _truncate_utf8(text: str, max_bytes: int) -> Tuple[str, bool]:
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= max_bytes:
        return text, False
    cut = raw[:max_bytes]
    return cut.decode("utf-8", errors="ignore"), True


def is_sensitive_filename(rel_path: str) -> bool:
    name = Path(rel_path).name
    low = name.lower()
    if low in SENSITIVE_FILE_NAMES or low.startswith(".env."):
        return True
    return low.endswith(SENSITIVE_SUFFIXES)


def redact_secrets(text: str) -> str:
    """Scrub tokens, API keys, passwords, JSON secrets, URL creds, auth headers, and private keys."""
    if not text:
        return text
    out = _PEM_BLOCK_RE.sub("[REDACTED_PRIVATE_KEY]", text)
    out = _PEM_TRUNCATED_RE.sub("[REDACTED_PRIVATE_KEY]", out)
    out = _AUTH_HEADER_RE.sub(r"\1[REDACTED]", out)
    out = _JSON_SECRET_RE.sub(r'"\1"\2"[REDACTED]"', out)
    out = _KV_SECRET_RE.sub(r"\1\2\3[REDACTED]\3", out)
    out = _URL_CRED_RE.sub(r"\1[REDACTED]\2", out)
    out = _KNOWN_TOKEN_RE.sub("[REDACTED_TOKEN]", out)
    return out


def _run_git(repo_dir: Path, args: Sequence[str], timeout: int = 15) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo_dir),
        capture_output=True,
        text=True,
        errors="replace",
        stdin=subprocess.DEVNULL,
        env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        timeout=timeout,
    )


def resolve_auto_git_scope(
    repo_dir: Path,
    *,
    scope: str = "auto",
    base: Optional[str] = None,
    commit: Optional[str] = None,
    files: Optional[Sequence[str]] = None,
    uncommitted: bool = False,
) -> Dict[str, Any]:
    """Resolve effective git or non-git review scope for `/final-review`."""
    probe = _run_git(repo_dir, ["rev-parse", "--is-inside-work-tree"])
    if probe.returncode != 0:
        err_low = (probe.stderr or probe.stdout or "").lower()
        if "not a git repository" in err_low:
            return {
                "mode": "nongit",
                "is_git": False,
                "git_dirty": False,
                "working_tree_matches_scope": True,
                "force_uncommitted": False,
                "base": None,
                "commit": None,
                "files": list(files) if files else None,
                "include_untracked": False,
                "commit_log": "",
                "label": "directory (non-git)",
            }
        raise RuntimeError(f"git rev-parse failed for {repo_dir}: {(probe.stderr or probe.stdout).strip()}")

    st_p = _run_git(repo_dir, ["status", "--porcelain"])
    git_dirty = bool(st_p.returncode == 0 and st_p.stdout.strip())

    if commit:
        return {
            "mode": "commit",
            "is_git": True,
            "git_dirty": git_dirty,
            "working_tree_matches_scope": False,
            "force_uncommitted": False,
            "base": None,
            "commit": commit,
            "files": None,
            "include_untracked": False,
            "commit_log": "",
            "label": f"commit {commit}",
        }
    if files:
        return {
            "mode": "files",
            "is_git": True,
            "git_dirty": git_dirty,
            "working_tree_matches_scope": True,
            "force_uncommitted": False,
            "base": None,
            "commit": None,
            "files": list(files),
            "include_untracked": False,
            "commit_log": "",
            "label": f"files ({len(files)})",
        }
    if base:
        mb = _run_git(repo_dir, ["merge-base", "HEAD", base])
        if mb.returncode != 0:
            raise RuntimeError(f"git merge-base HEAD {base} failed: {mb.stderr.strip()}")
        commit_log = ""
        if mb.stdout.strip():
            lg = _run_git(repo_dir, ["log", "--oneline", "-n", "30", f"{mb.stdout.strip()}..HEAD"])
            if lg.returncode == 0:
                commit_log = lg.stdout.strip()
        return {
            "mode": "branch",
            "is_git": True,
            "git_dirty": git_dirty,
            "working_tree_matches_scope": True,
            "force_uncommitted": False,
            "base": base,
            "commit": None,
            "files": None,
            "include_untracked": True,
            "commit_log": commit_log,
            "label": f"branch vs {base} + untracked",
        }
    if uncommitted or scope == "uncommitted":
        return {
            "mode": "uncommitted",
            "is_git": True,
            "git_dirty": git_dirty,
            "working_tree_matches_scope": True,
            "force_uncommitted": True,
            "base": None,
            "commit": None,
            "files": None,
            "include_untracked": True,
            "commit_log": "",
            "label": "uncommitted" if git_dirty else "uncommitted (clean)",
        }
    if scope == "head":
        return {
            "mode": "head",
            "is_git": True,
            "git_dirty": git_dirty,
            "working_tree_matches_scope": not git_dirty,
            "force_uncommitted": False,
            "base": None,
            "commit": "HEAD",
            "files": None,
            "include_untracked": False,
            "commit_log": "",
            "label": "HEAD" if not git_dirty else "HEAD (working tree dirty)",
        }

    # Detect default branch for auto / branch mode, keeping verified ref intact (e.g. origin/main).
    default_ref = ""
    short_default = ""
    sym = _run_git(repo_dir, ["symbolic-ref", "--short", "refs/remotes/origin/HEAD"])
    if sym.returncode == 0 and sym.stdout.strip():
        cand_ref = sym.stdout.strip()
        cand_short = cand_ref[len("origin/"):] if cand_ref.startswith("origin/") else cand_ref
        chk_local = _run_git(repo_dir, ["show-ref", "--verify", "--quiet", f"refs/heads/{cand_short}"])
        if chk_local.returncode == 0:
            default_ref = cand_short
            short_default = cand_short
        else:
            chk_remote = _run_git(repo_dir, ["show-ref", "--verify", "--quiet", f"refs/remotes/{cand_ref}"])
            if chk_remote.returncode == 0:
                default_ref = cand_ref
                short_default = cand_short
    if not default_ref:
        for cand in ("main", "master"):
            chk_local = _run_git(repo_dir, ["show-ref", "--verify", "--quiet", f"refs/heads/{cand}"])
            if chk_local.returncode == 0:
                default_ref = cand
                short_default = cand
                break
            chk_remote = _run_git(repo_dir, ["show-ref", "--verify", "--quiet", f"refs/remotes/origin/{cand}"])
            if chk_remote.returncode == 0:
                default_ref = f"origin/{cand}"
                short_default = cand
                break

    if scope == "branch" and not default_ref:
        raise RuntimeError("Cannot resolve base branch for --scope branch; pass --base <ref>.")

    cur = _run_git(repo_dir, ["symbolic-ref", "--short", "HEAD"])
    current_branch = cur.stdout.strip() if cur.returncode == 0 else ""

    if current_branch and default_ref and current_branch != short_default:
        mb = _run_git(repo_dir, ["merge-base", "HEAD", default_ref])
        if mb.returncode == 0 and mb.stdout.strip():
            mb_sha = mb.stdout.strip()
            cnt_p = _run_git(repo_dir, ["rev-list", "--count", f"{mb_sha}..HEAD"])
            ahead = int(cnt_p.stdout.strip()) if (cnt_p.returncode == 0 and cnt_p.stdout.strip().isdigit()) else 0
            if ahead > 0 or scope == "branch":
                lg = _run_git(repo_dir, ["log", "--oneline", "-n", "30", f"{mb_sha}..HEAD"])
                commit_log = lg.stdout.strip() if lg.returncode == 0 else ""
                return {
                    "mode": "branch",
                    "is_git": True,
                    "git_dirty": git_dirty,
                    "working_tree_matches_scope": True,
                    "force_uncommitted": False,
                    "base": default_ref,
                    "commit": None,
                    "files": None,
                    "include_untracked": True,
                    "commit_log": commit_log,
                    "label": f"{current_branch} vs {default_ref} ({ahead} commit(s)) + working tree",
                }
        elif scope == "branch":
            raise RuntimeError(f"git merge-base HEAD {default_ref} failed: {mb.stderr.strip()}")
    elif scope == "branch":
        raise RuntimeError(f"Current branch '{current_branch or 'HEAD'}' matches base '{default_ref}'; pass --base <ref>.")

    if git_dirty:
        return {
            "mode": "uncommitted",
            "is_git": True,
            "git_dirty": True,
            "working_tree_matches_scope": True,
            "force_uncommitted": True,
            "base": None,
            "commit": None,
            "files": None,
            "include_untracked": True,
            "commit_log": "",
            "label": "uncommitted",
        }
    return {
        "mode": "head",
        "is_git": True,
        "git_dirty": False,
        "working_tree_matches_scope": True,
        "force_uncommitted": False,
        "base": None,
        "commit": None,
        "files": None,
        "include_untracked": False,
        "commit_log": "",
        "label": "HEAD (working tree clean)",
    }


def _build_check_env(repo_dir: Optional[Path] = None) -> Dict[str, str]:
    env = dict(os.environ)
    env["ADVERSARIAL_COUNCIL_NESTED"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["CI"] = "true"
    parts = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    if repo_dir is not None:
        venv_dirs: List[str] = []
        for venv in (repo_dir / ".venv" / "bin", repo_dir / "venv" / "bin"):
            if venv.is_dir():
                vs = str(venv)
                if vs not in venv_dirs:
                    venv_dirs.append(vs)
        if venv_dirs:
            parts = venv_dirs + [p for p in parts if p not in venv_dirs]
    for d in FALLBACK_BIN_DIRS:
        ds = str(d)
        if d.is_dir() and ds not in parts:
            parts.append(ds)
    env["PATH"] = os.pathsep.join(parts)
    return env


def _kill_process_group(proc: subprocess.Popen, pgid: Optional[int] = None) -> None:
    gid = pgid if pgid is not None else proc.pid
    try:
        os.killpg(gid, signal.SIGTERM)
    except OSError:
        return
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        pass
    # Always verify group survival even if leader exited promptly.
    try:
        os.killpg(gid, 0)
        group_alive = True
    except OSError:
        group_alive = False
    if group_alive:
        try:
            os.killpg(gid, signal.SIGKILL)
        except OSError:
            pass
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass


def _run_check_subprocess(
    cmd: Sequence[str],
    cwd: Path,
    timeout: int,
    *,
    env_extra: Optional[Dict[str, str]] = None,
    shell_cmd: Optional[str] = None,
) -> Tuple[int, str, str, bool, float]:
    """Run a check command safely with process-group timeout and DEVNULL stdin."""
    t0 = time.monotonic()
    env = _build_check_env(repo_dir=cwd)
    if env_extra:
        env.update(env_extra)
    exec_cmd: List[str] = ["/bin/bash", "-c", shell_cmd] if shell_cmd is not None else list(cmd)
    try:
        proc = subprocess.Popen(
            exec_cmd,
            cwd=str(cwd),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            start_new_session=True,
        )
    except OSError as exc:
        return -2, "", str(exc), False, round(time.monotonic() - t0, 2)

    pgid = proc.pid
    try:
        stdout, stderr = proc.communicate(timeout=max(1, timeout))
        return proc.returncode, stdout or "", stderr or "", False, round(time.monotonic() - t0, 2)
    except subprocess.TimeoutExpired:
        _kill_process_group(proc, pgid=pgid)
        try:
            stdout, stderr = proc.communicate(timeout=2)
        except (subprocess.TimeoutExpired, ValueError):
            stdout, stderr = "", ""
        return -1, stdout or "", stderr or "", True, round(time.monotonic() - t0, 2)


def _find_tool(repo_dir: Path, name: str) -> Optional[str]:
    for venv in (repo_dir / ".venv" / "bin", repo_dir / "venv" / "bin"):
        cand = venv / name
        if cand.is_file() and os.access(str(cand), os.X_OK):
            return str(cand)
    found = shutil.which(name)
    if found:
        return found
    for d in FALLBACK_BIN_DIRS:
        cand = d / name
        if cand.is_file() and os.access(str(cand), os.X_OK):
            return str(cand)
    return None


def _find_repo_python(repo_dir: Path) -> str:
    for venv in (repo_dir / ".venv" / "bin", repo_dir / "venv" / "bin"):
        for name in ("python3", "python"):
            cand = venv / name
            if cand.is_file() and os.access(str(cand), os.X_OK):
                return str(cand)
    return sys.executable


def _find_verify_gate(repo_dir: Path) -> Optional[Path]:
    """Return canonical executable repo verification gate if present (scripts/verify.sh or bin/verify)."""
    for parts in VERIFY_GATE_CANDIDATES:
        cand = repo_dir.joinpath(*parts)
        if cand.is_file() and os.access(str(cand), os.X_OK):
            return cand
    return None


def _is_test_filename(rel_path: str) -> bool:
    name = Path(rel_path).name
    return (
        (name.startswith("test_") and name.endswith(".py"))
        or name.endswith("_test.py")
        or name.endswith(".test.js")
        or name.endswith(".test.ts")
        or name.endswith(".spec.js")
        or name.endswith(".spec.ts")
    )


def _func_has_assertion(node: ast.AST) -> bool:
    for child in ast.walk(node):
        if isinstance(child, ast.Assert):
            return True
        if isinstance(child, ast.Call):
            fn = child.func
            name = ""
            if isinstance(fn, ast.Attribute):
                name = fn.attr.lower()
            elif isinstance(fn, ast.Name):
                name = fn.id.lower()
            if any(tok in name for tok in ("assert", "expect", "raises", "fail")):
                return True
    return False


_C_ESCAPES: Dict[str, int] = {
    '"': ord('"'),
    "\\": ord("\\"),
    "n": ord("\n"),
    "r": ord("\r"),
    "t": ord("\t"),
    "b": ord("\b"),
    "f": ord("\f"),
    "a": ord("\a"),
    "v": ord("\v"),
}


def unquote_git_path(raw_path: str) -> str:
    """Decode a git C-quoted path safely into UTF-8 without latin1 crashes."""
    s = raw_path.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        inner = s[1:-1]
        buf = bytearray()
        i = 0
        n = len(inner)
        while i < n:
            ch = inner[i]
            if ch == "\\" and i + 1 < n:
                nxt = inner[i + 1]
                if i + 3 < n and all(c in "01234567" for c in inner[i + 1 : i + 4]):
                    buf.append(int(inner[i + 1 : i + 4], 8) & 0xFF)
                    i += 4
                elif nxt in _C_ESCAPES:
                    buf.append(_C_ESCAPES[nxt])
                    i += 2
                else:
                    buf.extend(nxt.encode("utf-8"))
                    i += 2
            else:
                buf.extend(ch.encode("utf-8"))
                i += 1
        return buf.decode("utf-8", errors="replace")
    return s


def parse_diff_header_path(header_line: str, prefix_strip: str = "b/") -> str:
    """Parse path from `+++ `, `--- `, `rename to `, or `rename from ` header lines."""
    raw = header_line
    for pfx in ("+++ ", "--- ", "rename to ", "rename from "):
        if raw.startswith(pfx):
            raw = raw[len(pfx):]
            break
    raw = raw.rstrip("\r\n")
    if raw and not raw.lstrip().startswith('"') and "\t" in raw:
        raw = raw.split("\t", 1)[0]
    decoded = unquote_git_path(raw)
    if decoded == "/dev/null":
        return ""
    if prefix_strip and decoded.startswith(prefix_strip):
        decoded = decoded[len(prefix_strip):]
    return decoded


def _read_quoted_git_token(text: str, start: int) -> Tuple[str, int]:
    """Read one C-quoted token starting at `start` (where text[start] == '\"')."""
    i = start + 1
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            i += 2
        elif ch == '"':
            return text[start : i + 1], i + 1
        else:
            i += 1
    return text[start:], n


def parse_diff_git_header_paths(diff_git_line: str) -> Tuple[str, str]:
    """Parse `(a_path, b_path)` from `diff --git ...` handling spaces and C-quotes."""
    rest = diff_git_line[len("diff --git "):].rstrip("\r\n") if diff_git_line.startswith("diff --git ") else diff_git_line.rstrip("\r\n")
    if not rest:
        return "", ""
    tokens: List[str] = []
    pos = 0
    n = len(rest)
    if '"' in rest:
        for _ in range(2):
            while pos < n and rest[pos] == " ":
                pos += 1
            if pos >= n:
                break
            if rest[pos] == '"':
                tok, pos = _read_quoted_git_token(rest, pos)
                tokens.append(unquote_git_path(tok))
            else:
                sp = rest.find(" ", pos)
                if sp == -1:
                    tokens.append(rest[pos:])
                    pos = n
                else:
                    tokens.append(rest[pos:sp])
                    pos = sp + 1
        if len(tokens) == 2:
            a_p = tokens[0][2:] if tokens[0].startswith("a/") else tokens[0]
            b_p = tokens[1][2:] if tokens[1].startswith("b/") else tokens[1]
            return a_p, b_p
    # Unquoted pair: handle identical spaced paths first (`a/<p> b/<p>`).
    if rest.startswith("a/"):
        body = rest[2:]
        if (len(body) - 3) > 0 and (len(body) - 3) % 2 == 0:
            half = (len(body) - 3) // 2
            if body[half : half + 3] == " b/" and body[:half] == body[half + 3 :]:
                return body[:half], body[:half]
        idx = body.find(" b/")
        if idx != -1:
            return body[:idx], body[idx + 3 :]
    parts = rest.split(" ", 1)
    if len(parts) == 2:
        a_p = parts[0][2:] if parts[0].startswith("a/") else parts[0]
        b_p = parts[1][2:] if parts[1].startswith("b/") else parts[1]
        return a_p, b_p
    return "", ""


def strip_sensitive_diff_sections(diff_text: str) -> str:
    """Replace tracked diff or snapshot sections matching sensitive filenames."""
    if not diff_text:
        return diff_text
    lines = diff_text.splitlines()
    sections: List[Tuple[str, Set[str], List[str]]] = []
    cur_kind = "preamble"
    cur_paths: Set[str] = set()
    cur_lines: List[str] = []
    in_git_header = False
    in_snapshot = False

    def _flush() -> None:
        if cur_lines:
            sections.append((cur_kind, set(cur_paths), list(cur_lines)))

    for ln in lines:
        if ln.startswith("# Untracked file: ") or ln.startswith("# File: "):
            _flush()
            pfx = "# Untracked file: " if ln.startswith("# Untracked file: ") else "# File: "
            p = ln[len(pfx):].strip()
            cur_kind = "snapshot"
            cur_paths = {p} if p else set()
            cur_lines = [ln]
            in_git_header = False
            in_snapshot = True
            continue
        if not in_snapshot and ln.startswith("diff --git "):
            _flush()
            a_p, b_p = parse_diff_git_header_paths(ln)
            cur_kind = "git"
            cur_paths = {p for p in (a_p, b_p) if p}
            cur_lines = [ln]
            in_git_header = True
            continue
        if cur_kind == "git" and in_git_header:
            if ln.startswith("--- "):
                p = parse_diff_header_path(ln, "a/")
                if p:
                    cur_paths.add(p)
            elif ln.startswith("+++ "):
                p = parse_diff_header_path(ln, "b/")
                if p:
                    cur_paths.add(p)
            elif ln.startswith("rename from "):
                p = parse_diff_header_path(ln, "")
                if p:
                    cur_paths.add(p)
            elif ln.startswith("rename to "):
                p = parse_diff_header_path(ln, "")
                if p:
                    cur_paths.add(p)
            elif ln.startswith("@@ "):
                in_git_header = False
        cur_lines.append(ln)
    _flush()

    out_lines: List[str] = []
    for kind, paths, body in sections:
        sensitive_hit = next((p for p in sorted(paths) if is_sensitive_filename(p)), None)
        if kind in ("git", "snapshot") and sensitive_hit is not None:
            label = "Sensitive file diff omitted" if kind == "git" else "Sensitive file omitted"
            out_lines.append(f"# {label}: {sensitive_hit}")
        else:
            out_lines.extend(body)
    return "\n".join(out_lines)


def _parse_diff_added_lines(diff_text: str) -> Tuple[Dict[str, Set[int]], Set[str], Dict[str, List[Tuple[int, str]]]]:
    """Extract added line numbers, brand-new/untracked files, and raw added lines per file."""
    added_lines: Dict[str, Set[int]] = {}
    new_files: Set[str] = set()
    added_content: Dict[str, List[Tuple[int, str]]] = {}
    current_file = ""
    in_untracked = False
    in_git_header = False
    new_lineno = 0
    saw_minus_dev_null = False

    for raw_line in diff_text.splitlines():
        if raw_line.startswith("# Untracked file: "):
            current_file = raw_line[len("# Untracked file: "):].strip()
            in_untracked = True
            in_git_header = False
            new_lineno = 0
            new_files.add(current_file)
            added_lines.setdefault(current_file, set())
            continue
        if raw_line.startswith("# File: "):
            current_file = raw_line[len("# File: "):].strip()
            in_untracked = True
            in_git_header = False
            new_lineno = 0
            new_files.add(current_file)
            added_lines.setdefault(current_file, set())
            continue
        if not in_untracked and raw_line.startswith("diff --git "):
            _, b_p = parse_diff_git_header_paths(raw_line)
            current_file = b_p
            in_git_header = True
            saw_minus_dev_null = False
            new_lineno = 0
            continue
        if in_git_header:
            if raw_line.startswith("--- "):
                saw_minus_dev_null = raw_line[4:].strip() == "/dev/null"
                continue
            if raw_line.startswith("+++ "):
                target = parse_diff_header_path(raw_line, "b/")
                current_file = target
                if current_file and saw_minus_dev_null:
                    new_files.add(current_file)
                continue
            if raw_line.startswith("rename to "):
                target = parse_diff_header_path(raw_line, "")
                if target:
                    current_file = target
                continue
            if raw_line.startswith("@@ "):
                in_git_header = False
                hm = _HUNK_HEADER_RE.match(raw_line)
                new_lineno = int(hm.group(1)) if hm else 0
                continue
            continue
        if not in_untracked and raw_line.startswith("@@ "):
            hm = _HUNK_HEADER_RE.match(raw_line)
            new_lineno = int(hm.group(1)) if hm else 0
            continue

        if not current_file:
            continue
        if in_untracked:
            new_lineno += 1
            added_lines.setdefault(current_file, set()).add(new_lineno)
            added_content.setdefault(current_file, []).append((new_lineno, raw_line))
        elif raw_line.startswith("+"):
            ln = new_lineno if new_lineno > 0 else 1
            added_lines.setdefault(current_file, set()).add(ln)
            added_content.setdefault(current_file, []).append((ln, raw_line[1:]))
            if new_lineno > 0:
                new_lineno += 1
        elif raw_line.startswith(" "):
            if new_lineno > 0:
                new_lineno += 1
    return added_lines, new_files, added_content


def _is_silent_except_handler(node: ast.ExceptHandler) -> bool:
    if node.type is not None:
        if isinstance(node.type, ast.Name) and node.type.id in ("Exception", "BaseException"):
            pass
        else:
            return False
    if len(node.body) != 1:
        return False
    stmt = node.body[0]
    if isinstance(stmt, (ast.Pass, ast.Continue)):
        return True
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and stmt.value.value is Ellipsis:
        return True
    if isinstance(stmt, ast.Return) and (
        stmt.value is None or (isinstance(stmt.value, ast.Constant) and stmt.value.value is None)
    ):
        return True
    return False


def _decorator_is_skip(dec: ast.expr) -> bool:
    target = dec.func if isinstance(dec, ast.Call) else dec
    parts: List[str] = []
    cur: ast.expr = target
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr.lower())
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id.lower())
    dotted = ".".join(reversed(parts))
    return any(
        dotted.endswith(sfx)
        for sfx in ("unittest.skip", "pytest.mark.skip", "pytest.mark.xfail", "mark.skip", "mark.xfail")
    )


def _scan_python_ast_and_comments(
    rel_path: str,
    source: str,
    tree: ast.AST,
    scoped_lines: Optional[Set[int]],
    is_new_file: bool,
) -> List[str]:
    """Use already-parsed AST for code red flags and tokenize strictly for COMMENT tokens."""
    hints: List[str] = []

    def _in_scope(lineno: int) -> bool:
        return is_new_file or scoped_lines is None or lineno in scoped_lines

    def _range_in_scope(start: int, end: int) -> bool:
        if is_new_file or scoped_lines is None:
            return True
        return any(ln in scoped_lines for ln in range(start, end + 1))

    is_test = _is_test_filename(rel_path)
    for node in ast.walk(tree):
        if len(hints) >= MAX_STATIC_HINTS:
            break
        if isinstance(node, ast.Raise) and node.exc is not None and _in_scope(getattr(node, "lineno", 0)):
            exc_name = ""
            if isinstance(node.exc, ast.Name):
                exc_name = node.exc.id
            elif isinstance(node.exc, ast.Call) and isinstance(node.exc.func, ast.Name):
                exc_name = node.exc.func.id
            if exc_name in ("NotImplementedError", "NotImplemented"):
                hints.append(f"stub_marker: `{rel_path}:{node.lineno}` raises `{exc_name}`")
        elif isinstance(node, ast.Call) and _in_scope(getattr(node, "lineno", 0)):
            fn = node.func
            if isinstance(fn, ast.Name) and fn.id == "breakpoint":
                hints.append(f"debug_leftover: `{rel_path}:{node.lineno}` calls `breakpoint()`")
            elif (
                isinstance(fn, ast.Attribute)
                and fn.attr == "set_trace"
                and isinstance(fn.value, ast.Name)
                and fn.value.id == "pdb"
            ):
                hints.append(f"debug_leftover: `{rel_path}:{node.lineno}` calls `pdb.set_trace()`")
        elif isinstance(node, ast.ExceptHandler) and _in_scope(getattr(node, "lineno", 0)):
            if _is_silent_except_handler(node):
                hints.append(f"silent_except: `{rel_path}:{node.lineno}` swallows exception silently")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            end_ln = getattr(node, "end_lineno", None) or node.lineno
            if is_test:
                for dec in node.decorator_list:
                    if _in_scope(getattr(dec, "lineno", 0)) and _decorator_is_skip(dec):
                        hints.append(f"skipped_test: `{rel_path}:{dec.lineno}` skips `{node.name}`")
                if node.name.startswith("test_") and _range_in_scope(node.lineno, end_ln):
                    if not _func_has_assertion(node):
                        hints.append(
                            f"suspicious_test: `{rel_path}:{node.lineno}` `{node.name}` has no assertion/expect/raises call"
                        )

    # COMMENT-only tokenize pass for unfinished-marker tags (zero false positives on strings/regexes).
    try:
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            if len(hints) >= MAX_STATIC_HINTS:
                break
            if tok.type == tokenize.COMMENT and _in_scope(tok.start[0]):
                if _COMMENT_TODO_RE.search(tok.string):
                    hints.append(f"stub_marker: `{rel_path}:{tok.start[0]}` `{tok.string.strip()[:100]}`")
    except (tokenize.TokenError, IndentationError):
        pass

    return hints


def run_static_and_hallucination_checks(
    repo_dir: Path,
    changed_files: Sequence[str],
    diff_text: str,
    *,
    run_syntax: bool = True,
    deadline: Optional[float] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any], List[str]]:
    """Run zero-side-effect syntax checks and AST/comment-scoped anti-hallucination scan."""
    t0 = time.monotonic()
    syntax_errors: List[str] = []
    checked_count = 0
    parsed_py_cache: Dict[str, Tuple[str, ast.AST]] = {}

    if not run_syntax:
        syntax_rec: Dict[str, Any] = {
            "name": "syntax",
            "kind": "syntax",
            "command": "in-memory ast/json/bash -n",
            "status": "SKIPPED",
            "exit_code": 0,
            "duration_seconds": 0.0,
            "summary": "reviewing historical revision while working tree differs",
            "details": "",
        }
    else:
        deadline_hit = False
        skipped_large: List[str] = []
        for rel in changed_files:
            if deadline is not None and time.monotonic() >= deadline:
                deadline_hit = True
                break
            fp = repo_dir / rel
            if not fp.is_file() or fp.is_symlink():
                continue
            suf = fp.suffix.lower()
            try:
                if suf in (".py", ".json", ".toml", ".yml", ".yaml"):
                    if fp.stat().st_size > MAX_STATIC_FILE_BYTES:
                        skipped_large.append(rel)
                        continue
                if suf == ".py":
                    checked_count += 1
                    src = fp.read_text(encoding="utf-8", errors="replace")
                    tree = ast.parse(src, filename=rel)
                    parsed_py_cache[rel] = (src, tree)
                elif suf == ".json":
                    checked_count += 1
                    raw = fp.read_text(encoding="utf-8", errors="replace")
                    json.loads(raw)
                elif suf in (".sh", ".bash"):
                    bash_bin = shutil.which("bash") or "/bin/bash"
                    if Path(bash_bin).is_file():
                        checked_count += 1
                        rem = 15 if deadline is None else max(1, min(15, int(deadline - time.monotonic())))
                        rc, _, err, timed_out, _ = _run_check_subprocess(
                            [bash_bin, "-n", str(fp)], cwd=repo_dir, timeout=rem
                        )
                        if timed_out:
                            syntax_errors.append(f"{rel}: bash -n timed out")
                            deadline_hit = True
                        elif rc != 0:
                            syntax_errors.append(f"{rel}: {err.strip() or f'bash -n exited {rc}'}")
                elif suf == ".toml":
                    try:
                        import tomllib  # type: ignore[import-not-found]
                    except ImportError:
                        continue
                    checked_count += 1
                    tomllib.loads(fp.read_text(encoding="utf-8", errors="replace"))
                elif suf in (".yml", ".yaml"):
                    try:
                        import yaml  # type: ignore[import-not-found]
                    except ImportError:
                        continue
                    checked_count += 1
                    list(yaml.safe_load_all(fp.read_text(encoding="utf-8", errors="replace")))
            except SyntaxError as exc:
                syntax_errors.append(f"{rel}:{exc.lineno or 1}: SyntaxError: {exc.msg}")
            except json.JSONDecodeError as exc:
                syntax_errors.append(f"{rel}:{exc.lineno}: JSONDecodeError: {exc.msg}")
            except Exception as exc:
                syntax_errors.append(f"{rel}: {type(exc).__name__}: {exc}")

        syntax_dur = round(time.monotonic() - t0, 2)
        large_note = (
            f"skipped {len(skipped_large)} large file(s) (>2 MB): " + ", ".join(skipped_large[:10])
            if skipped_large
            else ""
        )
        if deadline_hit and not syntax_errors:
            details_parts = [f"checks deadline reached after {checked_count} file(s)"]
            if large_note:
                details_parts.append(large_note)
            syntax_rec = {
                "name": "syntax",
                "kind": "syntax",
                "command": "in-memory ast/json/bash -n",
                "status": "TIMEOUT",
                "exit_code": -1,
                "duration_seconds": syntax_dur,
                "summary": f"syntax checks timed out after {checked_count} file(s)",
                "details": redact_secrets("\n".join(details_parts))[:MAX_CHECK_OUTPUT_CHARS],
            }
        elif syntax_errors:
            err_lines = list(syntax_errors)
            if large_note:
                err_lines.append(large_note)
            syntax_rec = {
                "name": "syntax",
                "kind": "syntax",
                "command": "in-memory ast/json/bash -n",
                "status": "FAIL",
                "exit_code": 1,
                "duration_seconds": syntax_dur,
                "summary": f"{len(syntax_errors)} syntax error(s) in {checked_count} file(s)",
                "details": redact_secrets("\n".join(err_lines))[:MAX_CHECK_OUTPUT_CHARS],
            }
        elif checked_count == 0 and skipped_large:
            syntax_rec = {
                "name": "syntax",
                "kind": "syntax",
                "command": "in-memory ast/json/bash -n",
                "status": "SKIPPED",
                "exit_code": 0,
                "duration_seconds": syntax_dur,
                "summary": f"skipped {len(skipped_large)} large file(s) (>2 MB)",
                "details": redact_secrets(large_note)[:MAX_CHECK_OUTPUT_CHARS],
            }
        elif checked_count == 0:
            syntax_rec = {
                "name": "syntax",
                "kind": "syntax",
                "command": "in-memory ast/json/bash -n",
                "status": "SKIPPED",
                "exit_code": 0,
                "duration_seconds": syntax_dur,
                "summary": "no checkable changed files",
                "details": "",
            }
        else:
            extra_sum = f" ({len(skipped_large)} large file(s) skipped)" if skipped_large else ""
            syntax_rec = {
                "name": "syntax",
                "kind": "syntax",
                "command": "in-memory ast/json/bash -n",
                "status": "PASS",
                "exit_code": 0,
                "duration_seconds": syntax_dur,
                "summary": f"{checked_count} file(s) parsed cleanly{extra_sum}",
                "details": redact_secrets(large_note)[:MAX_CHECK_OUTPUT_CHARS] if large_note else "",
            }

    t1 = time.monotonic()
    hints: List[str] = []
    added_lines, new_files, added_content = _parse_diff_added_lines(diff_text)

    # 1. Python files present in working tree: reuse AST + comment-only tokenize (zero string false positives).
    if run_syntax:
        for rel, (src, tree) in parsed_py_cache.items():
            if len(hints) >= MAX_STATIC_HINTS or (deadline is not None and time.monotonic() >= deadline):
                break
            if rel not in added_lines and rel not in new_files:
                continue
            for h in _scan_python_ast_and_comments(
                rel,
                src,
                tree,
                added_lines.get(rel),
                rel in new_files,
            ):
                if len(hints) >= MAX_STATIC_HINTS:
                    break
                hints.append(h)

    # 2. Non-Python files, conflict markers everywhere, and synthetic/historical diff files not parsed via AST.
    for rel, rows in added_content.items():
        if len(hints) >= MAX_STATIC_HINTS or (deadline is not None and time.monotonic() >= deadline):
            break
        is_parsed_py = rel in parsed_py_cache
        is_py = rel.lower().endswith(".py")
        prev_except: Optional[Tuple[int, str]] = None
        for ln, content in rows:
            if len(hints) >= MAX_STATIC_HINTS:
                break
            if _CONFLICT_MARKER_RE.match(content):
                hints.append(f"conflict_marker: `{rel}:{ln}` added `{content[:40].strip()}`")
            if is_parsed_py:
                continue
            if is_py:
                if _STUB_MARKER_RE.search(content):
                    hints.append(f"stub_marker: `{rel}:{ln}` added `{content.strip()[:100]}`")
                if _DEBUG_MARKER_RE.search(content):
                    hints.append(f"debug_leftover: `{rel}:{ln}` added `{content.strip()[:100]}`")
                if _is_test_filename(rel) and _SKIP_DECORATOR_RE.match(content):
                    hints.append(f"skipped_test: `{rel}:{ln}` added `{content.strip()[:100]}`")
                if prev_except is not None and content.strip():
                    ex_ln, ex_line = prev_except
                    if _SWALLOW_BODY_RE.match(content):
                        hints.append(
                            f"silent_except: `{rel}:{ex_ln}` added `{ex_line.strip()[:60]}` followed by `{content.strip()[:40]}`"
                        )
                    prev_except = None
                elif _BARE_EXCEPT_RE.match(content):
                    prev_except = (ln, content)
            else:
                if _COMMENT_TODO_RE.search(content) and re.search(r"(?://|#|/\*)", content):
                    hints.append(f"stub_marker: `{rel}:{ln}` added `{content.strip()[:100]}`")
                if _NONPY_DEBUG_RE.search(content):
                    hints.append(f"debug_leftover: `{rel}:{ln}` added `{content.strip()[:100]}`")

    hints = [redact_secrets(h) for h in hints[:MAX_STATIC_HINTS]]
    static_dur = round(time.monotonic() - t1, 2)
    static_rec: Dict[str, Any] = {
        "name": "static_red_flags",
        "kind": "static",
        "command": "AST + comment-scoped stub/except/debug/test scanner",
        "status": "WARN" if hints else "PASS",
        "exit_code": 0,
        "duration_seconds": static_dur,
        "summary": f"{len(hints)} hint(s)" if hints else "no red flags in added lines",
        "details": "\n".join(f"- {h}" for h in hints),
    }
    return syntax_rec, static_rec, hints


def parse_test_output(stdout: str, stderr: str, exit_code: int) -> Dict[str, Any]:
    """Extract counts, failure blocks, warnings, and anomalies across all test suites."""
    raw_combined = (stdout or "") + ("\n" + stderr if stderr else "")
    combined = _ANSI_ESCAPE_RE.sub("", raw_combined)
    counts: Dict[str, int] = {
        "passed": 0,
        "failed": 0,
        "errors": 0,
        "skipped": 0,
        "deselected": 0,
        "xfailed": 0,
        "xpassed": 0,
        "warnings": 0,
    }
    matched_frameworks: List[str] = []

    # 1. pytest: sum across ALL anchored summary lines (handles multi-suite wrappers).
    pytest_lines = [ln for ln in combined.splitlines() if _PYTEST_SUMMARY_LINE_RE.match(ln)]
    if pytest_lines:
        matched_frameworks.append("pytest")
        for pln in pytest_lines:
            for tok_val, tok_name in _PYTEST_COUNT_TOKEN_RE.findall(pln):
                n = int(tok_val)
                low = tok_name.lower()
                if low == "passed":
                    counts["passed"] += n
                elif low == "failed":
                    counts["failed"] += n
                elif low.startswith("error"):
                    counts["errors"] += n
                elif low == "skipped":
                    counts["skipped"] += n
                elif low == "deselected":
                    counts["deselected"] += n
                elif low == "xfailed":
                    counts["xfailed"] += n
                elif low == "xpassed":
                    counts["xpassed"] += n
                elif low.startswith("warning"):
                    counts["warnings"] += n
    elif _PYTEST_ZERO_LINE_RE.search(combined):
        matched_frameworks.append("pytest")

    # 2. unittest: inspect only the anchored OK/FAILED status line immediately after each `Ran N tests in ...`.
    ran_matches = list(_UNITTEST_RAN_RE.finditer(combined))
    if ran_matches:
        matched_frameworks.append("unittest")
        for idx, ran_m in enumerate(ran_matches):
            total_ran = int(ran_m.group(1))
            bound_end = ran_matches[idx + 1].start() if idx + 1 < len(ran_matches) else len(combined)
            non_empty_seen = 0
            u_failed = 0
            u_errors = 0
            u_skipped = 0
            for ln in combined[ran_m.end() : bound_end].splitlines():
                if not ln.strip():
                    continue
                non_empty_seen += 1
                sm = _UNITTEST_STATUS_LINE_RE.match(ln)
                if sm:
                    detail = sm.group(2) or ""
                    f_m = _UNITTEST_FAILED_RE.search(detail)
                    e_m = _UNITTEST_ERRORS_RE.search(detail)
                    s_m = _UNITTEST_SKIPPED_RE.search(detail)
                    u_failed = int(f_m.group(1)) if f_m else 0
                    u_errors = int(e_m.group(1)) if e_m else 0
                    u_skipped = int(s_m.group(1)) if s_m else 0
                    if sm.group(1) == "FAILED" and u_failed == 0 and u_errors == 0:
                        u_failed = 1
                    break
                if non_empty_seen >= 5:
                    break
            counts["failed"] += u_failed
            counts["errors"] += u_errors
            counts["skipped"] += u_skipped
            counts["passed"] += max(0, total_ran - u_failed - u_errors - u_skipped)

    # 3. Go test output.
    go_p = len(_GO_PASS_RE.findall(combined))
    go_f = len(_GO_FAIL_RE.findall(combined))
    go_s = len(_GO_SKIP_RE.findall(combined))
    if go_p or go_f or go_s:
        matched_frameworks.append("go")
        counts["passed"] += go_p
        counts["failed"] += go_f
        counts["skipped"] += go_s

    # 4. Cargo test output.
    cargo_matches = _CARGO_RESULT_RE.findall(combined)
    if cargo_matches:
        matched_frameworks.append("cargo")
        counts["passed"] += sum(int(m[0]) for m in cargo_matches)
        counts["failed"] += sum(int(m[1]) for m in cargo_matches)
        counts["skipped"] += sum(int(m[2]) for m in cargo_matches)

    # 5. Jest output (sum across all `Tests:` summary lines).
    jest_lines = _JEST_TESTS_LINE_RE.findall(combined)
    jest_matched = False
    for jln in jest_lines:
        jp = _JEST_PASS_RE.search(jln)
        jf = _JEST_FAIL_RE.search(jln)
        js = _JEST_SKIP_RE.search(jln)
        if jp or jf or js:
            jest_matched = True
            counts["passed"] += int(jp.group(1)) if jp else 0
            counts["failed"] += int(jf.group(1)) if jf else 0
            counts["skipped"] += int(js.group(1)) if js else 0
    if jest_matched:
        matched_frameworks.append("jest")

    if not matched_frameworks:
        framework = "generic"
    elif len(matched_frameworks) == 1:
        framework = matched_frameworks[0]
    else:
        framework = "mixed"

    anomalies: List[str] = []
    executed = (
        counts["passed"]
        + counts["failed"]
        + counts["errors"]
        + counts["xfailed"]
        + counts["xpassed"]
    )
    total_seen = executed + counts["skipped"]
    zero_executed = framework != "generic" and executed == 0
    if zero_executed:
        if total_seen == 0:
            anomalies.append("0 tests ran")
        else:
            anomalies.append("all tests skipped (0 executed)")
    elif total_seen > 0 and counts["skipped"] * 10 > total_seen * 3:
        anomalies.append(f"high skip ratio ({counts['skipped']}/{total_seen} skipped)")
    if exit_code == 0 and stderr and re.search(r"\b(?:Traceback|ERROR|FATAL)\b", stderr):
        anomalies.append("stderr contains Traceback/ERROR despite exit_code=0")

    # Collect failure/warning excerpts (tail + lines around failures/tracebacks).
    lines = combined.splitlines()
    keep_idxs: Set[int] = set()
    for i, ln in enumerate(lines):
        if re.search(
            r"(?:^FAILED\s|^ERROR:\s|^FAIL:\s|^---\s+FAIL:|Traceback \(most recent|AssertionError|warnings summary|"
            r"\[(?:GATE|VERIFY)[:\s](?:FAIL|ERROR|COULD_NOT_RUN)|^VERIFY_FAIL:)",
            ln,
        ):
            for j in range(max(0, i - 1), min(len(lines), i + 10)):
                keep_idxs.add(j)
    for j in range(max(0, len(lines) - 20), len(lines)):
        keep_idxs.add(j)

    excerpt = "\n".join(lines[i] for i in sorted(keep_idxs))
    excerpt = redact_secrets(excerpt)
    excerpt, _ = _truncate_utf8(excerpt, MAX_CHECK_OUTPUT_CHARS)

    parts = []
    if total_seen > 0:
        summary_bits = (
            f"passed={counts['passed']}, failed={counts['failed']}, "
            f"errors={counts['errors']}, skipped={counts['skipped']}"
        )
        if counts["xfailed"] or counts["xpassed"]:
            summary_bits += f", xfailed={counts['xfailed']}, xpassed={counts['xpassed']}"
        parts.append(summary_bits)
        if counts["warnings"]:
            parts.append(f"warnings={counts['warnings']}")
    else:
        parts.append(f"exit={exit_code}")
    if anomalies:
        parts.append("anomalies: " + "; ".join(anomalies))

    return {
        "framework": framework,
        "counts": counts,
        "executed": executed,
        "zero_executed": zero_executed,
        "anomalies": anomalies,
        "summary": ", ".join(parts),
        "excerpt": excerpt,
    }


def _collapse_consecutive_repeats(lines: Sequence[str]) -> List[str]:
    out: List[str] = []
    prev: Optional[str] = None
    count = 0
    for ln in lines:
        if ln == prev:
            count += 1
        else:
            if prev is not None:
                out.append(prev if count == 1 else f"{prev} [repeated {count}x]")
            prev = ln
            count = 1
    if prev is not None:
        out.append(prev if count == 1 else f"{prev} [repeated {count}x]")
    return out


def _read_bounded_tail_text(fp: Path, max_bytes: int = MAX_LOG_READ_BYTES) -> str:
    size = fp.stat().st_size
    with fp.open("rb") as f:
        if size > max_bytes:
            f.seek(size - max_bytes)
            raw = f.read(max_bytes)
            # Drop partial first line after seek.
            nl = raw.find(b"\n")
            if nl != -1:
                raw = raw[nl + 1:]
        else:
            raw = f.read()
    return raw.decode("utf-8", errors="replace")


def slice_log_evidence(
    log_paths: Sequence[Path],
    repo_dir: Optional[Path] = None,
    max_bytes: int = MAX_LOG_BYTES,
    *,
    include_lastfailed: bool = True,
    deadline: Optional[float] = None,
) -> Dict[str, Any]:
    """Slice high-signal error/warn windows + tail from log files with bounded reads & pre-slice redaction."""
    candidates: List[Tuple[str, Path]] = []
    seen_real: Set[str] = set()

    for lp in log_paths:
        p = Path(lp).expanduser().resolve()
        key = str(p)
        if key not in seen_real:
            seen_real.add(key)
            candidates.append((str(lp), p))

    if include_lastfailed and repo_dir is not None:
        lastfailed = repo_dir / ".pytest_cache" / "v" / "cache" / "lastfailed"
        try:
            st = os.lstat(str(lastfailed))
            if (
                not os.path.islink(str(lastfailed))
                and os.path.isfile(str(lastfailed))
                and (time.time() - st.st_mtime) <= LASTFAILED_MAX_AGE_SECONDS
            ):
                key = str(lastfailed.resolve())
                if key not in seen_real:
                    seen_real.add(key)
                    candidates.append((".pytest_cache/v/cache/lastfailed", lastfailed))
        except OSError:
            pass

    if not candidates:
        return {"files": [], "markdown": "", "signal_count": 0}

    sections: List[str] = []
    processed: List[Dict[str, Any]] = []
    total_signals = 0
    per_file_cap = max(2048, max_bytes // max(1, len(candidates)))

    for label, fp in candidates:
        if deadline is not None and time.monotonic() >= deadline:
            processed.append({"path": label, "status": "skipped (deadline)", "signals": 0})
            continue
        if not fp.is_file():
            processed.append({"path": label, "status": "missing", "signals": 0})
            sections.append(f"### Log: `{redact_secrets(label)}` (missing)")
            continue
        try:
            raw = redact_secrets(_read_bounded_tail_text(fp, MAX_LOG_READ_BYTES))
        except OSError as exc:
            processed.append({"path": label, "status": f"error: {exc}", "signals": 0})
            continue
        collapsed = _collapse_consecutive_repeats(raw.splitlines())
        keep: Set[int] = set()
        sig_count = 0
        for i, ln in enumerate(collapsed):
            if _LOG_SIGNAL_RE.search(ln):
                sig_count += 1
                for j in range(max(0, i - 3), min(len(collapsed), i + 4)):
                    keep.add(j)
        for j in range(max(0, len(collapsed) - MAX_LOG_TAIL_LINES), len(collapsed)):
            keep.add(j)
        total_signals += sig_count

        excerpt_lines: List[str] = []
        last_idx: Optional[int] = None
        for idx in sorted(keep):
            if last_idx is not None and idx > last_idx + 1:
                excerpt_lines.append("...")
            excerpt_lines.append(collapsed[idx])
            last_idx = idx
        body, f_trunc = _truncate_utf8("\n".join(excerpt_lines), per_file_cap)
        if f_trunc:
            body += "\n[TRUNCATED]"
        processed.append({"path": label, "status": "ok", "signals": sig_count})
        sections.append(
            f"### Log: `{redact_secrets(label)}` (lines={len(collapsed)}, signal_lines={sig_count})\n```\n{body}\n```"
        )

    md, truncated = _truncate_utf8("\n\n".join(sections), max_bytes)
    if truncated:
        md += "\n\n[LOG EVIDENCE TRUNCATED]"
    return {"files": processed, "markdown": md, "signal_count": total_signals}


def _existing_changed(repo_dir: Path, changed_files: Sequence[str], suffixes: Tuple[str, ...]) -> List[str]:
    out: List[str] = []
    for rel in changed_files:
        if any(rel.lower().endswith(s) for s in suffixes) and (repo_dir / rel).is_file():
            out.append(rel)
    return out


def _has_mypy_config(repo_dir: Path) -> bool:
    if (repo_dir / "mypy.ini").is_file() or (repo_dir / ".mypy.ini").is_file():
        return True
    pyproj = repo_dir / "pyproject.toml"
    if pyproj.is_file():
        try:
            return "[tool.mypy]" in pyproj.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False
    return False


def _make_cmd_record(
    name: str,
    kind: str,
    display_cmd: str,
    rc: int,
    stdout: str,
    stderr: str,
    timed_out: bool,
    dur: float,
) -> Dict[str, Any]:
    if timed_out:
        status = "TIMEOUT"
        summary = f"timed out after {dur}s"
    elif rc == 0:
        status = "PASS"
        summary = "ok"
    elif rc == -2:
        status = "ERROR"
        summary = stderr.strip()[:120] or "failed to execute"
    else:
        status = "FAIL"
        summary = f"exited {rc}"

    raw_out = "\n".join(p for p in (stdout.strip(), stderr.strip()) if p)
    details = redact_secrets(raw_out)
    details, _ = _truncate_utf8(details, MAX_CHECK_OUTPUT_CHARS)
    return {
        "name": name,
        "kind": kind,
        "command": redact_secrets(display_cmd),
        "status": status,
        "exit_code": rc,
        "duration_seconds": dur,
        "summary": summary,
        "details": details,
    }


def detect_and_run_linters(
    repo_dir: Path,
    changed_files: Sequence[str],
    run_dir: Path,
    *,
    lint_cmd: str = "",
    lint_timeout: int = DEFAULT_LINT_TIMEOUT,
    deadline: Optional[float] = None,
    skip_repo_check: bool = False,
) -> List[Dict[str, Any]]:
    """Run strictly non-mutating check-only linters and typecheckers."""
    records: List[Dict[str, Any]] = []

    def _eff_timeout(cap: int) -> int:
        if deadline is None:
            return cap
        return max(0, min(cap, int(deadline - time.monotonic())))

    if lint_cmd.strip():
        t = _eff_timeout(lint_timeout)
        if t <= 0:
            return records
        rc, out, err, to, dur = _run_check_subprocess([], repo_dir, t, shell_cmd=lint_cmd.strip())
        records.append(_make_cmd_record("custom_lint", "lint", lint_cmd.strip(), rc, out, err, to, dur))
        return records

    # 1. ./bin/repo-check
    repo_check = repo_dir / "bin" / "repo-check"
    if not skip_repo_check and repo_check.is_file() and os.access(str(repo_check), os.X_OK):
        t = _eff_timeout(90)
        if t > 0:
            rc, out, err, to, dur = _run_check_subprocess([str(repo_check)], repo_dir, t)
            records.append(_make_cmd_record("repo-check", "repo_check", "./bin/repo-check", rc, out, err, to, dur))

    # 2. Python: ruff / flake8 + optional mypy
    py_files = _existing_changed(repo_dir, changed_files, (".py",))
    if py_files:
        ruff = _find_tool(repo_dir, "ruff")
        flake8 = _find_tool(repo_dir, "flake8")
        if ruff:
            t = _eff_timeout(lint_timeout)
            if t > 0:
                cmd = [ruff, "check", "--no-cache", "--output-format=concise", "--", *py_files]
                rc, out, err, to, dur = _run_check_subprocess(cmd, repo_dir, t)
                records.append(_make_cmd_record("ruff", "lint", f"ruff check ({len(py_files)} py)", rc, out, err, to, dur))
        elif flake8:
            t = _eff_timeout(lint_timeout)
            if t > 0:
                cmd = [flake8, "--", *py_files]
                rc, out, err, to, dur = _run_check_subprocess(cmd, repo_dir, t)
                records.append(_make_cmd_record("flake8", "lint", f"flake8 ({len(py_files)} py)", rc, out, err, to, dur))

        if _has_mypy_config(repo_dir):
            mypy = _find_tool(repo_dir, "mypy")
            if mypy:
                t = _eff_timeout(lint_timeout)
                if t > 0:
                    cache_dir = run_dir / "mypy_cache"
                    cmd = [mypy, "--cache-dir", str(cache_dir), "--", *py_files]
                    rc, out, err, to, dur = _run_check_subprocess(cmd, repo_dir, t)
                    records.append(_make_cmd_record("mypy", "typecheck", f"mypy ({len(py_files)} py)", rc, out, err, to, dur))

    # 3. Shell: shellcheck
    sh_files = _existing_changed(repo_dir, changed_files, (".sh", ".bash"))
    if sh_files:
        sc = _find_tool(repo_dir, "shellcheck")
        if sc:
            t = _eff_timeout(lint_timeout)
            if t > 0:
                cmd = [sc, "-S", "warning", "--", *sh_files]
                rc, out, err, to, dur = _run_check_subprocess(cmd, repo_dir, t)
                records.append(_make_cmd_record("shellcheck", "lint", f"shellcheck ({len(sh_files)} sh)", rc, out, err, to, dur))

    # 4. JS/TS: local node_modules/.bin only (never npx network install)
    jsts_files = _existing_changed(repo_dir, changed_files, (".js", ".jsx", ".ts", ".tsx"))
    if jsts_files:
        local_eslint = repo_dir / "node_modules" / ".bin" / "eslint"
        if local_eslint.is_file() and os.access(str(local_eslint), os.X_OK):
            t = _eff_timeout(lint_timeout)
            if t > 0:
                cmd = [str(local_eslint), "--", *jsts_files]
                rc, out, err, to, dur = _run_check_subprocess(cmd, repo_dir, t)
                records.append(_make_cmd_record("eslint", "lint", f"eslint ({len(jsts_files)} js/ts)", rc, out, err, to, dur))
        local_tsc = repo_dir / "node_modules" / ".bin" / "tsc"
        if (
            (repo_dir / "tsconfig.json").is_file()
            and local_tsc.is_file()
            and os.access(str(local_tsc), os.X_OK)
        ):
            t = _eff_timeout(lint_timeout)
            if t > 0:
                cmd = [str(local_tsc), "--noEmit"]
                rc, out, err, to, dur = _run_check_subprocess(cmd, repo_dir, t)
                records.append(_make_cmd_record("tsc", "typecheck", "tsc --noEmit", rc, out, err, to, dur))

    # 5. Go
    go_files = _existing_changed(repo_dir, changed_files, (".go",))
    if go_files and (repo_dir / "go.mod").is_file():
        go_bin = _find_tool(repo_dir, "go")
        if go_bin:
            t = _eff_timeout(lint_timeout)
            if t > 0:
                rc, out, err, to, dur = _run_check_subprocess([go_bin, "vet", "./..."], repo_dir, t)
                records.append(_make_cmd_record("go_vet", "lint", "go vet ./...", rc, out, err, to, dur))

    # 6. Rust (read-only: --locked only when Cargo.lock exists, isolated CARGO_TARGET_DIR)
    rs_files = _existing_changed(repo_dir, changed_files, (".rs",))
    if rs_files and (repo_dir / "Cargo.toml").is_file():
        if not (repo_dir / "Cargo.lock").is_file():
            records.append({
                "name": "cargo_check",
                "kind": "typecheck",
                "command": "cargo check --locked",
                "status": "SKIPPED",
                "exit_code": 0,
                "duration_seconds": 0.0,
                "summary": "Cargo.lock absent (read-only mode)",
                "details": "",
            })
        else:
            cargo_bin = _find_tool(repo_dir, "cargo")
            if cargo_bin:
                t = _eff_timeout(lint_timeout)
                if t > 0:
                    target_dir = run_dir / "cargo_target"
                    rc, out, err, to, dur = _run_check_subprocess(
                        [cargo_bin, "check", "--locked", "--message-format=short"],
                        repo_dir,
                        t,
                        env_extra={"CARGO_TARGET_DIR": str(target_dir)},
                    )
                    records.append(_make_cmd_record("cargo_check", "typecheck", "cargo check --locked", rc, out, err, to, dur))

    return records


def _find_python_test_files(
    repo_dir: Path,
    max_hits: int = 5,
    *,
    deadline: Optional[float] = None,
) -> List[Path]:
    hits: List[Path] = []
    for root, dirs, files in os.walk(str(repo_dir)):
        if deadline is not None and time.monotonic() >= deadline:
            break
        dirs[:] = sorted(d for d in dirs if d not in SKIP_WALK_DIRS)
        for fname in sorted(files):
            if (fname.startswith("test_") and fname.endswith(".py")) or fname.endswith("_test.py"):
                hits.append(Path(root) / fname)
                if len(hits) >= max_hits:
                    return hits
    return hits


def _has_file_with_suffix(
    repo_dir: Path,
    suffix: str,
    *,
    deadline: Optional[float] = None,
) -> bool:
    for _, dirs, files in os.walk(str(repo_dir)):
        if deadline is not None and time.monotonic() >= deadline:
            return False
        dirs[:] = sorted(d for d in dirs if d not in SKIP_WALK_DIRS)
        for fname in files:
            if fname.endswith(suffix):
                return True
    return False


def _has_pytest_signals(repo_dir: Path, *, deadline: Optional[float] = None) -> bool:
    if (repo_dir / "pytest.ini").is_file() or (repo_dir / "conftest.py").is_file():
        return True
    pyproj = repo_dir / "pyproject.toml"
    if pyproj.is_file():
        try:
            if "[tool.pytest" in pyproj.read_text(encoding="utf-8", errors="replace"):
                return True
        except OSError:
            pass
    return bool(_find_python_test_files(repo_dir, max_hits=1, deadline=deadline))


def _is_unittest_discoverable_from(test_file: Path, start_dir: Path) -> bool:
    try:
        rel = test_file.parent.relative_to(start_dir)
    except ValueError:
        return False
    cur = start_dir
    for part in rel.parts:
        cur = cur / part
        if not (cur / "__init__.py").is_file():
            return False
    return True


def _find_unittest_candidates(
    repo_dir: Path,
    *,
    deadline: Optional[float] = None,
    max_candidates: int = 3,
) -> List[Path]:
    """Return ordered dirs from which `unittest discover -p test_*.py` can actually find tests."""
    test_files: List[Path] = []
    for root, dirs, files in os.walk(str(repo_dir)):
        if deadline is not None and time.monotonic() >= deadline:
            break
        dirs[:] = sorted(d for d in dirs if d not in SKIP_WALK_DIRS)
        for fname in sorted(files):
            if fname.startswith("test_") and fname.endswith(".py"):
                test_files.append(Path(root) / fname)

    if not test_files:
        return []

    candidates: List[Path] = []
    seen: Set[Path] = set()
    for root in (repo_dir / "tests", repo_dir / "scripts", repo_dir):
        if root.is_dir() and any(_is_unittest_discoverable_from(tf, root) for tf in test_files):
            if root not in seen:
                candidates.append(root)
                seen.add(root)
                if len(candidates) >= max_candidates:
                    return candidates

    for tf in test_files:
        if any(_is_unittest_discoverable_from(tf, c) for c in candidates):
            continue
        parent = tf.parent
        if parent not in seen:
            candidates.append(parent)
            seen.add(parent)
            if len(candidates) >= max_candidates:
                return candidates
    return candidates


def _find_unittest_dir(repo_dir: Path, *, deadline: Optional[float] = None) -> Optional[Path]:
    cands = _find_unittest_candidates(repo_dir, deadline=deadline, max_candidates=1)
    return cands[0] if cands else None


def _has_real_npm_test(repo_dir: Path) -> bool:
    pkg = repo_dir / "package.json"
    if not pkg.is_file() or not (repo_dir / "node_modules").is_dir():
        return False
    try:
        data = json.loads(pkg.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return False
    scripts = data.get("scripts") if isinstance(data, dict) else None
    t_cmd = scripts.get("test") if isinstance(scripts, dict) else None
    if not isinstance(t_cmd, str) or not t_cmd.strip():
        return False
    if "no test specified" in t_cmd.lower():
        return False
    return True


def detect_and_run_tests(
    repo_dir: Path,
    run_dir: Path,
    *,
    test_cmd: str = "",
    test_timeout: int = DEFAULT_TEST_TIMEOUT,
    deadline: Optional[float] = None,
    skip_verify_gate: bool = False,
) -> Dict[str, Any]:
    """Run explicit, canonical repo verify-gate, or auto-detected safe local unit tests."""
    def _remaining_timeout() -> int:
        return test_timeout if deadline is None else max(0, min(test_timeout, int(deadline - time.monotonic())))

    def _budget_exhausted_rec() -> Dict[str, Any]:
        return {
            "name": "tests",
            "kind": "tests",
            "command": "(skipped: checks budget exhausted)",
            "status": "SKIPPED",
            "exit_code": 0,
            "duration_seconds": 0.0,
            "summary": "checks budget exhausted",
            "details": "",
            "parsed": None,
        }

    eff_t = _remaining_timeout()
    if eff_t <= 0:
        return _budget_exhausted_rec()

    def _reconcile_test_record(rec: Dict[str, Any], parsed: Dict[str, Any], rc: int, timed_out: bool) -> Dict[str, Any]:
        if not timed_out and rc >= 0:
            rec["summary"] = parsed["summary"]
            rec["details"] = parsed["excerpt"]
            if rc == 0 and (parsed["counts"]["failed"] > 0 or parsed["counts"]["errors"] > 0):
                rec["status"] = "FAIL"
                rec["summary"] = "exit=0 contradicted by parsed failures: " + parsed["summary"]
            elif rc == 0 and parsed["anomalies"]:
                rec["status"] = "WARN"
            rec["zero_executed"] = bool(parsed.get("zero_executed"))
        rec["parsed"] = parsed
        return rec

    if test_cmd.strip():
        rc, out, err, to, dur = _run_check_subprocess([], repo_dir, eff_t, shell_cmd=test_cmd.strip())
        parsed = parse_test_output(out, err, rc)
        rec = _make_cmd_record("custom_tests", "tests", test_cmd.strip(), rc, out, err, to, dur)
        return _reconcile_test_record(rec, parsed, rc, to)

    # Prefer canonical repo verification gate (./scripts/verify.sh or ./bin/verify) when present.
    verify_gate = None if skip_verify_gate else _find_verify_gate(repo_dir)
    if verify_gate is not None:
        rel_gate = verify_gate.relative_to(repo_dir).as_posix()
        display = f"./{rel_gate}"
        rc, out, err, to, dur = _run_check_subprocess([str(verify_gate)], repo_dir, eff_t)
        parsed = parse_test_output(out, err, rc)
        rec = _make_cmd_record("verify", "tests", display, rc, out, err, to, dur)
        rec = _reconcile_test_record(rec, parsed, rc, to)
        if rec["status"] == "PASS" and parsed["framework"] == "generic" and not parsed["anomalies"]:
            clean_out = _ANSI_ESCAPE_RE.sub("", out or "")
            non_empty = [ln.strip() for ln in clean_out.splitlines() if ln.strip()]
            if non_empty:
                hint_line = redact_secrets(non_empty[-1]).replace("|", "/")[:140]
                rec["summary"] = f"exit=0 ({hint_line})"
        return rec

    # Auto-detect safe local unit test suite.
    env_extra: Optional[Dict[str, str]] = None
    pytest_bin = _find_tool(repo_dir, "pytest")
    if pytest_bin and _has_pytest_signals(repo_dir, deadline=deadline):
        cache_dir = run_dir / "pytest_cache"
        cmd = [pytest_bin, "--tb=short", "-ra", "-o", f"cache_dir={cache_dir}"]
        display = "pytest --tb=short -ra"
        name = "pytest"
    else:
        ut_cands = _find_unittest_candidates(repo_dir, deadline=deadline, max_candidates=3)
        if ut_cands:
            repo_py = _find_repo_python(repo_dir)
            last_rec: Optional[Dict[str, Any]] = None
            first_skipped_rec: Optional[Dict[str, Any]] = None
            for idx, ut_dir in enumerate(ut_cands):
                eff_t = _remaining_timeout()
                if eff_t <= 0 or (idx > 0 and eff_t < 5):
                    break
                rel = "." if ut_dir == repo_dir else str(ut_dir.relative_to(repo_dir))
                cmd = [repo_py, "-m", "unittest", "discover", "-s", rel, "-p", "test_*.py", "-v"]
                display = f"python3 -m unittest discover -s {rel} -p test_*.py"
                rc, out, err, to, dur = _run_check_subprocess(cmd, repo_dir, eff_t)
                parsed = parse_test_output(out, err, rc)
                rec = _make_cmd_record("unittest", "tests", display, rc, out, err, to, dur)
                rec = _reconcile_test_record(rec, parsed, rc, to)
                last_rec = rec
                if (
                    rc in (0, 5)
                    and parsed.get("zero_executed")
                    and parsed.get("counts", {}).get("failed", 0) == 0
                    and parsed.get("counts", {}).get("errors", 0) == 0
                ):
                    if rc == 0 and first_skipped_rec is None and (parsed.get("counts", {}).get("skipped", 0) > 0):
                        first_skipped_rec = rec
                    continue
                return rec
            if first_skipped_rec is not None:
                return first_skipped_rec
            if last_rec is not None:
                return last_rec
            return _budget_exhausted_rec()
        elif (repo_dir / "go.mod").is_file() and _has_file_with_suffix(repo_dir, "_test.go", deadline=deadline) and _find_tool(repo_dir, "go"):
            cmd = [str(_find_tool(repo_dir, "go")), "test", "./..."]
            display = "go test ./..."
            name = "go_test"
        elif (repo_dir / "Cargo.toml").is_file() and _find_tool(repo_dir, "cargo"):
            if not (repo_dir / "Cargo.lock").is_file():
                return {
                    "name": "cargo_test",
                    "kind": "tests",
                    "command": "cargo test --locked",
                    "status": "SKIPPED",
                    "exit_code": 0,
                    "duration_seconds": 0.0,
                    "summary": "Cargo.lock absent (read-only mode)",
                    "details": "",
                    "parsed": None,
                }
            cmd = [str(_find_tool(repo_dir, "cargo")), "test", "--locked"]
            display = "cargo test --locked"
            name = "cargo_test"
            env_extra = {"CARGO_TARGET_DIR": str(run_dir / "cargo_target")}
        elif _has_real_npm_test(repo_dir) and _find_tool(repo_dir, "npm"):
            cmd = [str(_find_tool(repo_dir, "npm")), "test"]
            display = "npm test"
            name = "npm_test"
        else:
            return {
                "name": "tests",
                "kind": "tests",
                "command": "auto-detect",
                "status": "SKIPPED",
                "exit_code": 0,
                "duration_seconds": 0.0,
                "summary": "no safe local unit test suite detected",
                "details": "",
                "parsed": None,
            }

    eff_t = _remaining_timeout()
    if eff_t <= 0:
        return _budget_exhausted_rec()
    rc, out, err, to, dur = _run_check_subprocess(cmd, repo_dir, eff_t, env_extra=env_extra)
    parsed = parse_test_output(out, err, rc)
    rec = _make_cmd_record(name, "tests", display, rc, out, err, to, dur)
    return _reconcile_test_record(rec, parsed, rc, to)


def collect_final_review_evidence(
    repo_dir: Path,
    changed_files: Sequence[str],
    diff_text: str,
    run_dir: Path,
    *,
    log_files: Optional[Sequence[Path]] = None,
    test_cmd: str = "",
    lint_cmd: str = "",
    no_tests: bool = False,
    no_checks: bool = False,
    skip_repo_check: bool = False,
    is_nongit: bool = False,
    working_tree_matches_scope: bool = True,
    checks_timeout: int = DEFAULT_CHECKS_TIMEOUT,
) -> Dict[str, Any]:
    """Orchestrate all non-mutating verification checks and return evidence bundle."""
    deadline = time.monotonic() + max(1, checks_timeout)
    checks: List[Dict[str, Any]] = []

    syntax_rec, static_rec, static_hints = run_static_and_hallucination_checks(
        repo_dir,
        changed_files,
        diff_text,
        run_syntax=working_tree_matches_scope,
        deadline=deadline,
    )
    checks.append(syntax_rec)
    checks.append(static_rec)

    tests_ran = False
    if not working_tree_matches_scope:
        checks.append({
            "name": "working_tree_checks",
            "kind": "meta",
            "command": "skipped",
            "status": "SKIPPED",
            "exit_code": 0,
            "duration_seconds": 0.0,
            "summary": "reviewing historical revision while working tree differs",
            "details": "",
        })
    elif not no_checks:
        if is_nongit:
            # In non-git dirs, only run executable commands when explicitly passed by the caller.
            if lint_cmd.strip():
                checks.extend(
                    detect_and_run_linters(
                        repo_dir,
                        changed_files,
                        run_dir,
                        lint_cmd=lint_cmd,
                        deadline=deadline,
                        skip_repo_check=True,
                    )
                )
            if not no_tests and test_cmd.strip():
                t_rec = detect_and_run_tests(
                    repo_dir,
                    run_dir,
                    test_cmd=test_cmd,
                    deadline=deadline,
                )
                checks.append(t_rec)
                tests_ran = t_rec["status"] != "SKIPPED"
            elif not no_tests:
                checks.append({
                    "name": "tests",
                    "kind": "tests",
                    "command": "skipped (non-git)",
                    "status": "SKIPPED",
                    "exit_code": 0,
                    "duration_seconds": 0.0,
                    "summary": "non-git directory defaults to static/syntax/logs; pass --test-cmd to run tests",
                    "details": "",
                    "parsed": None,
                })
        else:
            use_verify_gate = (
                not no_tests
                and not skip_repo_check
                and not test_cmd.strip()
                and _find_verify_gate(repo_dir) is not None
            )
            checks.extend(
                detect_and_run_linters(
                    repo_dir,
                    changed_files,
                    run_dir,
                    lint_cmd=lint_cmd,
                    deadline=deadline,
                    skip_repo_check=bool(skip_repo_check or no_tests or use_verify_gate),
                )
            )
            if not no_tests:
                t_rec = detect_and_run_tests(
                    repo_dir,
                    run_dir,
                    test_cmd=test_cmd,
                    deadline=deadline,
                    skip_verify_gate=bool(skip_repo_check),
                )
                checks.append(t_rec)
                tests_ran = t_rec["status"] != "SKIPPED"

    log_info = slice_log_evidence(
        log_paths=list(log_files or []),
        repo_dir=repo_dir,
        max_bytes=MAX_LOG_BYTES,
        include_lastfailed=(not tests_ran),
        deadline=time.monotonic() + LOG_SLICE_TIMEOUT_SECONDS,
    )

    hard_failures = [
        c["name"]
        for c in checks
        if c["kind"] in ("syntax", "repo_check", "tests")
        and c["status"] in ("FAIL", "TIMEOUT", "ERROR")
    ]
    soft_failures = [
        c["name"]
        for c in checks
        if (
            c["kind"] in ("lint", "typecheck")
            and c["status"] in ("FAIL", "TIMEOUT", "ERROR")
        )
        or (
            c["kind"] == "tests"
            and c["status"] == "WARN"
            and bool(c.get("zero_executed"))
        )
    ]

    md_lines: List[str] = [
        "## Verification Summary Table",
        "",
        "| Check | Kind | Status | Duration (s) | Summary |",
        "| --- | --- | --- | ---: | --- |",
    ]
    for c in checks:
        safe_sum = str(c["summary"]).replace("|", "\\|").replace("\n", " ")
        md_lines.append(
            f"| `{c['name']}` | `{c['kind']}` | `{c['status']}` | {c['duration_seconds']} | {safe_sum} |"
        )
    md_lines.append("")

    for c in checks:
        if c["details"] and c["status"] in ("FAIL", "TIMEOUT", "ERROR", "WARN"):
            md_lines.append(f"### Check Details: `{c['name']}` (`{c['status']}`)")
            md_lines.append(f"Command: `{c['command']}`")
            md_lines.append("```")
            md_lines.append(c["details"])
            md_lines.append("```")
            md_lines.append("")

    if log_info["markdown"]:
        md_lines.append("## Log Evidence")
        md_lines.append("")
        md_lines.append(log_info["markdown"])
        md_lines.append("")

    evidence_md, truncated = _truncate_utf8("\n".join(md_lines), MAX_EVIDENCE_BYTES)
    if truncated:
        evidence_md += "\n\n[EVIDENCE TRUNCATED]"

    return {
        "checks": checks,
        "static_hints": static_hints,
        "logs": log_info["files"],
        "log_signal_count": log_info["signal_count"],
        "hard_failures": hard_failures,
        "soft_failures": soft_failures,
        "evidence_markdown": evidence_md,
    }
