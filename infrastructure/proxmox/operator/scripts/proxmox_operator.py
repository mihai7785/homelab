#!/usr/bin/env python3
"""Proxmox operator: pinned TLS, live pool guard, approved SHA-256 plans and UPID checks.

Two standalone PVE hosts are approved: homelab (HP, default) and proxmox-rog (ROG).
Select one with --host for permissions/pool/guard-check/plan; apply takes the host
from the approved hash-bound plan only."""
from __future__ import annotations
import argparse
import hashlib
import hmac
import http.client
import json
import os
import re
import ssl
import stat
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

CONFIG = Path.home() / '.config/proxmox/operator.json'
PLAN_DIR = Path.home() / 'workspace/proxmox-plans'
POOL = 'agent-managed'
PBS = 'pbs'
DEFAULT_HOST = 'homelab'
# The only approved entries. Never derive a host from other operator.json keys.
# The instances are standalone: the same VMID on two hosts is two unrelated guests.
HOSTS = {
    'homelab': {'node':'homelab','api_host':'192.168.1.100','port':8006,
                'templates':(120,9000),'protected':(200,120,9000),
                'permission_paths':('/pool/agent-managed','/vms/301','/vms/200','/vms/120','/vms/9000','/storage/pbs','/')},
    'proxmox-rog': {'node':'proxmox-rog','api_host':'192.168.1.12','port':8006,
                    'templates':(400,),'protected':(200,102,400),
                    'permission_paths':('/pool/agent-managed','/vms/400','/vms/200','/vms/102','/storage/pbs','/storage/local-lvm','/')},
}
TEMPLATES = HOSTS[DEFAULT_HOST]['templates']
PROTECTED = HOSTS[DEFAULT_HOST]['protected']
CONFIG_KEYS = {'host','token_id','secret','fingerprint'}
OPERATIONS = ('start','shutdown','stop','reboot','snapshot','snapshot-delete','backup','clone','config','delete')
TASK_TYPES = {'start':'qmstart','shutdown':'qmshutdown','stop':'qmstop',
              'reboot':'qmreboot','snapshot':'qmsnapshot','snapshot-delete':'qmdelsnapshot','backup':'vzdump',
              'clone':'qmclone','config':'qmconfig','delete':'qmdestroy'}
CONFIG_PRIVS = {'description':'VM.Config.Options','tags':'VM.Config.Options','onboot':'VM.Config.Options',
                'cores':'VM.Config.CPU','memory':'VM.Config.Memory','balloon':'VM.Config.Memory','agent':'VM.Config.Options'}

class SafeError(Exception):
    """Messages intentionally omit request/response bodies, tokens and arbitrary VM config."""

def profile(host):
    if not isinstance(host,str) or host not in HOSTS:raise SafeError('Host is not an approved operator entry')
    return HOSTS[host]

def read_config(host=DEFAULT_HOST):
    prof=profile(host)
    try:
        fd=os.open(CONFIG,os.O_RDONLY|os.O_NOFOLLOW)
    except OSError:
        raise SafeError('Operator configuration invalid or unavailable') from None
    try:
        st=os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid!=os.getuid() or stat.S_IMODE(st.st_mode)!=0o600:
            raise SafeError('Operator configuration must be a regular 0600 file owned by this user')
        if st.st_size>65536:raise SafeError('Operator configuration invalid or unavailable')
        with os.fdopen(fd,'rb') as handle:
            fd=None
            raw=json.loads(handle.read(65537))
        if not isinstance(raw,dict):raise ValueError()
        entry=raw[host]
        if not isinstance(entry,dict) or set(entry)-(CONFIG_KEYS|{'node'}) or not all(isinstance(entry.get(k),str) and entry[k] for k in CONFIG_KEYS):
            raise ValueError()
        if 'node' in entry and entry['node']!=prof['node']:raise ValueError()
        if not re.fullmatch(r'[A-Za-z0-9._-]+@[A-Za-z0-9._-]+![A-Za-z0-9._-]+',entry['token_id']) or not re.fullmatch('[A-Za-z0-9_-]{1,256}',entry['secret']):
            raise ValueError()
        if endpoint(entry['host'])!=(prof['api_host'],prof['port']):
            raise SafeError('Configured endpoint does not match approved identity for '+host)
        fingerprint=pin(entry['fingerprint'])
        # Two approved hosts sharing one pinned certificate means a copied/misbound entry.
        for other in HOSTS:
            if other!=host and isinstance(raw.get(other),dict) and isinstance(raw[other].get('fingerprint'),str):
                try:same=pin(raw[other]['fingerprint'])==fingerprint
                except SafeError:same=False
                if same:raise SafeError('Approved hosts must not share a TLS pin')
        return {k:entry[k] for k in CONFIG_KEYS}
    except SafeError:raise
    except (OSError, ValueError, KeyError, TypeError):
        raise SafeError('Operator configuration invalid or unavailable') from None
    finally:
        if fd is not None:os.close(fd)

def endpoint(host):
    try:
        p=urlsplit(host if '://' in host else 'https://'+host)
        if p.scheme!='https' or not p.hostname or p.username or p.password or p.path not in ('','/') or p.query or p.fragment:
            raise ValueError()
        return p.hostname,p.port or 8006
    except (TypeError,ValueError):
        raise SafeError('Invalid HTTPS endpoint') from None

def pin(value):
    if not isinstance(value,str):raise SafeError('Invalid SHA-256 pin')
    value=re.sub('^sha256[:=]','',value.strip(),flags=re.I).replace(':','').lower()
    if not re.fullmatch('[0-9a-f]{64}',value):raise SafeError('Invalid SHA-256 pin')
    return value

def node_name(value):
    if not isinstance(value,str) or not re.fullmatch('[A-Za-z0-9_.-]{1,64}',value):
        raise SafeError('Invalid node')
    return value

def vmid_number(value):
    if type(value) is not int or not 100 <= value <= 999999999:
        raise SafeError('Invalid VMID')
    return value

class PinnedPVE:
    def __init__(self,entry,host=DEFAULT_HOST):
        prof=profile(host)
        self.hostname,self.port=endpoint(entry['host'])
        if (self.hostname,self.port)!=(prof['api_host'],prof['port']):
            raise SafeError('Configured endpoint does not match approved identity for '+host)
        self.host_key=host
        self.pin=pin(entry['fingerprint'])
        if not all(isinstance(entry[k],str) and re.fullmatch('[\x21-\x7e]+',entry[k]) for k in ('token_id','secret')):
            raise SafeError('Operator configuration invalid or unavailable')
        self._authorization='PVEAPIToken='+entry['token_id']+'='+entry['secret']

    def __repr__(self):return f'PinnedPVE(host={self.host_key!r})'

    def request(self,method,path,data=None):
        if method not in ('GET','POST','DELETE') or not isinstance(path,str) or not re.fullmatch('/[A-Za-z0-9_./%~-]+',path) or '..' in path:
            raise SafeError('Invalid API request')
        if method!='GET' and not getattr(self,'_approved_write',False):
            raise SafeError('Write requires approved apply gate')
        context=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname=False
        context.verify_mode=ssl.CERT_NONE
        conn=http.client.HTTPSConnection(self.hostname,self.port,timeout=20,context=context)
        try:
            conn.connect()
            cert=conn.sock.getpeercert(binary_form=True)
            if not cert or not hmac.compare_digest(hashlib.sha256(cert).hexdigest(),self.pin):
                raise SafeError('TLS certificate fingerprint mismatch')
            target='/api2/json'+path
            if method in ('GET','DELETE') and data:target+='?'+urlencode(data)
            body=urlencode(data or {}).encode('utf-8') if method=='POST' else None
            headers={'Authorization':self._authorization,'Accept':'application/json'}
            if method=='POST':headers['Content-Type']='application/x-www-form-urlencoded'
            conn.request(method,target,body=body,headers=headers)
            response=conn.getresponse()
            if response.status != 200:raise SafeError('API returned HTTP '+str(response.status))
            raw=response.read(16*1024*1024+1)
            if len(raw)>16*1024*1024:raise SafeError('API response too large')
            value=json.loads(raw)
            if not isinstance(value,dict) or 'data' not in value:raise SafeError('Unexpected API response')
            return value['data']
        except SafeError:raise
        except (OSError,ssl.SSLError,http.client.HTTPException,ValueError,TypeError):
            raise SafeError('TLS, transport or JSON failure') from None
        finally:conn.close()

    def get(self,path,params=None):return self.request('GET',path,params)
    def write(self,method,path,body):
        if not getattr(self,'_approved_write',False):raise SafeError('Write requires approved apply gate')
        return self.request(method,path,body)

def permissions(client,path):
    data=client.get('/access/permissions',{'path':path})
    if not isinstance(data,dict) or not isinstance(data.get(path),dict):raise SafeError('Permission map unavailable')
    return {key:int(val) for key,val in data[path].items() if isinstance(key,str) and val in (0,1)}

def require_priv(client,path,privilege):
    # /access/permissions maps privilege to propagation flag (0 or 1),
    # not a grant/deny boolean. Presence of the key grants the privilege.
    if privilege not in permissions(client,path):
        raise SafeError('Required privilege unavailable: '+privilege+' at '+path)

def endpoint_identity(client,host):
    """Non-secret identity a plan binds to. Only PinnedPVE has network access in this module."""
    prof=profile(host)
    fingerprint=None
    if isinstance(client,PinnedPVE):
        if client.host_key!=host or (client.hostname,client.port)!=(prof['api_host'],prof['port']):
            raise SafeError('Client endpoint is not bound to the plan host')
        fingerprint=client.pin
    return {'host':host,'api':prof['api_host']+':'+str(prof['port']),'node':prof['node'],'fingerprint_sha256':fingerprint}

def guard_member(client,vmid,host=DEFAULT_HOST):
    prof=profile(host)
    vmid_number(vmid)
    if vmid in prof['protected']:raise SafeError('Protected VMID refused')
    data=client.get('/pools/'+POOL)
    if not isinstance(data,dict) or not isinstance(data.get('members'),list):raise SafeError('Pool membership unavailable')
    matches=[item for item in data['members'] if isinstance(item,dict) and item.get('vmid')==vmid and item.get('type')=='qemu']
    if len(matches)!=1:raise SafeError('VMID is not a unique live QEMU member of '+POOL)
    member=matches[0]
    if node_name(member.get('node'))!=prof['node']:raise SafeError('Pool member is not on the selected host node')
    if member.get('template') not in (0,False):raise SafeError('Template flag absent or guest is a template')
    return member

def validate_clone(source,newid,host=DEFAULT_HOST):
    prof=profile(host)
    vmid_number(source);vmid_number(newid)
    if source not in prof['templates'] or not 400<=newid<=499 or newid in prof['protected'] or newid==source:
        raise SafeError('Clone must use a template approved for '+host+' ('+'/'.join(map(str,prof['templates']))+') and a free VMID 400..499')
    return source,newid

def upid_check(node,upid):
    if not isinstance(upid,str) or len(upid)>512 or not re.fullmatch(r'UPID:[A-Za-z0-9_.-]+:[^\s/]+:',upid):
        raise SafeError('API write did not return a valid UPID')
    if upid.split(':',2)[1]!=node_name(node):raise SafeError('UPID node mismatch')
    return upid

def poll_task(client,node,upid,timeout=1800,action=None,vmid=None):
    upid_check(node,upid)
    parts=upid.split(':')
    if len(parts)!=9 or (action is not None and parts[5]!=TASK_TYPES.get(action)):
        raise SafeError('UPID does not identify the planned operation')
    if vmid is not None and parts[6] and parts[6]!=str(vmid):
        raise SafeError('UPID does not identify the planned VMID')
    deadline=time.monotonic()+timeout
    path='/nodes/'+node+'/tasks/'+quote(upid,safe='')+'/status'
    while True:
        data=client.get(path)
        if not isinstance(data,dict) or data.get('status') not in ('running','stopped'):
            raise SafeError('Malformed UPID task status')
        if ((data.get('upid') is not None and data['upid']!=upid)
                or (data.get('type') is not None and data['type']!=parts[5])
                or (data.get('id') is not None and str(data['id'])!=parts[6])):
            raise SafeError('UPID task identity mismatch')
        if data['status']=='stopped':
            if data.get('exitstatus')!='OK':raise SafeError('UPID task ended without OK: '+upid)
            return {'upid':upid,'status':'stopped','exitstatus':'OK'}
        if time.monotonic()>=deadline:raise SafeError('UPID task not finished before timeout: '+upid)
        time.sleep(3)

def option_values(action,options):
    if not isinstance(options,dict):raise SafeError('Invalid operation options')
    allowed={'snapshot':{'snapname'},'snapshot-delete':{'snapname'},'clone':{'newid','name'},'config':{'settings'}}.get(action,set())
    if set(options)!=allowed if action in ('snapshot','snapshot-delete','clone','config') else bool(options):
        raise SafeError('Invalid options for operation')
    if action in ('snapshot','snapshot-delete'):
        name=options['snapname']
        if not isinstance(name,str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,39}',name) or name.lower() in ('current','pending'):
            raise SafeError('Invalid or reserved snapshot name')
        if action=='snapshot-delete' and not name.startswith('hermes-optest-'):
            raise SafeError('Only operator test snapshots may be deleted')
    if action=='clone':
        name=options['name']
        if not isinstance(name,str) or not re.fullmatch('[A-Za-z0-9][A-Za-z0-9_-]{0,49}',name):raise SafeError('Invalid clone name')
    if action=='config':
        settings=options['settings']
        if not isinstance(settings,dict) or not settings or set(settings)-set(CONFIG_PRIVS):raise SafeError('Config key not allowlisted')
        for key,value in settings.items():
            if key in ('cores','memory','balloon','onboot'):
                if type(value) is not int or value < (0 if key in ('balloon','onboot') else 1) or value > (1 if key=='onboot' else 262144):raise SafeError('Invalid config value')
            elif not isinstance(value,str) or len(value)>500 or '\x00' in value or '\n' in value:
                raise SafeError('Invalid config value')
    return options

def operation_spec(client,action,vmid,options,host=DEFAULT_HOST):
    prof=profile(host)
    vmid_number(vmid)
    if action not in OPERATIONS:raise SafeError('Operation not allowlisted')
    if not isinstance(options,dict):raise SafeError('Invalid operation options')
    if action=='clone':
        # The SOURCE is the only exception to live pool membership; the target must be new.
        if set(options)!={'newid','name'}:raise SafeError('Invalid options for operation')
        validate_clone(vmid,options.get('newid'),host)
        name=options.get('name')
        option_values(action,{'newid':options['newid'],'name':name})
        require_priv(client,'/vms/'+str(vmid),'VM.Clone')
        require_priv(client,'/pool/'+POOL,'VM.Allocate')
        free=client.get('/cluster/nextid',{'vmid':options['newid']})
        if str(free)!=str(options['newid']):raise SafeError('Requested new VMID not available')
        resources=client.get('/cluster/resources',{'type':'vm'})
        if not isinstance(resources,list) or any(isinstance(x,dict) and x.get('vmid')==options['newid'] for x in resources):
            raise SafeError('New VMID is already visible or inventory unavailable')
        sources=[x for x in resources if isinstance(x,dict) and x.get('vmid')==vmid and x.get('type')=='qemu']
        if len(sources)!=1:raise SafeError('Template source is not uniquely visible')
        node=node_name(sources[0].get('node'))
        if node!=prof['node']:raise SafeError('Template source is not on the selected host node')
        config=client.get(f'/nodes/{node}/qemu/{vmid}/config')
        if not isinstance(config,dict) or config.get('template') not in (1,True) or not isinstance(config.get('digest'),str):
            raise SafeError('Source is not a verified template')
        return {'action':action,'vmid':vmid,'options':options,'node':node,
                'request':{'method':'POST','path':f'/nodes/{node}/qemu/{vmid}/clone',
                           'body':{'newid':options['newid'],'name':name,'pool':POOL,'full':1}},
                'before':{'digest':config['digest'],'pool':POOL},
                'rollback':'No automatic rollback; clone removal requires a separate explicit destructive approval.'}
    member=guard_member(client,vmid,host)
    node=node_name(member['node'])
    option_values(action,options)
    vm_path=f'/vms/{vmid}'
    config=client.get(f'/nodes/{node}/qemu/{vmid}/config')
    if not isinstance(config,dict) or not isinstance(config.get('digest'),str):raise SafeError('VM config digest unavailable')
    if config.get('template') not in (None,0,False):raise SafeError('VM config identifies a template')
    current=client.get(f'/nodes/{node}/qemu/{vmid}/status/current')
    if not isinstance(current,dict) or current.get('status') not in ('running','stopped','paused','suspended'):
        raise SafeError('VM status unavailable')
    before={'digest':config['digest'],'status':current['status'],'pool':POOL}
    body={};method='POST'; path=f'/nodes/{node}/qemu/{vmid}'
    rollback='No automatic rollback; request a new approved plan before compensating.'
    if action in ('start','shutdown','stop','reboot'):
        require_priv(client,vm_path,'VM.PowerMgmt')
        path+=f'/status/{action}'
        if action=='stop':rollback='May lose unsaved guest data; starting later does not undo data loss.'
    elif action=='snapshot':
        require_priv(client,vm_path,'VM.Snapshot')
        rows=client.get(path+'/snapshot')
        if not isinstance(rows,list) or any(isinstance(x,dict) and x.get('name')==options['snapname'] for x in rows):
            raise SafeError('Snapshot name occupied or inventory unavailable')
        path+='/snapshot';body={'snapname':options['snapname'],'vmstate':0}
        rollback='Snapshot is retained; no automatic deletion or rollback.'
    elif action=='snapshot-delete':
        require_priv(client,vm_path,'VM.Snapshot')
        rows=client.get(path+'/snapshot')
        matching=[x for x in rows if isinstance(x,dict) and x.get('name')==options['snapname']] if isinstance(rows,list) else []
        if len(matching)!=1 or not isinstance(matching[0].get('snaptime'),int):
            raise SafeError('Scoped snapshot does not exist uniquely')
        before['snapshot_snaptime']=matching[0]['snaptime']
        method='DELETE';path+='/snapshot/'+options['snapname']
        rollback='Irreversible removal of this VM snapshot; PBS backups are not touched. No automatic rollback.'
    elif action=='backup':
        require_priv(client,vm_path,'VM.Backup')
        require_priv(client,'/storage/'+PBS,'Datastore.AllocateSpace')
        path=f'/nodes/{node}/vzdump';body={'vmid':vmid,'storage':PBS,'mode':'snapshot','remove':0}
        rollback='Backup is retained; never delete or prune backups.'
    elif action=='config':
        for privilege in set(CONFIG_PRIVS[k] for k in options['settings']):require_priv(client,vm_path,privilege)
        path+='/config';body={**options['settings'],'digest':config['digest']}
        before['settings']={k:config.get(k) for k in options['settings']}
        rollback='Restore previous allowlisted values with a separately approved plan; stored digest prevents stale writes.'
    elif action=='delete':
        require_priv(client,vm_path,'VM.Allocate')
        method='DELETE';body={'purge':0,'destroy-unreferenced-disks':0}
        rollback='Destructive and potentially irreversible; restore from a separately verified backup after separate approval. Never delete PBS VM or backup datastore.'
    return {'action':action,'vmid':vmid,'options':options,'node':node,
            'request':{'method':method,'path':path,'body':body},'before':before,'rollback':rollback}

def private_dir(path,create=False):
    """Require an operator-owned, non-symlink directory with no group/other access."""
    if create:path.mkdir(mode=0o700,parents=True,exist_ok=True)
    try:st=os.lstat(path)
    except OSError:raise SafeError('Operator plan directory unavailable') from None
    if not stat.S_ISDIR(st.st_mode) or st.st_uid!=os.getuid() or st.st_mode & 0o077:
        raise SafeError('Operator plan directory must be a private directory owned by this user')

def save_plan(client,action,vmid,options,host=DEFAULT_HOST):
    prof=profile(host)
    spec=operation_spec(client,action,vmid,options,host)
    if spec['node']!=prof['node']:raise SafeError('Plan node does not match selected host')
    obj={'schema':2,'created_at_utc':datetime.now(timezone.utc).isoformat(),
         'nonce':uuid.uuid4().hex,'operator':host,'endpoint':endpoint_identity(client,host),'spec':spec}
    blob=(json.dumps(obj,sort_keys=True,ensure_ascii=False,indent=2)+'\n').encode()
    private_dir(PLAN_DIR,create=True)
    path=PLAN_DIR/(datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')+'-'+uuid.uuid4().hex+'.json')
    fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,'wb') as f:
        os.fchmod(f.fileno(),0o600);f.write(blob);f.flush();os.fsync(f.fileno())
    # The private plan contains old configuration for rollback, but CLI output does not.
    return {'plan':str(path),'sha256':hashlib.sha256(blob).hexdigest(),'host':host,
            'action':action,'vmid':vmid,'node':spec['node'],
            'request':spec['request'],'rollback':spec['rollback']}

def read_approved_plan(path,approved_sha256):
    """Return (plan, host) from a private plan whose bytes match the approved hash."""
    if not isinstance(approved_sha256,str) or not re.fullmatch('[0-9a-f]{64}',approved_sha256):
        raise SafeError('Invalid approved SHA-256')
    path=Path(path)
    private_dir(PLAN_DIR)
    if path.is_symlink() or path.parent.resolve()!=PLAN_DIR.resolve() or not path.is_file():
        raise SafeError('Plan must be a private regular file in operator plan directory')
    try:
        fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW)
    except OSError:
        raise SafeError('Plan must be a private regular file in operator plan directory') from None
    with os.fdopen(fd,'rb') as handle:
        st=os.fstat(handle.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid!=os.getuid() or st.st_mode & 0o077:
            raise SafeError('Plan must be a private regular file in operator plan directory')
        blob=handle.read(4*1024*1024+1)
    if len(blob)>4*1024*1024:raise SafeError('Malformed plan')
    if not hmac.compare_digest(hashlib.sha256(blob).hexdigest(),approved_sha256):
        raise SafeError('Plan SHA-256 does not match approval')
    try:
        plan=json.loads(blob)
        if not isinstance(plan,dict):raise ValueError()
        if type(plan.get('schema')) is not int:raise ValueError()
        if plan['schema']==1:
            # Legacy plans predate host binding; they were only ever written for HP.
            if set(plan)!={'schema','created_at_utc','nonce','operator','spec'} or plan['operator']!=DEFAULT_HOST:raise ValueError()
        elif plan['schema']==2:
            if set(plan)!={'schema','created_at_utc','nonce','operator','endpoint','spec'} or plan['operator'] not in HOSTS:raise ValueError()
        else:raise ValueError()
        if not isinstance(plan['nonce'],str) or not isinstance(plan['created_at_utc'],str):raise ValueError()
        host=plan['operator']
        spec=plan['spec']
        if not isinstance(spec,dict) or set(spec)!={'action','vmid','options','node','request','before','rollback'}:raise ValueError()
        if spec['node']!=HOSTS[host]['node']:raise SafeError('Plan node does not match its bound host')
    except (KeyError,ValueError,TypeError):raise SafeError('Malformed plan') from None
    return plan,host

def apply_plan(client,path,approved_sha256,confirmed,connect=None):
    """Apply an approved plan. With connect, the client is built from the plan's host only."""
    if not confirmed:raise SafeError('Explicit operation approval required')
    plan,host=read_approved_plan(path,approved_sha256)
    # Early replay refusal without any API traffic; the O_EXCL receipt below stays authoritative.
    if os.path.lexists(PLAN_DIR/'used'/(approved_sha256+'.json')):
        raise SafeError('Approved plan already used; no repeat write')
    if connect is not None:client=connect(host)
    try:
        identity=endpoint_identity(client,host)
        if plan['schema']==2 and (not isinstance(client,PinnedPVE) or plan['endpoint']!=identity):
            raise SafeError('Plan endpoint identity (host, API, node or TLS pin) does not match current configuration')
        spec=plan['spec']
        # Re-read pool, permissions, config digest and status on the plan host before any write.
        fresh=operation_spec(client,spec['action'],spec['vmid'],spec['options'],host)
        if fresh!=spec:raise SafeError('Live preconditions changed; regenerate plan and obtain new approval')
    except (KeyError,ValueError,TypeError):raise SafeError('Malformed plan') from None
    request=spec['request'];node=spec['node']
    # Only operation_spec constructs the method, endpoint and body; reject any drift.
    # Consume the exact approved hash atomically BEFORE any external write. If a
    # transport error follows, do not retry: the task may have started remotely.
    used_dir=PLAN_DIR/'used'
    if used_dir.is_symlink():raise SafeError('Plan receipt directory is a symlink')
    try:
        used_dir.mkdir(mode=0o700,exist_ok=True)
        st=os.lstat(used_dir)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid!=os.getuid() or st.st_mode & 0o077:raise SafeError('Plan receipt directory permissions unsafe')
        receipt_path=used_dir/(approved_sha256+'.json')
        fd=os.open(receipt_path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    except FileExistsError:
        raise SafeError('Approved plan already used; no repeat write') from None
    except OSError:
        raise SafeError('Cannot reserve single-use approval') from None
    with os.fdopen(fd,'w',encoding='utf-8') as receipt:
        json.dump({'sha256':approved_sha256,'host':host,'status':'write-attempt-reserved',
                   'reserved_at_utc':datetime.now(timezone.utc).isoformat()},receipt)
        receipt.flush();os.fsync(receipt.fileno())
    directory_fd=os.open(used_dir,os.O_RDONLY|os.O_DIRECTORY)
    try:os.fsync(directory_fd)
    finally:os.close(directory_fd)
    client._approved_write=True
    try:
        upid=client.write(request['method'],request['path'],request['body'])
    finally:
        client._approved_write=False
    upid_check(node,upid)
    temp_receipt=used_dir/(approved_sha256+'-'+uuid.uuid4().hex+'.tmp')
    try:
        with temp_receipt.open('x',encoding='utf-8') as handle:
            os.fchmod(handle.fileno(),0o600)
            json.dump({'sha256':approved_sha256,'host':host,'status':'task-started','upid':upid},handle)
            handle.flush();os.fsync(handle.fileno())
        os.replace(temp_receipt,receipt_path)
    finally:
        if temp_receipt.exists():temp_receipt.unlink()
    result=poll_task(client,node,upid,action=spec['action'],vmid=spec['vmid'])
    verify_effect(client,spec)
    return {'host':host,'operation':spec['action'],'vmid':spec['vmid'],'task':result,'readback':'verified'}

def verify_effect(client,spec):
    action=spec['action'];node=spec['node'];vmid=spec['vmid']
    base=f'/nodes/{node}/qemu/{vmid}'
    if action in ('start','shutdown','stop','reboot'):
        data=client.get(base+'/status/current')
        expected='stopped' if action in ('shutdown','stop') else 'running'
        if not isinstance(data,dict) or data.get('status')!=expected:raise SafeError('Task OK but VM power state readback mismatched')
    elif action=='snapshot':
        rows=client.get(base+'/snapshot')
        if not isinstance(rows,list) or not any(isinstance(x,dict) and x.get('name')==spec['options']['snapname'] for x in rows):
            raise SafeError('Task OK but snapshot readback missing')
    elif action=='snapshot-delete':
        rows=client.get(base+'/snapshot')
        if not isinstance(rows,list) or any(isinstance(x,dict) and x.get('name')==spec['options']['snapname'] for x in rows):
            raise SafeError('Task OK but removed snapshot remains')
    elif action=='clone':
        data=client.get('/pools/'+POOL)
        if not isinstance(data,dict) or not isinstance(data.get('members'),list) or not any(isinstance(x,dict) and x.get('vmid')==spec['options']['newid'] and x.get('node')==node for x in data['members']):
            raise SafeError('Task OK but clone absent from managed pool')
    elif action=='config':
        data=client.get(base+'/config')
        if not isinstance(data,dict) or any(str(data.get(k))!=str(v) for k,v in spec['options']['settings'].items()):
            raise SafeError('Task OK but config readback mismatched')
    elif action=='delete':
        data=client.get('/cluster/nextid',{'vmid':vmid})
        if str(data)!=str(vmid):raise SafeError('Task OK but VMID still occupied')
    # vzdump UPID OK proves the task ended, not PBS integrity/restorability.

def cli_options(args):
    if args.action!='clone' and (args.newid is not None or args.name is not None):
        raise SafeError('Clone flags used for another operation')
    if args.action not in ('snapshot','snapshot-delete') and args.snapname is not None:
        raise SafeError('Snapshot flag used for another operation')
    if args.action!='config' and args.set is not None:
        raise SafeError('Config flag used for another operation')
    if args.action=='clone':return {'newid':args.newid,'name':args.name}
    if args.action in ('snapshot','snapshot-delete'):return {'snapname':args.snapname}
    if args.action=='config':
        settings={}
        for item in args.set or []:
            if '=' not in item:raise SafeError('Use --set KEY=VALUE')
            key,value=item.split('=',1)
            if key in settings:raise SafeError('Duplicate config key')
            if key in ('cores','memory','balloon','onboot'):
                try:value=int(value)
                except ValueError:raise SafeError('Config value must be integer') from None
            settings[key]=value
        return {'settings':settings}
    return {}

def connect(host):
    return PinnedPVE(read_config(host),host)

def main():
    parser=argparse.ArgumentParser(description=__doc__,formatter_class=argparse.RawDescriptionHelpFormatter)
    sub=parser.add_subparsers(dest='command',required=True)
    def with_host(p):
        p.add_argument('--host',choices=tuple(HOSTS),default=DEFAULT_HOST,
                       help='approved operator.json entry (default: %(default)s)');return p
    with_host(sub.add_parser('permissions'))
    with_host(sub.add_parser('pool'))
    guard=with_host(sub.add_parser('guard-check'));guard.add_argument('vmid',type=int)
    plan=with_host(sub.add_parser('plan'));plan.add_argument('action',choices=OPERATIONS);plan.add_argument('vmid',type=int)
    plan.add_argument('--newid',type=int);plan.add_argument('--name');plan.add_argument('--snapname');plan.add_argument('--set',action='append')
    # apply deliberately has no --host: the host comes from the approved plan.
    apply=sub.add_parser('apply');apply.add_argument('--plan',required=True);apply.add_argument('--approved-sha256',required=True)
    apply.add_argument('--confirm-approved',action='store_true')
    args=parser.parse_args()
    try:
        if args.command=='apply':
            result=apply_plan(None,args.plan,args.approved_sha256,args.confirm_approved,connect=connect)
            host=result.pop('host')
        else:
            host=args.host;client=connect(host)
        if args.command=='permissions':
            result={p:permissions(client,p) for p in HOSTS[host]['permission_paths']}
        elif args.command=='pool':
            data=client.get('/pools/'+POOL)
            if not isinstance(data,dict) or not isinstance(data.get('members'),list):raise SafeError('Pool list unavailable')
            result={'host':host,'node':HOSTS[host]['node'],'pool':POOL,
                    'members':[{'vmid':m.get('vmid'),'node':m.get('node'),'type':m.get('type')} for m in data['members'] if isinstance(m,dict)]}
        elif args.command=='guard-check':
            member=guard_member(client,args.vmid,host)
            result={'vmid':args.vmid,'member':{key:member[key] for key in ('vmid','type','node','template')}}
        elif args.command=='plan':
            result=save_plan(client,args.action,args.vmid,cli_options(args),host)
            result.pop('host')
        # Inner result shapes match the single-host helper; the selected host is an additive outer field.
        print(json.dumps({'command':args.command,'host':host,'result':result},ensure_ascii=False,sort_keys=True));return 0
    except SafeError as e:
        print(json.dumps({'command':args.command,'error':str(e)}));return 2

if __name__=='__main__':sys.exit(main())
