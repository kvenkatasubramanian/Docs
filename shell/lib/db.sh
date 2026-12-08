#!/usr/bin/env bash
# =============================================================================
# db.sh - runbook steps 9 to 13
#
#   phase_recover_db  rladmin recover list -> plan with the exact command per database -> checks -> confirm
#                     -> one `rladmin recover db <name> [only_configuration]` per database, in this order:
#                        Active-Active configuration-only, Active-Active from AA_DATA_BEARING (with data),
#                        standard databases (with data). `rladmin recover all` is never used.
#                     -> every "[... recovery] Initiated/Completed" line rladmin prints is logged per database
#                     -> wait until nothing is left in recovery state, rladmin status databases all active
#                     -> every recovered Active-Active database must be listed by crdb-cli and show syncer
#                        activity (in-sync PASS, syncing WARN + "keep clients off", nothing FAIL)
#
# Checks before anything is recovered:
#   - Active-Active detection must be consistent: REAADB objects present but no CRDB detected -> stop; every
#     Active-Active name in the plan must be listed by crdb-cli or exist as a REAADB, and no "standard" name
#     may be; RERC objects without any CRDB -> warning only (a remote cluster can be defined before a database)
#   - peers of every Active-Active database are probed from the pod (unauthenticated HTTPS to each peer's REST
#     API; any HTTP answer means reachable). A peer that does not answer is either down or unreachable from
#     this cluster (network). With --yes the script refuses to recover that database configuration-only
#     unless it is in AA_DATA_BEARING; interactively it asks.
#
# Failures while recovering:
#   - an Active-Active database that fails stops the run at once; the exact command and its full output are
#     printed in a marked block (and kept in recover-output.txt)
#   - a standard database that fails is reported and the run continues with the next one; all failures are
#     listed at the end
#   - exit code 124 means the in-container timeout killed the rladmin client after RL_RECOVER_TIMEOUT; the
#     recovery may still be running inside the cluster, so the run stops and says so instead of retrying
#
# --dry-run runs every check, prints the plan and the exact commands, and stops before the confirmation.
#
# Active-Active rule (Redis docs): if other participating clusters are live, recover the local instance
# configuration-only; recovering it with stale local files would merge old data back into the peers.
# Only when ALL participants were down should exactly one instance be recovered with data: name it in
# AA_DATA_BEARING in rec-recover.env.
# =============================================================================

RECOVER_DB_NAMES=""   # names from `rladmin recover list`, for the per-database status rows afterwards
RECOVERED_AA=""       # Active-Active databases recovered in this run, as "name:uid" words, for the sync check
AA_SYNC_DETAIL=""     # set by _aa_sync_probe

# _print_recover_list <plan.tsv>  - coloured table on stderr (the tsv stays plain)
_print_recover_list() {
  local plan="$1" id name kind status action col
  {
    printf '\n  %s%-7s %-24s %-14s %-14s %s%s\n' "$C_BOLD" "DB" "NAME" "KIND" "STATUS" "COMMAND" "$C_RESET"
    printf '  %s%s%s\n' "$C_DIM" "$(_repeat $(($(_cols) - 2)) "$S_BAR")" "$C_RESET"
    while IFS="$(printf '\t')" read -r id name kind status action; do
      [ -n "$id" ] || continue
      case "$status" in
        ready) col="$C_GREEN"; [ "${action#*only_configuration}" != "$action" ] && col="$C_ORANGE" ;;
        *)     col="$C_RED" ;;
      esac
      printf '  %-7s %-24s %-14s %s%-14s%s %s%s%s\n' "$id" "$name" "$kind" "$col" "$status" "$C_RESET" "$col" "$action" "$C_RESET"
    done <"$plan"
    printf '  %splan saved: %s%s\n\n' "$C_DIM" "$plan" "$C_RESET"
  } >&2
}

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

# _in_list "<newline separated>" <item>
_in_list() { printf '%s\n' "$1" | grep -qx -- "$2"; }

# -----------------------------------------------------------------------------
# Peer check (before the first Active-Active recovery)
# -----------------------------------------------------------------------------
PEER_UP=""      # peers of the database being checked that answered
PEER_DOWN=""    # peers that did not answer
PEER_SOURCE=""  # REAADB/RERC or crdb-cli

# _peers_of <name> <crdbcli raw list>  - fills PEER_UP / PEER_DOWN / PEER_SOURCE; prints one row per peer
_peers_of() {
  local name="$1" raw="$2" P=recover-db rercs r line rname recname recns url st local_flag code guid urls host local_fqdn
  PEER_UP="" PEER_DOWN="" PEER_SOURCE=""

  rercs="$(reaadb_participants "$name")"
  if [ -n "$rercs" ]; then
    PEER_SOURCE="REAADB/RERC"
    local table
    table="$(rerc_table)"
    for r in $rercs; do
      line="$(printf '%s\n' "$table" | awk -F'\t' -v n="$r" '$1 == n { print; exit }')"
      if [ -z "$line" ]; then
        report_add $P "peer-$name" WARN "RERC $r (participant of $name) not found in $NS"
        continue
      fi
      recname="$(printf '%s' "$line" | cut -f2)"; recns="$(printf '%s' "$line" | cut -f3)"
      url="$(printf '%s' "$line" | cut -f4)"; st="$(printf '%s' "$line" | cut -f5)"; local_flag="$(printf '%s' "$line" | cut -f6)"
      if [ "$local_flag" = "true" ] || { [ "$recname" = "$REC" ] && [ "${recns:-$NS}" = "$NS" ]; }; then
        continue   # this cluster
      fi
      [ -n "$url" ] || { report_add $P "peer-$name" WARN "RERC $r has no spec.apiFqdnUrl; cannot probe it"; continue; }
      code="$(peer_api_probe "https://$url:9443")"
      if [ "$code" != "000" ]; then
        PEER_UP="$PEER_UP $url"
        report_add $P "peer-$name" INFO "peer $url (RERC $r, status ${st:-unknown}): reachable from this cluster (HTTP $code)"
      else
        PEER_DOWN="$PEER_DOWN $url"
        report_add $P "peer-$name" WARN "peer $url (RERC $r, status ${st:-unknown}): NOT reachable from this cluster (no answer within ${PEER_PROBE_TIMEOUT}s). Either the peer is down, or this cluster cannot reach it (network)."
      fi
    done
    return 0
  fi

  guid="$(crdb_guid "$raw" "$name")"
  [ -n "$guid" ] || return 0
  PEER_SOURCE="crdb-cli"
  urls="$(crdb_instance_urls "$guid")"
  local_fqdn="$(local_cluster_name)"
  for url in $urls; do
    host="${url#*://}"; host="${host%%/*}"; host="${host%%:*}"
    if [ -n "$local_fqdn" ] && [ "$host" = "$local_fqdn" ]; then
      continue
    fi
    code="$(peer_api_probe "$url")"
    if [ "$code" != "000" ]; then
      PEER_UP="$PEER_UP $host"
      report_add $P "peer-$name" INFO "peer $host (crdb-cli instance): reachable from this cluster (HTTP $code)"
    else
      PEER_DOWN="$PEER_DOWN $host"
      report_add $P "peer-$name" WARN "peer $host (crdb-cli instance): NOT reachable from this cluster (no answer within ${PEER_PROBE_TIMEOUT}s). Either the peer is down, or this cluster cannot reach it (network)."
    fi
  done
  [ -z "$local_fqdn" ] && [ -n "$urls" ] && \
    report_add $P "peer-$name" WARN "could not tell which crdb-cli instance is this cluster; it is counted among the peers"
  return 0
}

# _check_peers <name> <with-data true|false> <crdbcli raw list>  -> 0 continue, 1 stop
_check_peers() {
  local name="$1" with_data="$2" raw="$3" P=recover-db
  _peers_of "$name" "$raw"
  if [ -z "$PEER_UP$PEER_DOWN" ]; then
    report_add $P "peer-$name" WARN "no peer of $name could be determined (no REAADB participants, no crdb-cli instances); continuing with the planned command"
    return 0
  fi
  if [ "$with_data" = "true" ]; then
    if [ -n "$PEER_UP" ]; then
      report_add $P "peer-$name" FAIL "$name is in AA_DATA_BEARING (recover WITH data) but these peers answer:$PEER_UP. Recovering this instance with its local files would push stale data into them."
      if [ "$ASSUME_YES" = "true" ]; then
        log_err "refusing with --yes: remove $name from AA_DATA_BEARING (its peers are up, configuration-only is right), or make sure every other participant is really down."
        return 1
      fi
      ask_yes_no "Recover $name WITH its data anyway, although its peers answer?" || return 1
      report_add $P "peer-$name" WARN "operator chose to recover $name with data although peers answer"
    else
      report_add $P "peer-$name" PASS "no peer of $name answers; recovering this instance with its data as AA_DATA_BEARING says"
    fi
    return 0
  fi
  if [ -n "$PEER_DOWN" ]; then
    report_add $P "peer-$name" FAIL "peer(s) of $name do not answer:$PEER_DOWN. Configuration-only recovery needs a live peer to sync from."
    if [ "$ASSUME_YES" = "true" ]; then
      log_err "refusing with --yes. If the peer is only unreachable from here, fix the connection (or wait for it) and re-run recover-db. If ALL participants of $name were down, add it to AA_DATA_BEARING in rec-recover.env on ONE cluster so that instance keeps its data."
      return 1
    fi
    ask_yes_no "Recover $name configuration-only anyway (y = the peers are really up and only unreachable from here; n = stop)?" || return 1
    report_add $P "peer-$name" WARN "operator chose configuration-only for $name although peer(s) do not answer:$PEER_DOWN"
  else
    report_add $P "peer-$name" PASS "every peer of $name answers:$PEER_UP; configuration-only recovery will sync from them"
  fi
  return 0
}

# -----------------------------------------------------------------------------
# Waiting and verification
# -----------------------------------------------------------------------------

# _wait_databases_active [failed names]  - poll until `rladmin recover list` is empty and every database in
# `rladmin status databases` is active, or RL_RECOVER_TIMEOUT runs out. Databases whose recover command
# already failed are expected to stay in recovery state and are not waited for. Then one row per recovered
# database with its final status, and a summary.
_wait_databases_active() {
  local P=recover-db failed="${1:-}" deadline remaining statuses bad total start name st
  start="$(date +%s)"
  deadline=$((start + RL_RECOVER_TIMEOUT))
  while :; do
    remaining="$(rl_recover_list 2>/dev/null || true)"
    statuses="$(rl_status_databases)"
    if [ -n "$failed" ]; then
      remaining="$(printf '%s\n' "$remaining" | awk -F'|' -v f=" $failed " 'NF && index(f, " " $2 " ") == 0')"
      statuses="$(printf '%s\n' "$statuses" | awk -F'|' -v f=" $failed " 'NF && index(f, " " $2 " ") == 0')"
    fi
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
    report_add $P recover-list FAIL "still in recovery state after ${RL_RECOVER_TIMEOUT}s: $(printf '%s' "$remaining" | cut -d'|' -f2 | tr '\n' ' '). The recovery may still be running inside the cluster: watch 'rladmin recover list' and 'rladmin status databases' before running anything again."
    rc=1
  fi
  # one row per database that was in recovery state
  for name in $RECOVER_DB_NAMES; do
    case " $failed " in
      *" $name "*) report_add $P "db-$name" FAIL "not recovered: its rladmin recover db command failed (see recover-output.txt)"; rc=1; continue ;;
    esac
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

# _aa_sync_probe <name> <uid>  - sets AA_SYNC_STATE to in-sync | syncing | out-of-sync | stopped | unknown and
# AA_SYNC_DETAIL to the evidence. Sources, in order: crdt_sync field of the database (REST),
# bdb_crdt_syncer_status / bdb_crdt_syncer_ingress_bytes (metrics endpoint in the pod), sync_source_stats (REST),
# REAADB status.replicationStatus.
AA_SYNC_STATE=""
_aa_sync_probe() {
  local name="$1" uid="$2" cs st ing total rs
  AA_SYNC_DETAIL="" AA_SYNC_STATE=unknown
  cs="$(bdb_crdt_sync "$uid" || true)"
  case "$cs" in
    stopped | disabled | paused) AA_SYNC_DETAIL="crdt_sync=$cs"; AA_SYNC_STATE=stopped; return 0 ;;
    enabled) AA_SYNC_DETAIL="crdt_sync=enabled" ;;
  esac
  st="$(crdt_syncer_metric "$uid" bdb_crdt_syncer_status || true)"
  case "$st" in
    0) AA_SYNC_DETAIL="${AA_SYNC_DETAIL:+$AA_SYNC_DETAIL }bdb_crdt_syncer_status=0 (in-sync)"; AA_SYNC_STATE=in-sync; return 0 ;;
    1) AA_SYNC_DETAIL="${AA_SYNC_DETAIL:+$AA_SYNC_DETAIL }bdb_crdt_syncer_status=1 (syncing)"; AA_SYNC_STATE=syncing; return 0 ;;
    2) AA_SYNC_DETAIL="${AA_SYNC_DETAIL:+$AA_SYNC_DETAIL }bdb_crdt_syncer_status=2 (out of sync)"; AA_SYNC_STATE=out-of-sync; return 0 ;;
  esac
  ing="$(crdt_syncer_metric "$uid" bdb_crdt_syncer_ingress_bytes || true)"
  if [ -n "$ing" ] && [ "${ing%.*}" -gt 0 ] 2>/dev/null; then
    AA_SYNC_DETAIL="${AA_SYNC_DETAIL:+$AA_SYNC_DETAIL }bdb_crdt_syncer_ingress_bytes=$ing"; AA_SYNC_STATE=syncing; return 0
  fi
  total="$(sync_source_ingress_total "$uid" || true)"
  if [ -n "$total" ] && [ "${total%.*}" -gt 0 ] 2>/dev/null; then
    AA_SYNC_DETAIL="${AA_SYNC_DETAIL:+$AA_SYNC_DETAIL }sync_source_stats ingress_bytes=$total"; AA_SYNC_STATE=syncing; return 0
  fi
  rs="$(reaadb_status "$name")"
  case "${rs#*|}" in
    up)   AA_SYNC_DETAIL="${AA_SYNC_DETAIL:+$AA_SYNC_DETAIL }REAADB status=${rs%%|*} replicationStatus=up"; AA_SYNC_STATE=syncing; return 0 ;;
    down) AA_SYNC_DETAIL="${AA_SYNC_DETAIL:+$AA_SYNC_DETAIL }REAADB status=${rs%%|*} replicationStatus=down"; AA_SYNC_STATE=out-of-sync; return 0 ;;
  esac
  if [ -n "$ing" ] || [ -n "$total" ]; then
    AA_SYNC_DETAIL="${AA_SYNC_DETAIL:+$AA_SYNC_DETAIL }no syncer traffic yet"; AA_SYNC_STATE=out-of-sync; return 0
  fi
  AA_SYNC_DETAIL="${AA_SYNC_DETAIL:-no sync information available (metrics endpoint, REST and REAADB all silent)}"
  AA_SYNC_DETAIL="$(printf '%s' "$AA_SYNC_DETAIL" | sed 's/^ *//')"
  return 0
}

# _verify_aa_sync  - for every Active-Active database recovered in this run: listed by crdb-cli, REAADB status,
# syncer state. Polls up to AA_SYNC_TIMEOUT. in-sync PASS; syncing WARN (keep clients off, note in the summary);
# stopped or still nothing after the timeout FAIL ("active but not syncing").
_verify_aa_sync() {
  [ -n "$RECOVERED_AA" ] || return 0
  local P=aa-sync raw names pending="" entry name uid state deadline rc=0 syncing=""
  phase_banner "ACTIVE-ACTIVE SYNC" "crdb-cli crdb list, REAADB status, syncer state of every recovered Active-Active database"

  raw="$(crdbcli_list 2>/dev/null || true)"
  printf '%s\n' "$raw" >"$ARTIFACT_DIR/post-crdb-list.txt"
  names="$(crdbcli_names "$raw")"
  for entry in $RECOVERED_AA; do
    name="${entry%%:*}"
    if _in_list "$names" "$name"; then
      report_add $P "crdb-list-$name" PASS "listed by crdb-cli crdb list"
    else
      report_add $P "crdb-list-$name" FAIL "NOT listed by crdb-cli crdb list after recovery (see post-crdb-list.txt)"
      rc=1
    fi
    local rs
    rs="$(reaadb_status "$name")"
    [ -n "$rs" ] && report_add $P "reaadb-$name" INFO "REAADB status=${rs%%|*} replicationStatus=${rs#*|}"
    pending="$pending $entry"
  done

  deadline=$(($(date +%s) + AA_SYNC_TIMEOUT))
  while [ -n "$pending" ]; do
    local still=""
    for entry in $pending; do
      name="${entry%%:*}"; uid="${entry#*:}"
      _aa_sync_probe "$name" "$uid"
      state="$AA_SYNC_STATE"
      case "$state" in
        in-sync)
          report_add $P "sync-$name" PASS "in sync with its peers ($AA_SYNC_DETAIL)" ;;
        syncing)
          report_add $P "sync-$name" WARN "syncing from its peers; keep application clients off $name until the sync completes ($AA_SYNC_DETAIL)"
          syncing="$syncing $name" ;;
        stopped)
          report_add $P "sync-$name" FAIL "active but NOT syncing: $AA_SYNC_DETAIL. Check 'crdb-cli crdb get --crdb-guid <guid>' and the syncer logs on the pod."
          rc=1 ;;
        *)
          still="$still $entry" ;;
      esac
    done
    pending="$still"
    [ -n "$pending" ] || break
    if [ "$(date +%s)" -ge "$deadline" ]; then
      for entry in $pending; do
        name="${entry%%:*}"; uid="${entry#*:}"
        _aa_sync_probe "$name" "$uid"
        if [ "$AA_SYNC_STATE" = unknown ]; then
          report_add $P "sync-$name" WARN "could not verify the sync of $name: $AA_SYNC_DETAIL. Check 'crdb-cli crdb list' and the REAADB status by hand; keep clients off it until it is in sync."
          syncing="$syncing $name"
        else
          report_add $P "sync-$name" FAIL "active but NOT syncing after ${AA_SYNC_TIMEOUT}s: $AA_SYNC_DETAIL. Check peer connectivity, 'crdb-cli crdb get --crdb-guid <guid>' and the syncer logs; keep clients off $name."
          rc=1
        fi
      done
      break
    fi
    log "waiting for syncer activity on:$(printf '%s' "$pending" | sed 's/:[0-9]*//g')"
    sleep "$POLL_INTERVAL"
  done

  if [ -n "$syncing" ]; then
    summary_note "Active-Active database(s) still syncing from their peers:$syncing. Keep application clients OFF them until the sync completes (watch 'crdb-cli crdb list', 'rladmin status databases', 'oc get reaadb')."
  fi
  return $rc
}

# _recover_one <name> <kind active-active|standard> <rladmin args...>  -> 0 ok, 1 failed, 2 stop the run (timeout)
# The full output is appended to recover-output.txt; on failure the exact command and output are shown in a block.
_recover_one() {
  local P=recover-db name="$1" kind="$2" cmd out cmd_rc=0
  shift 2
  cmd="rladmin $*"
  log "running $cmd on $RL_POD (timeout ${RL_RECOVER_TIMEOUT}s)"
  out="$(rl_long "$@" 2>&1)" || cmd_rc=$?
  printf '## %s (exit %s)\n%s\n\n' "$cmd" "$cmd_rc" "$out" >>"$ARTIFACT_DIR/recover-output.txt"
  _log_rladmin_lines "$out"
  if [ "$cmd_rc" -eq 124 ]; then
    report_add $P "recover-$name" FAIL "'$cmd' did not finish within RL_RECOVER_TIMEOUT=${RL_RECOVER_TIMEOUT}s. The rladmin client was stopped; the recovery may still be running inside the cluster. Nothing else is run: watch 'rladmin recover list' and 'rladmin status databases', then re-run recover-db for what is left (raise RL_RECOVER_TIMEOUT for very large databases)."
    show_command_failure "rladmin timed out for $name" "$cmd   (on $RL_POD)" "$out"
    return 2
  fi
  if _rladmin_ok "$out"; then
    return 0
  fi
  report_add $P "recover-$name" FAIL "'$cmd' did not complete cleanly (exit $cmd_rc)"
  show_command_failure "rladmin recover failed for $name ($kind)" "$cmd   (on $RL_POD)" "$out"
  return 1
}

# -----------------------------------------------------------------------------
# Phase
# -----------------------------------------------------------------------------
phase_recover_db() {
  local P=recover-db
  phase_banner "RECOVER DATABASES" \
    "Steps 9-13 - rladmin recover list, checks, one rladmin recover db per database, wait, rladmin status databases, Active-Active sync  (CHANGES THE CLUSTER)"

  # --- Step 10 (optional): map the recovery path on every node ------------------
  if [ -n "$RECOVERY_PATH" ]; then
    local nid
    for nid in $(rl_status_nodes | cut -d'|' -f1 | sed 's/node://'); do
      if [ "$DRY_RUN" = "true" ]; then
        dry_run_cmd $P "recovery-path-node-$nid" "rladmin node $nid recovery_path set $RECOVERY_PATH"
      elif rl node "$nid" recovery_path set "$RECOVERY_PATH" >>"$LOG_FILE" 2>&1; then
        report_add $P "recovery-path-node-$nid" PASS "recovery_path=$RECOVERY_PATH"
      else
        report_add $P "recovery-path-node-$nid" FAIL "rladmin node $nid recovery_path set failed"
        return 1
      fi
    done
  fi

  # --- rladmin recover list ------------------------------------------------------
  if ! rl_select_pod; then
    if [ "$DRY_RUN" = "true" ]; then
      report_add $P rladmin WARN "no reachable pod; the database plan can only be previewed once the cluster is up (run '$0 recover-db --dry-run' after the rebuild)"
      return 0
    fi
    report_add $P rladmin FAIL "no reachable pod"
    return 1
  fi
  local list
  list="$(rl_recover_list)" || return 1
  if [ -z "$list" ]; then
    report_add $P recover-list INFO "No recoverable databases found (nothing in recovery state); checking database status only"
    [ "$DRY_RUN" = "true" ] && return 0
    _wait_databases_active
    return
  fi
  printf '%s\n' "$list" >"$ARTIFACT_DIR/recover-list.txt"

  # --- Active-Active inventory from every source --------------------------------------------
  local crdbs reaadb_names rerc_count crdbcli_raw crdbcli_ok=1 crdbcli_names_list aa_ref
  crdbs="$(crdb_names)"
  reaadb_names="$(ocn get reaadb -o jsonpath='{.items[*].metadata.name}' 2>/dev/null | tr ' ' '\n' | sed '/^$/d')"
  rerc_count="$(rerc_table | grep -c . | tr -d ' ')"
  crdbcli_raw="$(crdbcli_list)" || crdbcli_ok=0
  printf '%s\n' "$crdbcli_raw" >"$ARTIFACT_DIR/crdb-list.txt"
  crdbcli_names_list="$(crdbcli_names "$crdbcli_raw")"
  aa_ref="$(printf '%s\n%s\n' "$reaadb_names" "$crdbcli_names_list" | sed '/^$/d' | sort -u)"

  report_add $P active-active-inventory INFO \
    "detected Active-Active: $(printf '%s' "$crdbs" | tr '\n' ' ' | sed 's/ *$//;s/^$/none/'); REAADB: $(printf '%s' "$reaadb_names" | tr '\n' ' ' | sed 's/ *$//;s/^$/none/'); crdb-cli: $(printf '%s' "$crdbcli_names_list" | tr '\n' ' ' | sed 's/ *$//;s/^$/none/'); RERC objects: $rerc_count"
  if [ "$crdbcli_ok" -eq 0 ]; then
    report_add $P active-active-inventory WARN "crdb-cli crdb list failed on $RL_POD: $(printf '%s' "$crdbcli_raw" | tail -1). Cross-check limited to REAADB objects."
  fi
  if [ -n "$reaadb_names" ] && [ -z "$crdbs" ]; then
    report_add $P active-active-check FAIL "REAADB objects exist ($(printf '%s' "$reaadb_names" | tr '\n' ' ')) but no Active-Active database was detected. Recovering them as standard databases would merge stale data into their peers."
    show_command_failure "Active-Active detection failed" \
      "oc -n $NS get reaadb; crdb-cli crdb list (on $RL_POD); GET /v1/bdbs (crdt=true)" \
      "REAADB: $(printf '%s' "$reaadb_names" | tr '\n' ' ')
crdb-cli crdb list:
$crdbcli_raw"
    return 1
  fi
  if [ "$rerc_count" -gt 0 ] && [ -z "$crdbs" ] && [ -z "$reaadb_names" ]; then
    report_add $P active-active-check WARN "$rerc_count RedisEnterpriseRemoteCluster object(s) exist but no Active-Active database was found; make sure that is expected before continuing"
  fi

  # --- Plan: one command per database -----------------------------------------------------------
  local plan="$ARTIFACT_DIR/db-plan.tsv" id name type status kind action missing=0 n_total n_cfg=0 n_data=0 n_std=0 mismatch=0
  local config_only="" data_bearing="" standard=""
  : >"$plan"
  while IFS='|' read -r id name type status; do
    [ -n "$id" ] || continue
    if _in_list "$crdbs" "$name"; then
      kind=active-active
      if csv_contains "$AA_DATA_BEARING" "$name"; then
        action="rladmin recover db $name"; data_bearing="$data_bearing $name"; n_data=$((n_data + 1))
      else
        action="rladmin recover db $name only_configuration"; config_only="$config_only $name"; n_cfg=$((n_cfg + 1))
      fi
      if [ -n "$aa_ref" ] && ! _in_list "$aa_ref" "$name"; then
        report_add $P "check-$name" FAIL "$name was detected as Active-Active but is neither a REAADB nor listed by crdb-cli crdb list"
        mismatch=1
      fi
    else
      kind=standard; action="rladmin recover db $name"; standard="$standard $name"; n_std=$((n_std + 1))
      if _in_list "$aa_ref" "$name"; then
        report_add $P "check-$name" FAIL "$name is a REAADB or listed by crdb-cli crdb list, but was NOT detected as Active-Active; it would have been recovered with data"
        mismatch=1
      fi
    fi
    [ "$status" = "ready" ] || missing=1
    printf '%s\t%s\t%s\t%s\t%s\n' "$id" "$name" "$kind" "$status" "$action" >>"$plan"
    RECOVER_DB_NAMES="$RECOVER_DB_NAMES $name"
  done <<<"$list"
  n_total="$(grep -c . "$plan")"
  _print_recover_list "$plan"

  if [ "$mismatch" -eq 1 ]; then
    show_command_failure "Active-Active classification does not match the cluster objects" \
      "oc -n $NS get reaadb; crdb-cli crdb list (on $RL_POD); GET /v1/bdbs (crdt=true)" \
      "detected Active-Active: $(printf '%s' "$crdbs" | tr '\n' ' ')
REAADB: $(printf '%s' "$reaadb_names" | tr '\n' ' ')
crdb-cli crdb list:
$crdbcli_raw"
    return 1
  fi
  if [ -z "$aa_ref" ] && [ -n "$crdbs" ]; then
    report_add $P active-active-check WARN "Active-Active names could not be cross-checked (no REAADB objects and crdb-cli unavailable); the REST classification above is used as is"
  fi
  if [ "$missing" -eq 1 ]; then
    report_add $P recover-list FAIL \
      "databases report missing-files. Fix before recovery: (1) files present under $PERSIST_ROOT/$DB_PERSIST_DIR on the nodes," \
      "(2) owner redislabs:redislabs mode 640, (3) files not corrupted, (4) set RECOVERY_PATH in rec-recover.env if they live elsewhere."
    return 1
  fi
  if [ "$n_cfg" -gt 0 ]; then
    report_add $P active-active INFO \
      "$n_cfg Active-Active database(s) are recovered configuration-only:$config_only." \
      "Each comes back empty and syncs from its live peer clusters. If ALL participants of one of them were down," \
      "name it in AA_DATA_BEARING in rec-recover.env so this cluster's instance keeps its data."
  fi
  if [ "$n_data" -gt 0 ]; then
    report_add $P active-active WARN \
      "$n_data Active-Active database(s) from AA_DATA_BEARING are recovered WITH their data:$data_bearing." \
      "Make sure every other participating cluster recovers those configuration-only."
  fi

  # --- Peers of every Active-Active database --------------------------------------------------
  for name in $config_only; do
    _check_peers "$name" false "$crdbcli_raw" || { report_add $P peers FAIL "stopped before any database was recovered"; return 1; }
  done
  for name in $data_bearing; do
    _check_peers "$name" true "$crdbcli_raw" || { report_add $P peers FAIL "stopped before any database was recovered"; return 1; }
  done

  # --- Dry run: the exact commands, nothing else ---------------------------------------------------
  if [ "$DRY_RUN" = "true" ]; then
    for name in $config_only; do dry_run_cmd $P "recover-$name" "rladmin recover db $name only_configuration   # on $RL_POD, timeout ${RL_RECOVER_TIMEOUT}s"; done
    for name in $data_bearing; do dry_run_cmd $P "recover-$name" "rladmin recover db $name   # WITH data (AA_DATA_BEARING), on $RL_POD"; done
    for name in $standard; do dry_run_cmd $P "recover-$name" "rladmin recover db $name   # on $RL_POD, timeout ${RL_RECOVER_TIMEOUT}s"; done
    report_add $P dry-run DRY "then: wait until 'rladmin recover list' is empty and 'rladmin status databases' shows every database active (up to ${RL_RECOVER_TIMEOUT}s)"
    [ "$n_cfg$n_data" != "00" ] && report_add $P dry-run DRY "then: verify every recovered Active-Active database is listed by 'crdb-cli crdb list' and shows syncer activity (up to ${AA_SYNC_TIMEOUT}s)"
    report_add $P dry-run INFO "dry run: no database was recovered"
    return 0
  fi

  # --- Confirm ------------------------------------------------------------------------------
  confirm "recover $n_total database(s) on $REC, one 'rladmin recover db' each ($n_cfg Active-Active configuration-only, $n_data Active-Active with data, $n_std standard)" \
    "Order: Active-Active configuration-only, Active-Active from AA_DATA_BEARING (with data), then standard databases." \
    "An Active-Active failure stops the run; a standard failure is reported and the run continues." \
    "The script then waits until nothing is left in recovery state and every database is active, and checks the Active-Active sync."

  local rc=0 failed_std="" r
  : >"$ARTIFACT_DIR/recover-output.txt"

  local uid
  # --- Active-Active, configuration only -----------------------------------------------------
  for name in $config_only; do
    uid="$(awk -F'\t' -v n="$name" '$2 == n { sub(/^db:/, "", $1); print $1; exit }' "$plan")"
    if _recover_one "$name" active-active recover db "$name" only_configuration; then
      report_add $P "recover-$name" PASS "recovered configuration-only (Active-Active; data syncs from the peers)"
      RECOVERED_AA="$RECOVERED_AA $name:$uid"
    else
      report_add $P stopped FAIL "Active-Active database $name failed; stopping before any other database is touched. Remaining: $(awk -F'\t' -v n="$name" '$2 != n { printf "%s ", $2 }' "$plan")"
      return 1
    fi
  done
  # --- Active-Active, with data (AA_DATA_BEARING) ---------------------------------------------
  for name in $data_bearing; do
    uid="$(awk -F'\t' -v n="$name" '$2 == n { sub(/^db:/, "", $1); print $1; exit }' "$plan")"
    if _recover_one "$name" active-active recover db "$name"; then
      report_add $P "recover-$name" PASS "recovered WITH data (Active-Active, AA_DATA_BEARING)"
      RECOVERED_AA="$RECOVERED_AA $name:$uid"
    else
      report_add $P stopped FAIL "Active-Active database $name failed; stopping before any other database is touched."
      return 1
    fi
  done
  # --- Standard databases ---------------------------------------------------------------------
  local done_list="$config_only $data_bearing" left
  for name in $standard; do
    r=0
    _recover_one "$name" standard recover db "$name" || r=$?
    case $r in
      0) report_add $P "recover-$name" PASS "recovered with data" ;;
      2) left="$(awk -F'\t' -v n="$name" -v done_="$done_list " 'index(done_, " " $2 " ") == 0 && $2 != n { printf " %s", $2 }' "$plan")"
         report_add $P stopped FAIL "stopped after the timeout on $name; not started yet:${left:- none}"; return 1 ;;
      *) failed_std="$failed_std $name"; rc=1 ;;
    esac
    done_list="$done_list $name"
  done

  # --- Wait for the databases, then check their status -------------------------------
  _wait_databases_active "$failed_std" || rc=1
  # --- Active-Active sync -------------------------------------------------------------
  _verify_aa_sync || rc=1

  if [ -n "$failed_std" ]; then
    report_add $P failed-databases FAIL "standard database(s) that failed to recover:$failed_std. See recover-output.txt; fix the cause and run '$0 recover-db' again (it lists only what is still in recovery state)."
  fi
  return $rc
}
