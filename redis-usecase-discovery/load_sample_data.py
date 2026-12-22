#!/usr/bin/env python3
"""Load synthetic data into a dedicated Redis test database. Python 3.9+."""
import argparse, json, os, random, secrets, inspect, ssl, struct, sys
from pathlib import Path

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

def build_redis_client(a, redis):
    password=os.getenv('REDIS_PASSWORD',os.getenv('DB_PASS')) or None
    config=dict(host=a.host,port=a.db_port,decode_responses=True,
                socket_timeout=10,socket_connect_timeout=10)
    if password:
        config['password']=password
    files={'ssl_ca_certs':a.cacert,'ssl_certfile':a.cert,'ssl_keyfile':a.key}
    config.update(ssl=True,ssl_cert_reqs='required',ssl_check_hostname=True)
    for name,value in files.items():
        if value:
            if not Path(value).is_file():
                raise Failure(f'Cannot find {name} file: {value}')
            config[name]=value
    strict=os.getenv('REDIS_SSL_STRICT','')
    if strict not in ('','0','1'):
        raise Failure('REDIS_SSL_STRICT must be 0 or 1')
    if a.relax_x509_strict and strict=='1':
        raise Failure('Conflicting strict verification settings')
    flag=getattr(ssl,'VERIFY_X509_STRICT',None)
    if flag and (a.relax_x509_strict or strict=='0'):
        if 'ssl_exclude_verify_flags' in inspect.signature(redis.connection.SSLConnection.__init__).parameters:
            config['ssl_exclude_verify_flags']=[flag]
        elif ssl.create_default_context().verify_flags & flag:
            raise Failure('Upgrade redis-py for ssl_exclude_verify_flags support: python -m pip install --upgrade redis')
    return redis.Redis(**config)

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

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--host',help='Redis database hostname')
    p.add_argument('--db-port',type=int,help='Redis port (default 443)')
    p.add_argument('--cacert',help='Trusted CA certificate')
    p.add_argument('--cert',help='Client certificate for mTLS')
    p.add_argument('--key',help='Client private key for mTLS')
    p.add_argument('--usecase',help='Sample data type from --list-usecases')
    p.add_argument('--sample-keys',type=int,default=1000,help='Keys to create (default 1000)')
    p.add_argument('--ttl',type=int,default=3600,help='Lifetime in seconds (default 3600)')
    p.add_argument('--relax-x509-strict',action='store_true',help='Legacy CA compatibility for error 92')
    p.add_argument('--list-usecases',action='store_true',help='List supported use cases')
    p.add_argument('--dry-run',action='store_true',help='Preview without connecting')
    p.add_argument('--ping-only',action='store_true',help='Test connectivity without writing')
    a=p.parse_args()
    for field,env in [('cacert','REDIS_CA_CERT'),('cert','REDIS_CLIENT_CERT'),('key','REDIS_CLIENT_KEY')]:
        if not getattr(a,field):
            setattr(a,field,os.getenv(env) or None)
    if a.list_usecases:
        print(*RULES,sep='\n')
        return 0
    a.host=a.host or os.getenv('REDIS_HOST')
    if a.db_port is None:
        a.db_port=int(os.getenv('REDIS_PORT') or 443)
    if a.ping_only and a.dry_run:
        p.error('Choose --ping-only or --dry-run')
    label=next((x for x in RULES if x.casefold()==(a.usecase or '').strip().casefold()),None)
    if not label and not a.ping_only:
        p.error('Choose a supported --usecase with --list-usecases')
    if a.sample_keys<1 or not 1<=a.db_port<=65535 or bool(a.cert)!=bool(a.key):
        p.error('Check count, port and paired certificate/key.')
    if not (a.host or a.dry_run):
        p.error('Specify --host or REDIS_HOST')
    if not a.ping_only:
        markers,types,expiry=RULES[label]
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
    try:
        import redis
        import redis.connection
    except ImportError:
        raise Failure('Install redis-py with: python -m pip install --upgrade redis')
    done=0
    try:
        with build_redis_client(a,redis) as client:
            print(f'Pinging Redis at {a.host}:{a.db_port}...',flush=True)
            if not client.ping():
                raise Failure('PING failed')
            print('PONG',flush=True)
            if a.ping_only:
                return 0
            for start in range(1,a.sample_keys+1,25):
                ids=range(start,min(start+25,a.sample_keys+1))
                with client.pipeline(transaction=False) as pipe:
                    for i in ids:
                        pipe.eval(CREATE,1,prefix+str(i),ttl,*payload(label,i))
                    replies=pipe.execute(raise_on_error=False)
                done+=replies.count(1)
                for v in replies:
                    if v!=1:
                        raise Failure('Key collision or expiry failure' if v==0 else f'Write failed ({v}). Check EVAL and Redis command permissions.')
                print(f'{done}/{a.sample_keys} created ({100*done//a.sample_keys}%)',end='\r' if sys.stdout.isatty() else '\n',flush=True)
    except redis.exceptions.RedisError as exc:
        raise Failure(f'{type(exc).__name__}: {exc}') from None
    finally:
        if not a.ping_only:
            print(f'\nConfirmed writes: {done}/{a.sample_keys}. Prefix: {prefix}')
    return 0

if __name__=='__main__':
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except (Failure,OSError,ValueError,IndexError,TypeError) as exc:
        sys.exit(f'{type(exc).__name__}: {exc}')
