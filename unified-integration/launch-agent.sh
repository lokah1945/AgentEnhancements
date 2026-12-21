#!/bin/bash
# Universal AI Agent Launcher with Enhancements

set -euo pipefail

AGENT="${1:-claude-code}"
if [ $# -gt 0 ]; then
    shift
fi

# Resolve installation paths from this script's location; environment
# variables take precedence.
# The link /usr/local/bin/agent-enhanced -> launch-agent.sh must resolve to the
# real script directory (portable loop: BSD readlink has no -f).
_ae_src="${BASH_SOURCE[0]}"
while [ -L "$_ae_src" ]; do
    _ae_dir="$(cd -P "$(dirname "$_ae_src")" && pwd)"
    _ae_src="$(readlink "$_ae_src")"
    case "$_ae_src" in
        /*) ;;
        *) _ae_src="$_ae_dir/$_ae_src" ;;
    esac
done
UNIFIED_DIR="${AGENT_ENHANCEMENTS_UNIFIED_DIR:-$(cd "$(dirname "$_ae_src")" && pwd)}"
unset _ae_src _ae_dir
BASE_DIR="${AGENT_ENHANCEMENTS_BASE_DIR:-$(dirname "$UNIFIED_DIR")}"
# Get isolated AE state environment from project_paths.py.
# Fail if project_paths.py reports an invalid state directory (relative, symlinked, etc.).
# stdout (the export lines) and stderr (errors/warnings) are kept apart: only
# stdout of a successful run is ever eval'd.
state_err_file="$(mktemp "${TMPDIR:-/tmp}/ae-launch-paths.XXXXXX" 2>/dev/null)" || state_err_file=/dev/null
state_env=""
if state_env="$(python3 "$UNIFIED_DIR/scripts/project_paths.py" shell 2>"$state_err_file")"; then
    if [ -s "$state_err_file" ]; then cat "$state_err_file" >&2; fi
    [ "$state_err_file" = /dev/null ] || rm -f "$state_err_file"
    eval "$state_env"
else
    state_err="$(cat "$state_err_file" 2>/dev/null || true)"
    [ "$state_err_file" = /dev/null ] || rm -f "$state_err_file"
    state_env=""
    # Check if the error is about invalid state directory
    if echo "$state_err" | grep -q -E "(must be absolute|symlinked AE state directory|AE installation requires)"; then
        echo "Error: AE state environment unavailable - $state_err" >&2
        exit 1
    fi
    # Other errors (e.g., missing project_paths.py) fall back to minimal local env
    echo "Warning: project_paths.py unavailable, using minimal local environment" >&2
    # Minimal fallback environment (matches project_paths.py defaults)
    export AGENT_ENHANCEMENTS_STATE_DIR="${AGENT_ENHANCEMENTS_STATE_DIR:-$BASE_DIR/.agentenhancements}"
    export AGENT_MEMORY_ROOT="${AGENT_MEMORY_ROOT:-$BASE_DIR/.agentenhancements/memory}"
    export AGENT_ENHANCEMENTS_API_FILE="${AGENT_ENHANCEMENTS_API_FILE:-$BASE_DIR/ui.api.json}"
    export TASK_OBSERVER_WORKSPACE="${TASK_OBSERVER_WORKSPACE:-$BASE_DIR/.agentenhancements/memory/task-observer}"
    export HEADROOM_BIN="${HEADROOM_BIN:-$BASE_DIR/headroom/target/release/headroom}"
    export XDG_CACHE_HOME="${XDG_CACHE_HOME:-$BASE_DIR/.agentenhancements/cache}"
    export UV_CACHE_DIR="${UV_CACHE_DIR:-$BASE_DIR/.agentenhancements/cache/uv}"
    export PIP_CACHE_DIR="${PIP_CACHE_DIR:-$BASE_DIR/.agentenhancements/cache/pip}"
    export TIKTOKEN_CACHE_DIR="${TIKTOKEN_CACHE_DIR:-$BASE_DIR/.agentenhancements/cache/tiktoken}"
    export HF_HOME="${HF_HOME:-$BASE_DIR/.agentenhancements/cache/huggingface}"
    export TORCH_HOME="${TORCH_HOME:-$BASE_DIR/.agentenhancements/cache/torch}"
    export npm_config_cache="${npm_config_cache:-$BASE_DIR/.agentenhancements/cache/npm}"
    export CARGO_HOME="${CARGO_HOME:-$BASE_DIR/.agentenhancements/cache/cargo}"
    export CARGO_TARGET_DIR="${CARGO_TARGET_DIR:-$BASE_DIR/headroom/target}"
    export PUPPETEER_CACHE_DIR="${PUPPETEER_CACHE_DIR:-$BASE_DIR/.agentenhancements/cache/puppeteer}"
    export PLAYWRIGHT_BROWSERS_PATH="${PLAYWRIGHT_BROWSERS_PATH:-$BASE_DIR/.agentenhancements/cache/playwright}"
    export PYTHONPYCACHEPREFIX="${PYTHONPYCACHEPREFIX:-}"
    export TMPDIR="${TMPDIR:-$BASE_DIR/.agentenhancements/cache/tmp}"
    export TMP="${TMP:-$BASE_DIR/.agentenhancements/cache/tmp}"
    export TEMP="${TEMP:-$BASE_DIR/.agentenhancements/cache/tmp}"
fi

# Validate agent by checking if binary exists in PATH (dynamic detection).
# This matches the 9 agents handled in the case statement below.
agent_binary() {
    case "$1" in
        claude-code) echo "claude" ;;
        codex)       echo "codex" ;;
        opencode)    echo "opencode" ;;
        cursor)      echo "cursor" ;;
        gemini-cli)  echo "gemini" ;;
        hermes)      echo "hermes" ;;
        windsurf)    echo "windsurf" ;;
        copilot)     echo "gh" ;;  # gh copilot extension
        kiro)        echo "kiro" ;;
        *)           echo "" ;;
    esac
}

binary=$(agent_binary "$AGENT")
if [ -z "$binary" ]; then
    echo "Unknown agent: $AGENT"
    echo "Supported agents: claude-code, codex, opencode, cursor, gemini-cli, hermes, windsurf, copilot, kiro"
    exit 1
fi

# Special check for copilot: needs gh + copilot extension
if [ "$AGENT" = "copilot" ]; then
    if ! command -v gh &> /dev/null || ! gh extension list 2>/dev/null | grep -q copilot; then
        echo "Agent 'copilot' not available: requires 'gh' CLI with copilot extension"
        echo "Run: gh extension install github/gh-copilot"
        exit 1
    fi
elif ! command -v "$binary" &> /dev/null; then
    echo "Agent '$AGENT' not found in PATH (binary: $binary)"
    echo "Run $UNIFIED_DIR/setup.sh to (re)detect installed agents, or install $binary first."
    echo "Usage: $0 <agent> [args...]"
    exit 1
fi

# Initialize memory
if [ -x "$UNIFIED_DIR/memory/init-memory.sh" ]; then
    # Status lines go to stderr so JSON/piped agent output stays clean.
    "$UNIFIED_DIR/memory/init-memory.sh" >&2
else
    echo "Warning: memory initializer not found at $UNIFIED_DIR/memory/init-memory.sh" >&2
fi

# Set environment variables (AGENT_MEMORY_ROOT already set by project_paths.py)
export AGENT_SKILLS_DIR="$UNIFIED_DIR/skills"
export AGENT_COMPRESSION_CONFIG="$UNIFIED_DIR/compression/config.yaml"
export AGENT_PROMPTS_DIR="$UNIFIED_DIR/prompts"
export AGENT_ENHANCEMENTS_BASE_DIR="$BASE_DIR"
export AGENT_ENHANCEMENTS_UNIFIED_DIR="$UNIFIED_DIR"

# Launch agent with enhancements
case "$AGENT" in
    claude-code) exec claude "$@" ;;
    codex)       exec codex "$@" ;;
    opencode)    exec opencode "$@" ;;
    cursor)      exec cursor "$@" ;;
    gemini-cli)  exec gemini "$@" ;;
    hermes) exec "$AGENT" "$@" ;;
    windsurf)    exec windsurf "$@" ;;
    copilot)     exec gh copilot "$@" ;;
    kiro)        exec kiro "$@" ;;
    *)
        echo "Unknown agent: $AGENT"
        exit 1
        ;;
esac
