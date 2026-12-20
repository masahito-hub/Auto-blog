#!/usr/bin/env bash
# One entry point for the PR -> inbox handoff, the draft post-check and the
# in-place update of an existing draft (draft_update).
#
#   scripts/run_handoff.sh            # dry run of both steps
#   scripts/run_handoff.sh --apply    # write (ZIPs, ledger, PR comments, labels)
#
# - Both steps run under ONE flock, so cron and manual runs never touch the
#   ledger at the same time. If another run holds the lock, this run logs
#   "skip: locked" and exits 75 without doing anything.
# - All output of the whole run (both steps, stdout and stderr) goes to one
#   log file, with a start/end line per run.
# - --apply is refused by the Python scripts unless started from here
#   (P2I_LOCK_HELD=1 is set only while the lock is held).
# - The post-check runs even if the handoff step failed (it is read-only
#   towards WordPress and only reports on earlier handoffs). The exit code is
#   non-zero if either step failed.
#
# Settings (environment, optional):
#   P2I_PYTHON  python of the pipeline venv   (default: venv/bin/python)
#   P2I_LOCK    lock file                     (default: var/pr_to_inbox.lock)
#   P2I_LOG     log file                      (default: var/log/pr_to_inbox.log)
# Other P2I_* settings are read by the Python scripts themselves.
set -uo pipefail

cd "$(dirname "$0")/.." || exit 1

APPLY=""
if [ "$#" -gt 1 ]; then
  echo "usage: $0 [--apply]  (got $# arguments)" >&2; exit 2
fi
case "${1:-}" in
  "") ;;
  --apply) APPLY="--apply" ;;
  *) echo "usage: $0 [--apply]" >&2; exit 2 ;;
esac

PY="${P2I_PYTHON:-venv/bin/python}"
LOCK="${P2I_LOCK:-var/pr_to_inbox.lock}"
LOG="${P2I_LOG:-var/log/pr_to_inbox.log}"
mkdir -p "$(dirname "$LOCK")" "$(dirname "$LOG")"

# From here on, everything this run prints goes to the log.
exec >>"$LOG" 2>&1

ts() { date '+%Y-%m-%dT%H:%M:%S%z'; }

exec 9>"$LOCK"
if ! flock -n 9; then
  echo "$(ts) skip: locked ($LOCK) mode=${APPLY:-dry-run}"
  exit 75
fi
export P2I_LOCK_HELD=1

echo "$(ts) start mode=${APPLY:-dry-run} pid=$$"
"$PY" -m scripts.pr_to_inbox $APPLY
rc1=$?
"$PY" -m scripts.draft_postcheck $APPLY
rc2=$?
"$PY" -m scripts.draft_update $APPLY
rc3=$?
echo "$(ts) end pr_to_inbox=$rc1 draft_postcheck=$rc2 draft_update=$rc3"

[ "$rc1" -eq 0 ] && [ "$rc2" -eq 0 ] && [ "$rc3" -eq 0 ]
