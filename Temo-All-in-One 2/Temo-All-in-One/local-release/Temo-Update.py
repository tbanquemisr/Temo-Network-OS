#!/usr/bin/python3
# Temo project, Apache-2.0. Offline application-only upgrade candidate.
"""Strict signed update/repair. No installer execution, network reconfiguration or schema migrations."""
import argparse, contextlib, ctypes, fcntl, hashlib, ipaddress, json, os, pathlib, re, shutil, signal, sqlite3, stat, subprocess, sys, tarfile, tempfile, time, uuid, zipfile
P=pathlib.Path
APP=P('/opt/temo'); ETC=P('/etc/temo'); DATA=P('/var/lib/temo'); ROOT=P('/var/lib/temo-updater'); HELPER=P('/usr/local/lib/temo-updater/Temo-Update.py'); SYSTEMD=P('/etc/systemd/system')
NETPLAN = P('/etc/netplan')
ORIGINAL='a26daffcae1348cdf9f25c1b0e64a41c671fa64d5d9c4d0df31c582dfd9437c0'
ORIGINAL_MANIFEST='c46ab4f239b789420023e5d9d621ed3fe2be5a3b24ab6de5913b38408ba52e4f'
LOCAL_TARGET='9bf8a777792d1b31ab9ec20ace0e023d21c4b37a0aff70f8958bf7919ff9c878'
LOCAL_MANIFEST='4d034985e115921867e0d6d2f0c02cdd12b5e7706df76d388c5967959966375b'
PREVIOUS_MANIFESTS={'31f4a7ae9244df78319e528b576fa21d56223564f77a5545631e3439694ad2a8': '06c1a31666ba9e5929f9c1b617b5517b94ebc4b63a88e20241c976f28613323d', '0d60164ec67fde0daefad2619542e738cdb3663601da84ea22b5f898159e2d14': 'fb8bc58b6076fb906b34e799c03d278ec1588db1d368b031fff110a83f05c708', '6367137dac7b5a422c5d329a20a4a97f1e7ea38c0584a1d9fddfd608951fe46b': '09c42b76b95067e9f672f94a0915437878ae8dd1e9fcd1ecbbe4b8445ce6dd2a', '3d027366dd9e6b61ea62c294728c6756758421bbb317d3c73f64aad6e5011d94': '5dfbc4fe10e619f009ff0ba9b515de46834cdb9f9e75658086f00385d9b9727b', 'dfc3be30a69da045679137ef63464e61ad2739df0825fde073a60769da2bb0d3': '7a12c398a84459581787831207937814f7fb2c80746528657f2963c603ae6c98', 'c5256c8d09d6d20c1d08d2b683b08c6211822eea96a0ae9d35bb5307d7efa6ca': '6b2b7a4a0e92af43f8f7ac0b223af407fb8ed799998120222c3ed34d5fa3f93c', 'fdb26f73a5123dd23d6e87a75aa9f6c2e8bd71d246cba759de051fb2b1037d95': 'b56bd97719d75f4cba6d76c3b66864df6d556d0bc3274b00d7e35a1dfe6835ce', 'f6d1029225a9df50009ab4ea760663e67d60cbf952a8a94b9c06f52e457f6726': '4528a718807d6b123df69e51f4793d677627aa69cc9e6ea405f27697fe2808f3', '6d6d326dec9f512d5e5b8d66fc692f7e3cb5abb8bab4b261c2a2835112d8439c': '80da4d4784883122d1ce86b4862cf75f7b31566b5ad8a8816fbabd4d2e4c6a6e', 'de18b9407b15647ea860d42f8e9313ef0d072d2f8aca6bd10efcdc3fbf29d8a2': '62d9776c44a869549ea63c68c199c978af1cc1f742d872d6622ed91d585dd66d', '4d2a05a35fe8d107cab85027abb5bb8226ecbafae9ba4dea412c3c676e8b49c5': '5220e987446ec7157f3880aab17227d3c85db45b5e22767cc507099390fd67b2', '835f0cdd6f93697b291eb916392890c4bd5c3ed2b152c73bc658dafc8492c1f2': '316380ae04d5d579903595c8bf449de6491b1f7f61b7aaa029906ba6a73ec293', '029d0804133b79807aeaa539a27c91ee5f95f1388dfe101f8a2628d42ec49bb1': '1c9b1ea681fb86ae7e43465f3eac850fd5acf62a0ca4bc54d77576ae6a170f0b', 'cbe38c151fc9ff31286c9e24f80aee87c08dcce3c0ca539c7f6da8710b4c7981': '620bb213e11ff61bf81917e8b6e22f96f9a595344a1eef10a9a22ba64a00dbb6', 'bffa22efac1d99fbaf39dd04253a53d53156760bd73b5db3b7461d74056061ae': '18f86ed891e8463a295c0463c996fb3a142ff008ae7c195b8fab175a757e29b8', 'd245e5a78cb5491ebe4d1fa3e0016206f562b3c13bd9b8dfb388eb094a3a1189': 'ce03e02549845f6c1e03a432c6544852de0821230290e0ee9956b546acfeb452', '5c01475853f03d26d27c4216d37a3ad24a419e469939f3e2aeea99eb5a107b6c': 'a92df830caaecc5e44c1a49a3da5f71ab0de884b9797b19db7e24d76f397b82c', 'c0e92509f08382fd7785e2040e46a725ffd4a68c8fbe206604c71b4d48520d1a': 'f8ca0fc1129e500400938f8733cc903754f11f89c3b8f2f1dc41bbd23a9be5a9', 'b403e51d7e447bd9bdce476fe0f0dc7f3cecb07a07895c25cb425a0d0401423d': 'da8c51d89d4229f74873b7b85a566d84cdc1edebbb403e4c7fffdfea68713385', 'e87ae63e8eb93703dd0ef060f27a73b454a4deaa7a44665b8c2fcb17482d74d8': 'c26f5763666d2eb00147fc7734876fad82644f79cb9e2a2400f35e0e1d53798f', 'c61640e8961c5540b1331d22245697c78660e3239473703a652aa63e579a4edc': '68c4ded78b9bc4b8a14f0bcd0730144e00a896a69074645b0f49dd9efd12e12d', 'd0577e50bb5a6b48b5cceff175dcdcdc08769dab4b1e625d7a2d21b27f2455c6': 'b8dffbb9739793729b4655323a91139b5f9411fe731b5d8e5b138390e9976ebd', 'f2a4b565e1f7e175c25c17973a2e01281c7355ebc3e486153aed0d79058df3bf': '458551a1f20740ca42362b2aa216750f0fb2780eea47b158794b03a709cb22fb', '38703bd10ecf995fa0a0eab3138ca13194c65dae9f3bd49971e4827ad5d5c0b9': 'fc1d7e426b29304ec5c0d5989e929d7cc04bb384122b405e58b72a691cee6ff3', 'd41f279de901f74b36859e00f744028737798c4a39ddae7fe84f929ff533e31d': '193023e4eb060c1a9bcaf26b38eeea433f9922322c9b4d5eccf1358ca6615833', 'a7dc3ca8a2cb7d8eab783056e5a63bb40b19139bb9ac83ae212a25f1f9b0ffe8': '5f47b91597508fb64465f55df1c7b4c65774a9fadd53ee3f34856501bfd00b44', 'a2b2ed059b6572bd0a510e2b4ed9b0fa748a32299abf5d35eb24202dab6d0c3f': 'b83d37cc187bd780b9e328ba2039f810ba6d3f6e66c97c337da3255522968fee', '293f23448958731bb19ba4d8cc1cfc011ebe146fda5a703ed21072a8498670ec': '03ed9aa3f5ece0892ead4a54117095766299136934fd346751555cf5257604e7', '4412996878214a9947df1c90802613c3a17617d1ee905c61d0b374d51bd3ab20': 'cf212fab457a70e0dc92330637b704ae4ddb4d59d5b4288643375d10ebcdf703', '468cfd4730776b1fc03792e0bc3fe038798742b701af6de140898a8169f6a1d5': '0f435ed1324093ce96f6ad6f5356ffd66db13f67c6f6864cae8c53421bc01385', 'bd240e91548b4184c8618f89457b9ae06b7527b0ba46a4cd934f001b554ceaae': '3ed159f6a9cb366d84f2af72b13657a2ac0d6a43b44be77ded1e0ea735668f48'}
KEY=b'-----BEGIN PUBLIC KEY-----\nMCowBQYDK2VwAyEAZydrXK0SVEpoFNM+fTcgcNwoBU5oR2pfgssq2F32ejM=\n-----END PUBLIC KEY-----\n'
GW='temo-gateway.service'; DNS='temo-dnsmasq.service'; TIMER='temo-network-watchdog.timer'; WATCH='temo-network-watchdog.service'; REC='temo-network-recover.service'; BOOT='temo-update-recovery.service'
TABLE='temo_update_guard'; MAX=512*1024**2; HEX=re.compile(r'[0-9a-f]{64}'); VERSION=re.compile(r'[0-9][a-zA-Z0-9.+-]{0,63}')
class Error(RuntimeError): pass

def run(*args, check=True, timeout=120, data=None):
    p=subprocess.run([str(a) for a in args],input=data,text=True,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=timeout)
    if check and p.returncode: raise Error(f'{args[0]} {args[1]}: {p.stderr.strip() or p.stdout.strip()}')
    return p

def system(*args,**kw): return run('systemctl',*args,**kw)
def active(u): return system('is-active','--quiet',u,check=False).returncode==0

def recovery_ready(require_enabled=True):
    """A completed enabled oneshot may be inactive; a failed/missing one is not ready."""
    p = system('show', REC, '--no-pager', '--property=LoadState,UnitFileState,Type,ActiveState,SubState,Result,ExecMainCode,ExecMainStatus,ExecMainExitTimestampMonotonic', check=False)
    if p.returncode: return False
    props = dict(line.split('=', 1) for line in p.stdout.splitlines() if '=' in line)
    return (props.get('LoadState') == 'loaded' and (not require_enabled or props.get('UnitFileState') == 'enabled')
            and props.get('Type') == 'oneshot' and props.get('Result') == 'success'
            and props.get('ExecMainExitTimestampMonotonic','0').isdigit() and int(props['ExecMainExitTimestampMonotonic']) > 0
            and props.get('ExecMainStatus') == '0' and props.get('ExecMainCode') == '1'
            and (props.get('ActiveState'), props.get('SubState')) in (('active', 'exited'), ('inactive', 'dead')))

def require_services(extra=(), require_enabled=True):
    bad = [unit for unit in (GW, DNS, TIMER, *extra) if not active(unit)]
    if not recovery_ready(require_enabled): bad.append(REC + ' (expected enabled, successful oneshot)')
    if bad: raise Error('Services not ready: ' + ', '.join(bad) + '. Check systemctl status for these units; no update started.')

def digest(p):
    # hashlib.file_digest needs Python 3.11; the lab console runs 3.10.
    h=hashlib.sha256()
    with P(p).open('rb') as f:
        for block in iter(lambda: f.read(1<<20), b''): h.update(block)
    return h.hexdigest()

def sync(p):
    fd=os.open(p,os.O_RDONLY|os.O_NOFOLLOW)
    try: os.fsync(fd)
    finally: os.close(fd)

def atomic(p,data,mode=0o600):
    p=P(p)
    with tempfile.NamedTemporaryFile(dir=p.parent,delete=False) as f:
        name=P(f.name)
        try:
            os.fchmod(f.fileno(),mode); f.write(data); f.flush(); os.fsync(f.fileno()); os.replace(name,p); sync(p.parent)
        finally: name.unlink(missing_ok=True)

def secure_dir(p):
    p.mkdir(mode=0o700,exist_ok=True)
    s=p.lstat()
    if not stat.S_ISDIR(s.st_mode) or s.st_uid!=os.geteuid() or stat.S_IMODE(s.st_mode)!=0o700: raise Error(f'Unsafe private directory: {p}')

def safe_name(s):
    if not s or '\\' in s or s.startswith('/') or any(x in ('','.','..') for x in s.split('/')): raise Error('Unsafe archive path')
    if not re.fullmatch(r'[A-Za-z0-9_./+@()-]+',s): raise Error('Unexpected archive path characters')
    return s

TRUST=P('/opt/temo/update-public.pem')

def trust_anchor():
    # Explicitly selected local LAB fork, never substitute the installed publisher key.
    return KEY

def signature(data,sig,key=None):
    key=key or trust_anchor()
    if len(sig)!=64: raise Error('Invalid Ed25519 signature length')
    with tempfile.TemporaryDirectory() as d:
        d=P(d); (d/'key').write_bytes(key); (d/'message').write_bytes(data); (d/'sig').write_bytes(sig)
        if run('openssl','pkeyutl','-verify','-pubin','-inkey',d/'key','-rawin','-in',d/'message','-sigfile',d/'sig',check=False).returncode: raise Error('Publisher signature invalid or untrusted')

def unique_pairs(pairs):
    out={}
    for k,v in pairs:
        if k in out: raise Error('Duplicate manifest key')
        out[k]=v
    return out

def parse_manifest(data):
    m=json.loads(data,object_pairs_hook=unique_pairs)
    keys={'format','source_sha256','target_sha256','manifest_sha256','version','contract','rollback_compatible'}
    if not isinstance(m,dict) or set(m)!=keys or m['format']!='temo-app-update-v1' or m['contract']!='same-schema-same-units-same-dependencies' or m['rollback_compatible'] is not True: raise Error('Unsupported signed update contract')
    if any(not isinstance(m[k],str) or not HEX.fullmatch(m[k]) for k in ('source_sha256','target_sha256','manifest_sha256')) or not isinstance(m['version'],str) or not VERSION.fullmatch(m['version']): raise Error('Invalid signed release identity')
    if m['source_sha256']==m['target_sha256']: raise Error('Update cannot have identical source and target')
    return m

def extract_payload(tarpath,dest):
    seen=set(); size=0
    with tarfile.open(tarpath,'r:gz') as t:
        for n,member in enumerate(t,1):
            name=safe_name(member.name)
            if name not in ('SHA256SUMS','requirements.txt','release.version','update-public.pem') and name.split('/')[0] not in ('app','systemd','wheels'): raise Error('Unexpected payload root')
            if n>5000 or name in seen or not member.isfile() or member.size<0: raise Error('Archive contains nonregular, duplicate or excessive entries')
            seen.add(name); size+=member.size
            if size>MAX: raise Error('Payload too large')
            target=dest/name; target.parent.mkdir(parents=True,exist_ok=True,mode=0o755)
            with t.extractfile(member) as src,target.open('xb') as dst: shutil.copyfileobj(src,dst)
            target.chmod(0o644 if not member.mode&0o111 else 0o755)
    if not seen: raise Error('Empty payload')
    for p in dest.rglob('*'):
        if p.is_dir(): p.chmod(0o755)
    dest.chmod(0o755)

def verify_tree(path,manifest_hash,strict=False):
    manifest=path/'SHA256SUMS'
    if manifest.is_symlink() or digest(manifest)!=manifest_hash: raise Error('File manifest hash mismatch')
    seen=set()
    for line in manifest.read_text().splitlines():
        match=re.fullmatch(r'([0-9a-f]{64})  (.+)',line)
        if not match: raise Error('Malformed file manifest')
        name=safe_name(match[2]); f=path/name
        if (name in seen or not f.is_file() or f.is_symlink()
                or any((path / parent).is_symlink() for parent in f.relative_to(path).parents)
                or digest(f)!=match[1]):
            raise Error(f'File integrity failure: {name}')
        seen.add(name)
    if not {'app/run.py','app/LICENSE','app/NOTICE','requirements.txt','release.version','systemd/temo-gateway.service'}<=seen: raise Error('Incomplete file manifest')
    if strict:
        actual={str(p.relative_to(path)) for p in path.rglob('*') if p.is_file()}
        if actual!=seen|{'SHA256SUMS'}: raise Error('Unlisted payload files')
    return seen

def installed_identity(path=APP,verify=True):
    if path.is_symlink() or path.stat().st_uid!=0 or (path/'release.sha256').is_symlink(): raise Error('Unsafe installed release path')
    ident=(path/'release.sha256').read_text().strip()
    if ident==ORIGINAL: mh=ORIGINAL_MANIFEST
    elif ident==LOCAL_TARGET: mh=LOCAL_MANIFEST
    elif ident in PREVIOUS_MANIFESTS: mh=PREVIOUS_MANIFESTS[ident]
    else:
        raise Error('Unsupported identity for this local LAB updater')
    if verify: verify_tree(path,mh)
    return ident

def stage_package(bundle,dest,source):
    # Copy the untrusted input to a private directory before verifying/reading.
    local = dest.parent / 'incoming.zip'
    fd = os.open(bundle, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as incoming:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX:
            raise Error('Invalid update package')
        with local.open('xb') as staged:
            remaining = MAX
            while chunk := incoming.read(1024 * 1024):
                remaining -= len(chunk)
                if remaining < 0:
                    raise Error('Update package exceeds size limit')
                staged.write(chunk)
    with zipfile.ZipFile(local) as z:
        infos=z.infolist(); names={i.filename for i in infos}
        if len(infos)!=3 or names!={'manifest.json','manifest.sig','payload.tar.gz'}: raise Error('Unexpected update archive members')
        limits={'manifest.json':8192,'manifest.sig':64,'payload.tar.gz':MAX}
        for i in infos:
            mode = stat.S_IFMT(i.external_attr >> 16)
            if i.file_size > limits[i.filename] or i.is_dir() or mode not in (0, stat.S_IFREG):
                raise Error('Update member too large or invalid')
        raw=z.read('manifest.json'); sig=z.read('manifest.sig'); signature(raw,sig); m=parse_manifest(raw)
        if source not in {ORIGINAL,*PREVIOUS_MANIFESTS} or m['source_sha256']!=source or m['target_sha256']!=LOCAL_TARGET or m['manifest_sha256']!=LOCAL_MANIFEST: raise Error('Only the exact local LAB update is accepted')
        tarpath=dest.parent/'payload.tar.gz'
        with z.open('payload.tar.gz') as f,tarpath.open('xb') as g: shutil.copyfileobj(f,g)
    if digest(tarpath)!=m['target_sha256']: raise Error('Signed payload hash mismatch')
    extract_payload(tarpath,dest); verify_tree(dest,m['manifest_sha256'],True)
    if (dest/'release.version').read_text().strip()!=m['version']: raise Error('Version mismatch')
    (dest/'release.sha256').write_text(m['target_sha256']+'\n'); (dest/'update-manifest.json').write_bytes(raw); (dest/'update-manifest.sig').write_bytes(sig)
    return m

def stage_repair(installer,dest,*, verify=signature):
    # Exact known signed baseline only. Extract as data; never execute the installer.
    import base64
    src=P(installer)
    if src.stat().st_size>100*1024**2: raise Error('Installer too large')
    raw=src.read_bytes(); verify(raw,src.with_name(src.name+'.sig').read_bytes())
    try: data=base64.b64decode(raw.split(b'TEMO_PAYLOAD_START\n',1)[1].split(b'\nTEMO_PAYLOAD_END',1)[0])
    except (IndexError,ValueError) as e: raise Error('Unrecognized original installer') from e
    tarpath=dest.parent/'payload.tar.gz'; tarpath.write_bytes(data)
    if digest(tarpath)!=ORIGINAL: raise Error('Repair only supports the original rc-deploy.3 installer')
    extract_payload(tarpath,dest); verify_tree(dest,ORIGINAL_MANIFEST,True); (dest/'release.sha256').write_text(ORIGINAL+'\n')

def same_runtime(candidate,current=APP):
    # Reject dependency/unit/wheel changes. No new packages, service or network configuration.
    def runtime_files(path): return {str(p.relative_to(path)):digest(p) for base in ('systemd','wheels') for p in (path/base).rglob('*') if p.is_file() and not p.is_symlink()}
    if digest(candidate/'requirements.txt')!=digest(current/'requirements.txt') or runtime_files(candidate)!=runtime_files(current): raise Error('Runtime contract changed; full migration-aware updater required')
    for p in (candidate/'systemd').iterdir():
        q=SYSTEMD/p.name
        if not q.is_file() or q.is_symlink() or digest(q)!=digest(p): raise Error('Installed unit differs: '+p.name)
    if not (current/'venv/bin/python').exists(): raise Error('Virtual environment missing; application-only repair cannot rebuild it')
    shutil.copytree(current/'venv',candidate/'venv',symlinks=True)

def check_db(clean=False,path=None):
    path=path or DATA/'quota.db'
    if not path.is_file(): raise Error('Database missing')
    with contextlib.closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=10)) as db:
        if db.execute('PRAGMA quick_check').fetchall()!=[('ok',)]: raise Error('SQLite quick_check failed')
        if clean and db.execute("SELECT 1 FROM settings WHERE key='temo_metering_active'").fetchone(): raise Error('Accounting was not flushed cleanly; refusing update')
        return db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name").fetchall()

def schema_digest(schema):
    return hashlib.sha256(json.dumps(schema).encode()).hexdigest()

def flush_tree(p):
    for item in p.rglob('*'):
        if item.is_file() and not item.is_symlink(): sync(item)
    for item in sorted((x for x in p.rglob('*') if x.is_dir() and not x.is_symlink()),key=lambda x:len(x.parts),reverse=True): sync(item)
    sync(p)

def exchange(a,b):
    f=ctypes.CDLL(None,use_errno=True).renameat2; f.argtypes=[ctypes.c_int,ctypes.c_char_p,ctypes.c_int,ctypes.c_char_p,ctypes.c_uint]; f.restype=ctypes.c_int
    if f(-100,os.fsencode(a),-100,os.fsencode(b),2): raise OSError(ctypes.get_errno(),'Atomic directory exchange failed')
    sync(P(a).parent); sync(P(b).parent)

def ident(p):
    s=p.stat(); return [s.st_dev,s.st_ino]

def boot_id(): return P('/proc/sys/kernel/random/boot_id').read_text().strip()
def journal(): return ROOT/'pending.json'
def last_record(): return ROOT/'last.json'
def write_record(r): atomic(journal(),json.dumps(r,sort_keys=True).encode())

def load_record():
    r=json.loads(journal().read_text()); tid=r['id']
    if not re.fullmatch(r'[0-9a-f]{32}',tid) or r['phase'] not in ('quiescing','prepared','committed','rolledback'): raise Error('Invalid transaction journal; manual intervention needed')
    return r

def slot(r): return APP.parent/('.temo-update-'+r['id'])/'release'
def snap(r): return ROOT/r['id']

def guard_present(): return run('nft','list','table','inet',TABLE,check=False).returncode==0

def guard_healthy():
    result = run('nft', '-j', 'list', 'chain', 'inet', TABLE, 'forward', check=False)
    if result.returncode:
        return False
    return any(entry.get('chain', {}).get('policy') == 'drop' for entry in json.loads(result.stdout)['nftables'])


def web_profile():
    config = run(APP / 'venv/bin/python', '-IB', '-c', '''
import json, sys, yaml
with open(sys.argv[1]) as stream:
    web = yaml.safe_load(stream)['web']
print(json.dumps([web.get('port', 8080), web.get('tls_certfile'), web.get('captive_http_port', 8081)]))
''', ETC / 'config.yaml')
    port, certificate, captive_port = json.loads(config.stdout)
    for value in (port, captive_port):
        if type(value) is not int or not 0 <= value <= 65535:
            raise Error('Invalid dashboard port')
    if port == 0:
        raise Error('Dashboard port cannot be zero')
    return port, certificate, captive_port


def guard_on():
    if guard_present(): raise Error('Existing update firewall gate; recover previous transaction first')
    port, certificate, captive_port = web_profile()
    ports = {port, captive_port} if certificate and captive_port else {port}
    port_set = ', '.join(str(p) for p in sorted(ports))
    run('nft', '-f', '-', data=f'''table inet {TABLE} {{
 chain forward {{ type filter hook forward priority -300; policy drop; }}
 chain input {{ type filter hook input priority -300; policy accept;
     iifname != "lo" tcp dport {{ {port_set} }} drop;
 }}
}}
''')
    if not guard_healthy(): raise Error('Maintenance firewall gate missing')

def guard_off():
    if guard_present(): run('nft','delete','table','inet',TABLE)

def stop_services():
    system('stop',TIMER,WATCH); system('stop',GW); system('stop',DNS)
    if any(active(x) for x in (GW,DNS,TIMER,WATCH)): raise Error('Services did not stop')

def start_services():
    system('start',DNS,GW); system('start',TIMER)
    if not all(active(x) for x in (DNS,GW,TIMER)): raise Error('Service restart failed')

def customer_fingerprint(path=None):
    path=path or DATA/'quota.db'
    h=hashlib.sha256()
    with contextlib.closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=10)) as db:
        db.execute('BEGIN')
        tables={x[0] for x in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for name in ('users','devices','usage_daily','account_usage','attributed_usage_samples','lan_usage_daily','transferred_usage','removed_devices','bundle_config','bundle_recharges','daily_caps','free_usage','mac_lists','static_leases','vpn_nodes','vpn_routing','guest_vouchers','domain_rules'):
            if name not in tables: continue
            h.update(name.encode()+b'\0')
            cols=len(db.execute(f'SELECT * FROM {name} LIMIT 0').description)
            order=','.join(map(str,range(1,cols+1)))
            for row in db.execute(f'SELECT * FROM {name} ORDER BY {order}'):
                h.update(repr(row).encode()+b'\n')
        for row in db.execute("SELECT key,value FROM settings WHERE key IN ('admin_password','admin_password_default','free_mode','unmanaged_policy') ORDER BY key"):
            h.update(repr(row).encode()+b'\n')
    return h.hexdigest()

def network_fingerprint():
    paths = [path for root in (ETC, NETPLAN) for path in root.rglob('*') if path.is_file()]
    paths.append(DATA / 'active-wan')
    return {str(path): digest(path) if path.exists() else None for path in paths}

def health(expected,schema,customer,network):
    addr=str(ipaddress.IPv4Interface(json.loads((ETC/'routed.json').read_text())['lan_address']).ip)
    port, certificate, _ = web_profile()
    url = f'{"https" if certificate else "http"}://{addr}:{port}/'
    tls = ['--cacert', certificate] if certificate else []
    def dashboard_ready():
        probe = run('curl', '--disable', '--noproxy', '*', '--fail', '--silent', '--max-time', '3',
                    '-o', '/dev/null', '-w', '%{http_code}', *tls, url, check=False)
        return probe.returncode == 0 and probe.stdout.startswith('2')

    deadline=time.monotonic()+65
    while time.monotonic()<deadline:
        if active(GW) and active(DNS) and dashboard_ready(): break
        time.sleep(2)
    else: raise Error('Dashboard/DHCP did not pass health check')
    # Check again after multiple metering ticks; the gate keeps customers offline.
    time.sleep(15)
    if not all(active(x) for x in (GW,DNS)) or not guard_healthy() or not dashboard_ready(): raise Error('Service or maintenance gate stopped during trial')
    if installed_identity()!=expected or check_db()!=schema: raise Error('Release integrity or database schema changed during trial')
    if customer_fingerprint()!=customer or network_fingerprint()!=network: raise Error('Customer state or network settings changed during trial')
    with contextlib.closing(sqlite3.connect((DATA/'quota.db').as_uri()+'?mode=ro',uri=True)) as db:
        if not db.execute("SELECT 1 FROM settings WHERE key='temo_metering_active'").fetchone(): raise Error('Accounting token missing')
    if run('nft','list','chain','inet','temo_routed','budget_up',check=False).returncode or run('nft','list','chain','inet','temo_routed','budget_down',check=False).returncode: raise Error('Routed admission guard not present')
    if (run('nft', 'list', 'chain', 'inet', 'temo_accounting', 'output', check=False).returncode
            or not run('nft', 'list', 'table', 'inet', 'temo_accounting_hold', check=False).returncode):
        raise Error('Kernel accounting is not ready')

def copy_snapshot(r):
    snapshot = snap(r)
    snapshot.mkdir(mode=0o700)
    shutil.copytree(ETC, snapshot / 'etc', symlinks=True)
    if NETPLAN.is_dir():
        shutil.copytree(NETPLAN, snapshot / 'netplan', symlinks=True)
    db_names = {'quota.db', 'quota.db-wal', 'quota.db-shm', 'quota.db-journal'}
    shutil.copytree(DATA, snapshot / 'data', symlinks=True,
                    ignore=lambda path, names: set(names) & db_names if P(path) == DATA else ())
    if any(path.is_symlink() for path in snapshot.rglob('*')):
        raise Error('External/symlinked state needs a dedicated migration plan')
    database = snapshot / 'data/quota.db'
    source = (DATA / 'quota.db').as_uri() + '?mode=ro'
    with contextlib.closing(sqlite3.connect(source, uri=True, timeout=10)) as live:
        with contextlib.closing(sqlite3.connect(database)) as backup:
            live.backup(backup)
            backup.execute('PRAGMA journal_mode=DELETE')
            if backup.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                raise Error('Snapshot failed SQLite integrity check')
    check_db(True, database)
    files = sorted(path for path in snapshot.rglob('*') if path.is_file())
    checksums = ''.join(f'{digest(path)}  {path.relative_to(snapshot)}\n' for path in files)
    atomic(snapshot / 'SHA256SUMS', checksums.encode())
    flush_tree(snapshot)
    sync(ROOT)


def validate_candidate(candidate, snapshot, schema):
    # Exercise the actual application DB initializer on a disposable copy.
    # A package requiring a migration belongs to a different update contract.
    with tempfile.TemporaryDirectory(dir=snapshot.parent, prefix='.schema-check-') as scratch:
        database = P(scratch) / 'quota.db'
        shutil.copyfile(snapshot / 'data/quota.db', database)
        check = '''
import asyncio, sys
sys.path.insert(0, sys.argv[1])
import run
from quota.db import Database

async def validate():
    database = Database(sys.argv[2])
    try:
        await database.connect()
    finally:
        await database.close()

asyncio.run(validate())
'''
        customer = customer_fingerprint(database)
        run(candidate / 'venv/bin/python', '-IB', '-c', check, candidate / 'app', database, timeout=60)
        if check_db(True, database) != schema or customer_fingerprint(database) != customer:
            raise Error('Candidate changes the database during initialization; incompatible update')


def require_compatible_live_data(record):
    try:
        if schema_digest(check_db(True)) != record.get('schema_sha256'):
            raise Error('Live database schema differs from the pre-update schema')
    except (Error, OSError, sqlite3.Error) as exc:
        atomic(snap(record) / 'MANUAL-REVIEW', f'{exc}\n'.encode())
        raise Error('Live database needs manual reconciliation; recovery left it intact') from exc

def recover_record(boot=False):
    if not journal().exists():
        if guard_present(): raise Error('Unowned update firewall gate: inspect before removing')
        return
    r=load_record(); phase=r['phase']
    if (snap(r)/'MANUAL-REVIEW').exists(): raise Error('Manual accounting review required; automatic recovery disabled')
    if phase=='prepared' and r.get('boot_id')==boot_id() and not guard_healthy():
        # Traffic may have resumed; do not erase any potentially new usage.
        atomic(snap(r)/'MANUAL-REVIEW',b'Maintenance gate was missing; do not restore old usage automatically.\n')
        stop_services()
        if not guard_present():
            guard_on()
        raise Error('Maintenance gate disappeared; manual accounting review required')
    if phase not in ('committed','rolledback'):
        if boot:
            if active(GW) or active(DNS): raise Error('Boot recovery must precede application services')
        else: stop_services()
        if phase=='prepared':
            require_compatible_live_data(r)
            if ident(APP)==r['new_inode'] and ident(slot(r))==r['old_inode']: exchange(APP,slot(r))
            elif ident(APP)!=r['old_inode'] or ident(slot(r))!=r['new_inode']: raise Error('Unknown release directory identities; refusing destructive rollback')
        if installed_identity() != r['source']:
            raise Error('The previous release failed verification; application services remain stopped')
        if not boot:
            start_services()
        r['phase']='rolledback'; write_record(r)
        print('Uncommitted upgrade rolled back. Current data retained.',flush=True)
    else:
        expected = r['target'] if phase == 'committed' else r['source']
        if installed_identity() != expected:
            raise Error('The installed release does not match the transaction journal')
    if phase=='committed' and r['source']!=r['target']:
        atomic(last_record(),json.dumps(r,sort_keys=True).encode())
    atomic(ROOT / (r['id'] + '.json'), json.dumps(r, sort_keys=True).encode())
    guard_off(); journal().unlink(); sync(ROOT)
    # Keep old/staged releases and private snapshots for diagnosis. Never restore
    # a pre-update database after a committed release has served real traffic.

def recovery_install():
    secure_dir(ROOT); HELPER.parent.mkdir(mode=0o755,exist_ok=True)
    HELPER.parent.chmod(0o755)
    if HELPER.parent.is_symlink() or HELPER.parent.stat().st_uid!=0: raise Error('Unsafe recovery helper directory')
    atomic(HELPER,P(__file__).read_bytes(),0o755)
    unit='''[Unit]\nDescription=Recover interrupted Temo application updates\nDefaultDependencies=no\nAfter=local-fs.target\nBefore=temo-network-recover.service temo-dnsmasq.service temo-gateway.service shutdown.target\nConflicts=shutdown.target\nRequiresMountsFor=/opt /var/lib/temo-updater /var/lib/temo /etc/temo\n[Service]\nType=oneshot\nRemainAfterExit=yes\nExecStart=/usr/bin/python3 -I /usr/local/lib/temo-updater/Temo-Update.py recover --boot\nTimeoutStartSec=600\nUMask=0077\n'''
    atomic(SYSTEMD/BOOT,unit.encode(),0o644)
    for u in (REC,GW,DNS):
        d=SYSTEMD/(u+'.d'); d.mkdir(mode=0o755,exist_ok=True)
        if d.is_symlink() or d.stat().st_uid!=0: raise Error('Unsafe systemd override directory')
        d.chmod(0o755)
        atomic(d/'90-temo-update-recovery.conf',f'[Unit]\nRequires={BOOT}\nAfter={BOOT}\n'.encode(),0o644)
    system('daemon-reload'); system('start',BOOT)
    if not active(BOOT): raise Error('Recovery service failed to arm')

UNITS=(GW,DNS,TIMER,WATCH,REC,BOOT)
DESKTOP_UNITS=('temo-desktop-recovery.timer','temo-desktop-recovery.service')
DESKTOP=P('/var/lib/temo-desktop-setup'); KEEP=P('/var/lib/temo-uninstall-backup')

def temo_netplan():
    """Netplan files this product wrote: the Temo name, or a Temo marker inside."""
    owned=[]
    for path in sorted(NETPLAN.glob('*.yaml')):
        try: text=path.read_text(errors='ignore')
        except OSError: continue
        if 'temo' in path.name.lower() or 'Temo' in text: owned.append(path)
    return owned

def uninstall(drop_data=False):
    """Remove the application, its units and its network files.

    Customer data (/var/lib/temo: accounts, devices, quotas, history) is kept
    unless drop_data is set. The network configuration Temo replaced is put
    back; if there was none, the Temo file is left in place and named, because
    deleting it would leave the machine without a working configuration.
    """
    if journal().exists(): raise Error('An interrupted update is pending. Run recover or roll back first.')
    if not any(path.exists() for path in (APP, DATA, ETC, HELPER)): raise Error('No Temo installation found. Nothing to remove.')
    keep=KEEP; keep.mkdir(mode=0o700, exist_ok=True)
    if ETC.exists(): shutil.copytree(ETC, keep/'etc-temo', symlinks=True, dirs_exist_ok=True)
    for unit in UNITS+DESKTOP_UNITS:
        system('stop', unit, check=False); system('disable', unit, check=False)
    for unit in UNITS+DESKTOP_UNITS:
        for path in (SYSTEMD/unit, SYSTEMD/'multi-user.target.wants'/unit, SYSTEMD/'timers.target.wants'/unit, SYSTEMD/'multi-user.target.wants'/unit):
            if path.is_symlink() or path.exists(): path.unlink()
        for dropin in SYSTEMD.glob(f'{unit}.d'):
            if dropin.is_dir(): shutil.rmtree(dropin, ignore_errors=True)
    for path in SYSTEMD.glob('90-temo-*.conf'): path.unlink()
    system('daemon-reload', check=False); system('reset-failed', check=False)
    restored=False
    backup=DESKTOP/'netplan-backup'
    if backup.is_dir() and any(backup.iterdir()):
        for item in backup.iterdir():
            target=NETPLAN/item.name
            if item.is_dir(): shutil.copytree(item, target, symlinks=True, dirs_exist_ok=True)
            else: shutil.copy2(item, target)
        restored=True
    kept=[]
    for path in temo_netplan():
        if restored and not (backup/path.name).exists(): path.unlink()
        else: kept.append(path)
    if restored: run('netplan','generate',check=False)
    for path in (APP, ROOT, HELPER.parent, P('/usr/local/lib/temo-desktop-setup')):
        if path.is_dir() and not path.is_symlink(): shutil.rmtree(path, ignore_errors=True)
        elif path.exists(): path.unlink()
    if ETC.exists(): shutil.rmtree(ETC, ignore_errors=True)
    if drop_data and DATA.exists():
        shutil.rmtree(DATA, ignore_errors=True); data_line='Customer data deleted as requested.'
    else:
        data_line=f'Customer data kept in {DATA}.'
    print('Temo application, services and owned configuration removed.')
    print(data_line)
    print(f'Configuration copy kept in {keep}.')
    if restored: print('The previous network configuration was restored and netplan regenerated. Reboot to apply it.')
    elif kept:
        print('No previous network configuration was found, so these files were left in place:')
        for path in kept: print(f'  {path}')
        print('Remove them yourself only if you have another way to reach this machine.')
    else: print('No Temo network file was found.')

@contextlib.contextmanager
def locks(network=True):
    secure_dir(ROOT)
    paths=[P('/run/temo-installer.lock'),ROOT/'lock']
    if network:
        paths.append(DATA/'network-transaction/lock')
        if P('/var/lib/temo-desktop-setup/state.json').exists(): paths.append(P('/var/lib/temo-desktop-setup/lock'))
    with contextlib.ExitStack() as stack:
        for p in paths:
            fd=os.open(p,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
            stack.enter_context(os.fdopen(fd,'r+b'))
            s=os.fstat(fd)
            if not stat.S_ISREG(s.st_mode) or s.st_uid!=0: raise Error('Unsafe lock')
            fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        yield

def preflight():
    for directory in (ETC,DATA,DATA/'network-transaction'):
        st=directory.lstat()
        if not stat.S_ISDIR(st.st_mode) or st.st_uid!=0 or stat.S_IMODE(st.st_mode)!=0o700: raise Error('Unexpected private state directory: '+str(directory))
    if (os.uname().sysname!='Linux' or not P('/run/systemd/system').is_dir()): raise Error('Requires Ubuntu systemd host')
    osrel=dict(line.split('=',1) for line in P('/etc/os-release').read_text().splitlines() if '=' in line)
    if osrel.get('ID','').strip('"')!='ubuntu' or osrel.get('VERSION_ID','').strip('"')!='24.04': raise Error('Requires Ubuntu 24.04')
    network = json.loads((DATA/'network-transaction/journal.json').read_text())
    restored_confirmed = network['phase'] == 'reverted' and network.get('installed') is True
    if not (network['phase'] == 'confirmed' or restored_confirmed):
        raise Error('Confirm network before updating')
    d=P('/var/lib/temo-desktop-setup/state.json')
    if d.exists() and json.loads(d.read_text())['phase']!='confirmed': raise Error('Desktop network confirmation pending')
    require_services()
    vpn_policy = DATA / 'vpn-selection.json'
    if vpn_policy.exists() and json.loads(vpn_policy.read_text()).get('mode') != 'off':
        raise Error('Disable routed VPN before changing application versions. '
                    'The compatible-update contract can return to an application without the VPN kill switch.')
    for p in (APP.parent,ROOT):
        if shutil.disk_usage(p).free<2*1024**3: raise Error('At least 2 GiB free required on application and snapshot filesystems')
    def size(p): return sum(x.stat().st_size for x in p.rglob('*') if x.is_file() and not x.is_symlink())
    app_need=2*MAX+size(APP/'venv'); data_need=2*(size(DATA)+size(ETC))
    if APP.parent.stat().st_dev==ROOT.stat().st_dev:
        if shutil.disk_usage(ROOT).free<app_need+data_need+512*1024**2: raise Error('Insufficient shared disk for retained application and data snapshot')
    elif shutil.disk_usage(APP.parent).free<app_need or shutil.disk_usage(ROOT).free<data_need: raise Error('Insufficient disk for safe snapshot and staging')

def stage_rollback(candidate,source):
    if not last_record().exists(): raise Error('No committed upgrade with a retained previous release')
    old=json.loads(last_record().read_text())
    if old.get('phase')!='committed' or old.get('target')!=source or not re.fullmatch(r'[0-9a-f]{32}',old.get('id','')): raise Error('No compatible previous release for this version')
    previous=slot(old)
    if ident(previous)!=old['old_inode'] or installed_identity(previous)!=old['source']: raise Error('Previous release integrity/identity failure')
    names=[line.split('  ',1)[1] for line in (previous/'SHA256SUMS').read_text().splitlines()]
    names+=['SHA256SUMS','release.sha256']
    # A fresh local install has a signed payload but no update manifest.
    metadata = ('update-manifest.json','update-manifest.sig')
    present = [(previous/name).is_file() for name in metadata]
    if any(present) and not all(present): raise Error('Incomplete previous update metadata')
    if all(present): names+=metadata
    for name in names:
        p=previous/safe_name(name); q=candidate/name
        q.parent.mkdir(parents=True,exist_ok=True); shutil.copy2(p,q)
    for p in candidate.rglob('*'):
        if p.is_dir(): p.chmod(0o755)
    candidate.chmod(0o755)
    return old['source']

def verify_rollback_profile(candidate):
    if (candidate/'app/temo/durable_credit.py').is_file():
        return
    if json.loads((ETC/'routed.json').read_text()).get('additional_lans'):
        raise Error('Restore the compatible single-LAN profile before rolling back the application.')
    with contextlib.closing(sqlite3.connect((DATA/'quota.db').as_uri()+'?mode=ro', uri=True)) as db:
        credit = db.execute("SELECT value FROM settings WHERE key='temo_credit_v1'").fetchone()
        if credit:
            period = db.execute('SELECT period_start FROM bundle_config LIMIT 1').fetchone()
            if period and json.loads(credit[0])['holds'].get(period[0]):
                raise Error('Current billing period has withheld credit from crash recovery. '
                            'The previous release cannot enforce it; review accounting before rollback.')

def transaction(action,file,apply=False):
    secure_dir(ROOT); preflight()
    if journal().exists() or guard_present(): raise Error('Recover the pending transaction first')
    source=installed_identity(verify=action!='repair')
    if action=='repair' and source!=ORIGINAL: raise Error('Original repair is not a downgrade')
    tid=uuid.uuid4().hex; stage=APP.parent/('.temo-update-'+tid); stage.mkdir(mode=0o700); candidate=stage/'release'; candidate.mkdir(mode=0o755)
    r=None
    try:
        if action=='repair': stage_repair(file,candidate); target=ORIGINAL
        elif action=='rollback':
            target=stage_rollback(candidate,source)
            verify_rollback_profile(candidate)
        else: target=stage_package(file,candidate,source)['target_sha256']
        same_runtime(candidate); flush_tree(candidate)
        print('Verified candidate:',(candidate/'release.version').read_text().strip(),target,flush=True)
        if not apply: print('Preflight only. No running services, installed code or database changed.'); return
        recovery_install()
        with locks():
            preflight()
            if journal().exists() or guard_present() or installed_identity(verify=action!='repair')!=source: raise Error('Concurrent release or transaction change')
            r={'id':tid,'phase':'quiescing','old_inode':ident(APP),'new_inode':ident(candidate),'source':source,'target':target,'boot_id':boot_id(),
               'started_at': int(time.time()), 'target_version': (candidate/'release.version').read_text().strip()}
            write_record(r)
            try:
                guard_on(); stop_services(); schema=check_db(True)
                if action=='rollback': verify_rollback_profile(candidate)
                copy_snapshot(r)
                validate_candidate(candidate, snap(r), schema)
                customer=customer_fingerprint(); network=network_fingerprint()
                r['schema_sha256'] = schema_digest(schema)
                r['phase']='prepared'; write_record(r); exchange(APP,candidate)
                system('start',DNS,GW); health(target,schema,customer,network); system('start',TIMER)
                if not active(TIMER) or not guard_healthy(): raise Error('Watchdog timer or maintenance gate failed')
                r['phase']='committed'; write_record(r); recover_record()
                print('Upgrade committed. Current customer state retained; snapshot:',snap(r),flush=True)
            except BaseException:
                # Journal and gate remain if rollback itself fails. Never erase
                # a committed database after traffic may have resumed.
                try: recover_record()
                except Exception as e: print('RECOVERY REQUIRED:',e,file=sys.stderr)
                raise
    finally:
        if r is None: shutil.rmtree(stage)

def main():
    p=argparse.ArgumentParser(description=__doc__); p.add_argument('action',choices=['check','apply','repair-check','repair','rollback-check','rollback','recover','verify-installed','status','uninstall']); p.add_argument('file',nargs='?'); p.add_argument('--boot',action='store_true'); p.add_argument('--drop-data',action='store_true'); a=p.parse_args()
    if os.geteuid()!=0: p.error('Run with sudo from local console')
    if bool(a.file)!=(a.action in ('check','apply','repair-check','repair')) or (a.boot and a.action!='recover') or (a.drop_data and a.action!='uninstall'): p.error('Invalid arguments')
    os.umask(0o077)
    signal.signal(signal.SIGTERM,lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    try:
        if a.action=='uninstall': uninstall(drop_data=a.drop_data); return 0
        if a.action=='verify-installed': print(installed_identity()); return 0
        if a.action == 'status':
            installed = installed_identity()
            print('Installed version:', (APP / 'release.version').read_text().strip())
            print('Installed payload SHA-256:', installed)
            print('Pending upgrade:', load_record()['phase'] if journal().exists() else 'none')
            records = [json.loads(path.read_text()) for path in ROOT.glob('*.json')
                       if re.fullmatch(r'[0-9a-f]{32}', path.stem)]
            for record in sorted(records, key=lambda item: item.get('started_at', 0), reverse=True)[:10]:
                started_at = record.get('started_at')
                started = (time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(started_at))
                           if started_at is not None else 'Date unavailable')
                print(started, record.get('target_version', record['target']), record['phase'])
            return 0
        if a.action=='recover':
            restart=False
            with locks(network=not a.boot):
                restart=not a.boot and journal().exists() and not active(BOOT)
                if restart and (active(GW) or active(DNS)): raise Error('Recovery dependency is inactive while application is running; inspect services')
                recover_record(a.boot or restart)
            if restart:
                system('reset-failed',BOOT,check=False); system('start',BOOT); start_services()
        else: transaction('repair' if a.action.startswith('repair') else 'rollback' if a.action.startswith('rollback') else 'update',a.file,a.action in ('apply','repair','rollback'))
    except (Exception,KeyboardInterrupt) as e:
        print('ERROR:',e,file=sys.stderr); return 1
    return 0
if __name__=='__main__': sys.exit(main())
