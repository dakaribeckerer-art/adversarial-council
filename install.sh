#!/usr/bin/env bash
set -euo pipefail

REPO_URL="${ADVERSARIAL_COUNCIL_REPO_URL:-https://github.com/dakaribeckerer-art/adversarial-council.git}"
DEFAULT_TARGET="$HOME/.gemini/config/plugins/adversarial-council"
CACHE_DIR="${ADVERSARIAL_COUNCIL_CACHE_DIR:-$HOME/.cache}"

TARGET_DIR="$DEFAULT_TARGET"
NO_OPUS=0
SKIP_TESTS=0
UNINSTALL=0

usage() {
  cat <<'EOF'
Usage: install.sh [options]

Install, update, or uninstall the adversarial-council Antigravity plugin.

Options:
  --no-opus          Configure for Gemini + Codex only (accounts without Claude Opus 5.5)
  --target <path>    Override install directory (default: ~/.gemini/config/plugins/adversarial-council)
  --skip-tests       Skip running unit tests before replacing an existing install
  --uninstall        Back up (if present) and remove the installed plugin
  -h, --help         Show this help text
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --no-opus)
      NO_OPUS=1
      shift
      ;;
    --target)
      if [ "$#" -lt 2 ] || [ -z "${2:-}" ]; then
        echo "ERROR: --target requires a directory path" >&2
        exit 1
      fi
      TARGET_DIR="$2"
      shift 2
      ;;
    --skip-tests)
      SKIP_TESTS=1
      shift
      ;;
    --uninstall)
      UNINSTALL=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "ERROR: unknown option: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

TS="$(date -u +%Y%m%d-%H%M%S)-$$"
PLUGINS_PARENT="$(dirname "$TARGET_DIR")"
PLUGIN_NAME="$(basename "$TARGET_DIR")"
BACKUP_TGZ="$CACHE_DIR/adversarial-council-backup-$TS.tar.gz"
STAGE_DIR="$CACHE_DIR/adversarial-council-stage-$TS"
PREV_DIR="$CACHE_DIR/adversarial-council-prev-$TS"
LOCK_DIR="$CACHE_DIR/adversarial-council"
LOCK_FILE="$LOCK_DIR/active.lock"
CLONE_DIR=""
LOCK_HELD=0

cleanup() {
  if [ -n "$CLONE_DIR" ] && [ -d "$CLONE_DIR" ]; then
    rm -rf "$CLONE_DIR"
  fi
  if [ "$LOCK_HELD" -eq 1 ]; then
    exec 9>&- 2>/dev/null || true
    LOCK_HELD=0
  fi
}
trap cleanup EXIT

acquire_optional_lock() {
  if command -v flock >/dev/null 2>&1; then
    mkdir -p "$LOCK_DIR"
    chmod 700 "$LOCK_DIR"
    exec 9>>"$LOCK_FILE"
    if ! flock -n 9; then
      echo "ERROR: active adversarial-council run holds $LOCK_FILE; refusing swap" >&2
      exec 9>&-
      return 3
    fi
    LOCK_HELD=1
  fi
  return 0
}

if [ "$UNINSTALL" -eq 1 ]; then
  if [ ! -e "$TARGET_DIR" ]; then
    echo "Nothing to uninstall at $TARGET_DIR"
    exit 0
  fi
  mkdir -p "$CACHE_DIR"
  if ! acquire_optional_lock; then
    exit 3
  fi
  tar -czf "$BACKUP_TGZ" -C "$PLUGINS_PARENT" "$PLUGIN_NAME"
  rm -rf "$TARGET_DIR"
  echo "Backed up to $BACKUP_TGZ and removed $TARGET_DIR"
  exit 0
fi

# Determine source directory: local checkout if plugin.json sits next to install.sh,
# otherwise perform a shallow clone into a temporary directory (supports curl | bash).
SRC_DIR=""
SCRIPT_PATH="${BASH_SOURCE[0]:-}"
if [ -n "$SCRIPT_PATH" ] && [ -f "$SCRIPT_PATH" ]; then
  CAND_DIR="$(cd "$(dirname "$SCRIPT_PATH")" && pwd)"
  if [ -f "$CAND_DIR/plugin.json" ] && [ -f "$CAND_DIR/scripts/council_runner.py" ]; then
    SRC_DIR="$CAND_DIR"
  fi
fi

if [ -z "$SRC_DIR" ]; then
  if ! command -v git >/dev/null 2>&1; then
    echo "ERROR: git is required when running install.sh remotely" >&2
    exit 1
  fi
  CLONE_DIR="$(mktemp -d)"
  echo "Cloning $REPO_URL into temporary directory..."
  git clone --depth 1 "$REPO_URL" "$CLONE_DIR/repo" >/dev/null 2>&1
  SRC_DIR="$CLONE_DIR/repo"
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "ERROR: python3 (3.9+) is required" >&2
  exit 1
fi

if [ "$NO_OPUS" -eq 1 ]; then
  RULES_TEMPLATE="templates/rules.no-opus.md"
  RULES_VARIANT="manual-only-no-opus"
else
  RULES_TEMPLATE="templates/rules.standard.md"
  RULES_VARIANT="manual-only"
fi

mkdir -p "$CACHE_DIR" "$PLUGINS_PARENT" "$STAGE_DIR"
chmod 755 "$STAGE_DIR"

COPYFILE_DISABLE=1 tar -C "$SRC_DIR" \
  --exclude='.git' \
  --exclude='__pycache__' \
  --exclude='*.pyc' \
  --exclude='.DS_Store' \
  --exclude='._*' \
  --exclude='install.sh' \
  --exclude='LICENSE' \
  --exclude='host_config.json' \
  --exclude='rules/AGENTS.md' \
  -cf - . | tar -xf - -C "$STAGE_DIR"

mkdir -p "$STAGE_DIR/rules"
cp "$STAGE_DIR/$RULES_TEMPLATE" "$STAGE_DIR/rules/AGENTS.md"
if [ "$NO_OPUS" -eq 1 ]; then
  printf '{\n  "host_variant": "no-opus",\n  "opus_available": false\n}\n' > "$STAGE_DIR/host_config.json"
fi
chmod +x "$STAGE_DIR/scripts/council_runner.py"

grep -q "rules-variant: $RULES_VARIANT" "$STAGE_DIR/rules/AGENTS.md"

if [ "$SKIP_TESTS" -eq 0 ]; then
  echo "Running unit tests before install..."
  if ! python3 "$STAGE_DIR/scripts/test_council_runner.py" -v >/dev/null 2>&1; then
    echo "ERROR: unit tests failed; aborting install" >&2
    python3 "$STAGE_DIR/scripts/test_council_runner.py" -v >&2 || true
    rm -rf "$STAGE_DIR"
    exit 1
  fi
fi

if [ -e "$PREV_DIR" ]; then
  echo "ERROR: backup staging path already exists: $PREV_DIR" >&2
  rm -rf "$STAGE_DIR"
  exit 1
fi

if ! acquire_optional_lock; then
  rm -rf "$STAGE_DIR"
  exit 3
fi

SWAP_DONE=0
rollback() {
  local rc="${1:-$?}"
  trap - ERR INT TERM
  if [ "$rc" -eq 0 ]; then
    rc=1
  fi
  echo "ERROR: install aborted/failed (rc=$rc); restoring previous install if needed..." >&2
  if [ "$SWAP_DONE" -eq 0 ] && [ -d "$PREV_DIR" ] && [ ! -e "$TARGET_DIR" ]; then
    mv "$PREV_DIR" "$TARGET_DIR"
    echo "Restored $TARGET_DIR from $PREV_DIR" >&2
  elif [ "$SWAP_DONE" -eq 0 ] && [ -d "$PREV_DIR" ] && [ -d "$TARGET_DIR" ]; then
    rm -rf "$TARGET_DIR"
    mv "$PREV_DIR" "$TARGET_DIR"
    echo "Restored $TARGET_DIR from $PREV_DIR" >&2
  fi
  rm -rf "$STAGE_DIR"
  exit "$rc"
}
trap 'rollback $?' ERR
trap 'rollback 130' INT
trap 'rollback 143' TERM

if [ -d "$TARGET_DIR" ]; then
  tar -czf "$BACKUP_TGZ" -C "$PLUGINS_PARENT" "$PLUGIN_NAME"
  echo "Backed up previous install to $BACKUP_TGZ"
  mv "$TARGET_DIR" "$PREV_DIR"
fi
mv "$STAGE_DIR" "$TARGET_DIR"
SWAP_DONE=1
trap - ERR INT TERM

if [ -d "$PREV_DIR" ]; then
  rm -rf "$PREV_DIR"
fi

if [ "$LOCK_HELD" -eq 1 ]; then
  exec 9>&- 2>/dev/null || true
  LOCK_HELD=0
fi

echo "Installed adversarial-council at $TARGET_DIR (variant: $RULES_VARIANT)"
echo ""
echo "Running doctor check..."
if ! python3 "$TARGET_DIR/scripts/council_runner.py" doctor; then
  echo ""
  echo "NOTE: Installation succeeded, but doctor reported missing CLI auth or models above."
  echo "If your Antigravity account does not include Claude Opus 5.5, re-run with --no-opus."
fi
