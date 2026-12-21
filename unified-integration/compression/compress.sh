#!/bin/bash
# Universal context compression wrapper; consumes stdin exactly once.
set -euo pipefail
# Resolve symlinks to this script (portable loop: BSD readlink has no -f).
_ae_src="${BASH_SOURCE[0]}"
while [ -L "$_ae_src" ]; do
    _ae_dir="$(cd -P "$(dirname "$_ae_src")" && pwd)"
    _ae_src="$(readlink "$_ae_src")"
    case "$_ae_src" in
        /*) ;;
        *) _ae_src="$_ae_dir/$_ae_src" ;;
    esac
done
SCRIPT_DIR="$(cd "$(dirname "$_ae_src")" && pwd)"
unset _ae_src _ae_dir
UNIFIED_DIR="$(dirname "$SCRIPT_DIR")"
INPUT="${1:-/dev/stdin}"
MODE="${2:-auto}"
AGENT="${3:-claude-code}"
case "$MODE" in
    auto|code|logs|json|markdown|generic) ;;
    *) printf 'Unknown mode: %s\n' "$MODE" >&2; exit 2 ;;
esac
if [ "$INPUT" = "-" ]; then INPUT=/dev/stdin; fi
exec python3 "$UNIFIED_DIR/scripts/compress.py" "$MODE" "$AGENT" < "$INPUT"
