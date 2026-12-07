#!/usr/bin/env bash
# =============================================================================
# db.sh - runbook steps 9 to 13
#
#   phase_recover_db  rladmin recover list -> show what will be recovered -> confirm
#                     -> every Active-Active database first: `rladmin recover db <name> only_configuration`
#                        (the instance comes back empty and syncs from the live peers), unless the database
#                        is listed in AA_DATA_BEARING
#                     -> `rladmin recover all` for whatever is still in recovery state (standard databases,
#                        and Active-Active databases from AA_DATA_BEARING, with their data)
#                     -> every "[... recovery] Initiated/Completed" line rladmin prints is logged per database
#                     -> wait until nothing is left in recovery state
#                     -> rladmin status databases: one row per recovered database, every one must be active
#
# Active-Active rule (Redis docs): if other participating clusters are live, recover the local instance
# configuration-only; recovering it with stale local files would merge old data back into the peers.
# Only when ALL participants were down should exactly one instance be recovered with data: name it in
# AA_DATA_BEARING in rec-recover.env.
# =============================================================================

# _print_recover_list <plan.tsv>  - coloured table on stderr (the tsv stays plain)
_print_recover_list() {
  local plan="$1" id name kind status action col
  {
    printf '\n  %s%-7s %-24s %-14s %-14s %s%s\n' "$C_BOLD" "DB" "NAME" "KIND" "STATUS" "ACTION" "$C_RESET"
    printf '  %s%s%s\n' "$C_DIM" "$(_repeat $(($(_cols) - 2)) "$S_BAR")" "$C_RESET"
    while IFS="$(printf '\t')" read -r id name kind status action; do
      [ -n "$id" ] || continue
      case "$status" in
        ready) col="$C_GREEN"; [ "${action#*only_configuration}" != "$action" ] && col="$C_ORANGE" ;;
        *)     col="$C_RED" ;;
      esac
      printf '  %-7s %-24s %-14s %s%-14s%s %s%s%s\n' "$id" "$name" "$kind" "$col" "$status" "$C_RESET" "$col" "$action" "$C_RESET"
    done <"$plan"
    printf '  %slist saved: %s%s\n\n' "$C_DIM" "$plan" "$C_RESET"
  } >&2
}

RECOVER_DB_NAMES=""   # names from `rladmin recover list`, for the per-database status rows afterwards

# _log_rladmin_lines <output>  - every per-database line rladmin printed goes into the run log
_log_rladmin_lines() {
  local P=recover-db line
  while IFS= read -r line; do
    case "$line" in
      *recovery\]*|*\[db:*|*recover*) report_add $P rladmin-output INFO "$(printf '%s' "$line" | sed 's/^ *//')" ;;
    esac
  done <<<"$1"
}

# _rladmin_ok <output>  -> 0 when rladmin reported success and no failures
_rladmin_ok() {
  printf '%s' "$1" | grep -q 'Completed successfully' && ! printf '%s' "$1" | grep -qE '\| [1-9][0-9]* failed'
}

# _wait_databases_active  - poll until `rladmin recover list` is empty and every database in
# `rladmin status databases` is active, or RL_RECOVER_TIMEOUT runs out. Then one row per recovered
# database with its final status, and a summary.
_wait_databases_active() {
  local P=recover-db deadline remaining statuses bad total start name st
  start="$(date +%s)"
  deadline=$((start + RL_RECOVER_TIMEOUT))
  while :; do
    remaining="$(rl_recover_list 2>/dev/null || true)"
    statuses="$(rl_status_databases)"
    bad="$(printf '%s\n' "$statuses" | awk -F'|' 'NF >= 4 && $4 != "active" { print $2 "=" $4 }')"
    if [ -z "$remaining" ] && [ -n "$statuses" ] && [ -z "$bad" ]; then
      break
    fi
    if [ "$(date +%s)" -ge "$deadline" ]; then
      break
    fi
    log "waiting: $(printf '%s\n' "$remaining" | grep -c . | tr -d ' ') database(s) still in recovery state, not active: ${bad:-none}"
    sleep "$POLL_INTERVAL"
  done

  printf '%s\n' "$statuses" >"$ARTIFACT_DIR/post-db-status.txt"
  rl status databases >"$ARTIFACT_DIR/post-rladmin-status-databases.txt" 2>&1 || true

  local rc=0
  if [ -z "$remaining" ]; then
    report_add $P recover-list PASS "nothing left in recovery state ($(( $(date +%s) - start ))s)"
  else
    report_add $P recover-list FAIL "still in recovery state after ${RL_RECOVER_TIMEOUT}s: $(printf '%s' "$remaining" | cut -d'|' -f2 | tr '\n' ' ')"
    rc=1
  fi
  # one row per database that was in recovery state
  for name in $RECOVER_DB_NAMES; do
    st="$(printf '%s\n' "$statuses" | awk -F'|' -v n="$name" '$2 == n { print $4; exit }')"
    case "$st" in
      active) report_add $P "db-$name" PASS "active" ;;
      "")     report_add $P "db-$name" FAIL "not listed by rladmin status databases"; rc=1 ;;
      *)      report_add $P "db-$name" FAIL "status $st"; rc=1 ;;
    esac
  done
  total="$(printf '%s\n' "$statuses" | grep -c . | tr -d ' ')"
  if [ -z "$statuses" ]; then
    report_add $P db-status FAIL "rladmin status databases returned nothing; check the cluster by hand"
    rc=1
  elif [ -n "$bad" ]; then
    report_add $P db-status FAIL "databases not active: $(printf '%s' "$bad" | tr '\n' ' ')"
    rc=1
  else
    report_add $P db-status PASS "all $total database(s) active: $(printf '%s\n' "$statuses" | cut -d'|' -f2 | tr '\n' ' ')"
  fi
  return $rc
}

phase_recover_db() {
  local P=recover-db
  phase_banner "RECOVER DATABASES" \
    "Steps 9-13 - rladmin recover list, rladmin recover all, wait, rladmin status databases  (CHANGES THE CLUSTER)"

  # --- Step 10 (optional): map the recovery path on every node ------------------
  if [ -n "$RECOVERY_PATH" ]; then
    local nid
    for nid in $(rl_status_nodes | cut -d'|' -f1 | sed 's/node://'); do
      if rl node "$nid" recovery_path set "$RECOVERY_PATH" >>"$LOG_FILE" 2>&1; then
        report_add $P "recovery-path-node-$nid" PASS "recovery_path=$RECOVERY_PATH"
      else
        report_add $P "recovery-path-node-$nid" FAIL "rladmin node $nid recovery_path set failed"
        return 1
      fi
    done
  fi

  # --- rladmin recover list ------------------------------------------------------
  if ! rl_select_pod; then
    report_add $P rladmin FAIL "no reachable pod"
    return 1
  fi
  local list
  list="$(rl_recover_list)" || return 1
  if [ -z "$list" ]; then
    report_add $P recover-list INFO "No recoverable databases found (nothing in recovery state); checking database status only"
    _wait_databases_active
    return
  fi
  printf '%s\n' "$list" >"$ARTIFACT_DIR/recover-list.txt"

  local crdbs
  crdbs="$(crdb_names)"

  # --- Show what will be recovered -------------------------------------------------------
  local plan="$ARTIFACT_DIR/db-plan.tsv" id name type status kind action missing=0 n_total n_crdb=0 n_cfg=0
  local config_only=""   # Active-Active databases recovered configuration-only first
  : >"$plan"
  while IFS='|' read -r id name type status; do
    [ -n "$id" ] || continue
    if printf '%s\n' "$crdbs" | grep -qx "$name"; then
      kind=active-active; n_crdb=$((n_crdb + 1))
      if csv_contains "$AA_DATA_BEARING" "$name"; then
        action="recover all (WITH data: AA_DATA_BEARING)"
      else
        action="recover db $name only_configuration"
        config_only="$config_only $name"; n_cfg=$((n_cfg + 1))
      fi
    else
      kind=standard; action="recover all (with data)"
    fi
    [ "$status" = "ready" ] || missing=1
    printf '%s\t%s\t%s\t%s\t%s\n' "$id" "$name" "$kind" "$status" "$action" >>"$plan"
    RECOVER_DB_NAMES="$RECOVER_DB_NAMES $name"
  done <<<"$list"
  n_total="$(grep -c . "$plan")"
  _print_recover_list "$plan"

  if [ "$missing" -eq 1 ]; then
    report_add $P recover-list FAIL \
      "databases report missing-files. Fix before recovery: (1) files present under $PERSIST_ROOT/$DB_PERSIST_DIR on the nodes," \
      "(2) owner redislabs:redislabs mode 640, (3) files not corrupted, (4) set RECOVERY_PATH in rec-recover.env if they live elsewhere."
    return 1
  fi
  if [ "$n_cfg" -gt 0 ]; then
    report_add $P active-active INFO \
      "$n_cfg Active-Active database(s) are recovered configuration-only first:$config_only." \
      "Each comes back empty and syncs from its live peer clusters. If ALL participants of one of them were down," \
      "name it in AA_DATA_BEARING in rec-recover.env so this cluster's instance keeps its data."
  fi
  if [ "$n_crdb" -gt "$n_cfg" ]; then
    report_add $P active-active WARN \
      "$((n_crdb - n_cfg)) Active-Active database(s) from AA_DATA_BEARING will be recovered WITH their data by 'rladmin recover all'." \
      "Make sure every other participating cluster recovers those configuration-only."
  fi

  # --- Confirm ------------------------------------------------------------------------------
  confirm "recover $n_total database(s) on $REC ($n_cfg Active-Active configuration-only, then 'rladmin recover all')" \
    "Active-Active databases are recovered one by one with 'rladmin recover db <name> only_configuration' first," \
    "then 'rladmin recover all' recovers everything still in recovery state from its persistence files." \
    "The script then waits until nothing is left in recovery state and every database is active."

  local out rc=0 name
  : >"$ARTIFACT_DIR/recover-output.txt"

  # --- Active-Active first: configuration only -----------------------------------------------
  for name in $config_only; do
    log "running rladmin recover db $name only_configuration"
    out="$(rl_long recover db "$name" only_configuration 2>&1)" || true
    printf '## rladmin recover db %s only_configuration\n%s\n\n' "$name" "$out" >>"$ARTIFACT_DIR/recover-output.txt"
    _log_rladmin_lines "$out"
    if _rladmin_ok "$out"; then
      report_add $P "recover-$name" PASS "recovered configuration-only (Active-Active; data syncs from the peers)"
    else
      report_add $P "recover-$name" FAIL "rladmin recover db $name only_configuration did not complete cleanly: $(printf '%s' "$out" | tail -2 | tr '\n' ' ')"
      rc=1
    fi
  done

  # --- Everything still in recovery state: rladmin recover all ---------------------------------
  local remaining
  remaining="$(rl_recover_list 2>/dev/null || true)"
  if [ -z "$remaining" ]; then
    report_add $P recover-all INFO "nothing left in recovery state after the Active-Active step; 'rladmin recover all' not needed"
  else
    log "running rladmin recover all for: $(printf '%s\n' "$remaining" | cut -d'|' -f2 | tr '\n' ' ')"
    out="$(rl_long recover all 2>&1)" || true
    printf '## rladmin recover all\n%s\n' "$out" >>"$ARTIFACT_DIR/recover-output.txt"
    _log_rladmin_lines "$out"
    if _rladmin_ok "$out"; then
      report_add $P recover-all PASS "rladmin recover all: $(printf '%s' "$out" | grep 'Completed' | tail -1 | sed 's/^ *//')"
    else
      report_add $P recover-all FAIL "rladmin recover all did not complete cleanly: $(printf '%s' "$out" | tail -2 | tr '\n' ' ')"
      rc=1
    fi
  fi

  # --- Wait for the databases, then check their status -------------------------------
  _wait_databases_active || rc=1
  return $rc
}
