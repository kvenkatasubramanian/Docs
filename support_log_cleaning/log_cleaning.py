# /// script
# requires-python = ">=3.10"
version = "A.6.0"
# ///
import argparse
import gzip
import json
import os
import re
import shutil
import sys
import tarfile
import tempfile
import time
import zlib
from concurrent.futures import ProcessPoolExecutor, as_completed
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass, field

if sys.version_info < (3, 10):
    sys.exit(
        f"log_cleaning.py requires Python 3.10 or newer (found {sys.version.split()[0]}). "
        "Run it with python3.10 or later."
    )

def _neutralize_unsanitized_file(file_path: str) -> None:
    """Clear a file we could not sanitize so unsanitized content never ships."""
    try:
        with open(file_path, "w", encoding="utf-8") as f:
            f.write("[log_cleaning: file could not be sanitized and was cleared]\n")
    except OSError as e:
        print(f"  warning: failed to neutralize {os.path.basename(file_path)}: {e}")


def _container_placeholder(match: re.Match) -> str:
    prefix = match.group().split("://")[0]
    return f"{prefix}://" + "0" * 64


# Database ports (10000-19999) in a port context: key/value (`port: 12001`, escaped
# JSON too), prose (`on port 12001`), `IP:port`, or `12001/TCP`.
_db_port_pattern = re.compile(
    r"""
    (?P<prefix>
        \b[a-z_]*port\\?['"]?\s*[:=]\s*\\?['"]?   # ...Port: / port= / "databasePort": / \"databasePort\":
      | \bport\s+                             # prose: "on port 12001"
      | (?:\d{1,3}\.){3}\d{1,3}:              # IP:port (IP already 0.0.0.0)
    )
    (?P<port_pre>1\d{4})\b
    |
    \b(?P<port_suf>1\d{4})(?P<suffix>\s*/?\s*TCP)\b   # 12001/TCP or "12001  TCP"
    """,
    re.IGNORECASE | re.VERBOSE,
)
_db_port_replacement_value = "00000"


def _db_port_replacement(match: re.Match) -> str:
    if match.group("port_pre") is not None:
        return match.group("prefix") + _db_port_replacement_value
    return _db_port_replacement_value + match.group("suffix")


# Prefilter: every port match contains "port", "TCP" or `<digit>:1xxxx`, so the full
# pattern only runs on the lines around a hit (widened across whitespace/newlines).
_db_port_gate = re.compile(r"port|tcp|\d:1\d{4}", re.IGNORECASE)
_db_port_tail = re.compile(r"[\\'\":=\s]*\d{0,5}")


def _port_spans(text: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    length = len(text)
    for hit in _db_port_gate.finditer(text):
        start = hit.start()
        while start > 0 and (text[start - 1].isspace() or text[start - 1] == "/"):
            start -= 1
        line_start = text.rfind("\n", 0, start) + 1
        end = _db_port_tail.match(text, hit.end()).end()
        line_end = text.find("\n", end)
        line_end = length if line_end < 0 else line_end
        if spans and line_start <= spans[-1][1]:
            spans[-1] = (spans[-1][0], max(spans[-1][1], line_end))
        else:
            spans.append((line_start, line_end))
    return spans


def scrub_db_ports(text: str) -> str:
    """Replace database ports with 19999 (opt-in via --scrub-ports)."""
    parts: list[str] = []
    pos = 0
    for start, end in _port_spans(text):
        parts.append(text[pos:start])
        parts.append(_db_port_pattern.sub(_db_port_replacement, text[start:end]))
        pos = end
    parts.append(text[pos:])
    return "".join(parts)


# Domains: a linear-time candidate pattern, with the TLD validated against this set.
_DOMAIN_TLDS = frozenset(
    "com org net gov edu io ai co us uk ca de fr jp cn in au br ru nl se no dk fi "
    "be ch at nz sg hk kr tw mx es it pl cz za ae sa tr id th my ph vn ar cl pe ve "
    "ec uy py bo cr pa do gt hn ni sv cu jm tt bz bb gd lc vc ag dm kn bs ky vg tc "
    "bm gl fo is li mc sm va ad mt cy lu ie pt gr ro bg hr si sk ee lv lt by ua md "
    "ge am az kz uz tm kg tj mn np bt bd lk mv mm la kh bn tl pg fj sb vu nc pf ws "
    "to ki tv nr pw mh fm gu mp as um vi pr dev app cloud tech online site website "
    "space store shop blog biz name pro mobi tel travel museum aero coop jobs "
    "post asia cat int mil arpa local localhost test example invalid onion exit i2p".split()
)

_domain_candidate_pattern = re.compile(
    r"\b(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?\.)+"
    r"[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?"
    r"(?::\d{2,6})?\b"
)
_domain_replacement_value = "example.com"


def _domain_replacement(
    match: re.Match, extra_tlds: frozenset[str] = frozenset()
) -> str:
    """Scrub a dotted-token candidate; ``extra_tlds`` adds to the built-in endings."""
    token = match.group()
    host, sep, port = token.partition(":")
    labels = host.split(".")

    tld_index = -1
    for i in range(len(labels) - 1, 0, -1):
        if labels[i].lower() in _DOMAIN_TLDS or labels[i].lower() in extra_tlds:
            tld_index = i
            break

    if tld_index == -1:
        return token  # no TLD in a domain position -> not a hostname, leave as-is

    trailing = labels[tld_index + 1 :]
    if trailing:
        tail = "." + ".".join(trailing) + (sep + port if sep else "")
        return _domain_replacement_value + tail
    return _domain_replacement_value


def sanitize_text(
    text: str,
    scrub_ports: bool = False,
    custom_tlds: frozenset[str] = frozenset(),
    custom_strings: "CustomStrings | None" = None,
) -> str:
    ip_pattern = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
    ipv6_pattern = re.compile(r"\b(?:[0-9a-fA-F]{1,4}:){3,7}[0-9a-fA-F]{1,4}\b")
    uuid_pattern = re.compile(
        r"(?<![a-zA-Z0-9])[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(?![a-zA-Z0-9])"
    )
    container_id_pattern = re.compile(r"\b(?:cri-o|docker|containerd)://[0-9a-f]{64}\b")
    mac_pattern = re.compile(r"\b(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}\b")

    ip_replacement = "0.0.0.0"
    ipv6_replacement = "0000:0000:0000:0000:0000:0000:0000:0000"
    domain_replacement = "example.com"
    uuid_replacement = "00000000-0000-0000-0000-000000000000"
    mac_replacement = "00:00:00:00:00:00"

    # Custom strings first, so a dotted hostname is replaced whole.
    if custom_strings is not None:
        text = custom_strings.apply(text)

    text = ip_pattern.sub(ip_replacement, text)
    text = ipv6_pattern.sub(ipv6_replacement, text)

    # If empty, replace all domains found.
    # Otherwise, only replace the ones in the list.
    domains_to_replace: list[str] = []
    if domains_to_replace:
        target_pattern = re.compile(
            r"\b(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)*?(?:"
            + "|".join(re.escape(d) for d in domains_to_replace)
            + r")(?::\d{2,6})?\b"
        )
        text = target_pattern.sub(domain_replacement, text)
    else:
        text = _domain_candidate_pattern.sub(
            lambda m: _domain_replacement(m, custom_tlds), text
        )

    text = uuid_pattern.sub(uuid_replacement, text)
    text = container_id_pattern.sub(_container_placeholder, text)
    text = mac_pattern.sub(mac_replacement, text)

    if scrub_ports:
        text = scrub_db_ports(text)
    return text


# Files are cleaned in chunks of whole lines so memory stays bounded. A chunk is never
# cut where a cross-line port match could still be continuing.
_CHUNK_CHARS = 16_000_000
_MAX_EXTRA_LINES = 10_000
_PROGRESS_MIN_BYTES = 200_000_000
_PORT_SUFFIX_TAIL = re.compile(r"(?<!\d)1\d{4}[\s/]*$")


def _port_match_may_continue(tail: str) -> bool:
    last_hit = None
    for last_hit in _db_port_gate.finditer(tail):
        pass
    if last_hit and _db_port_tail.match(tail, last_hit.end()).end() == len(tail):
        return True
    return _PORT_SUFFIX_TAIL.search(tail) is not None


def _line_chunks(lines, chunk_chars: int):
    """Group an iterator of lines into chunks of about chunk_chars characters."""
    chunk: list[str] = []
    size = extra = 0
    for line in lines:
        chunk.append(line)
        size += len(line)
        if size < chunk_chars:
            continue
        if extra < _MAX_EXTRA_LINES and _port_match_may_continue(
            "".join(chunk[-8:])[-512:]
        ):
            extra += 1
            continue
        yield "".join(chunk)
        chunk, size, extra = [], 0, 0
    if chunk:
        yield "".join(chunk)


def sanitize_text_file(
    file_path: str,
    scrub_ports: bool = False,
    custom_tlds: frozenset[str] = frozenset(),
    custom_strings: "CustomStrings | None" = None,
) -> None:
    total = os.path.getsize(file_path)
    name = os.path.basename(file_path)
    tmp_path = file_path + ".clean.tmp"
    done = shown = 0
    try:
        with open(file_path, "r", encoding="utf-8", errors="ignore") as src, open(
            tmp_path, "w", encoding="utf-8"
        ) as dst:
            for chunk in _line_chunks(src, _CHUNK_CHARS):
                dst.write(
                    sanitize_text(
                        chunk,
                        scrub_ports=scrub_ports,
                        custom_tlds=custom_tlds,
                        custom_strings=custom_strings,
                    )
                )
                done += len(chunk)
                if total >= _PROGRESS_MIN_BYTES and done * 10 // total > shown:
                    shown = min(done * 10 // total, 10)
                    print(f"  {name}: {shown * 10}%", flush=True)
        os.replace(tmp_path, file_path)
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


def _decompress_gz_salvaging(gz_path: str, out_path: str) -> None:
    """Decompress a .gz to out_path, tolerating truncation and multi-member streams."""
    read_size = 1024 * 1024
    salvaged = 0
    truncated = False
    with open(gz_path, "rb") as src, open(
        out_path, "w", encoding="utf-8", errors="ignore"
    ) as dst:
        decompressor = zlib.decompressobj(wbits=31)  # 31 = gzip header + trailer
        try:
            while True:
                compressed = src.read(read_size)
                if not compressed:
                    break
                out = decompressor.decompress(compressed)
                if out:
                    dst.write(out.decode("utf-8", errors="ignore"))
                    salvaged += len(out)
                while decompressor.eof and decompressor.unused_data:
                    leftover = decompressor.unused_data
                    decompressor = zlib.decompressobj(wbits=31)
                    out = decompressor.decompress(leftover)
                    if out:
                        dst.write(out.decode("utf-8", errors="ignore"))
                        salvaged += len(out)
            tail = decompressor.flush()
            if tail:
                dst.write(tail.decode("utf-8", errors="ignore"))
                salvaged += len(tail)
            if not decompressor.eof:
                truncated = True
        except (zlib.error, OSError) as e:
            truncated = True
            print(
                f"  warning: {os.path.basename(gz_path)} could not fully decompress "
                f"({type(e).__name__}: {e})"
            )

    if truncated:
        print(
            f"  warning: {os.path.basename(gz_path)} is truncated/corrupt; "
            f"salvaged {salvaged} bytes and sanitizing those"
        )


def process_gzip_file(
    gz_path: str,
    scrub_ports: bool = False,
    custom_tlds: frozenset[str] = frozenset(),
    custom_strings: "CustomStrings | None" = None,
) -> None:
    temp_dir = tempfile.mkdtemp()
    temp_plain_path = os.path.join(
        temp_dir, os.path.basename(gz_path[:-3]) or "unzipped_file"
    )
    tmp_output = gz_path + ".tmp"

    try:
        _decompress_gz_salvaging(gz_path, temp_plain_path)

        sanitize_text_file(
            temp_plain_path,
            scrub_ports=scrub_ports,
            custom_tlds=custom_tlds,
            custom_strings=custom_strings,
        )

        with open(temp_plain_path, "rb") as src, gzip.open(tmp_output, "wb") as dst:
            shutil.copyfileobj(src, dst)

        os.replace(tmp_output, gz_path)
    finally:
        if os.path.exists(tmp_output):
            os.remove(tmp_output)
        shutil.rmtree(temp_dir)


def process_file(
    file_path: str,
    scrub_ports: bool = False,
    custom_tlds: frozenset[str] = frozenset(),
    custom_strings: "CustomStrings | None" = None,
) -> None:
    lowered = file_path.lower()

    if lowered.endswith(".tar.gz") or lowered.endswith(".tgz"):
        try:
            process_nested_tar(
                file_path,
                scrub_ports=scrub_ports,
                custom_tlds=custom_tlds,
                custom_strings=custom_strings,
            )
        except Exception as e:
            print(f"Error processing {file_path}: {e}")
            _neutralize_unsanitized_file(file_path)
        return

    if lowered.endswith(".gz"):
        try:
            process_gzip_file(
                file_path,
                scrub_ports=scrub_ports,
                custom_tlds=custom_tlds,
                custom_strings=custom_strings,
            )
        except Exception as e:
            print(f"Error processing {file_path}: {e}")
            _neutralize_unsanitized_file(file_path)
        return

    try:
        sanitize_text_file(
            file_path,
            scrub_ports=scrub_ports,
            custom_tlds=custom_tlds,
            custom_strings=custom_strings,
        )
    except Exception as e:
        print(f"Error processing {file_path}: {e}")
        _neutralize_unsanitized_file(file_path)


def process_nested_tar(
    tar_path: str,
    scrub_ports: bool = False,
    custom_tlds: frozenset[str] = frozenset(),
    custom_strings: "CustomStrings | None" = None,
) -> None:
    temp_dir = tempfile.mkdtemp()
    try:
        extract_and_clean_tar(
            tar_path,
            temp_dir,
            scrub_ports=scrub_ports,
            custom_tlds=custom_tlds,
            custom_strings=custom_strings,
        )
        tmp_output = tar_path + ".tmp"
        with tarfile.open(tmp_output, "w:gz") as tar:
            tar.add(temp_dir, arcname=".")
        os.replace(tmp_output, tar_path)
    finally:
        shutil.rmtree(temp_dir)


def _is_safe_tar_member(member: tarfile.TarInfo) -> bool:
    if os.path.isabs(member.name):
        return False
    normalized = os.path.normpath(member.name)
    return not (normalized == ".." or normalized.startswith(".." + os.sep))


def extract_tar(tar_path: str, output_dir: str) -> None:
    with tarfile.open(tar_path, "r:gz") as tar:
        if sys.version_info >= (3, 12):
            tar.extractall(output_dir, filter="data")
        else:
            members = (m for m in tar.getmembers() if _is_safe_tar_member(m))
            tar.extractall(output_dir, members=members)


def _list_files(root: str) -> list[str]:
    return [
        os.path.join(dirpath, name)
        for dirpath, _, names in os.walk(root)
        for name in names
    ]


def clean_tree(
    output_dir: str,
    scrub_ports: bool = False,
    custom_tlds: frozenset[str] = frozenset(),
    custom_strings: "CustomStrings | None" = None,
    workers: int = 1,
) -> None:
    """Sanitize every file under output_dir (nested archives run serially in-worker)."""
    all_files = _list_files(output_dir)
    total = len(all_files)
    options = {
        "scrub_ports": scrub_ports,
        "custom_tlds": custom_tlds,
        "custom_strings": custom_strings,
    }

    pool = None
    if workers > 1 and total > 1:
        try:
            pool = ProcessPoolExecutor(max_workers=workers)
        except (OSError, NotImplementedError) as e:
            print(f"warning: cannot start worker processes ({e}); running serially")

    if pool is None:
        for i, file_path in enumerate(all_files, 1):
            print(f"cleaning file {i}/{total}: {os.path.basename(file_path)}")
            process_file(file_path, **options)
        return

    # Biggest first, so a huge file doesn't start last.
    all_files.sort(key=os.path.getsize, reverse=True)
    unfinished = set(all_files)
    try:
        with pool:
            futures = {pool.submit(process_file, f, **options): f for f in all_files}
            for done, future in enumerate(as_completed(futures), 1):
                file_path = futures[future]
                future.result()
                unfinished.discard(file_path)
                print(f"cleaned file {done}/{total}: {os.path.basename(file_path)}")
    except BrokenProcessPool:
        # A worker died (likely OOM): redo unfinished files serially so none ships raw.
        print(
            f"warning: a worker process died; reprocessing {len(unfinished)} "
            "unfinished file(s) serially"
        )
        for i, file_path in enumerate(sorted(unfinished), 1):
            print(f"retry {i}/{len(unfinished)}: {os.path.basename(file_path)}")
            process_file(file_path, **options)


def extract_and_clean_tar(
    tar_path: str,
    output_dir: str,
    scrub_ports: bool = False,
    custom_tlds: frozenset[str] = frozenset(),
    custom_strings: "CustomStrings | None" = None,
) -> None:
    extract_tar(tar_path, output_dir)
    clean_tree(
        output_dir,
        scrub_ports=scrub_ports,
        custom_tlds=custom_tlds,
        custom_strings=custom_strings,
    )


DEFAULT_CUSTOM_STRING_REPLACEMENT = "REDACTED"


@dataclass(frozen=True)
class CustomStrings:
    """Literals to mask; ``aliases`` gives specific ones their own replacement."""

    pattern: re.Pattern
    replacement: str
    aliases: dict[str, str] = field(default_factory=dict)

    def apply(self, text: str) -> str:
        return self.pattern.sub(
            lambda m: self.aliases.get(m.group().lower(), self.replacement), text
        )


# No match inside a longer alphanumeric token, except right after a JSON `\uXXXX` escape.
_CUSTOM_LEFT_BOUNDARY = r"(?:(?<![A-Za-z0-9])|(?<=\\u[0-9a-fA-F]{4}))"


def build_custom_strings(
    strings: list[str],
    replacement: str = DEFAULT_CUSTOM_STRING_REPLACEMENT,
    aliases: dict[str, str] | None = None,
) -> CustomStrings | None:
    """Compile literals (longest first) into one case-insensitive pattern."""
    alias_map = {k.lower(): v for k, v in (aliases or {}).items()}
    literals = sorted({*strings, *alias_map}, key=len, reverse=True)
    if not literals:
        return None
    alternation = "|".join(map(re.escape, literals))
    pattern = re.compile(
        rf"{_CUSTOM_LEFT_BOUNDARY}(?:{alternation})(?![A-Za-z0-9])", re.IGNORECASE
    )
    return CustomStrings(pattern=pattern, replacement=replacement, aliases=alias_map)


# Hostname sources, in priority order: ccs-redis.json `node:<id>`, the rladmin
# HOSTNAME column, then `"short_hostname" -->` in node_N.ccs.
_MIN_HOSTNAME_LEN = 4
_NODE_KEY_PATTERN = re.compile(r"node:(\d+)")
_USER_KEY_PATTERN = re.compile(r"user:(\d+)")
_MIN_USERNAME_LEN = 3
_BUILTIN_USERNAMES = frozenset({"default", "system", "administrator"})
_RLADMIN_NODE_ROW = re.compile(
    r"^\*?node:(\d+)\s+\S+\s+\S+\s+\S+\s+(\S+)", re.MULTILINE
)
_CCS_SHORT_HOSTNAME = re.compile(r'^"short_hostname" --> "([^"]*)"', re.MULTILINE)


def _walk_json(
    node,
    names: dict[int, str],
    fqdns: set[str],
    clusters: set[str],
    users: dict[int, str],
) -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            key_match = (
                _NODE_KEY_PATTERN.fullmatch(key) if isinstance(key, str) else None
            )
            if key_match and isinstance(value, dict):
                short = value.get("short_hostname")
                if isinstance(short, str) and short:
                    names.setdefault(int(key_match.group(1)), short)
            elif (
                isinstance(key, str)
                and isinstance(value, dict)
                and (user_match := _USER_KEY_PATTERN.fullmatch(key))
            ):
                user_name = value.get("name")
                if isinstance(user_name, str) and user_name:
                    users.setdefault(int(user_match.group(1)), user_name)
            elif key == "fqdn" and isinstance(value, str) and value:
                fqdns.add(value)
            elif key == "cluster" and isinstance(value, dict):
                cluster_name = value.get("name")
                if isinstance(cluster_name, str) and cluster_name:
                    clusters.add(cluster_name)
            elif key == "default_suffix" and isinstance(value, str) and value:
                clusters.add(value)
            _walk_json(value, names, fqdns, clusters, users)
    elif isinstance(node, list):
        for item in node:
            _walk_json(item, names, fqdns, clusters, users)


def _read_text(path: str) -> str:
    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        return f.read()


@dataclass(frozen=True)
class HarvestedNames:
    nodes: dict[int, str]  # node id -> short hostname
    fqdns: set[str]
    clusters: set[str]  # cluster name(s), e.g. redis.example.com
    users: dict[int, str] = field(default_factory=dict)  # user uid -> username


def harvest_names(root: str) -> HarvestedNames:
    """Read node hostnames, usernames and the cluster name from the extracted bundle."""
    names: dict[int, str] = {}
    fqdns: set[str] = set()
    clusters: set[str] = set()
    users: dict[int, str] = {}
    node_dirs = sorted(
        d
        for d in os.listdir(root)
        if re.fullmatch(r"node_\d+", d) and os.path.isdir(os.path.join(root, d))
    )
    for node_dir in node_dirs:
        base = os.path.join(root, node_dir)
        json_path = os.path.join(base, "ccs-redis.json")
        if os.path.isfile(json_path):
            try:
                with open(json_path, "r", encoding="utf-8", errors="ignore") as f:
                    _walk_json(json.load(f), names, fqdns, clusters, users)
            except (OSError, ValueError) as e:
                print(f"  warning: could not read {json_path}: {e}")
        bootstrap_path = os.path.join(base, "conf", "last_bootstrap.json")
        if os.path.isfile(bootstrap_path):
            try:
                with open(bootstrap_path, "r", encoding="utf-8", errors="ignore") as f:
                    creds = json.load(f).get("cluster_credentials", {})
                cluster_name = creds.get("cluster_name")
                if isinstance(cluster_name, str) and cluster_name:
                    clusters.add(cluster_name)
            except (OSError, ValueError, AttributeError) as e:
                print(f"  warning: could not read {bootstrap_path}: {e}")
        rladmin_path = os.path.join(base, f"{node_dir}.rladmin")
        if os.path.isfile(rladmin_path):
            for node_id, host in _RLADMIN_NODE_ROW.findall(_read_text(rladmin_path)):
                names.setdefault(int(node_id), host)
        ccs_path = os.path.join(base, f"{node_dir}.ccs")
        if os.path.isfile(ccs_path):
            match = _CCS_SHORT_HOSTNAME.search(_read_text(ccs_path))
            if match and match.group(1):
                names.setdefault(int(node_dir.split("_")[1]), match.group(1))
    return HarvestedNames(
        nodes={i: n for i, n in names.items() if len(n) >= _MIN_HOSTNAME_LEN},
        fqdns=fqdns,
        clusters={c for c in clusters if len(c) >= _MIN_HOSTNAME_LEN},
        users={
            uid: name
            for uid, name in users.items()
            if len(name) >= _MIN_USERNAME_LEN and name.lower() not in _BUILTIN_USERNAMES
        },
    )


def username_aliases(users: dict[int, str]) -> dict[str, str]:
    """Map usernames to user-<uid>."""
    return {name: f"user-{uid}" for uid, name in users.items()}


def cluster_aliases(clusters: set[str]) -> dict[str, str]:
    """Map cluster names to the domain replacement (or "cluster" if undotted)."""
    return {
        name: _domain_replacement_value if "." in name else "cluster"
        for name in clusters
    }


def cluster_tlds(clusters: set[str]) -> frozenset[str]:
    """Domain endings of dotted cluster names."""
    tlds = {c.rsplit(".", 1)[1].lower() for c in clusters if "." in c}
    return frozenset(t for t in tlds if _TLD_LABEL_PATTERN.fullmatch(t))


def hostname_aliases(
    names: dict[int, str], fqdns: set[str], prefix: str = "host"
) -> dict[str, str]:
    """Map hostnames (and FQDNs starting with one) to <prefix>-<node id>."""
    aliases = {name: f"{prefix}-{node_id}" for node_id, name in names.items()}
    by_short = {name.lower(): alias for name, alias in aliases.items()}
    for fqdn in fqdns:
        alias = by_short.get(fqdn.split(".")[0].lower())
        if alias:
            aliases[fqdn] = alias
    return aliases


_TLD_LABEL_PATTERN = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?")


def parse_custom_domains(value: str) -> frozenset[str]:
    """Parse comma-separated domain endings, e.g. "rpg,abc" (leading dot tolerated)."""
    tlds = set()
    for raw in value.split(","):
        tld = raw.strip().lstrip(".").lower()
        if not tld:
            continue
        if not _TLD_LABEL_PATTERN.fullmatch(tld):
            raise argparse.ArgumentTypeError(f"invalid domain ending: {raw.strip()!r}")
        tlds.add(tld)
    return frozenset(tlds)


def positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid integer: {value!r}") from None
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Sanitize a tar.gz support bundle by replacing IPs, domains, UUIDs, "
        "MAC addresses, and container IDs in all text files, including nested .gz files."
    )
    parser.add_argument("input_tar", help="Path to the input tar.gz file")
    parser.add_argument("output_tar", help="Path to save the sanitized tar.gz file")
    parser.add_argument(
        "--threads",
        type=positive_int,
        default=1,
        metavar="N",
        help="Number of worker processes used to sanitize files concurrently "
        "(default: 1, serial)",
    )
    parser.add_argument(
        "--scrub-ports",
        action="store_true",
        help="Also replace database ports (any number in 10000-19999) with 19999. "
        "Off by default",
    )
    parser.add_argument(
        "--custom-domains",
        type=parse_custom_domains,
        default=frozenset(),
        metavar="ENDINGS",
        help="Comma-separated extra domain endings to scrub in addition to the built-in "
        "list, e.g. --custom-domains rpg,abc,one",
    )
    parser.add_argument(
        "--custom-strings",
        type=lambda v: [x.strip() for x in v.split(",") if x.strip()],
        action="extend",
        default=[],
        metavar="STRINGS",
        help="Comma-separated strings to replace wherever found, case-insensitive "
        "(repeatable), e.g. --custom-strings host1,host2",
    )
    parser.add_argument(
        "--custom-string-replacement",
        default=DEFAULT_CUSTOM_STRING_REPLACEMENT,
        metavar="TEXT",
        help="Text that replaces each --custom-strings match "
        f"(default: {DEFAULT_CUSTOM_STRING_REPLACEMENT})",
    )
    parser.add_argument(
        "--scrub-hostnames",
        action="store_true",
        help="Also mask node hostnames, read from the bundle, as host-<node id> (see --hostname-prefix). Off by default",
    )
    parser.add_argument(
        "--scrub-cluster-name",
        action="store_true",
        help="Also mask the cluster name, read from the bundle, and treat its domain ending as a custom domain. Off by default",
    )
    parser.add_argument(
        "--scrub-usernames",
        action="store_true",
        help="Also mask the usernames of the cluster's users (the accounts clients "
        "connect as), read from the bundle, as user-<uid>. Off by default",
    )
    parser.add_argument(
        "--hostname-prefix",
        default="host",
        metavar="PREFIX",
        help="Alias prefix for auto-detected hostnames: <PREFIX>-<node id> (default: host)",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    started = time.monotonic()
    temp_dir = tempfile.mkdtemp()
    try:
        extract_tar(args.input_tar, temp_dir)

        harvested = harvest_names(temp_dir)
        aliases: dict[str, str] = {}
        custom_tlds = args.custom_domains

        if args.scrub_hostnames:
            aliases.update(
                hostname_aliases(harvested.nodes, harvested.fqdns, args.hostname_prefix)
            )
            for node_id, name in sorted(harvested.nodes.items()):
                print(
                    f"masking hostname of node {node_id}: {name} -> {args.hostname_prefix}-{node_id}"
                )
            if not harvested.nodes:
                print(
                    "warning: no node hostnames found in the bundle; "
                    "pass --custom-strings to mask hostnames manually"
                )

        if args.scrub_cluster_name:
            aliases.update(cluster_aliases(harvested.clusters))
            custom_tlds = custom_tlds | cluster_tlds(harvested.clusters)
            for name in sorted(harvested.clusters):
                print(f"masking cluster name: {name} -> {aliases[name]}")
            if not harvested.clusters:
                print(
                    "warning: no cluster name found in the bundle; "
                    "pass --custom-strings to mask it manually"
                )

        if args.scrub_usernames:
            aliases.update(username_aliases(harvested.users))
            for uid, name in sorted(harvested.users.items()):
                print(f"masking username of user {uid}: {name} -> user-{uid}")
            if not harvested.users:
                print(
                    "warning: no usernames found in the bundle; "
                    "pass --custom-strings to mask them manually"
                )

        clean_tree(
            temp_dir,
            scrub_ports=args.scrub_ports,
            custom_tlds=custom_tlds,
            custom_strings=build_custom_strings(
                args.custom_strings, args.custom_string_replacement, aliases
            ),
            workers=args.threads,
        )
        with tarfile.open(args.output_tar, "w:gz") as tar:
            tar.add(temp_dir, arcname=".")
    finally:
        shutil.rmtree(temp_dir)

    minutes = (time.monotonic() - started) / 60
    print(f"Cleaned archive saved as {args.output_tar} ({minutes:.1f} minutes)")


if __name__ == "__main__":
    main()
