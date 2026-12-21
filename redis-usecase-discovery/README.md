# Redis use case discovery

Python 3.9+ with standard library only. Run from the extracted directory. Start with one database during a quiet period. Check shard and proxy CPU, p99 latency and replication lag. Stop with Ctrl+C if service levels degrade. No production performance guarantee.

## Mixed authentication
Copy databases.example.json to databases.json. Replace the names with exact inventory names and delete unused examples. Paths are relative to your working directory.

```sh
python3 redis_usecase_discovery.py --cluster https://api.example.com:443 --username demo@redis.com --db-config databases.json
```

The cluster API accepts a hostname, HTTPS base URL or full /v1/bdbs URL. The default port is 443. --clusterpassword accepts an API password, but command arguments can be visible in process listings. Prefer the hidden prompt or API_PASS. API credentials are never reused for Redis AUTH.

--db-config selects only listed databases. Legacy --overrides still includes unlisted databases with shared defaults. Each entry can override host, port, user, password_env, cacert, cert, key and tls. For mixed configurations keep certificates inside the individual profiles. Export the named environment variables before running. A missing or empty named variable fails that database. Set password_env to JSON null to skip AUTH, even when DB_PASS is set. Omission inherits DB_PASS or the shared hidden prompt. Set user to a Redis ACL username for two-argument AUTH. Without user the password uses the default Redis user.

TLS is enabled by default. A password-only TLS profile uses system trust when no CA file is supplied. Global --cert and --key are inherited unless overridden together or cleared with both set to null. Global --cacert is inherited unless overridden or reset with null. For an explicitly unencrypted endpoint only, tls set to false disables TLS and exposes passwords and traffic on the network. Never use that setting to resolve certificate errors. No automatic downgrade or alternate credential attempts.

## Single endpoint
```sh
python3 redis_usecase_discovery.py --host demo-db.redis-enterprise.example.com --db-port 443 \
  --cacert certs/demo-ca.crt --cert certs/client.crt --key certs/client.key --lengths
```
Use the DNS name for TLS verification and SNI. Use --db-user for named ACL users. Enter the database password at the hidden prompt or export DB_PASS. Blank skips AUTH for certificate-only access. Omit --cert and --key together for server-only TLS. No plaintext connections.

## Cluster
```sh
python3 redis_usecase_discovery.py --cluster cluster.example.com \
  --username admin@example.com \
  --cacert certs/demo-ca.crt --cert certs/client.crt --key certs/client.key \
  --database customer-db --sample-size 100 --max-ops 50
```
The management REST API defaults to HTTPS port 443. Add --port 9443 if your API listens there. This setting does not change discovered database ports. Management TLS uses system trust plus any global --cacert. Use --api-ca to override this separately. The database --cacert is separate.

| Option | Default | Meaning |
|---|---|---|
| --sample-size | 100 | Target unique usable keys per database, up to 5000. Small databases, duplicates and time limits can reduce coverage. |
| --batch-size | 10 | Random key draws per group, up to 100. Each usable key requires multiple commands. |
| --max-ops | 50 | Target average Redis commands per second. Pipelines can send bursts. |
| --delay | 0.25 | Pause in seconds between groups. Command pacing can add waiting time. |
| --max-duration | 300 | Sampling budget in seconds for each database. Completed observations are retained. |
| --lengths | off | Add type-specific size checks. String size is bytes and collection size is entry count. This is not memory usage. |

Remove --database to include all visible databases, or repeat it to select several. Use a management user allowed to GET /v1/bdbs. API_PASS and DB_PASS are separate optional environment variables. Use trusted terminal prompts for secrets. API and database CA files default to system trust. Only use a trusted cluster and review advertised endpoints before sharing a common database credential. The tool uses the first endpoint with dns_name for each database. It never uses passwords from inventory. Use a separate database ACL with DBSIZE, RANDOMKEY, TYPE and TTL access to the intended keys. With --lengths add STRLEN, HLEN, LLEN, SCARD, ZCARD and XLEN as appropriate. No application values are requested.

For external ingress, custom credentials or alternate ports pass --overrides endpoints.json. Keys are exact database names. Example:
```json
{"customer-db":{"host":"demo-db.redis-enterprise.example.com","port":443,"user":"reader","password_env":"CUSTOMER_DB_PASS"}}
```
Export the named variable first. Missing variables cause a per-database error. Profiles can specify separate client certificate and key pairs. Use a proxy endpoint that handles routing. MOVED and ASK stop the affected database. Active-Active mode is inferred from inventory metadata. Direct mode cannot tell database mode. Assess one region per logical database to avoid double counting. No cross-cluster deduplication.

## Reading results
Each run creates a new reports directory. --output must be a new path. Open redis_usecase_report.html or the six CSVs. Inspect errors.log and status for partial runs. Exit 0 indicates completed sampling (check warnings), 1 indicates incomplete coverage or configuration failure, 130 means interrupted. Completed databases are saved after each database. Protect reports because database names and configured markers remain visible.

Default 100 unique samples, 10 draws per batch, 250 ms between batches, 50 commands/sec average pacing in bursts, 300 seconds per database (socket timeouts can extend this). Up to five draws per target key. Duplicate and expired draws can reduce coverage. Timeouts and connection failures end that database. No automatic reconnect. Optional length errors retain metadata unless WRONGTYPE indicates a race. Measurements are not atomic.

Edit rules.json to customize trusted labels. Each entry contains space-separated lowercase alphanumeric markers, accepted types and a TTL hint (short means <=600s, expires means any nonnegative TTL, any accepts persistent keys too). First matching marker in rule order wins. Only the first 256 bytes are tokenized. Unrecognized tokens are hidden. For example add "Load testing":["load1","string","any"] only after confirming the purpose. Unknown names are grouped together. Low and Medium indicate heuristic matches, never confirmed intent. TTL is remaining time. Sample shares cannot measure traffic, memory, or guarantee shard coverage. Command statistics and live command tracing are excluded. Run python3 -m unittest -v to test offline.

## Live status and Markdown
Progress is automatic. The fraction before the hostname identifies the current database. The bar measures usable unique samples against the target for that database. Draws include duplicates and expired keys. Partial runs can stop below 100%. Use --no-progress for unattended runs. The output directory contains summary.md, refreshed after each database, alongside the HTML, CSV and log files.

For standalone use copy just redis_usecase_discovery.py. If rules.json is absent, built-in rules apply. An adjacent rules.json overrides them, and --rules takes priority. databases.example.json is a template for --db-config. test_discovery.py is for offline development tests. Run tests with the extracted package.

This edition retains the uploaded database TLS compatibility setting that clears VERIFY_X509_STRICT on database connections. Management TLS is unchanged. Use a compliant CA and restore strict verification for production.
