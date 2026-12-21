from urllib.parse import urlsplit
from contextlib import nullcontext
"""Bounded Redis Enterprise metadata inventory. Python 3.9+."""
import hashlib, argparse, base64, csv, getpass, html, http.client, json, os, re, socket, ssl, sys, time
from collections import Counter
from pathlib import Path

LENGTH = dict(string='STRLEN', hash='HLEN', list='LLEN', set='SCARD', zset='ZCARD', stream='XLEN')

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

class Client:
    def __init__(self,s,f,a):
        self.s,self.f,self.a = s,f,a
        self.end = time.monotonic()+a.max_duration
        self.next = 0

    def batch(self,cmds):
        result = []
        for i in range(0,len(cmds),self.a.max_ops):
            chunk = cmds[i:i+self.a.max_ops]
            wait = max(0,self.next-time.monotonic())
            if time.monotonic()+wait >= self.end:
                raise Failure('time_limit')
            time.sleep(wait)
            self.next = time.monotonic()+len(chunk)/self.a.max_ops
            self.s.sendall(b''.join(map(encode,chunk)))
            for _ in chunk:
                if time.monotonic() >= self.end:
                    raise Failure('time_limit')
                result.append(read(self.f))
        return result

    def one(self,*cmd):
        x = self.batch([cmd])[0]
        if isinstance(x,Reply):
            raise Failure(cmd[0]+'_'+str(x))
        return x

def bucket(t):
    if t == -1:
        return 'no expiry'
    for limit,name in [(60,'under 1m'),(300,'1-5m'),(1800,'5-30m'),(3600,'30-60m'),(86400,'1-24h')]:
        if t < limit:
            return name
    return '24h+'

def classify(key,typ,t,rules):
    words = set(re.findall(rb'[a-z0-9]+',key[:256].lower()))
    for label,(names,types,expiry) in rules.items():
        for name in names.split():
            if name.encode() in words:
                match = typ in types.split()
                fits = expiry=='any' or (expiry=='short' and 0<=t<=600) or (expiry=='expires' and t>=0)
                return name+':{...}',label if match else 'Unknown',('Medium' if fits else 'Low') if match else 'Unknown'
    return '{redacted}','Unknown','Unknown'

def inspect(c,keys,rules,rows,issues,lengths):
    replies = c.batch([(op,k) for k in keys for op in ('TYPE','TTL')])
    pending = []
    for k,raw,t in zip(keys,replies[::2],replies[1::2]):
        for op,v in [('TYPE',raw),('TTL',t)]:
            if isinstance(v,Reply):
                raise Failure(op+'_'+str(v))
        if raw==b'none' or t==-2:
            issues['missing_or_expired']+=1
            continue
        typ = raw.decode('ascii','replace').lower()
        if typ in ('rejson-rl','json'):
            typ='json'
        elif typ not in LENGTH:
            typ='other'
        row = (*classify(k,typ,t,rules),typ,bucket(t))
        if lengths and typ in LENGTH:
            pending.append(((LENGTH[typ],k),row))
        else:
            rows[row+('',)] += 1
    for ((cmd,k),row),v in zip(pending,c.batch([x for x,_ in pending])):
        if isinstance(v,Reply):
            issues[cmd+'_'+str(v)]+=1
            if str(v)=='WRONGTYPE':
                continue
            v=''
        elif v==0:
            # Missing keys can produce zero. Empty strings are also valid.
            check=c.one('TYPE',k)
            if check!=row[3].encode():
                issues['missing_or_changed']+=1
                continue
        rows[row+(v,)] += 1

DEFAULT_RULES = {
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

def progress(meta, done, target, draws):
    if not meta.get('_progress') or not target:
        return
    now=time.monotonic()
    tty=sys.stderr.isatty()
    if done < target and now-meta.get('_last',-100) < (0.5 if tty else 5):
        return
    meta['_last']=now
    blocks=20*done//target
    bar='#'*blocks+'-'*(20-blocks)
    line=f"[{bar}] {100*done//target:3}%  {done}/{target} sampled  {draws} draws  {now-meta['_start']:.0f}s"
    print(line,file=sys.stderr,end='\r' if tty else '\n',flush=True)

def sample(c,a,rules,rows,issues,meta):
    n = c.one('DBSIZE')
    meta['total_keys']=n
    target = min(a.sample_size,n)
    progress(meta,0,target,0)
    seen=set()
    attempts=0
    while sum(rows.values())<target and attempts<target*5:
        count=min(a.batch_size,target-sum(rows.values()),target*5-attempts)
        draws=c.batch([('RANDOMKEY',)]*count)
        attempts+=count
        keys=[]
        for k in draws:
            if isinstance(k,Reply):
                raise Failure('RANDOMKEY_'+str(k))
            if k is None:
                issues['empty_draw']+=1
            elif (digest := hashlib.sha256(k).digest()) not in seen:
                seen.add(digest)
                keys.append(k)
        inspect(c,keys,rules,rows,issues,a.lengths)
        progress(meta,sum(rows.values()),target,attempts)
        if sum(rows.values())<target:
            time.sleep(min(a.delay,max(0,c.end-time.monotonic())))
    return 'empty' if not n else 'complete' if sum(rows.values())==target else 'draw_limit'

def inventory(a):
    if a.host:
        return [dict(name=a.host,uid='direct',host=a.host,port=a.db_port,mode='direct')]
    try:
        u=urlsplit(a.cluster if '://' in a.cluster else 'https://'+a.cluster)
        if u.scheme!='https' or not u.hostname or u.username is not None or u.query or u.fragment or any(ch.isspace() for ch in a.cluster):
            raise ValueError
        if u.port is not None and a.port is not None and u.port!=a.port:
            raise Failure('Conflicting URL port and --port')
        a.cluster=u.hostname
        a.port=u.port if u.port is not None else a.port or 443
        path=u.path.rstrip('/')
        if not path.endswith('/v1/bdbs'):
            path+='/bdbs' if path.endswith('/v1') else '/v1/bdbs'
    except ValueError:
        raise Failure('Expected an HTTPS API URL or hostname without credentials or query parameters.')
    try:
        socket.getaddrinfo(a.cluster,a.port,type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise Failure(f'Cluster API DNS lookup failed for {a.cluster!r} on port {a.port} ({e.strerror}). Check management hostname, VPN and DNS.') from None
    password=a.clusterpassword or os.getenv('API_PASS') or getpass.getpass('Cluster API password: ')
    auth=base64.b64encode((a.username+':'+password).encode()).decode()
    api_ctx=ssl.create_default_context(cafile=a.api_ca)
    if a.cacert and not a.api_ca:
        api_ctx.load_verify_locations(cafile=a.cacert)
    conn=http.client.HTTPSConnection(a.cluster,a.port,timeout=10,context=api_ctx)
    try:
        conn.request('GET',path,headers={'Authorization':'Basic '+auth})
        r=conn.getresponse()
        if r.status!=200:
            raise Failure('inventory_HTTP_'+str(r.status))
        data=json.load(r)
    except socket.gaierror:
        raise Failure(f'Cluster API DNS lookup failed for {a.cluster!r}. Check VPN and DNS.') from None
    except ssl.SSLCertVerificationError as e:
        raise Failure(f'Cluster API certificate verification failed for {a.cluster}:{a.port} ({e.verify_message}). Check hostname and management CA.') from None
    except OSError as e:
        raise Failure(f'Cluster API connection to {a.cluster}:{a.port} failed ({type(e).__name__}). Check API port and network access.') from None
    finally:
        conn.close()
    result=[]
    for d in data:
        name=d['name']
        if a.database and name not in a.database:
            continue
        ep=next((e for e in d.get('endpoints') or [] if e.get('dns_name')), {})
        result.append(dict(name=name,uid=d['uid'],host=ep.get('dns_name'),port=ep.get('port') or d.get('port'),
            mode='Active-Active' if d.get('crdt') or d.get('crdt_guid') else 'Standard',
            memory_limit=d.get('memory_size'),eviction=d.get('eviction_policy'),persistence=d.get('data_persistence'),shards=d.get('shards_count')))
    if not result or set(a.database)-{x['name'] for x in result}:
        raise Failure('empty_inventory_or_unknown_database')
    return result

def profile(a,cfg,password):
    if not isinstance(cfg,dict) or set(cfg)-set('host port tls cacert cert key password_env user'.split()):
        raise Failure('invalid_database_profile')
    tls=cfg.get('tls',True)
    if type(tls)!=bool:
        raise Failure('tls_requires_boolean')
    cert,key=(cfg.get('cert'),cfg.get('key')) if 'cert' in cfg or 'key' in cfg else (a.cert,a.key) if tls else (None,None)
    ca=cfg.get('cacert',a.cacert if tls else None)
    if bool(cert)!=bool(key) or (not tls and (cert or ca)):
        raise Failure('invalid_tls_settings')
    if 'password_env' in cfg:
        env=cfg['password_env']
        if env is not None and (not isinstance(env,str) or not os.getenv(env)):
            raise Failure('database_password_variable_missing')
        password=os.getenv(env) if env else None
    user=cfg.get('user',a.db_user if password else None)
    if user and not password:
        raise Failure('database_user_requires_password')
    ctx=ssl.create_default_context(cafile=ca) if tls else None
    if ctx and hasattr(ssl, "VERIFY_X509_STRICT"):
        ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT

    if cert:
        ctx.load_cert_chain(cert,key)
    return ctx,user,password

def run_db(a,d,cfg,password,rules,rows,issues):
    ctx,user,pw=profile(a,cfg,password)
    host=cfg.get('host',d['host'])
    port=cfg.get('port',d['port'])
    if not host or not port:
        raise Failure('endpoint_override_required')
    with socket.create_connection((host,int(port)),timeout=5) as raw, (ctx.wrap_socket(raw,server_hostname=host) if ctx else nullcontext(raw)) as s, s.makefile('rb') as f:
        c=Client(s,f,a)
        if pw:
            c.one('AUTH',user,pw) if user else c.one('AUTH',pw)
        return sample(c,a,rules,rows,issues,d)

def safe(x):
    return "'"+x if isinstance(x,str) and x.lstrip().startswith(('=','+','-','@')) else x

def markdown(out,tables,errors,planned,rules=DEFAULT_RULES):
    def clean(x):
        return html.escape(' '.join(str(x).split())).replace('|','&#124;').replace('[','&#91;').replace(']','&#93;')
    summary=tables['cluster_summary'][1]
    completed=sum(row[4]=='complete' for row in summary)
    empty=sum(row[4]=='empty' for row in summary)
    lines=['# Redis use case discovery','',
           f'**{len(summary)} of {planned} databases processed** · {completed} complete · {empty} empty · {len(summary)-completed-empty} incomplete or failed',
           '',f'**{sum(row[3] for row in summary):,} keys sampled** across processed databases.',
           '', 'Use cases are estimates. Percentages describe sampled keys only. Review incomplete results and unknown patterns with the application owner.','']
    def table(title,headers,records):
        if not records:
            return
        lines.extend(['## '+title,'','| '+' | '.join(headers)+' |','| '+' | '.join(['---']*len(headers))+' |'])
        lines.extend('| '+' | '.join(clean(x) for x in row)+' |' for row in records)
        lines.append('')
    table('Database overview',['Database','Mode','Total keys','Sampled','Status','Leading candidate'],summary)
    table('Likely use cases',['Database','Candidate','Confidence','Keys','Sample share'],
          [[*row[:-1],str(row[-1])+'%'] for row in tables['usecase_analysis'][1]])
    for key,label in [('datatype_distribution','Data type'),('ttl_distribution','Remaining TTL')]:
        table(label+' distribution',['Database',label,'Keys'],tables[key][1])
    lines.extend(['## Observations and Recommendations',''])
    grouped={}
    for db,marker,typ,ttl,size,count,label,confidence in tables.get('key_patterns',([],[]))[1]:
        stats=grouped.setdefault(db,{}).setdefault(label,Counter())
        stats['total']+=count
        stats['missing']+=count*(ttl=='no expiry')
        stats['long']+=count*(ttl!='no expiry' and confidence=='Low')
    advice={
        'Locking':'Check that a failed worker cannot leave a lock indefinitely. Review lease expiry and owner-safe release.',
        'Caching':'Confirm how stale entries are invalidated and how cache growth is bounded.',
        'Session management':'Verify idle and absolute session timeouts with the application owner.',
        'Authentication':'Verify token lifetime and revocation handling.',
        'OTP':'Verify the code lifetime and single-use enforcement.',
        'Rate limiting':'Check the time window and how counters are reset.',
        'Idempotency':'Compare the retention period with the retry window.'}
    for db,mode,n,total,status,lead in summary:
        lines.extend(['### '+clean(db),''])
        if status=='empty':
            lines.extend(['No keys were present. Repeat during normal traffic if activity is expected.',''])
            continue
        if status!='complete':
            lines.extend([f'Incomplete sample ({clean(status)}). Review errors.log and retry before drawing conclusions.',''])
        if not total:
            continue
        lines.extend([f'Analyzed {total:,} sampled keys. The percentages below are within each candidate group.',''])
        for label,stats in sorted(grouped.get(db,{}).items(),key=lambda x:-x[1]['total']):
            k,m,long=stats['total'],stats['missing'],stats['long']
            hint=rules.get(label,('', '', 'any'))[2]
            msg=f"- **{clean(label)}** — {k:,} keys. {m:,} of {k:,} ({m/k:.1%}) had no expiry."
            if label=='Unknown':
                msg+=' Confirm naming conventions with the application owner before extending the classification rules.'
            elif hint=='any':
                msg+=' This rule accepts keys with or without expiry. No TTL discrepancy was found.'
            elif m or long:
                if long:
                    msg+=f' {long:,} had more than 10 minutes remaining. For synthetic data, the loader defaults to one hour. Use `--ttl 600` to test this short-lived rule.'
                msg+=' '+advice.get(label,'Confirm the intended expiry policy with the application owner.')
            else:
                msg+=' All sampled keys in this group matched the TTL rule.'
            lines.append(msg)
        lines.append('')
    if errors:
        lines.extend(['## Issues','']+['- '+clean(e) for e in errors])
    temp=out/'summary.md.tmp'
    temp.write_text('\n'.join(lines)+'\n',encoding='utf-8')
    temp.replace(out/'summary.md')

def report(out,tables,errors):
    page=['<meta charset="utf-8"><style>body{font:15px system-ui;margin:3%}th,td{padding:6px;border-bottom:1px solid #ddd;text-align:left}th{background:#164458;color:white}</style><h1>Redis use case discovery</h1><p>Sample counts only. Labels are hypotheses. TTL is remaining lifetime. Length is bytes for strings and entry count for collections. Blank means unavailable or disabled.</p>']
    for name,(header,records) in tables.items():
        page.append('<h2>'+name.replace('_',' ').title()+'</h2><table>')
        with (out/(name+'.csv')).open('w',newline='') as f:
            w=csv.writer(f)
            for i,row in enumerate([header]+records):
                w.writerow(map(safe,row))
                tag='td' if i else 'th'
                page.append('<tr>'+''.join(f'<{tag}>{html.escape(str(x))}</{tag}>' for x in row)+'</tr>')
        page.append('</table>')
    (out/'redis_usecase_report.html').write_text(''.join(page),encoding='utf8')
    (out/'errors.log').write_text(''.join(errors))

def main():
    p=argparse.ArgumentParser(description=__doc__)
    group=p.add_mutually_exclusive_group(required=True)
    group.add_argument('--host')
    group.add_argument('--cluster')
    for flag in ('username','cacert','cert','key','db-user','overrides'):
        p.add_argument('--'+flag)
    p.add_argument('--clusterpassword',help='API password only. Omit to use API_PASS or hidden prompt.')
    p.add_argument('--db-config',help='JSON database profiles. Only listed databases are contacted.')
    p.add_argument('--api-ca',help='Override management trust (default system trust plus --cacert).')
    p.add_argument('--database',action='append',default=[])
    p.add_argument('--lengths',action='store_true',help='Also measure string bytes or collection entry counts. Off by default.')
    p.add_argument('--rules',help='Custom rules JSON. Defaults to adjacent rules.json or built-in rules.')
    p.add_argument('--output',default='reports-'+time.strftime('%Y%m%d-%H%M%S'))
    p.add_argument('--port',type=int,default=None,help='Cluster REST API port (default 443).')
    p.add_argument('--db-port',type=int,default=443,help='Direct --host port (default 443).')
    p.add_argument('--batch-size',type=int,default=10,help='Random key draws per batch (default 10, max 100).')
    p.add_argument('--sample-size',type=int,default=100,help='Target unique usable keys per database (default 100, max 5000).')
    p.add_argument('--max-ops',type=int,default=50,help='Average Redis commands per second to target (default 50, bursts possible).')
    p.add_argument('--max-duration',type=int,default=300,help='Sampling time budget per database in seconds (default 300).')
    p.add_argument('--delay',type=float,default=.25,help='Pause between sampling batches in seconds (default 0.25).')
    p.add_argument('--no-progress',action='store_true',help='Suppress live sampling progress.')
    a=p.parse_args()
    if a.cluster and not a.username or bool(a.cert)!=bool(a.key) or a.host and a.database:
        p.error('Cluster requires --username. Supply cert/key together. --database requires --cluster.')
    if min(a.max_ops,a.max_duration,a.batch_size,a.sample_size)<1 or a.sample_size>5000 or a.batch_size>100 or not 0<=a.delay<=60:
        p.error('Use positive limits, sample <=5000, batch <=100 and delay 0..60.')
    os.umask(0o077)
    path=Path(a.rules) if a.rules else Path(__file__).with_name('rules.json')
    rules=json.loads(path.read_text()) if a.rules or path.exists() else DEFAULT_RULES
    if a.db_config and a.overrides:
        p.error('Choose --db-config or --overrides.')
    config=a.db_config or a.overrides
    overrides=json.loads(Path(config).read_text()) if config else {}
    if not isinstance(overrides,dict) or any(not isinstance(v,dict) for v in overrides.values()):
        raise Failure('Expected JSON object mapping database names to profiles.')
    dbs=inventory(a)
    if a.db_config:
        selected={d['name'] for d in dbs}
        if a.database and selected-set(overrides):
            raise Failure('Requested database missing from --db-config')
        if not a.database and set(overrides)-selected:
            raise Failure('Unknown database in --db-config. Check exact database names.')
        dbs=[d for d in dbs if d['name'] in overrides]
        if not dbs:
            raise Failure('No matching database profiles')
    pw=os.getenv('DB_PASS')
    if pw is None and any('password_env' not in overrides.get(d['name'],{}) for d in dbs):
        pw=getpass.getpass('Database password (blank for cert only): ')
    out=Path(a.output)
    out.mkdir(parents=True,exist_ok=False)
    tables={n:(h.split(),[]) for n,h in [
        ('cluster_summary','database mode total_keys sampled status leading_candidate'),
        ('database_details','database uid memory_limit eviction persistence shards'),
        ('key_patterns','database marker type remaining_ttl length count candidate confidence'),
        ('datatype_distribution','database type count'),('ttl_distribution','database remaining_ttl count'),
        ('usecase_analysis','database candidate confidence count sample_percent')]}
    errors=[]
    failed=False
    print('Report directory:',out,flush=True)
    for index,d in enumerate(dbs,1):
        if not a.no_progress:
            print(f"[{index}/{len(dbs)}] Connecting to {ascii(d['name'])}",file=sys.stderr,flush=True)
            d.update(_progress=True,_start=time.monotonic())
        name=d['name']
        rows,issues=Counter(),Counter()
        try:
            status=run_db(a,d,overrides.get(name,{}),pw,rules,rows,issues)
        except ssl.SSLCertVerificationError as e:
            status=f'Database TLS verification failed (code {e.verify_code}): {e.verify_message}'
            issues['SSLCertVerificationError']+=1
        except socket.gaierror:
            endpoint=overrides.get(name,{}).get('host',d['host'])
            status=f'Database DNS lookup failed for {ascii(endpoint)}. Check DNS or --overrides.'
            issues[status]+=1
        except (Failure,OSError,ValueError,KeyError,TypeError) as e:
            status=str(e) if isinstance(e,Failure) else type(e).__name__
            issues[status]+=1
        total=sum(rows.values())
        uses,types,ttls=Counter(),Counter(),Counter()
        for (marker,label,confidence,typ,ttl,size),count in rows.items():
            tables['key_patterns'][1].append([name,marker,typ,ttl,size,count,label,confidence])
            uses[label,confidence]+=count
            types[typ]+=count
            ttls[ttl]+=count
        for (label,confidence),count in uses.most_common():
            tables['usecase_analysis'][1].append([name,label,confidence,count,round(100*count/total,2)])
        for table,counts in [('datatype_distribution',types),('ttl_distribution',ttls)]:
            tables[table][1].extend([name,k,v] for k,v in counts.most_common())
        tables['cluster_summary'][1].append([name,d['mode'],d.get('total_keys',''),total,status,uses.most_common(1)[0][0][0] if uses else 'Unassessed'])
        tables['database_details'][1].append([name]+[d.get(k,'') for k in 'uid memory_limit eviction persistence shards'.split()])
        errors.extend(f"{ascii(name)} {k} {v}\n" for k,v in issues.items())
        failed |= status not in ('complete','empty') or any(k.endswith(('NOPERM','ERR','server_error')) for k in issues)
        if sys.stderr.isatty() and '_last' in d:
            print(file=sys.stderr)
        print(ascii(name),status,total,'sampled',dict(issues),flush=True)
        report(out,tables,errors)
        markdown(out,tables,errors,len(dbs),rules)
    print(out)
    return int(failed)

if __name__=='__main__':
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as exc:
        sys.exit(str(exc) if isinstance(exc,Failure) else 'Check configuration, TLS, inventory or output path: '+type(exc).__name__)
