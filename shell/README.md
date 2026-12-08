rec-recover.sh - recover a Redis Enterprise cluster on OpenShift

## What this script does

When a Redis Enterprise cluster on OpenShift loses more than half of its nodes at once, the surviving pods
cannot form a quorum and the cluster stops serving. The data is usually still there: the cluster
configuration (CCS) and every database's persistence files live on the persistent volumes, and those
survive the pods.

`rec-recover.sh` brings such a cluster back in a controlled way:

1. **Checks** that recovery is really needed and that everything it depends on is in place.
2. **Backs up** the cluster configuration and the database files from the pods, so the recovery can never
   make things worse than they already are.
3. **Rebuilds the cluster** by asking the Redis Enterprise operator to recover it. The operator recreates the
   pods on the same volumes, restores the cluster configuration from the CCS and rejoins the nodes.
4. **Recovers every database** from its persistence files, one `rladmin recover db` at a time: standard
   databases with their data, Active-Active databases configuration-only so they sync from their peers, after
   checking that those peers answer. Then it verifies that every Active-Active database is syncing.

Nothing changes on the cluster until you type the cluster name at a confirmation prompt. Add `--dry-run` to
any command to see the exact commands it would run without changing anything. Database and application
validation afterwards is yours: check keys, TLS, authentication and client connectivity.

```bash
./rec-recover.sh precheck          # read-only: is recovery needed? what would block it?
./rec-recover.sh backup            # archive CCS + database files from the pods
./rec-recover.sh recover-cluster   # operator rebuilds the cluster (asks you to confirm)
./rec-recover.sh recover-db        # one rladmin recover db per database, standard and Active-Active
./rec-recover.sh all               # the four steps above in one go
./rec-recover.sh all --dry-run     # preview: checks, plan and exact commands, nothing changed
```

## Recovery flow at a glance

![rec-recover.sh recovery flow](docs/recovery-flow.svg)

Green is read-only, orange changes the cluster, grey is yours to do by hand. The diamonds are the points
where the script stops and waits for you: the confirmation before the rebuild and the confirmation before
the databases are recovered.

## Assumptions

The script only covers the situation it was written for. Check these before relying on it.

| Assumption | Why it matters |
|---|---|
| The cluster was deployed with **persistence enabled** (`spec.persistentSpec.enabled: true`). | Without it there is no CCS and no database files to recover from. The precheck blocks. |
| The **original PVCs still exist** and are `Bound`. | The operator mounts them into the new pods. If the volumes are gone, this is a restore-from-external-backup scenario, which this script does not do. |
| The **operator is running** and is the same version as before. | The operator performs the rebuild. The script never recreates the REC itself. |
| The databases you want back had **persistence** (AOF or snapshot) configured. | A database without persistence is recovered empty, by design. |
| For **Active-Active** databases the other participating clusters are up, or you know they are all down. | The script probes every peer from the pod. Peers up: this instance is recovered configuration-only and syncs from them. A peer that does not answer stops the run (with `--yes`) or asks you. All peers down: name the database in `AA_DATA_BEARING` on one cluster so that instance keeps its data. |
| The failure is a **cluster** failure, not a single pod or node. | Single faults heal on their own. The precheck says `RECOVERY_NOT_NEEDED` in that case, and the script warns you before letting you override it. |

## Prerequisites on the workstation

- `bash` 3.2 or later
- `oc`, logged in (`oc login`) with access to the REC namespace, nodes and volumeattachments
- `tar`, `awk`, `sed`, `grep`, `base64` (ship with macOS, Linux and Git for Windows)
- for `recover-cluster` and `all`: the customer CA certificate `O1_G2_Certificate.pem` in the current directory
  or next to the script (it is appended to `trusted_ca.pem` in every pod; both commands stop at once without it)

No `jq`, no Python. Cluster objects are read with `oc -o jsonpath`; REST output is parsed inside the Redis pod.

| Platform | Works? | Notes |
|---|---|---|
| macOS, Linux | Yes | Nothing to install beyond `oc`. |
| Windows, Git Bash | Yes | Open **Git Bash** (comes with Git for Windows), put `oc.exe` on your PATH. The script disables MSYS path rewriting so pod paths reach `oc exec` unchanged. Keep LF line endings (`.gitattributes` enforces this). |
| Windows, WSL | Yes | Behaves like Linux. |
| Windows PowerShell or cmd | No | The script is bash. Use Git Bash or WSL. |

Run it from an admin workstation or bastion **outside** the cluster, never inside a Redis pod (the rebuild
recreates the pods). Use `tmux` or `screen`: the rebuild can take 10 to 30 minutes.

**The target is detected for you.** Every command first checks the `oc` session and stops with a clear
message if it has expired, then looks for `RedisEnterpriseCluster` resources on the logged-in cluster. One
is used automatically, several give you a numbered prompt, none is an error. Pin a cluster with `NS`/`REC`
in the settings file if you prefer.

## Commands in detail

### `precheck`  (read-only)

Checks the REC state, persistence, PVCs, OpenShift nodes, VolumeAttachments pinned to dead nodes, the
operator, pod readiness, `rladmin status` (under a timeout, so a dead cluster cannot hang the script), loaded
module versions, and the Active-Active inventory. Ends with a verdict:

| Verdict | Meaning | Next |
|---|---|---|
| `RECOVERY_NOT_NEEDED` | Cluster healthy or healing. | Nothing. Re-run in a few minutes if pods are still restarting. |
| `RECOVERY_RECOMMENDED` | Quorum lost or cluster unhealthy. | `backup`, `recover-cluster`, `recover-db`, or simply `all`. |
| `BLOCKED` | A prerequisite is missing. | Fix the FAIL lines, re-run `precheck`. |

### `backup`  (read-only on the cluster)

Prints a **size estimate first**: the CCS directory and each pod's database directory (uncompressed, so an
upper bound) against the free space where the archives will be written. It stops if there is not enough
space, warns above 80 % usage, and tells you which pods exceed `BACKUP_MAX_BYTES` and will be skipped. Then
it archives the CCS from the first reachable pod and the database files from every reachable pod into
`artifacts/<run>/backup/`, with a `SHA256SUMS` manifest. **Copy that folder off the cluster before you
continue.** To write the archives somewhere bigger, set `ARTIFACT_ROOT` in the settings file.

### `recover-cluster`  (changes the cluster)

1. Re-runs the precheck. `BLOCKED` stops here.
2. Shows the verdict and asks you to **type the cluster name**. A `RECOVERY_NOT_NEEDED` verdict adds a loud
   warning first.
3. Patches `spec.clusterRecovery: true`. The operator recreates the pods on the existing volumes and restores
   the cluster configuration.
4. Waits until the REC is `Running` and the operator has cleared the flag, then until every pod is Ready.
   **While waiting, completes `trusted_ca.pem` with the customer CA certificate**: on every poll, each pod
   that is up and has `/etc/opt/redislabs/trusted_ca.pem` gets the content of `O1_G2_Certificate.pem`
   appended at the bottom, keeping the file's owner and mode, unless the certificate is already in it, and
   `supervisorctl restart all` runs on that pod straight away so the services load the new file. The
   operator's first-pod recovery needs the certificate and otherwise sits in `RecoveringFirstPod`.
5. Checks `rladmin status`: every node `OK`, no running cluster actions.
6. **Checks every pod again.** All pods must be reachable and have `trusted_ca.pem`; a pod without the file
   stops the command here. Wherever the certificate is still missing it is appended and that pod gets
   `supervisorctl restart all`, one pod at a time, waiting for every node to be `OK` again before the next.
   Nothing is restarted on pods that already carry it. The file as it was before and after each append is
   kept under the run's `trusted_ca/` folder.
7. **Moves the cluster master to another node** with `rladmin cluster master set <id>`: the lowest healthy
   node that is not the current master, or `NEW_MASTER_NODE` from the settings file. The master before the
   switch is logged first; afterwards the script re-reads the ROLE column of `rladmin status nodes` until
   it names the new node and reports both the previous and the current master. If the role has not moved
   within two minutes, that is a FAIL. Turn off with `SWITCH_MASTER=false`.

`recover-cluster` and `all` look for `O1_G2_Certificate.pem` in the current directory, then next to the
script, **before anything else runs**, and stop with a clear message if it is not there. `precheck`,
`backup` and `recover-db` do not need it. A different file name or path goes in `CA_CERT_FILE` in the
settings file.

### `recover-db`  (changes the cluster)

1. Runs `rladmin recover list` and shows the databases in recovery state as a table with the **exact command**
   each one gets: `rladmin recover db <name> only_configuration` for Active-Active databases,
   `rladmin recover db <name>` for standard databases and for Active-Active databases named in
   `AA_DATA_BEARING`. `rladmin recover all` is never used, so a database that appears later is never touched.
2. **Checks the Active-Active detection** against the cluster objects. REAADB objects present but no
   Active-Active database detected stops the command. Every Active-Active name in the plan must exist as a
   REAADB or be listed by `crdb-cli crdb list`, and no standard name may be; a mismatch stops the command and
   prints the commands used and their output. Remote clusters (RERC) without any Active-Active database only
   warn.
3. **Probes the peers** of every Active-Active database from the pod: each participating cluster (from the
   REAADB and its RERC objects, or from `crdb-cli crdb get`) gets an HTTPS request to its REST API. Any answer
   means reachable; no answer means the peer is down or unreachable from this cluster, which can be a network
   problem. One line per peer is logged. A peer that does not answer stops the command with `--yes`, or asks
   you interactively. A database in `AA_DATA_BEARING` whose peers do answer is also stopped, because
   recovering it with data would push stale data into them.
4. Asks you to type the cluster name.
5. Runs **one `rladmin recover db` per database**, in this order: Active-Active configuration-only,
   Active-Active from `AA_DATA_BEARING` with data, then the standard databases with data. Each command runs
   under `RL_RECOVER_TIMEOUT`. An Active-Active failure stops the command at once; the exact command and its
   full output are printed in a marked block. A standard failure is reported and the run continues; the
   failed databases are listed at the end. If the timeout hits, the script says the recovery may still be
   running inside the cluster, runs nothing else, and tells you what to watch before re-running.
   Every per-database line rladmin prints (`[<name> (db:<id>) recovery] Initiated.`, `... Completed`) goes
   into the run log, and the full output of every command is saved as `recover-output.txt`.
6. Waits until `rladmin recover list` is empty and `rladmin status databases` reports every database
   `active`, up to `RL_RECOVER_TIMEOUT`. One status row per recovered database is logged; any that is not
   `active`, or missing from the status, is a FAIL.
7. **Verifies the Active-Active sync** of every recovered Active-Active database: it must be listed by
   `crdb-cli crdb list`, the REAADB status is logged, and the syncer state is read from the database's
   `crdt_sync` field, the `bdb_crdt_syncer_status` and `bdb_crdt_syncer_ingress_bytes` metrics, the
   `sync_source_stats` REST call and the REAADB `replicationStatus`. In sync is a PASS. Syncing is a WARN
   that ends the run with the instruction to **keep application clients off that database** until the sync
   completes, repeated in the summary footer. A stopped syncer, or no syncer activity after
   `AA_SYNC_TIMEOUT` (10 minutes by default), is a FAIL: "active but not syncing".

Databases reporting `missing-files` stop the command before anything is recovered, with the checks to make.
If nothing is in recovery state, the command only runs the status check.

### `all`

`precheck` → `backup` → `recover-cluster` → `recover-db`, with the same prompts. Stops at the first failure.

### `--dry-run`

Works with every command. The read-only checks run, nothing is changed, no confirmation is asked, and every
command that would have changed the cluster is printed as a blue `DRY` line:

- `backup --dry-run`: the size estimate and the free-space check; no archive is written.
- `recover-cluster --dry-run`: the precheck and verdict, the `oc patch` command, the current state of
  `trusted_ca.pem` in each reachable pod with the append and restart commands, and the `rladmin cluster master
  set` target.
- `recover-db --dry-run`: the plan table, the detection cross-check, the peer probes, and one line per
  `rladmin recover db` command.
- `all --dry-run`: all of the above. On a cluster that is down, the database plan cannot be previewed until
  the cluster is rebuilt; the script says so instead of failing.

```bash
./rec-recover.sh all --dry-run
```

## Active-Active databases

An Active-Active database has an instance on each participating cluster. Recovering this cluster's instance
from its local persistence files would merge stale data back into the peers, so the Redis documentation
recommends configuration-only recovery whenever the other participating clusters are still up. That is what
`recover-db` does by default, interactively and with `--yes`, after probing that the peers answer.

| Situation | What `recover-db` does |
|---|---|
| The other participating clusters **answer** (the normal case) | `rladmin recover db <name> only_configuration`. The instance comes back empty and syncs from the peers. Nothing to configure. Afterwards the sync is verified. |
| A peer does **not answer** | With `--yes`: stops before any database is recovered. Interactively: asks whether to continue configuration-only (only if you know the peer is up and merely unreachable from here). |
| **All** participating clusters were down | List the database in `AA_DATA_BEARING` in the settings file on **one** cluster only. That instance is recovered with its data by `rladmin recover db <name>`; recover it configuration-only everywhere else. If a peer of such a database does answer, the script stops (or asks). |

The precheck warns when Active-Active databases are present, and the plan table shows the command per database
before you confirm.

## Unattended runs

`--yes` skips every prompt; every confirmation is accepted. The two Active-Active safeguards cannot be
accepted automatically: a configuration-only database whose peer does not answer, or an `AA_DATA_BEARING`
database whose peer does answer, stops an unattended run before anything is recovered.

```bash
./rec-recover.sh all --yes
```

## Settings file

Optional. Copy `rec-recover.env.example` to `rec-recover.env` next to the script. It documents every
setting: pinning a cluster, the customer CA certificate file and the `trusted_ca.pem` path in the pods, the
master switch after recovery, Active-Active databases that must keep their data, where to write backups,
the per-database recovery timeout, the Active-Active sync wait and the peer probe timeout.

## Output

Colour-coded status lines (green PASS, orange WARN, red FAIL, blue DRY for commands a dry run would have
run), a banner per phase, a verdict box and a summary footer that repeats anything you must still do, such
as keeping clients off a database that is still syncing. Colour turns off when output is not a terminal or
with `NO_COLOR=1`. Each run writes `artifacts/<run>/` with `report.md`, `report.tsv`, `run.log`, raw
`rladmin` output, `rec-spec.yaml` (a copy of the REC for manual recreation), `trusted_ca/` with each pod's
`trusted_ca.pem` before and after the certificate was appended, the database plan, `crdb-list.txt` before and
`post-crdb-list.txt` after the recovery, `recover-output.txt` with every rladmin recover command and its
output, and the backup archives.

## Safety rules

- Read-only until you confirm; `recover-cluster` and `recover-db` need the cluster name typed, or `--yes`.
- `--dry-run` never changes anything and never asks.
- The precheck runs again inside `recover-cluster`; `BLOCKED` refuses to continue.
- Nothing is ever deleted: no PVCs, no VolumeAttachments, no force-deleted pods. The REC is never recreated.
- `rladmin recover all` is never used; every database is recovered by name, Active-Active ones only after
  their peers were probed, and an Active-Active failure stops the run.
- Every `rladmin` call runs under an in-container timeout.


