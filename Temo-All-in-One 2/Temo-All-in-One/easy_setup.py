#!/usr/bin/env python3
"""Local UI for the verified publisher engine. No automatic replacement of a running installation."""
import ipaddress as ip, json, os, pathlib, subprocess, tempfile, sys, re
from signed_bundle import verify_stage, load_wizard
P=pathlib.Path
HERE=P(__file__).resolve().parent

def choice(prompt, options, default=None):
    while True:
        try: answer=input(prompt).strip()
        except (EOFError,KeyboardInterrupt): return '0'
        if not answer and default is not None: answer=default
        if answer in options: return answer
        print('Choose one of: '+', '.join(options))

def approve(prompt):
    prompt=re.sub(r'(?i)\??[ .]*(?:type YES|Type YES).*$', '?', prompt)
    print('\n'+prompt+'\n1. Continue\n0. Cancel (default)')
    return choice('Choose [0]: ',('1','0'),'0')=='1'

def detected(port):
    """Only a unique usable address whose gateway is on-link is a proposed default."""
    if not port.gateway: return None
    try: gw=ip.IPv4Address(port.gateway)
    except ValueError: return None
    found=[]
    for raw in port.addresses:
        try: a=ip.IPv4Interface(raw)
        except ValueError: continue
        if (a.ip.is_private and not a.ip.is_link_local and not a.ip.is_loopback and a.network.prefixlen<=30
            and a.network.network_address<gw<a.network.broadcast_address and gw!=a.ip
            and a.network.network_address<a.ip<a.network.broadcast_address): found.append((str(a),str(gw)))
    return found[0] if len(found)==1 else None

def port_plan(q):
    ports=q.scan(); q.show_ports(ports)
    if len(ports)<2: raise ValueError('Connect at least two wired interfaces.')
    wan=q.choose_port(ports,'WAN1 (Internet)',[])
    if wan is None: return None
    lan=q.choose_port(ports,'LAN (customers)',[wan]) if len(ports)>2 else next(p for p in ports if p!=wan)
    if lan is None: return None
    print('LAN:',lan.name)
    wan2=q.choose_port(ports,'WAN2 (optional)',[wan,lan],optional=True) if len(ports)>2 else None
    wans=[]
    for i,port in enumerate([wan]+([wan2] if wan2 else []),1):
        hint=detected(port)
        print(f'\nWAN{i}: {port.name}. This signed engine requires STATIC setup. Client DHCP stays ON.')
        if hint:
            print(f'Found current {hint[0]} via {hint[1]}. Use only if reserved for this NIC on the router.')
            print('1. Reuse detected reserved address\n2. Enter another reserved address\n0. Cancel')
            action=choice('Choose [0]: ',('1','2','0'),'0')
            if action=='0': return None
            if action=='1': address,gateway=hint
        else:
            action='2'; print('No unambiguous current address/gateway; a reserved static address is needed.')
        if action=='2':
            address=q.ask('Reserved WAN IP/prefix',hint[0] if hint else None)
            gateway=q.ask('Upstream gateway',hint[1] if hint else port.gateway or None)
        wans.append((port,address,gateway))
    settings=q.DEFAULT_LAN.copy()
    print('\nLAN defaults: 10.10.0.1/23, DHCP 10.10.0.100–10.10.1.254')
    lan_choice=choice('1. Use defaults [Enter]  2. Custom  0. Cancel: ',('1','2','0'),'1')
    if lan_choice=='0': return None
    if lan_choice=='2':
        for key,label in [('lan_address','LAN address/prefix'),('pool_start','DHCP first'),('pool_end','DHCP last')]: settings[key]=q.ask(label,settings[key])
    return q.make_plan(lan,settings,wans)

def host(q,action,*args):
    p=subprocess.run(['sudo','--','/usr/bin/python3','-I',str(HERE/'host_prepare.py'),action,*args],text=True,capture_output=True)
    if p.returncode: raise ValueError((p.stderr or p.stdout).strip())
    return json.loads(p.stdout)

def get_state(q): return host(q,'inspect')

def provision(q):
    q.privileged('/usr/bin/python3','-I',HERE/'vpn_provision.py')

def local_apply(q,stage,local):
    current=host(q,'inspect')
    if current['state']!='installed': raise ValueError('Installed gateway required.')
    helper=local/'Temo-Update.py'
    source=subprocess.run(['sudo','/usr/bin/python3','-I',str(helper),'verify-installed'],text=True,capture_output=True,check=True).stdout.strip()
    manifest_path=local/'manifests'/source/'manifest.json'
    if not manifest_path.is_file(): raise ValueError('No signed update for this verified release. No changes.')
    # Private per-attempt directory: a cancelled/failed attempt never blocks retry.
    attempt=P(tempfile.mkdtemp(prefix='attempt-',dir=stage))
    update=attempt/'local-vpn-update.zip'
    import zipfile
    with zipfile.ZipFile(update,'x',compression=zipfile.ZIP_STORED) as z:
        for name in ('manifest.json','manifest.sig','payload.tar.gz'):
            z.write(local/name if name=='payload.tar.gz' else manifest_path.parent/name,name)
    helper=local/'Temo-Update.py'
    q.privileged('/usr/bin/python3','-I',helper,'verify-installed')
    # Check before downloading or interrupting the installed service.
    q.privileged('/usr/bin/python3','-I',helper,'check',update)
    if not approve('Apply the local Temo12.8 All-in-One LAB build using a NEW local signing key? This is NOT an Instinct-signed update. Disable VPN first, disconnect clients and keep an external backup. The updater checkpoints customer data. If system DNS is missing, the provisioner may fill DNS on the managed WAN for this boot. No network files are rewritten.'): return
    provision(q)
    q.privileged('/usr/bin/python3','-I',helper,'apply',update)
    q.open_dashboard(q.installed_address())

def install_flow(q,backend,stage,local):
    state=get_state(q)
    if state['state']=='installed':
        ident=subprocess.run(['sudo','/usr/bin/python3','-I',str(local/'Temo-Update.py'),'verify-installed'],text=True,capture_output=True,check=True).stdout.strip()
        if state.get('lan_missing') or (state.get('lan_port') and not q.active('temo-gateway.service')):
            print("Management LAN:",state['lan_port'],state['lan_address'])
            if not approve("Management address or gateway unavailable. Check the LAN cable and switch. Save a private database snapshot, restore the confirmed address on the original adapter if needed and start the gateway? No WAN or Netplan changes."):
                print("Cancelled before LAN recovery.")
                return
            q.privileged('/usr/bin/python3','-I',local/'Temo-Uninstall.py',stage/'desktop_network.py','--restore-lan')
        if ident==json.loads((local/'manifest.json').read_text())['target_sha256']:
            print('Temo12.8 build already installed. No reinstall.'); q.open_dashboard(q.installed_address()); return
        print('Existing supported Temo detected. Upgrade in place; no clean reinstall required.')
        local_apply(q,stage,local); return
    if state['state']=='blocked': raise ValueError(state['reason'])
    if state['state']=='repair' or (state['state']=='resume' and
            state.get('release')!=json.loads((local/'manifest.json').read_text())['version']):
        print('Inactive installation detected. Recovery keeps the current database.')
        if not approve('Back up customer data, finish any pending Desktop restore and prepare Temo 12.8? Networking may disconnect. No customer data will be removed.'):
            print('Cancelled before recovery.')
            return
        q.privileged('/usr/bin/python3','-I',local/'Temo-Uninstall.py',stage/'desktop_network.py','--repair')
        state=get_state(q)
        if state['state']!='resume':
            raise ValueError('Network recovery needs review. Check option 3 before continuing.')
    print('Detected host state:',state['state'])
    plan=port_plan(q)
    if plan is None: print('Cancelled.'); return
    q.review(plan)
    mode='fresh'
    if state['state']=='residual':
        print('1. Start a new database (archive remaining Temo files)\n2. Keep a verified existing database\n0. Cancel')
        m=choice('Choose [0]: ',('1','2','0'),'0')
        if m=='0': return
        mode='keep' if m=='2' else 'fresh'
    elif state['state']=='resume':
        ident=subprocess.run(['sudo','/usr/bin/python3','-I',str(local/'Temo-Update.py'),'verify-installed'],text=True,capture_output=True,check=True).stdout.strip()
        if ident!=json.loads((local/'manifest.json').read_text())['target_sha256']: raise ValueError('Partial installation belongs to another release. No changes.')
        mode='resume'
    if not approve('Isolated LAB only. Obtain the verified Xray engine (local archive or official download), validate it and install the displayed plan? Disconnect customers; keep an external backup.'): return
    provision(q)
    if state['state']!='resume':
        print('Preparation:',host(q,'prepare',mode,state['state']))
    q.privileged('bash',backend,'--plan')
    if state['state']!='resume': q.privileged('bash',backend,'--yes')
    converting=q.active('NetworkManager.service')
    if not converting and not q.active('systemd-networkd.service'): raise ValueError('Neither supported network manager is active.')
    activate(q,plan,converting)

def activate(q,plan,converting):
    migration=False; attempted=False; confirmed=False
    try:
        if converting:
            q.desktop('begin',plan); migration=True
        q.prepare_admin()
        q.network('preview',plan); attempted=True; q.network('apply',plan)
        address=str(ip.IPv4Interface(plan['lan_address']).ip)
        q.open_dashboard(address)
        if approve('Sign in on this Mini PC. Did the dashboard work? Selecting 1 runs the original health checks and confirms the network. Selecting 0 restores the prior network.'):
            q.desktop('confirm'); confirmed=True
            print('Setup complete. Dashboard: http://'+address+':8080/')
        else: print('Network not confirmed; restoring previous settings.')
    finally:
        if not confirmed:
            try:
                if migration: q.desktop('restore')
                elif attempted: q.network('revert')
            except Exception as e: print('Rollback needs inspection; the original watchdog remains armed:',e)

def local_maintenance(stage):
    local=HERE/'local-release'
    # Pin this explicit local build; publisher trust is unchanged.
    import hashlib
    if hashlib.sha256((local/'local-build-public.pem').read_bytes()).hexdigest() != 'cfd3cb193cfbe7b2c46bd5e3c36ddbaabb9ca15725c57b9b75933e739a296300':
        raise ValueError('Local build public key mismatch')
    # Verify detached signatures before invoking any local candidate file.
    for filename,sig in [('installer.sh','installer.sh.sig'),('manifest.json','manifest.sig'),('Temo-Update.py','Temo-Update.py.sig'),('Temo-Maintenance.py','Temo-Maintenance.py.sig'),('Temo-Uninstall.py','Temo-Uninstall.py.sig')]:
        subprocess.run(['openssl','pkeyutl','-verify','-pubin','-inkey',str(local/'local-build-public.pem'),'-rawin','-in',str(local/filename),'-sigfile',str(local/sig)],check=True)
    import base64, hashlib
    manifest=json.loads((local/'manifest.json').read_text())
    payload=(local/'payload.tar.gz').read_bytes()
    if hashlib.sha256(payload).hexdigest()!=manifest['target_sha256']:
        raise ValueError('Local payload checksum mismatch')
    # The clean installer and the offline update must deploy identical bytes.
    raw=(local/'installer.sh').read_bytes()
    encoded=raw.split(b'\nTEMO_PAYLOAD_START\n',1)[1].split(b'\nTEMO_PAYLOAD_END',1)[0]
    if base64.b64decode(b''.join(encoded.splitlines()),validate=True)!=payload:
        raise ValueError('Signed installer and update payload differ')
    identity=json.loads((HERE/'BUILD-IDENTITY.json').read_text())
    if any(identity.get(k)!=v for k,v in manifest.items()):
        raise ValueError('Build identity differs from signed manifest')
    sources=identity.get('supported_sources')
    if (not isinstance(sources,list) or not sources or
        any(not isinstance(x,str) or not re.fullmatch(r'[0-9a-f]{64}',x) for x in sources) or
        len(set(sources))!=len(sources) or manifest['source_sha256'] not in sources):
        raise ValueError('Invalid supported source identities')
    items=list((local/'manifests').iterdir())
    if {item.name for item in items}!=set(sources) or any(not item.is_dir() for item in items):
        raise ValueError('Missing or unexpected signed upgrade manifests')
    for item in items:
        subprocess.run(['openssl','pkeyutl','-verify','-pubin','-inkey',str(local/'local-build-public.pem'),'-rawin','-in',str(item/'manifest.json'),'-sigfile',str(item/'manifest.sig')],check=True)
        m=json.loads((item/'manifest.json').read_text())
        if m!={**manifest,'source_sha256':item.name}:
            raise ValueError('Unexpected signed update identity')
    print('Signed installer, payload and all upgrade manifests agree.')
    return local

def current_maintenance(q,local,action):
    if action=='backup' and not approve('Create consistent backup? Internet and DHCP stop briefly.'): return
    q.privileged('/usr/bin/python3','-I',local/'Temo-Maintenance.py',action)

def restore_network(q):
    state = get_state(q)
    if not (state.get('dashboard_wan') and state.get('desktop_confirmed')):
        return q.restore()
    if not state.get('setup_snapshot'):
        raise ValueError('Original Desktop setup snapshot unavailable after a previous WAN change. Inspect the external backup before restoring. No changes made.')
    if approve('Restore the original Ubuntu Desktop network and stop Temo routing on ALL uplinks? Customer data is retained.'):
        q.network('restore-setup')
        q.desktop('restore')

def main():
    if os.geteuid()==0 or not sys.stdin.isatty(): raise ValueError('Run locally as a normal user.')
    with tempfile.TemporaryDirectory(prefix='temo-easy-signed-') as d:
        stage=P(d); verify_stage(stage); q=load_wizard(stage); q.host_check()
        q.yes_answer=approve # numeric, never silently approves
        local=local_maintenance(stage); backend=local/'installer.sh'
        print('Temo12.8 All-in-One — LOCAL LAB build, not publisher-approved. Original publisher key remains unchanged. Future publisher updates require a bridge for this build.')
        while True:
            print('\n1. Install Temo12.8 (existing supported releases preserved)\n2. Open dashboard\n3. Status and Ethernet ports\n4. Create verified backup\n5. Enable automatic startup\n6. Recover interrupted local update\n7. Roll back local application update\n8. Restore previous network\n9. Verify backup\n10. Full Uninstall (restore network, remove app and customer data)\n0. Exit')
            action=choice('Choose: ',tuple('1234567890')+('10',))
            if action=='0': return
            try:
                if action=='1': install_flow(q,backend,stage,local)
                elif action=='2':
                    if not q.active('temo-gateway.service'): print('Dashboard inactive; use status or resume setup.'); continue
                    q.open_dashboard(q.installed_address())
                elif action=='3':
                    q.show_ports(q.scan()); print(json.dumps(get_state(q),indent=2));
                    for u in ('temo-gateway.service','temo-dnsmasq.service','temo-network-recover.service','temo-network-watchdog.timer','systemd-networkd.service','NetworkManager.service'):
                        print(u, 'active' if q.active(u) else 'inactive')
                    if q.active('temo-gateway.service'): print('Dashboard: http://'+q.installed_address()+':8080/')
                elif action=='4': current_maintenance(q,local,'backup')
                elif action=='5': current_maintenance(q,local,'boot-enable')
                elif action=='6': q.privileged('/usr/bin/python3','-I',local/'Temo-Update.py','recover')
                elif action=='7':
                    if approve('Roll back the local application update, preserving current data? Disable VPN first.'): q.privileged('/usr/bin/python3','-I',local/'Temo-Update.py','rollback')
                elif action=='8': restore_network(q)
                elif action=='10':
                    q.privileged('/usr/bin/python3','-I',local/'Temo-Uninstall.py',stage/'desktop_network.py')
                elif action=='9':
                    path=q.ask('Path to backup .tar.gz (Enter cancels)')
                    if path: q.privileged('/usr/bin/python3','-I',local/'Temo-Maintenance.py','verify',P(path).expanduser().resolve())
            except (OSError,ValueError,RuntimeError,subprocess.SubprocessError) as e: print('Setup stopped:',e,'\nNo automatic reinstall. Retain backups; check status before retrying.')
            except (KeyboardInterrupt,EOFError): print('\nCancelled. Recovery timers remain active.'); return
if __name__=='__main__':
    try: main()
    except (OSError,ValueError,RuntimeError,subprocess.SubprocessError) as e: print('Setup stopped:',e,file=sys.stderr); sys.exit(1)
