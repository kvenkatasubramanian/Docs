# Redis sample data and use case discovery

Install the Redis client with `python -m pip install --upgrade redis`. Replace the hostname and certificate paths below. Use `--relax-x509-strict` only for a legacy test CA that triggers error 92.

## 1. `load_sample_data.py`

Create 1,000 session keys in a dedicated test database. They expire after one hour.

```powershell
python load_sample_data.py `
  --host test-db.redis-enterprise.example.com `
  --db-port 443 `
  --cacert certs/demo-ca.crt `
  --cert certs/client.crt `
  --key certs/client.key `
  --sample-keys 1000 `
  --usecase "Session management" `
  --ttl 3600 `
  --relax-x509-strict
```

Run `python load_sample_data.py --list-usecases` to see all 16 choices. Add `--dry-run` to the load command to preview without writing.

### Parameters for `load_sample_data.py`

| Parameter | Default | Purpose |
|---|---|---|
| `--host HOST` | None | Hostname of the test database to populate. Required for a connection. Used for TLS hostname verification. |
| `--db-port PORT` | `443` | Port exposed by the database or OpenShift route. |
| `--cacert FILE` | System trust | CA certificate used to verify the Redis server. |
| `--cert FILE` | None | Client certificate presented to Redis for mutual TLS (mTLS). |
| `--key FILE` | None | Private key matching the client certificate. Supply both together. |
| `--relax-x509-strict` | Off | Relaxes strict certificate checks for older test CAs. Server trust and hostname checks remain enabled. |
| `--usecase NAME` | Required for loading | Choose the key pattern and data type. Quote names with spaces, such as `"Session management"`. |
| `--sample-keys N` | 1000 | Number of new keys to create. Minimum 1. |
| `--ttl SECONDS` | 3600 | Set how long each new key lives. Use 600 for 10 minutes or 3600 for one hour. |
| `--list-usecases` | Off | List all 16 supported names and exit. No connection needed. |
| `--dry-run` | Off | Preview the selected use case, key prefix, type, count and TTL without connecting. |
| `--ping-only` | Off | Send PING and exit without writing keys. |
| `-h`, `--help` | Off | Show the script's options and exit. |

## 2. `redis_usecase_discovery.py`

Sample existing keys to identify likely use cases without reading application values.

```powershell
python redis_usecase_discovery.py `
  --host test-db.redis-enterprise.example.com `
  --db-port 443 `
  --cacert certs/demo-ca.crt `
  --cert certs/client.crt `
  --key certs/client.key `
  --sample-size 500 `
  --batch-size 10 `
  --max-ops 50 `
  --delay 0.25 `
  --max-duration 300 `
  --memory `
  --top 10 `
  --output reports-test-db `
  --relax-x509-strict
```

Run before the sample keys expire. Choose a new output folder each time. Open `reports-test-db/summary.md` for findings and recommendations.

### Parameters for `redis_usecase_discovery.py`

| Parameter | Default | Purpose |
|---|---|---|
| `--host HOST` | None | Hostname of the database to analyze. Required for a connection. Used for TLS hostname verification. |
| `--db-port PORT` | `443` | Port exposed by the database or OpenShift route. |
| `--cacert FILE` | System trust | CA certificate used to verify the Redis server. |
| `--cert FILE` | None | Client certificate presented to Redis for mutual TLS (mTLS). |
| `--key FILE` | None | Private key matching the client certificate. Supply both together. |
| `--relax-x509-strict` | Off | Relaxes strict certificate checks for older test CAs. Server trust and hostname checks remain enabled. |
| `--sample-size N` | 100 | Target number of unique keys to inspect, from 1 to 5000. The actual sample can be smaller. |
| `--batch-size N` | 10 | Request 1 to 100 random keys per batch. Smaller batches reduce bursts. |
| `--max-ops N` | 50 | Target average Redis commands per second. Each sampled key takes several commands. |
| `--delay SECONDS` | 0.25 | Pause between batches. Accepts 0 to 60 seconds. |
| `--max-duration SECONDS` | 300 | Stop sampling after this time budget and report the observations collected so far. |
| `--lengths` | Off | Measure string bytes or collection entry counts where supported. Adds Redis commands. |
| `--memory` | Off | Estimate memory per sampled key with `MEMORY USAGE ... SAMPLES 5`. Also enables `--lengths`. |
| `--top N` | 10 | Show the N largest measured keys by memory. Use with `--memory`. |
| `--show-key-names` | Off | Include actual key names in memory rankings. Use with `--memory` only when reports can contain sensitive names. |
| `--output DIRECTORY` | `reports-YYYYMMDD-HHMMSS` | Save all reports in a new directory. Choose a path that does not already exist. |
| `--ping-only` | Off | Send PING and exit without sampling keys or generating reports. |
| `-h`, `--help` | Off | Show the script's options and exit. |

### Use Case Analysis

In `summary.md`, each use case shows the sample count, sample share, confidence and three TTL columns.

| Column | Meaning |
|---|---|
| With TTL | Keys that have an expiration time. |
| Without TTL | Keys that have no expiration time. |
| Avg. remaining TTL | Average time left for expiring keys only. N/A means no keys in this group expire. |

For example, if two keys expire in 10 and 20 minutes and a third has no expiry, the average is 15 minutes. See `ttl_distribution.csv` for the full sample grouped by time remaining.

### Confidence scoring

The **Confidence Score** is the average of the key scores for one use case, out of 100. It measures how closely the keys match the rules. It is not a probability.

| Evidence | Points | Rule |
|---|---:|---|
| Key name | 40 | First matching keyword rule wins. Without a recognized keyword, the key is Unknown and scores 0. |
| Data type | 30 | The type matches the use case. A mismatch keeps the name-based guess at Low or below. |
| Remaining TTL | 20 | OTP, locking and rate limiting require 0–600 seconds. Sessions, caching, authentication and idempotency require an expiry. Other rules accept any TTL. |
| Supporting length | 10 | Requires a matching type and a qualifying length from `--lengths` or `--memory`. Missing measurements earn no bonus. |

Length checks are hints. OTP strings qualify at 4–8 bytes, counter and rate-limit strings at 1–20 bytes, hashes at two or more fields, and lists, sets, sorted sets and streams at one or more entries. Other strings and JSON get no bonus. No values are read.

**Confidence** uses the unrounded average. High starts at 90, Medium at 70, Low at 40 and Unknown is below 40. **Confidence Explanation** shows the evidence and lists mixed ratings when keys in the same group score in different bands. The CSV files retain the individual confidence bands.

For example, 80 cache strings with expiry score 90 each. Another 20 without expiry score 70 each. The average is **86/100 (Medium)**. The explanation shows 80 High and 20 Medium.

### Memory reports

Open `summary.md` for the six-section report. Use `--memory` to include memory statistics and rankings. The same data is available in four CSV files.

| File | Contents |
|---|---|
| `sample_memory_summary.csv` | Sampled count, measured count and average bytes per key, overall and by type |
| `top_memory_keys.csv` | Largest measured keys across all types |
| `largest_by_type.csv` | Largest measured key for each data type |
| `key_size_distribution.csv` | Key counts and percentages by memory range |

Rankings cover only the sample. Averages and percentages exclude keys without a memory measurement. If measured counts are lower than sampled counts, check `errors.log`. Key names are masked by default.
