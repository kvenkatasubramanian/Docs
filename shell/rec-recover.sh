#!/usr/bin/env bash
# =============================================================================
# rec-recover.sh - Redis Enterprise cluster recovery on OpenShift
#
# Rebuilds a Redis Enterprise cluster whose pods are gone or cannot form a quorum, using the
# cluster configuration and database files that survived on the persistent volumes.
#
#   ./rec-recover.sh precheck          read-only health check and verdict
#   ./rec-recover.sh backup            archive CCS + database files from the pods
#   ./rec-recover.sh recover-cluster   operator rebuilds the cluster      (asks for confirmation)
#   ./rec-recover.sh recover-db        one rladmin recover db per database (Active-Active config-only), wait, verify
#   ./rec-recover.sh all               all of the above in order
#
# Add --dry-run to any command to run the read-only checks and print the exact commands without changing anything.
# Target cluster is detected from your `oc login` session. Nothing changes on the
# cluster until you type the cluster name at the confirmation prompt (or pass --yes).
# Requires on the workstation: bash >= 3.2, oc (logged in), tar, awk, sed, grep, base64.
# recover-cluster and all also require the customer CA certificate O1_G2_Certificate.pem in the
# current directory or next to this script; it is appended to /etc/opt/redislabs/trusted_ca.pem in
# every pod. Both commands stop at once if the file is missing.
# =============================================================================
set -euo pipefail

SCRIPT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export SCRIPT_ROOT

# Git Bash / MSYS2 / Cygwin rewrite arguments that look like POSIX paths (for example
# /var/opt/redislabs/persist) into Windows paths before oc receives them. Disable that.
case "$(uname -s 2>/dev/null)" in
  MINGW* | MSYS* | CYGWIN*)
    export MSYS_NO_PATHCONV=1
    export MSYS2_ARG_CONV_EXCL='*'
    ;;
esac

# Optional settings file (timeouts, pinning a specific REC, certificate file, Active-Active exceptions).
ENV_FILE="${ENV_FILE:-$SCRIPT_ROOT/rec-recover.env}"
# shellcheck disable=SC1090
[ -f "$ENV_FILE" ] && . "$ENV_FILE"

ASSUME_YES="${ASSUME_YES:-false}"
DRY_RUN="${DRY_RUN:-false}"
SUBCMD=""

usage() {
  cat <<USAGE
Usage: $0 <command> [--yes] [--dry-run]

Commands:
  precheck          Check the cluster and print a verdict. Read-only.
  backup            Archive the cluster configuration (CCS) and database files from every reachable pod.
  recover-cluster   Re-run the precheck, ask for confirmation, then let the operator rebuild the cluster.
                    Appends O1_G2_Certificate.pem (from the current directory or next to the script) to
                    /etc/opt/redislabs/trusted_ca.pem in each pod as it comes up during the rebuild, and
                    once more on every pod afterwards; each append is followed by supervisorctl restart all.
  recover-db        Show the databases in recovery state with the exact command each one gets, check that
                    the Active-Active detection matches the REAADB objects and crdb-cli, probe the peers of
                    every Active-Active database, ask for confirmation. Then one 'rladmin recover db <name>'
                    per database: Active-Active ones configuration-only (they sync from their peers;
                    AA_DATA_BEARING in rec-recover.env lists the ones that keep their data), standard ones
                    with data. Waits until every database is active and verifies the Active-Active sync.
  all               precheck -> backup -> confirmation -> recover-cluster -> recover-db

Options:
  --yes             Do not prompt; accepts every confirmation. For unattended runs only. With --yes the
                    script refuses to recover an Active-Active database whose peer does not answer.
  --dry-run         Run the read-only checks, print the plan and the exact commands, change nothing.
  -h, --help        This text.

The target namespace and cluster are detected from the cluster you are logged in to with 'oc login'.
Settings such as timeouts live in rec-recover.env (see rec-recover.env.example).
USAGE
}

while [ $# -gt 0 ]; do
  case "$1" in
    precheck | backup | recover-cluster | recover-db | all) SUBCMD="$1" ;;
    --yes | -y) ASSUME_YES=true ;;
    --dry-run | -n) DRY_RUN=true ;;
    -h | --help) usage; exit 0 ;;
    *)
      echo "unknown argument: $1" >&2
      usage
      exit 2 ;;
  esac
  shift
done
[ -n "$SUBCMD" ] || { usage; exit 2; }
export ASSUME_YES DRY_RUN

# -----------------------------------------------------------------------------
# Libraries
# -----------------------------------------------------------------------------
# shellcheck source=lib/common.sh
. "$SCRIPT_ROOT/lib/common.sh"
# shellcheck source=lib/rl.sh
. "$SCRIPT_ROOT/lib/rl.sh"
# shellcheck source=lib/precheck.sh
. "$SCRIPT_ROOT/lib/precheck.sh"
# shellcheck source=lib/backup.sh
. "$SCRIPT_ROOT/lib/backup.sh"
# shellcheck source=lib/cluster.sh
. "$SCRIPT_ROOT/lib/cluster.sh"
# shellcheck source=lib/db.sh
. "$SCRIPT_ROOT/lib/db.sh"

# -----------------------------------------------------------------------------
# Preflight: tools, oc session, target cluster
# -----------------------------------------------------------------------------
require_cmd oc tar awk sed grep base64
init_artifacts
check_login      # dies if there is no oc session or it has expired
discover_target  # fills NS/REC from the cluster unless pinned in rec-recover.env
case "$SUBCMD" in
  recover-cluster | all) require_ca_cert_file ;;   # dies if O1_G2_Certificate.pem is not on the workstation
esac

printf '%s\n' "${C_BOLD}Redis Enterprise cluster recovery${C_RESET}  \
${C_DIM}command=${C_RESET}${C_BOLD}$SUBCMD${C_RESET}  \
${C_DIM}namespace=${C_RESET}$NS  ${C_DIM}cluster=${C_RESET}$REC\
$([ "$DRY_RUN" = "true" ] && printf '  %s' "${C_BLUE}${C_BOLD}DRY RUN - nothing will be changed${C_RESET}")" >&2
printf '%s [INFO ] command=%s ns=%s rec=%s dry_run=%s\n' "$(_ts)" "$SUBCMD" "$NS" "$REC" "$DRY_RUN" >>"$LOG_FILE"

# -----------------------------------------------------------------------------
# Dispatch
# -----------------------------------------------------------------------------
rc=0
case "$SUBCMD" in
  precheck)        phase_precheck || rc=$? ;;
  backup)          phase_backup || rc=$? ;;
  recover-cluster) phase_recover_cluster || rc=$? ;;
  recover-db)      phase_recover_db || rc=$? ;;
  all)
    if ! phase_precheck; then
      finalize_report "BLOCKED"
      exit 1
    fi
    if ! phase_backup; then
      finalize_report "STOPPED_AT_BACKUP"
      exit 1
    fi
    phase_recover_cluster skip-precheck || { finalize_report "FAILED_CLUSTER_RECOVERY"; exit 1; }
    phase_recover_db                    || { finalize_report "FAILED_DB_RECOVERY"; exit 1; }
    if [ "$DRY_RUN" = "true" ]; then
      log "Dry run complete. Nothing was changed on the cluster."
    else
      log "Recovery complete. Validate databases and application connectivity manually."
    fi
    ;;
esac

if [ "$DRY_RUN" = "true" ]; then
  if [ "$rc" -eq 0 ]; then finalize_report "DRY_RUN"; else finalize_report "DRY_RUN_WITH_FINDINGS"; fi
elif [ "$rc" -eq 0 ]; then
  finalize_report "COMPLETED"
else
  finalize_report "COMPLETED_WITH_FINDINGS"
fi
exit "$rc"
