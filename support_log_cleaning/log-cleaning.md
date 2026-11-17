# Log Cleaning Runbook

- Sanitize a Redis Software support bundle before sharing it externally.
- The script scrubs sensitive identifiers from every text file inside the archive and writes a clean copy.

## What gets replaced

| Data | Default Replacement (changeable in script) |
|------|-------------|
| IPv4 addresses | `0.0.0.0` |
| IPv6 addresses | `0000:0000:0000:0000:0000:0000:0000:0000` |
| Domain names | `example.com` |
| UUIDs | `00000000-0000-0000-0000-000000000000` |
| Container IDs (`docker://`, `cri-o://`, `containerd://`) | prefix + 64 zeros |
| MAC addresses | `00:00:00:00:00:00` |
| Database ports (opt-in, see [Scrubbing database ports](#scrubbing-database-ports-optional)) | `19999` |

> Nested files inside the bundle are extracted, cleaned, and repacked automatically.

## Step 1 — Locate your support bundle

Identify the support bundle file you received from the cluster or collected
via the Redis Software UI.

## Step 2 — Run `log_cleaning.py`

| Argument | Description |
|----------|-------------|
| `input_tar` | Path to the original support bundle |
| `output_tar` | Path to write the sanitized output (new file, original is untouched) |
| `--scrub-ports` | Optional. Also replace database ports with `19999`. Off by default. See [Scrubbing database ports](#scrubbing-database-ports-optional) below. |
| `--scrub-hostnames` | Optional. Also mask node hostnames. They are read from the bundle (`ccs-redis.json`, `rladmin`, `.ccs`) and replaced with `host-<node id>`, so `host-2` is node 2. Off by default. |
| `--hostname-prefix` | Optional. Alias prefix for auto-detected hostnames (default `host`). |
| `--scrub-cluster-name` | Optional. Also mask the cluster name, read from the bundle (`ccs-redis.json`, `last_bootstrap.json`) and replaced with `example.com`. Its domain ending (e.g. `rpg`) is also treated as a custom domain ending. Off by default. |
| `--scrub-usernames` | Optional. Also mask the usernames clients connect as, read from the bundle (`ccs-redis.json`) and replaced with `user-<uid>`. Off by default. `default`, `system` and `Administrator` are not masked. Usernames that are common words will also be masked inside unrelated text such as package descriptions. |
| `--threads` | Optional. Number of worker processes used to clean files in parallel (default `1`, serial). Large bundles clean in roughly `1/N` of the time, and each worker uses a bounded amount of memory (about 150 MB) regardless of file size. If worker processes cannot start, the script warns and runs serially. |
| `--custom-domains` | Optional. Comma-separated domain endings to scrub in addition to the built-in list, e.g. `--custom-domains rpg,abc,one`. Use when the customer's domains use an uncommon ending. |
| `--custom-strings` | Optional. Comma-separated literal strings (hostnames, node names, etc.) to replace with `REDACTED` wherever found, case-insensitive, e.g. `--custom-strings lva71bwbolss01v,lva71bwbolss02v`. |
| `--custom-string-replacement` | Optional. Text that replaces each `--custom-strings` match. Default: `REDACTED`. |

### Example

```bash
python log_cleaning.py support-bundle.tar.gz support-bundle-clean.tar.gz
```

The script prints a confirmation when complete.

## Step 3 — Verify the output

Spot-check the sanitized archive before sharing:

```bash
tar -tzf support-bundle-clean.tar.gz | head -20
```

To inspect a specific file inside the archive:

```bash
tar -xOzf support-bundle-clean.tar.gz <./path/to/file.log> | \
grep -E '([0-9]{1,3}\.){3}[0-9]{1,3}' | grep -vE '0\.0\.0\.0|127\.0\.0\.1'
```

If any real IPs or domains appear, re-run the script and verify the bundle
path was correct.

## Scrubbing database ports (optional)

Some customers cannot share database port numbers. The optional
`--scrub-ports` flag replaces them with `19999`. It is **off by default** —
ports are only scrubbed when the flag is passed, so normal bundles keep their
real ports.

```bash
# normal run (ports untouched)
uv run log_cleaning.py support-bundle.tar.gz support-bundle-clean.tar.gz

# customer who cannot share ports
uv run log_cleaning.py support-bundle.tar.gz support-bundle-clean.tar.gz --scrub-ports
```

### Verify ports were scrubbed (if needed)

After a `--scrub-ports` run, no in-range port should remain. Replace `12001`
with the customer's actual database port:

```bash
tar -xOzf support-bundle-clean.tar.gz --wildcards '*/redis/*' | grep -E '12001'
```

This should return nothing.

## Notes

- The original input file is never modified. The sanitized output is always
  written to a new path.
- Binary files are skipped automatically — only text files are processed.
- If the bundle contains nested `.tar.gz` files, they are cleaned in place
  within the output archive.
- Run from the directory containing `log_cleaning.py`, or provide the full
  path to the script.
