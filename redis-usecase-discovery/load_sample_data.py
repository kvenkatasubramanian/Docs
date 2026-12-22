#!/usr/bin/env python3
"""Load synthetic data into a dedicated Redis test database. Python 3.9+."""
import argparse, getpass, json, os, random, secrets, socket, ssl, struct, sys
from pathlib import Path
import base64, http.client
from urllib.parse import urlsplit

RULES = {
 "Rate limiting":["ratelimit ratelimiter throttle quota","string hash zset","short"],
 "Session management":["session sessions sess","string hash json","expires"],
 "Ranking":["leaderboard leaderboardglobal ranking ranks","zset","any"],
 "Caching":["cache cached caches","string hash json","expires"],
 "OTP":["otp","string hash","short"],
 "Authentication":["token tokens jwt","string hash","expires"],
 "Shopping cart":["cart basket","hash json string","any"],
 "Locking":["lock mutex","string","short"],
 "Queue":["queue jobs","list zset stream","any"],
 "Events":["events stream","stream","any"],
 "Counters":["counter counters","string hash","any"],
 "Membership":["members membership","set","any"],
 "Geospatial":["geo locations","zset","any"],
 "Idempotency":["idempotency dedup","string hash set","expires"],
 "Profile":["profile profiles","hash json","any"],
 "Vector search":["embedding embeddings vector","hash json","any"]
}
class Failure(Exception):
    pass

class Reply(Exception):
    pass

def read(f):
    line = f.readline(8192)
    if not line.endswith(b'\r\n'):
        raise Failure('connection_closed_or_invalid_reply')
    kind, data = line[:1], line[1:-2]
    if kind == b'-':
        code = data.split(b' ')[0].decode('ascii','ignore')
        return Reply(code if code in ('WRONGTYPE','NOPERM','NOAUTH','WRONGPASS','MOVED','ASK','LOADING','CLUSTERDOWN','BUSY','ERR') else 'server_error')
    if kind == b'+':
        return data
    if kind == b':':
        return int(data)
    if kind == b'$':
        n = int(data)
        if n == -1:
            return None
        if 0 <= n <= 8388608:
            body = f.read(n)
            if len(body) == n and f.read(2) == b'\r\n':
                return body
    raise Failure('unexpected_or_oversize_reply')

def encode(cmd):
    parts = [x if isinstance(x,bytes) else str(x).encode() for x in cmd]
    return b'*%d\r\n'%len(parts) + b''.join(b'$%d\r\n'%len(x)+x+b'\r\n' for x in parts)


# One key per atomic script. Never append to or replace an existing key.
CREATE = """if redis.call('EXISTS',KEYS[1]) ~= 0 then return 0 end
redis.call(ARGV[2],KEYS[1],unpack(ARGV,3))
return redis.call('EXPIRE',KEYS[1],ARGV[1])"""
TYPES = dict(SET='string',HSET='hash',GEOADD='zset',ZADD='zset',
             RPUSH='list',SADD='set',XADD='stream')
def payload(label,i):
    user=f'u{i}'
    if label=='Vector search':
        rng=random.Random(i)
        return ('HSET','title',f'item {i}','embedding',struct.pack('<8f',*(rng.uniform(-1,1) for _ in range(8))))
    return {
        'Rate limiting':('SET',1+i%99),
        'Session management':('HSET','user',user,'state','active'),
        'Ranking':('ZADD',i,user,i+5,f'u{i+1}'),
        'Caching':('SET',json.dumps(dict(product=i,price=12.50))),
        'OTP':('SET',f'{i%1000000:06d}'),
        'Authentication':('SET',f'synthetic-token-{i}'),
        'Shopping cart':('HSET','sku1',2,'sku2',1),
        'Locking':('SET',f'worker-{i}'),
        'Queue':('RPUSH',f'job-{i}-a',f'job-{i}-b'),
        'Events':('XADD','*','event','checkout','user',user),
        'Counters':('SET',i),
        'Membership':('SADD',user,f'u{i+1}'),
        'Geospatial':('GEOADD',-87.63,41.88,f'place-{i}'),
        'Idempotency':('SET',f'processed-{i}'),
        'Profile':('HSET','id',user,'tier','silver')
    }[label]

def discover(a):
    u=urlsplit(a.cluster if '://' in a.cluster else 'https://'+a.cluster)
    if u.scheme!='https' or not u.hostname or u.username is not None or u.query or u.fragment:
        raise Failure('Use an HTTPS management URL without embedded credentials.')
    path=u.path.rstrip('/')
    if not path.endswith('/v1/bdbs'):
        path+='/bdbs' if path.endswith('/v1') else '/v1/bdbs'
    ctx=ssl.create_default_context(cafile=a.api_ca)
    if not a.api_ca and a.cacert:
        ctx.load_verify_locations(cafile=a.cacert)
    conn=http.client.HTTPSConnection(u.hostname,u.port or 443,context=ctx,timeout=10)
    password=os.getenv('API_PASS') or getpass.getpass('Cluster API password: ')
    if not password:
        raise Failure('Cluster API password required')
    auth=base64.b64encode((a.username+':'+password).encode()).decode()
    try:
        conn.request('GET',path,headers={'Authorization':'Basic '+auth})
        response=conn.getresponse()
        if response.status!=200:
            raise Failure(f'Cluster inventory HTTP {response.status}. Check URL and database list permissions.')
        items=json.load(response)
    except ssl.SSLCertVerificationError as exc:
        raise Failure(f'Cluster TLS: {exc.verify_message}. Check --api-ca and management hostname.') from None
    except (ValueError,http.client.HTTPException):
        raise Failure('Invalid API response. Check the management HTTPS URL.') from None
    except OSError as exc:
        raise Failure('Cluster connection failed: '+type(exc).__name__) from None
    finally:
        conn.close()
    if not isinstance(items,list):
        raise Failure('Expected an inventory list from GET /v1/bdbs')
    matches=[d for d in items if isinstance(d,dict) and d.get('name')==a.database]
    if len(matches)!=1:
        raise Failure('Expected exactly one visible database with that exact name')
    db=matches[0]
    endpoints=set()
    for e in db.get('endpoints') or []:
        if not isinstance(e,dict):
            continue
        host=e.get('dns_name')
        port=str(e.get('port') or db.get('port') or '')
        if isinstance(host,str) and host and port.isdecimal() and 0<int(port)<65536:
            endpoints.add((host,int(port)))
    if len(endpoints)!=1:
        raise Failure('No unique advertised DNS endpoint. Use --host and --db-port directly.')
    host,port=endpoints.pop()
    print(f'Discovered {a.database!r} at {host!r} port {port}',flush=True)
    return host,port

def main():
    p=argparse.ArgumentParser(description=__doc__)
    for flag in ('host','cacert','cert','key','db-user','usecase'):
        p.add_argument('--'+flag)
    p.add_argument('--db-port',type=int,help='Direct database port (default 443)')
    p.add_argument('--cluster',help='HTTPS cluster API URL, default port 443')
    p.add_argument('--username',help='Cluster API username. Use API_PASS or the hidden prompt.')
    p.add_argument('--database',help='Exact database name to discover')
    p.add_argument('--api-ca',help='Separate management API CA file')
    p.add_argument('--discover-only',action='store_true',help='Show endpoint without connecting to Redis or writing keys')
    p.add_argument('--sample-keys',type=int,default=1000)
    p.add_argument('--ttl',type=int,default=3600,help='Expiration in seconds for every new key (default 3600)')
    p.add_argument('--list-usecases',action='store_true')
    p.add_argument('--relax-x509-strict',action='store_true',help='Legacy CA compatibility for verification error 92')
    p.add_argument('--dry-run',action='store_true',help='Preview locally without opening a connection')
    p.add_argument('--rules',type=Path)
    a=p.parse_args()
    path=a.rules or Path(__file__).with_name('rules.json')
    rules=json.loads(path.read_text()) if a.rules or path.exists() else RULES
    labels=[name for name in rules if name in RULES]
    if a.list_usecases:
        print(*labels,sep='\n')
        return 0
    if a.cluster:
        if a.host or a.db_port is not None or not a.username or not a.database:
            p.error('--cluster requires --username and --database and cannot be combined with --host or --db-port')
    elif a.username or a.database or a.api_ca or a.discover_only:
        p.error('Management options require --cluster')
    if a.discover_only:
        if a.dry_run:
            p.error('Choose --discover-only or --dry-run')
        discover(a)
        return 0
    if a.db_port is None:
        a.db_port=443
    label=next((x for x in labels if x.casefold()==(a.usecase or '').strip().casefold()),None)
    if not label:
        p.error('Choose a supported --usecase with --list-usecases')
    if a.sample_keys<1 or not 1<=a.db_port<=65535 or bool(a.cert)!=bool(a.key):
        p.error('Check count, port and paired certificate/key.')
    if not (a.host or a.cluster or a.dry_run):
        p.error('Specify --host or --cluster')
    markers,types,expiry=rules[label]
    marker=markers.split()[0]
    kind=TYPES[payload(label,1)[0]]
    if kind not in types.split() or not marker.isascii() or not marker.isalnum():
        p.error('Rule incompatible with built-in data generator')
    if not 1 <= a.ttl <= 2147483647:
        p.error('--ttl must be between 1 and 2147483647 seconds')
    ttl=a.ttl
    prefix=f'sample:{marker}:{secrets.token_hex(12)}:'
    print(f'{label} | {kind} | {a.sample_keys} keys | TTL {ttl}s | {prefix}*',flush=True)
    if a.dry_run:
        return 0
    if a.cluster:
        a.host,a.db_port=discover(a)
    ctx=ssl.create_default_context(cafile=a.cacert)
    if a.relax_x509_strict:
        ctx.verify_flags &= ~getattr(ssl,'VERIFY_X509_STRICT',0)
        print('Legacy CA compatibility enabled. Hostname and chain verification remain enabled.',file=sys.stderr)
    if a.cert:
        ctx.load_cert_chain(a.cert,a.key)
    password=os.getenv('DB_PASS')
    if password is None:
        password=getpass.getpass('Database password (blank for certificate only): ')
    if a.db_user and not password:
        p.error('--db-user requires a password')
    done=0
    try:
        with socket.create_connection((a.host,a.db_port),timeout=10) as raw, ctx.wrap_socket(raw,server_hostname=a.host) as sock, sock.makefile('rb') as f:
            if password:
                sock.sendall(encode(('AUTH',a.db_user,password) if a.db_user else ('AUTH',password)))
                reply=read(f)
                if reply!=b'OK':
                    raise Failure('AUTH failed: '+str(reply))
            for start in range(1,a.sample_keys+1,25):
                ids=range(start,min(start+25,a.sample_keys+1))
                sock.sendall(b''.join(encode(('EVAL',CREATE,1,prefix+str(i),ttl,*payload(label,i))) for i in ids))
                replies=[read(f) for i in ids]
                done+=replies.count(1)
                for v in replies:
                    if v!=1:
                        raise Failure('Key collision or expiry failure' if v==0 else f'Write failed ({v}). Check EVAL and Redis command permissions.')
                print(f'{done}/{a.sample_keys} created ({100*done//a.sample_keys}%)',end='\r' if sys.stdout.isatty() else '\n',flush=True)
    finally:
        print(f'\nConfirmed writes: {done}/{a.sample_keys}. Prefix: {prefix}')
    return 0

if __name__=='__main__':
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except (Failure,OSError,ValueError,IndexError,TypeError) as exc:
        sys.exit(f'{type(exc).__name__}: {exc}')
