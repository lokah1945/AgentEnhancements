#!/usr/bin/env bash
# Consent gate for sensitive operations (voice cloning, personalized video,
# custom avatar generation). AE policy requires explicit approval before
# voice cloning/custom avatars; external callers must check the exit status.
#
# Usage:
#   bash consent-gate.sh "<purpose>" "<sample_path_or_id>" ["<label>"]
# The confirmation is read ONLY from the controlling terminal (/dev/tty),
# never from stdin, so a calling agent cannot approve its own request by
# piping "y". Without a controlling terminal (CI, pipes, agent subprocess)
# the gate fails closed. The approver identity is the OS user (id -un) plus
# the tty name; the optional label is recorded only as an annotation.
# Exit codes:
#   0 = approved, 1 = refused (answered anything but y/Y, or EOF on the tty),
#   2 = invalid args, 3 = denied: no controlling terminal (fail closed)
# Audit log: unified-integration/memory/audit/consent.jsonl

set -euo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UNIFIED_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
LOG_FILE="$UNIFIED_DIR/memory/audit/consent.jsonl"

log_info()  { echo -e "\033[0;34m[consent]\033[0m $1"; }

if [ -L "$UNIFIED_DIR/memory" ] || [ -L "$(dirname "$LOG_FILE")" ] || [ -L "$LOG_FILE" ]; then
    echo "Refusing symlinked consent storage" >&2
    exit 1
fi
if ! command -v jq >/dev/null 2>&1; then
    echo "[consent] jq is required to write the consent audit record (refusing)" >&2
    exit 1
fi
mkdir -p "$(dirname "$LOG_FILE")"
chmod 700 "$(dirname "$LOG_FILE")"
touch "$LOG_FILE"
chmod 600 "$LOG_FILE"

purpose="${1:-}"
sample="${2:-}"
label="${3:-}"

if [ -z "$purpose" ] || [ -z "$sample" ]; then
    echo "Usage: $0 <purpose> <sample_path_or_id> [label]"
    exit 2
fi

# Sample hash untuk audit trail (evidence bila ada dispute)
sample_hash="null"
if [ -f "$sample" ]; then
    # sha256sum is GNU-only; stock macOS ships shasum, and python3 is a
    # last resort. A hashing failure must not abort before the audit record.
    if command -v sha256sum >/dev/null 2>&1; then
        sample_hash=$(sha256sum "$sample" | awk '{print $1}') || sample_hash="unavailable"
    elif command -v shasum >/dev/null 2>&1; then
        sample_hash=$(shasum -a 256 "$sample" | awk '{print $1}') || sample_hash="unavailable"
    else
        sample_hash=$(python3 -c 'import hashlib, sys; print(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest())' "$sample" 2>/dev/null) || sample_hash="unavailable"
    fi
    [ -n "$sample_hash" ] || sample_hash="unavailable"
fi

ts=$(date -u +"%Y-%m-%dT%H:%M:%SZ")

# Approver identity comes from the OS, never from an argument.
approver="$(id -un 2>/dev/null)" || approver=""
[ -n "$approver" ] || approver="unknown"

# Open the controlling terminal explicitly. Failure (no ctty) means there is
# no human channel, so the gate denies. stdin is never read.
approver_tty="none"
approval_channel="none"
if { exec 3<>/dev/tty; } 2>/dev/null; then
    approval_channel="tty"
    approver_tty="$(tty <&3 2>/dev/null)" || approver_tty="unknown"
    # Some systems resolve the fd only to the generic /dev/tty alias; prefer
    # the concrete device name from ps when it is available (POSIX ps -o).
    if [ "$approver_tty" = "/dev/tty" ] || [ -z "$approver_tty" ]; then
        ps_tty="$(ps -o tty= -p "$$" 2>/dev/null | tr -d ' ')" || ps_tty=""
        case "$ps_tty" in
            ""|"?"|"??"|"-") [ -n "$approver_tty" ] || approver_tty="unknown" ;;
            *) approver_tty="/dev/$ps_tty" ;;
        esac
    fi
    out=3
else
    out=2
fi

banner() {
    echo "==============================================="
    echo "CONSENT GATE - Operasi Sensitif"
    echo "==============================================="
    printf 'Purpose    : %s\nSample/Ref : %s\nApprover   : %s (tty: %s)\nLabel      : %s\n' \
        "$purpose" "$sample" "$approver" "$approver_tty" "${label:-none}" |
        python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); from api_config import redact; print(redact(sys.stdin.read()), end="")' "$SCRIPT_DIR"
    echo "Sample SHA : ${sample_hash:0:16}..."
    echo "Timestamp  : $ts"
    echo "-----------------------------------------------"
    echo "Operasi ini akan melakukan:"
    echo "  - Voice cloning / personalized video generation"
    echo "  - Data diproses oleh third-party (HeyGen / ElevenLabs)"
    echo "  - Audit trail disimpan; persetujuan dan retensi mengikuti kebijakan operator"
    echo ""
}

if [ "$approval_channel" = "tty" ]; then
    banner >&3
    confirm=""
    printf 'Setujui? (y/n): ' >&3
    read -r confirm <&3 || { confirm=""; echo "" >&3; }
    exec 3<&- 3>&-
    if [ "$confirm" = "y" ] || [ "$confirm" = "Y" ]; then
        decision="approved"
        exit_code=0
        log_info "Approved. Log disimpan ke $LOG_FILE"
    else
        decision="refused"
        exit_code=1
        log_info "Refused. Log disimpan ke $LOG_FILE"
    fi
else
    decision="denied"
    exit_code=3
    echo "[consent] DENIED: tidak ada controlling terminal (/dev/tty). Persetujuan hanya dibaca dari terminal, bukan stdin; gate fail-closed (exit 3)." >&2
fi

entry=$(jq -c -n \
  --arg ts "$ts" \
  --arg purpose "$purpose" \
  --arg sample "$sample" \
  --arg hash "$sample_hash" \
  --arg approver "$approver" \
  --arg tty "$approver_tty" \
  --arg alabel "$label" \
  --arg decision "$decision" \
  --arg channel "$approval_channel" \
  '{timestamp: $ts, purpose: $purpose, sample_ref: $sample, sample_sha256: $hash, approver: $approver, approver_tty: $tty, approver_label: $alabel, decision: $decision, approval_channel: $channel}')

entry=$(python3 -c '
import json, sys
sys.path.insert(0, sys.argv[1])
from api_config import redact
entry = json.load(sys.stdin)
print(json.dumps({key: redact(value) if isinstance(value, str) else value for key, value in entry.items()}, ensure_ascii=False))
' "$SCRIPT_DIR" <<< "$entry")

echo "$entry" >> "$LOG_FILE"

exit $exit_code
