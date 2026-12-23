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

def confidence_band(score):
    return 'High' if score>=90 else 'Medium' if score>=70 else 'Low' if score>=40 else 'Unknown'

def classify(key,rules):
    words=set(re.findall(rb'[a-z0-9]+',key[:256].lower()))
    for label,(names,_,_) in rules.items():
        for name in names.split():
            if name.encode() in words:
                return name+':{...}',label
    return '{redacted}','Unknown'

def score_key(label,typ,seconds,length,rules,stats):
    if label not in rules:
        return 0
    _,types,hint=rules[label]
    match=typ in types.split()
    fits=hint=='any' or (hint=='short' and 0<=seconds<=600) or (hint=='expires' and seconds>=0)
    support=False
    if match and isinstance(length,int):
        stats['checked']+=1
        if typ=='string':
            if label=='OTP':
                support=4<=length<=8
            elif label in ('Counters','Rate limiting'):
                support=1<=length<=20
        elif typ=='hash':
            support=length>=2
        else:
            support=length>=1
    stats['type_ok']+=int(match)
    stats['ttl_ok']+=int(fits)
    stats['extra']+=int(support)
    stats['long']+=int(hint=='short' and seconds>600)
    return 40+30*match+20*fits+10*support

def explain(label,stats,n,levels,rules):
    if label not in rules:
        return 'No recognized name marker. The use case is unknown.'
    hint=rules[label][2]
    ttl={'any':'any TTL accepted','short':'0–600 s remaining','expires':'expiry set'}[hint]
    parts=['Name matched',f"type matched {stats['type_ok']}/{n}",f"{ttl} ({stats['ttl_ok']}/{n})"]
    if stats['checked']:
        parts.append(f"length bonus on {stats['extra']}/{n} keys")
    else:
        parts.append('no eligible length evidence')
    if len(levels)>1:
        parts.append('Mixed ratings ('+', '.join(f'{levels[l]} {l}' for l in ('High','Medium','Low') if levels[l])+')')
    return '. '.join(parts)+'.'

def inspect(c,keys,rules,rows,issues,lengths,ttl_stats):
    replies = c.batch([(op,k) for k in keys for op in ('TYPE','TTL')])
    accepted=[]
    def record(k,row,seconds,length):
        marker,label,typ,ttl=row
        stats=ttl_stats.setdefault(label,Counter())
        points=score_key(label,typ,seconds,length,rules,stats)
        stats['points']+=points
        if seconds>=0:
            stats['expiring']+=1
            stats['seconds']+=seconds
        accepted.append((k,typ,marker,length))
        rows[(marker,label,confidence_band(points),typ,ttl,length)]+=1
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
        row = (*classify(k,rules),typ,bucket(t))
        if lengths and typ in LENGTH:
            pending.append(((LENGTH[typ],k),row,t))
        else:
            record(k,row,t,'')
    for ((cmd,k),row,t),v in zip(pending,c.batch([x for x,_,_ in pending])):
        if isinstance(v,Reply):
            issues[cmd+'_'+str(v)]+=1
            if str(v)=='WRONGTYPE':
                continue
            v=''
        elif v==0:
            # Missing keys can produce zero. Empty strings are also valid.
            check=c.one('TYPE',k)
            if check!=row[2].encode():
                issues['missing_or_changed']+=1
                continue
        record(k,row,t,v)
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
        accepted=inspect(c,keys,rules,rows,issues,a.lengths,a.ttl_stats)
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

def format_memory(n):
    if not isinstance(n,(float,int)):
        return 'N/A'
    for unit in ('B','KiB','MiB','GiB','TiB'):
        if n<1024 or unit=='TiB':
            return f'{n:,.2f}'.rstrip('0').rstrip('.')+' '+unit
        n/=1024

def markdown(out,tables,errors,ttl_stats,rules=DEFAULT_RULES):
    def clean(value):
        text=html.escape(str(value)).replace('\n',' ').replace('\r',' ')
        for char in '|[]`*_\\':
            text=text.replace(char,f'&#{ord(char)};')
        return text
    def records(key):
        return tables.get(key,([],[]))[1]
    def section(number,title):
        lines.extend([f'## {number}. {title}',''])
    def table(headers,rows):
        if not rows:
            lines.extend(['No sampled keys available.',''])
            return
        lines.extend(['| '+' | '.join(headers)+' |','| '+' | '.join(['---']*len(headers))+' |'])
        lines.extend('| '+' | '.join(clean(v) for v in row)+' |' for row in rows)
        lines.append('')
    db,_,n,total,status,_=records('cluster_summary')[0]
    def share(count):
        return f'{count/total:.2%}' if total else 'N/A'
    memory=records('sample_memory_summary')
    measured=memory[0][2] if memory else 0
    lines=['# Redis use case discovery','']
    section(1,'Database Overview')
    overview=[['Database',db],['Status',status],['Total keys at start',n if n!='' else 'Unknown'],
              ['Sampled keys',total],['Sampling coverage',f'{total/n:.2%}' if n else 'N/A']]
    if memory:
        overview.append(['Average memory per measured key',format_memory(memory[0][3])])
        if measured!=total:
            overview.append(['Memory measured',f'{measured} of {total} keys'])
    table(['Attribute','Value'],overview)
    lines.extend(['Results describe the sample. Memory estimates include only measured keys.' if memory else 'Results describe the sample.',''])
    section(2,'Use Case Analysis')
    uses=records('usecase_analysis')
    groups={}
    for _,label,confidence,k,_ in uses:
        groups.setdefault(label,Counter())[confidence]+=k
    analysis=[]
    for label,levels in sorted(groups.items(),key=lambda item:-sum(item[1].values())):
        k=sum(levels.values())
        stats=ttl_stats[label]
        exp=stats['expiring']
        avg='N/A'
        if exp:
            seconds=stats['seconds']/exp
            avg=f'{seconds:.2f} s' if seconds<60 else f'{seconds/60:.2f} min'
        score=stats['points']/k
        explanation=explain(label,stats,k,levels,rules)
        analysis.append([label,k,share(k),exp,k-exp,avg,confidence_band(score),f'{score:.2f}',explanation])
    table(['Use case','Keys','Sample share','With TTL','Without TTL','Avg. remaining TTL','Confidence','Confidence Score','Confidence Explanation'],analysis)
    if analysis:
        lines.extend(['Scores are average rule points out of 100, not probabilities. Mixed ratings show the per-key breakdown.',''])
        lines.extend(['Average remaining TTL includes only keys with an expiry. N/A means none had an expiry.',''])
    section(3,'Data Type and Memory Analysis')
    headers=['Data type','Keys','Sample share']
    if memory:
        if measured!=total:
            headers.append('Measured')
        headers+=['Average memory','Largest key by memory']
    stats={t:(m,avg) for t,_,m,avg in memory}
    largest={t:v for v,t,_,_ in records('largest_by_type')}
    rows=[]
    for _,typ,k in records('datatype_distribution'):
        row=[typ,k,share(k)]
        if memory:
            m,avg=stats[typ]
            if measured!=total:
                row.append(m)
            row.extend([format_memory(avg),format_memory(largest.get(typ))])
        rows.append(row)
    table(headers,rows)
    section(4,'Key Size Distribution')
    if measured:
        table(['Memory range','Keys','Measured share'],[[label,k,f'{pct:g}%'] for label,k,pct in records('key_size_distribution') if k])
    else:
        lines.extend(['No memory measurements available.' if memory else 'Run with `--memory` to populate sections 4 and 5.',''])
    section(5,'Top Memory-Consuming Keys')
    if measured:
        table(['Rank','Key reference','Type','Memory','String bytes or entries'],
              [[i,ref,t,format_memory(v),length if length!='' else 'N/A']
               for i,(v,t,ref,length) in enumerate(records('top_memory_keys'),1)])
    else:
        lines.extend(['No measured keys to rank.',''])
    section(6,'Observations and Recommendations')
    notes=[]
    if status=='empty':
        notes.append('The database was empty. Retry during normal traffic if activity was expected.')
    elif status!='complete':
        notes.append('The sample is incomplete. Check errors.log and repeat before drawing conclusions.')
    if memory and measured<total:
        notes.append('Some memory estimates are missing. Check command permissions and whether keys expired during sampling.')
    counts=Counter()
    for _,label,_,k,_ in uses:
        counts[label]+=k
    unknown=counts.pop('Unknown',0)
    if unknown:
        notes.append('Review unclassified key patterns with the application owner.')
    if len(counts)>1 and max(counts.values())-min(counts.values())<=0.05*total:
        notes.append('The identified use cases have similar sample shares. Avoid treating one as the primary workload.')
    if total and len(records('ttl_distribution'))==1 and records('ttl_distribution')[0][1]!='no expiry':
        notes.append('All sampled keys fall in one expiration window. Confirm the TTL policy if this was unexpected.')
    missing,long=Counter(),Counter()
    for _,_,_,ttl,_,k,label,confidence in records('key_patterns'):
        hint=rules.get(label,('', '', 'any'))[2]
        if hint!='any' and ttl=='no expiry':
            missing[label]+=k
    for label,stats in ttl_stats.items():
        if stats['long']:
            long[label]=stats['long']
        mismatches=counts[label]-stats['type_ok']
        if mismatches>0:
            notes.append(f'{label} — {mismatches} keys matched by name have unexpected data types. Confirm their purpose.')
    advice={
        'Locking':'Check that a failed worker cannot leave a lock indefinitely. Review lease expiry and owner-safe release.',
        'Caching':'Confirm how stale entries are invalidated and how cache growth is bounded.',
        'Session management':'Verify idle and absolute session timeouts with the application owner.',
        'Authentication':'Verify token lifetime and revocation handling.',
        'OTP':'Verify the code lifetime and single-use enforcement.',
        'Rate limiting':'Check the time window and how counters are reset.',
        'Idempotency':'Compare the retention period with the retry window.'}
    for label in sorted(set(missing)|set(long)):
        findings=[]
        if missing[label]:
            findings.append(f'{missing[label]} keys without expiry')
        if long[label]:
            findings.append(f'{long[label]} keys with more than ten minutes remaining')
        notes.append(label+' — '+', '.join(findings)+'. '+advice.get(label,'Verify the expiration policy.'))
    if errors and status=='complete':
        notes.append('See errors.log for collection warnings.')
    if not notes:
        notes.append('No exceptions to the configured TTL rules were found. Confirm inferred use cases with the application owner.')
    lines.extend('- '+clean(note) for note in notes)
    lines.append('')
    temp=out/'summary.md.tmp'
    temp.write_text('\n'.join(lines)+'\n',encoding='utf-8')
    temp.replace(out/'summary.md')

def report(out,tables,errors):
    for name,(header,records) in tables.items():
        with (out/(name+'.csv')).open('w',newline='') as f:
            w=csv.writer(f)
            for row in [header]+records:
                w.writerow(map(safe,row))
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
    a.ttl_stats={}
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
        ('cluster_summary','database mode total_keys sampled status most_common_use_case_in_sample'),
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
    counts=Counter()
    for (label,confidence),count in uses.items():
        counts[label]+=count
    highest=max(counts.values(),default=0)
    leaders=', '.join(sorted(label for label,n in counts.items() if n==highest))
    tables['cluster_summary'][1].append([name,d['mode'],d.get('total_keys',''),total,status,leaders or 'Unassessed'])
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
    markdown(out,tables,errors,a.ttl_stats,rules)
    if not a.ping_only: print(out)
    return int(failed)

if __name__=='__main__':
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as exc:
        sys.exit(str(exc) if isinstance(exc,Failure) else 'Check configuration, TLS or output path: '+type(exc).__name__)
