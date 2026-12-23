"""Sample one Redis database over TLS and report likely use cases."""
import inspect as introspection
import hashlib, argparse, csv, html, os, re, socket, ssl, sys, time
from collections import Counter
from pathlib import Path

LENGTH = dict(string='STRLEN', hash='HLEN', list='LLEN', set='SCARD', zset='ZCARD', stream='XLEN')

class Failure(Exception):
    pass

class Reply(Exception):
    pass

class Client:
    def __init__(self,db,a):
        self.db,self.a = db,a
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
            with self.db.pipeline(transaction=False) as pipe:
                for cmd in chunk:
                    pipe.execute_command(*cmd)
                replies=pipe.execute(raise_on_error=False)
            if time.monotonic() >= self.end:
                raise Failure('time_limit')
            for v in replies:
                if isinstance(v,Exception):
                    code=str(v).split(' ',1)[0]
                    if type(v).__name__=='NoPermissionError':
                        code='NOPERM'
                    v=Reply(code if code in ('NOPERM','WRONGTYPE','ERR','NOAUTH') else 'server_error')
                result.append(v)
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
    accepted=[]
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
            accepted.append((k,typ,row[0],''))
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
        accepted.append((k,row[3],row[0],v))
    return accepted
def measure(c,accepted,a,issues):
    if not accepted or a.memory_blocked:
        return
    replies=c.batch([('MEMORY USAGE',k,'SAMPLES',5) for k,_,_,_ in accepted])
    for (k,typ,marker,length),v in zip(accepted,replies):
        if isinstance(v,Reply):
            issues['MEMORY_USAGE_'+str(v)]+=1
            a.memory_blocked=True
            continue
        if v is None:
            issues['memory_key_missing']+=1
            continue
        ref=marker+' #'+hashlib.sha256(k).hexdigest()[:16]
        if a.show_key_names:
            ref=ascii(k.decode('utf-8','backslashreplace'))[1:-1]
        a.measured.append((v,typ,ref,length))

def add_metrics(tables,a,types):
    measured=sorted(a.measured,reverse=True,key=lambda r:r[0])
    by_type={t:[] for t in types}
    bins=['Under 1 KiB','1 to <4 KiB','4 to <16 KiB','16 to <64 KiB','64 to <256 KiB','256 KiB to <1 MiB','1 MiB and above']
    counts=[0]*len(bins)
    for record in measured:
        size,typ,ref,length=record
        by_type[typ].append(record)
        counts[sum(size>=limit*1024 for limit in (1,4,16,64,256,1024))]+=1
    def stats(t,n,items):
        sizes=[row[0] for row in items]
        return [t,n,len(items),round(sum(sizes)/len(sizes),2) if sizes else 'N/A']
    tables['sample_memory_summary']=(['type','sampled_keys','measured_keys','average_bytes'],
        [stats('All',sum(types.values()),measured)]+[stats(t,types[t],items) for t,items in by_type.items()])
    header=['memory_bytes','type','key_reference','string_bytes_or_entries']
    tables['top_memory_keys']=(header,measured[:a.top])
    tables['largest_by_type']=(header,[v[0] for v in by_type.values() if v])
    tables['key_size_distribution']=(['memory_range','measured_keys','percent'],
        [[label,n,round(100*n/len(measured),2)] for label,n in zip(bins,counts)] if measured else [])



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
        accepted=inspect(c,keys,rules,rows,issues,a.lengths)
        if a.memory:
            measure(c,accepted,a,issues)
        progress(meta,sum(rows.values()),target,attempts)
        if sum(rows.values())<target:
            time.sleep(min(a.delay,max(0,c.end-time.monotonic())))
    return 'empty' if not n else 'complete' if sum(rows.values())==target else 'draw_limit'

def build_redis_client(a, redis, password):
    config=dict(host=a.host,port=a.db_port,decode_responses=False,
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
        if 'ssl_exclude_verify_flags' in introspection.signature(redis.connection.SSLConnection.__init__).parameters:
            config['ssl_exclude_verify_flags']=[flag]
        elif ssl.create_default_context().verify_flags & flag:
            raise Failure('Upgrade redis-py for ssl_exclude_verify_flags support: python -m pip install --upgrade redis')
    return redis.Redis(**config)


def run_db(a,d,password,rules,rows,issues):
    import redis
    import redis.connection
    try:
        with build_redis_client(a,redis,password) as db:
            if not db.ping():
                raise Failure('PING failed')
            if a.ping_only:
                return 'PONG'
            return sample(Client(db,a),a,rules,rows,issues,d)
    except redis.exceptions.RedisError as exc:
        reason=type(exc).__name__
        if 'CERTIFICATE_VERIFY_FAILED' in str(exc):
            reason+=' Check CA, hostname and certificate validity'
        raise Failure(reason) from None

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
    if 'sample_memory_summary' in tables:
        lines.extend(['## Sampled key memory','',
            'Ranked by estimated memory in bytes. Averages and percentages exclude missing measurements. Check measured counts for coverage.',''])
        for key in ('sample_memory_summary','top_memory_keys','largest_by_type','key_size_distribution'):
            headers,data=tables[key]
            table(key.replace('_',' ').title(),[h.replace('_',' ').capitalize() for h in headers],data)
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
    conn=p.add_argument_group('Database connection')
    conn.add_argument('--host',default=os.getenv('REDIS_HOST'),help='Redis database hostname')
    conn.add_argument('--db-port',type=int,default=os.getenv('REDIS_PORT') or 443,help='Database port (default 443)')
    conn.add_argument('--cacert',default=os.getenv('REDIS_CA_CERT'),help='Trusted CA certificate')
    conn.add_argument('--cert',default=os.getenv('REDIS_CLIENT_CERT'),help='Client certificate')
    conn.add_argument('--key',default=os.getenv('REDIS_CLIENT_KEY'),help='Client private key')
    conn.add_argument('--relax-x509-strict',action='store_true',help='Legacy CA compatibility for error 92')
    group=p.add_argument_group('Sampling')
    group.add_argument('--sample-size',type=int,default=100,help='Target unique keys (default 100, maximum 5000)')
    group.add_argument('--batch-size',type=int,default=10,help='Random draws per batch (default 10, maximum 100)')
    group.add_argument('--max-ops',type=int,default=50,help='Target Redis commands per second (default 50)')
    group.add_argument('--delay',type=float,default=.25,help='Seconds between batches (default 0.25)')
    group.add_argument('--max-duration',type=int,default=300,help='Sampling budget in seconds (default 300)')
    group.add_argument('--lengths',action='store_true',help='Include string sizes and collection lengths')
    group.add_argument('--memory',action='store_true',help='Sample memory usage and lengths, including top keys')
    group.add_argument('--top',type=int,default=10,help='Number of largest measured keys to report (default 10)')
    group.add_argument('--show-key-names',action='store_true',help='Include sensitive key names in memory rankings')
    p.add_argument_group('Reporting').add_argument('--output',default='reports-'+time.strftime('%Y%m%d-%H%M%S'),help='New report directory')
    p.add_argument_group('Utilities').add_argument('--ping-only',action='store_true',help='Test connectivity without sampling or creating reports')
    a=p.parse_args()
    if a.top<1 or (not a.memory and (a.show_key_names or a.top!=10)):
        p.error('Use --memory with a positive --top or --show-key-names')
    a.measured=[]
    a.memory_blocked=False
    a.lengths=a.lengths or a.memory
    if not a.host or not 1<=a.db_port<=65535 or bool(a.cert)!=bool(a.key):
        p.error('Specify --host or REDIS_HOST, a valid port and matching cert/key options.')
    if min(a.max_ops,a.max_duration,a.batch_size,a.sample_size)<1 or a.sample_size>5000 or a.batch_size>100 or not 0<=a.delay<=60:
        p.error('Use positive limits, sample <=5000, batch <=100 and delay 0..60.')
    try:
        import redis
    except ImportError:
        raise Failure('Install redis-py with python -m pip install --upgrade redis')
    os.umask(0o077)
    rules=DEFAULT_RULES
    pw=os.getenv('REDIS_PASSWORD',os.getenv('DB_PASS')) or None
    out=Path(a.output)
    if not a.ping_only: out.mkdir(parents=True,exist_ok=False)
    tables={n:(h.split(),[]) for n,h in [
        ('cluster_summary','database mode total_keys sampled status leading_candidate'),
        ('database_details','database uid memory_limit eviction persistence shards'),
        ('key_patterns','database marker type remaining_ttl length count candidate confidence'),
        ('datatype_distribution','database type count'),('ttl_distribution','database remaining_ttl count'),
        ('usecase_analysis','database candidate confidence count sample_percent')]}
    errors=[]
    failed=False
    if not a.ping_only: print('Report directory:',out,flush=True)
    name=a.host
    print(f'Connecting to {ascii(name)} on port {a.db_port}',file=sys.stderr,flush=True)
    d=dict(mode='direct',_progress=True,_start=time.monotonic())
    rows,issues=Counter(),Counter()
    try:
        status=run_db(a,d,pw,rules,rows,issues)
    except ssl.SSLCertVerificationError as e:
        status=f'Database TLS verification failed (code {e.verify_code}): {e.verify_message}'
        issues['SSLCertVerificationError']+=1
    except socket.gaierror:
        endpoint=name
        status=f'Database DNS lookup failed for {ascii(endpoint)}. Check DNS and hostname.'
        issues[status]+=1
    except (Failure,OSError,ValueError,KeyError,TypeError) as e:
        status=str(e) if isinstance(e,Failure) else type(e).__name__
        issues[status]+=1
    if a.ping_only:
        print(ascii(name),status,flush=True)
        return int(status!='PONG')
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
    if a.memory:
        add_metrics(tables,a,types)
        if a.memory_blocked:
            print('Memory checks stopped after a Redis error. See errors.log.',file=sys.stderr)
            failed=True
    report(out,tables,errors)
    markdown(out,tables,errors,1,rules)
    if not a.ping_only: print(out)
    return int(failed)

if __name__=='__main__':
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as exc:
        sys.exit(str(exc) if isinstance(exc,Failure) else 'Check configuration, TLS or output path: '+type(exc).__name__)
