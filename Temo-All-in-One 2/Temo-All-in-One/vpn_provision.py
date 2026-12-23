#!/usr/bin/env python3
"""Download fixed official engine releases, verify GitHub release asset SHA256 and validate configs; no services started."""
import hashlib, json, os, pathlib, re, shutil, stat, subprocess, sys, tarfile, tempfile, urllib.request, urllib.parse, urllib.error, zipfile, socket, time, argparse, importlib.util
P=pathlib.Path
ROOT=P('/opt/temo-vpn-cores')
SPECS={'xray':('XTLS/Xray-core','v26.6.27','Xray-linux-64.zip','xray')}
PINNED={'xray':'b3e5902d06d6282fe53cfa2fc426058b9aeaa429b2c812e20887cd47f26d08bf'}
LIMIT=160*1024*1024
CACHE=P(__file__).resolve().parent/'vpn-assets'

def release_url(spec):
    return f'https://github.com/{spec[0]}/releases/download/{spec[1]}/{spec[2]}'

def local_archive(path):
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    with os.fdopen(fd,'rb') as f:
        info=os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size>LIMIT: raise ValueError('Invalid offline asset')
        data=f.read(LIMIT+1)
        if len(data)>LIMIT: raise ValueError('Offline asset too large')
        return data

def checked_archive(engine, spec, fetcher=None, cache=None):
    cache=CACHE if cache is None else cache
    fetcher=fetch if fetcher is None else fetcher
    candidate=cache/spec[2]; url=release_url(spec); expected=PINNED[engine]
    if candidate.exists() or candidate.is_symlink():
        archive=local_archive(candidate)
    else:
        archive=fetcher(url,LIMIT)
    if hashlib.sha256(archive).hexdigest()!=expected:
        raise ValueError(f'{engine}: official pinned SHA256 mismatch; asset rejected')
    return url,expected,archive

def retry_fetch(url,limit):
    for attempt in range(3):
        try: return fetch(url,limit)
        except (urllib.error.URLError,TimeoutError) as e:
            if isinstance(e,urllib.error.HTTPError) and e.code not in (429,500,502,503,504): raise
            if isinstance(getattr(e,'reason',None), socket.gaierror): raise
            if attempt==2: raise
            time.sleep(2**attempt)

def dns_preflight():
    if all((CACHE/s[2]).is_file() for s in SPECS.values()): return
    try:
        subprocess.run(['getent','ahostsv4','github.com'],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=8)
        return
    except (OSError,subprocess.SubprocessError): pass
    print('GitHub DNS failed. Checking the current Temo-managed WAN for missing DNS.',flush=True)
    spec=importlib.util.spec_from_file_location('temo_host_dns',P(__file__).with_name('host_dns.py'))
    helper=importlib.util.module_from_spec(spec);spec.loader.exec_module(helper)
    try: print(helper.repair_installed(),flush=True)
    except (ValueError,RuntimeError,OSError,subprocess.SubprocessError) as e: print('Runtime DNS repair not possible:',e,flush=True)
    try:
        subprocess.run(['getent','ahostsv4','github.com'],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=8)
    except (OSError,subprocess.SubprocessError) as e:
        raise ValueError('GitHub DNS still unavailable. Put the exact official Xray archive in vpn-assets/ and retry; no app or DB change. See README-AR.txt.') from e

HOSTS={'api.github.com','github.com','release-assets.githubusercontent.com','objects.githubusercontent.com','github-releases.githubusercontent.com'}
def allowed(url):
    p=urllib.parse.urlparse(url)
    return p.scheme=='https' and p.hostname in HOSTS and not p.username and not p.password and p.port in (None,443)
class Redirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,req,fp,code,msg,headers,newurl):
        if not allowed(newurl): raise ValueError('Unexpected download redirect host')
        return super().redirect_request(req,fp,code,msg,headers,newurl)
OPENER=urllib.request.build_opener(urllib.request.ProxyHandler({}),Redirect())
def fetch(url,limit):
    if not allowed(url): raise ValueError('Invalid release URL')
    with OPENER.open(urllib.request.Request(url,headers={'User-Agent':'Temo-local-lab/1.0','Accept':'application/vnd.github+json' if 'api.github.com' in url else 'application/octet-stream'}),timeout=45) as r:
        if not allowed(r.geturl()): raise ValueError('Unexpected response URL')
        data=r.read(limit+1)
        if len(data)>limit: raise ValueError('Release asset exceeds size limit')
        return data
def member_bytes(archive,spec):
    import io
    name=spec[3]
    if spec[2].endswith('.zip'):
        with zipfile.ZipFile(io.BytesIO(archive)) as z:
            matches=[m for m in z.infolist() if m.filename==name]
            if len(matches)!=1 or matches[0].is_dir() or matches[0].file_size>LIMIT or stat.S_IFMT(matches[0].external_attr>>16) not in (0,stat.S_IFREG): raise ValueError('Invalid executable member')
            return z.read(matches[0])
    with tarfile.open(fileobj=io.BytesIO(archive),mode='r:gz') as t:
        matches=[m for m in t.getmembers() if m.name==name]
        if len(matches)!=1 or not matches[0].isfile() or matches[0].size>LIMIT: raise ValueError('Invalid executable member')
        return t.extractfile(matches[0]).read()
def run(args):
    p=subprocess.run(list(map(str,args)),stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,timeout=30,env={'PATH':'/usr/sbin:/usr/bin:/sbin:/bin','HOME':'/nonexistent'})
    if p.returncode: raise ValueError(f'{pathlib.Path(args[0]).name} failed version/configuration preflight: '+(p.stderr or p.stdout)[-500:])
    return p.stdout
def check_configs(work):
    # Synthetic credentials; check syntax only, never start a tunnel or send traffic.
    uuid='00000000-0000-4000-8000-000000000001'
    xr={'log':{'loglevel':'none'},'inbounds':[{'protocol':'tun','tag':'temo-tun','settings':{'name':'temovpn0','mtu':1400,'gateway':['198.18.0.1/30']}}],'outbounds':[{'protocol':'vless','tag':'temo-remote','settings':{'vnext':[{'address':'192.0.2.1','port':443,'users':[{'id':uuid,'encryption':'none'}]}]},'streamSettings':{'network':'tcp','sockopt':{'mark':1024}}}]}
    for name,obj,cmd in [('xray',xr,['run','-test','-c'])]:
        config=work/(name+'.json'); config.write_text(json.dumps(obj)); run([work/name,*cmd,config])
def reuse_verified_cores():
    """Reuse the exact pinned build recorded by a previous successful provision.

    Root-owned provenance is local evidence, not a new publisher signature.
    Missing or modified records fall back to official archives, never trust blindly.
    """
    def safe(path, directory=False):
        if path.is_symlink(): return False
        try: info=path.stat()
        except OSError: return False
        return info.st_uid==0 and not info.st_mode&0o022 and (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))
    if not safe(ROOT,True) or not safe(ROOT/'provenance.json'): return False
    try:
        report=json.loads((ROOT/'provenance.json').read_text())
        for engine,spec in SPECS.items():
            binary=ROOT/engine; row=report[engine]
            if not safe(binary) or row['source']!=release_url(spec) or row['asset_sha256']!=PINNED[engine]: return False
            if hashlib.sha256(binary.read_bytes()).hexdigest()!=row['binary_sha256']: return False
            if spec[1][1:] not in run([binary,'version']).splitlines()[0]: return False
        with tempfile.TemporaryDirectory(prefix='temo-core-check-') as tmp:
            work=P(tmp)
            for engine in SPECS: shutil.copy2(ROOT/engine,work/engine)
            check_configs(work)
        return True
    except (OSError,ValueError,KeyError,TypeError,IndexError,subprocess.SubprocessError): return False

def main():
    if os.geteuid()!=0 or os.uname().machine!='x86_64': raise ValueError('Root on amd64 Ubuntu required')
    if not P('/dev/net/tun').exists():
        subprocess.run(['/usr/sbin/modprobe','tun'],check=True,timeout=15)
    if not P('/dev/net/tun').is_char_device(): raise ValueError('TUN unavailable; no application changed')
    if reuse_verified_cores():
        print('Existing pinned Xray verified and reused; no download required.',flush=True)
        return
    dns_preflight()
    with tempfile.TemporaryDirectory(prefix='.temo-cores-',dir='/opt') as tmp:
        work=P(tmp); work.chmod(0o700); report={}
        for engine,spec in SPECS.items():
            print('Downloading and verifying',engine,spec[1],flush=True)
            try:
                url,digest,archive=checked_archive(engine,spec,fetcher=retry_fetch)
            except (OSError,urllib.error.URLError,TimeoutError) as e:
                raise ValueError(f'{engine}: download failed ({e}). Place the exact official archive in vpn-assets/ and retry. No app or database change.') from e
            binary=member_bytes(archive,spec)
            if binary[:4]!=b'\x7fELF': raise ValueError('Invalid Linux executable')
            path=work/engine; path.write_bytes(binary); path.chmod(0o755)
            report[engine]={'version':run([path,'version']).splitlines()[0], 'asset_sha256':digest,'binary_sha256':hashlib.sha256(binary).hexdigest(),'source':url}
            if spec[1][1:] not in report[engine]['version']: raise ValueError('Engine version mismatch')
        check_configs(work)
        (work/'provenance.json').write_text(json.dumps(report,indent=2)+'\n')
        for name in ('xray.json',): (work/name).unlink()
        if ROOT.exists() or ROOT.is_symlink():
            if ROOT.is_symlink() or ROOT.stat().st_uid!=0 or ROOT.stat().st_mode&0o022 or not ROOT.is_dir(): raise ValueError('Unsafe existing core directory')
            for engine in SPECS:
                target=ROOT/engine
                if target.is_symlink() or not target.is_file() or target.stat().st_uid!=0 or target.stat().st_mode&0o022 or hashlib.sha256(target.read_bytes()).hexdigest()!=report[engine]['binary_sha256']: raise ValueError('Existing different engine; refusing to overwrite it')
        else:
            ready=work/'ready'; ready.mkdir(0o755)
            for name in (*SPECS,'provenance.json'): os.rename(work/name,ready/name)
            os.rename(ready,ROOT)
        print('Xray installed/verified; syntax checks passed. No tunnel activated.',flush=True)
if __name__=='__main__':
    try: main()
    except Exception as e: print('VPN prerequisite failed:',e,file=sys.stderr); sys.exit(1)
