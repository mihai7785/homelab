"""Offline multi-host tests: fake config files and fake PVE transports only."""
import contextlib
import copy
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
import unittest.mock
from unittest.mock import patch
SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'proxmox_operator.py'
sys.path.insert(0, str(SCRIPT.parent))
import proxmox_operator as op

HP_PIN = 'aa' * 32
ROG_PIN = 'bb' * 32
SECRET = 'FAKE-SECRET-0000'
ENTRIES = {
    'homelab': {'host': '192.168.1.100:8006', 'token_id': 'hermes@pve!op', 'secret': SECRET, 'fingerprint': HP_PIN},
    'proxmox-rog': {'host': 'https://192.168.1.12:8006', 'token_id': 'hermes@pve!op', 'secret': SECRET, 'fingerprint': ROG_PIN},
}
ALL_PRIVS = {p: 1 for p in ('VM.PowerMgmt', 'VM.Snapshot', 'VM.Backup', 'VM.Clone', 'VM.Allocate', 'VM.Config.Options',
                            'VM.Config.CPU', 'VM.Config.Memory', 'Datastore.AllocateSpace')}


def rog_state():
    return {
        'node': 'proxmox-rog',
        'members': [{'vmid': 400, 'type': 'qemu', 'node': 'proxmox-rog', 'template': 1}],
        'vms': {400: {'config': {'digest': 'd400', 'template': 1, 'scsi0': 'local-lvm:base-400-disk-0'}, 'status': 'stopped'},
                102: {'config': {'digest': 'd102'}, 'status': 'running'},
                200: {'config': {'digest': 'd200'}, 'status': 'running'}},
        'privs': ALL_PRIVS,
        'snapshots': {},
        'task_exit': 'OK',
    }


def hp_state():
    return {
        'node': 'homelab',
        'members': [{'vmid': 301, 'type': 'qemu', 'node': 'homelab', 'template': 0}],
        'vms': {301: {'config': {'digest': 'd301'}, 'status': 'stopped'},
                120: {'config': {'digest': 'd120', 'template': 1}, 'status': 'stopped'},
                9000: {'config': {'digest': 'd9000', 'template': 1}, 'status': 'stopped'},
                200: {'config': {'digest': 'd200'}, 'status': 'running'}},
        'privs': ALL_PRIVS,
        'snapshots': {},
        'task_exit': 'OK',
    }


class FakePVE(op.PinnedPVE):
    """Real PinnedPVE gate logic (endpoint identity, write gate) over an in-memory host."""

    def __init__(self, host, state, entry=None):
        super().__init__(entry or ENTRIES[host], host)
        self.state = state
        self.calls = []
        self.writes = []

    def request(self, method, path, data=None):
        self.calls.append((method, path))
        if method != 'GET':
            if not getattr(self, '_approved_write', False):
                raise AssertionError('write outside approved gate')
            return self._write(method, path, data)
        s = self.state; node = s['node']
        if path == '/access/permissions':
            return {data['path']: dict(s['privs'])}
        if path == '/pools/agent-managed':
            return {'members': copy.deepcopy(s['members'])}
        if path == '/cluster/nextid':
            return data['vmid'] if data['vmid'] not in s['vms'] else 999
        if path == '/cluster/resources':
            return [{'vmid': v, 'type': 'qemu', 'node': node} for v in s['vms']]
        parts = path.split('/')
        if parts[1:3] == ['nodes', node] and parts[3] == 'qemu':
            vm = s['vms'][int(parts[4])]
            if parts[5:] == ['config']: return dict(vm['config'])
            if parts[5:] == ['status', 'current']: return {'status': vm['status']}
            if parts[5:] == ['snapshot']: return [{'name': 'current'}] + s['snapshots'].get(int(parts[4]), [])
        if parts[1:3] == ['nodes', node] and parts[3] == 'tasks':
            return {'status': 'stopped', 'exitstatus': s['task_exit']}
        raise AssertionError('unexpected GET ' + path)

    def _write(self, method, path, body):
        self.writes.append((method, path, body))
        node = self.state['node']
        parts = path.split('/')
        if parts[1:3] != ['nodes', node]:
            raise AssertionError('write to foreign node')
        vmid = int(parts[4])
        if parts[5:7] == ['status', 'start']:
            self.state['vms'][vmid]['status'] = 'running'
            return f'UPID:{node}:00001:00001:01:qmstart:{vmid}:hermes@pve!op:'
        if parts[5:] == ['clone']:
            self.state['vms'][body['newid']] = {'config': {'digest': 'new'}, 'status': 'stopped'}
            self.state['members'].append({'vmid': body['newid'], 'type': 'qemu', 'node': node, 'template': 0})
            return f'UPID:{node}:00001:00001:01:qmclone:{vmid}:hermes@pve!op:'
        raise AssertionError('unexpected write ' + path)


def add_rog_vm(state, vmid=401):
    state['members'].append({'vmid': vmid, 'type': 'qemu', 'node': 'proxmox-rog', 'template': 0})
    state['vms'][vmid] = {'config': {'digest': 'd%d' % vmid}, 'status': 'stopped'}


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = Path(self.tmp.name) / 'operator.json'
        self.patch = patch.object(op, 'CONFIG', self.cfg)
        self.patch.start()

    def tearDown(self):
        self.patch.stop(); self.tmp.cleanup()

    def write(self, data, mode=0o600):
        if self.cfg.exists(): os.chmod(self.cfg, 0o600)
        self.cfg.write_text(json.dumps(data) if not isinstance(data, str) else data)
        os.chmod(self.cfg, mode)

    def refused(self, host='homelab', pattern=None):
        with self.assertRaises(op.SafeError) as ctx:
            op.read_config(host)
        self.assertNotIn(SECRET, str(ctx.exception))
        if pattern: self.assertRegex(str(ctx.exception), pattern)

    def test_default_is_hp_and_rog_selected_explicitly(self):
        self.write({**ENTRIES, 'other-node': ENTRIES['homelab']})
        self.assertEqual(op.read_config()['fingerprint'], HP_PIN)
        self.assertEqual(op.read_config('homelab')['host'], '192.168.1.100:8006')
        self.assertEqual(op.read_config('proxmox-rog')['fingerprint'], ROG_PIN)
        self.assertEqual(op.connect('proxmox-rog').host_key, 'proxmox-rog')
        self.assertEqual((op.connect('proxmox-rog').hostname, op.connect('homelab').hostname), ('192.168.1.12', '192.168.1.100'))

    def test_unknown_host_never_enrolled_even_if_present_in_file(self):
        self.write({**ENTRIES, 'other-node': ENTRIES['homelab']})
        self.refused('other-node', 'not an approved')
        with self.assertRaises(op.SafeError): op.PinnedPVE(ENTRIES['homelab'], 'other-node')

    def test_rog_entry_pointing_at_hp_endpoint_is_refused(self):
        self.write({'homelab': ENTRIES['homelab'], 'proxmox-rog': {**ENTRIES['proxmox-rog'], 'host': '192.168.1.100:8006'}})
        self.refused('proxmox-rog', 'approved identity')
        self.write({'homelab': {**ENTRIES['homelab'], 'host': '192.168.1.12'}})
        self.refused('homelab', 'approved identity')
        self.write({'proxmox-rog': {**ENTRIES['proxmox-rog'], 'host': '192.168.1.12:8443'}})
        self.refused('proxmox-rog', 'approved identity')
        with self.assertRaises(op.SafeError): op.PinnedPVE(ENTRIES['homelab'], 'proxmox-rog')

    def test_missing_invalid_and_malformed_config_fail_closed(self):
        self.refused()  # missing file
        self.write('{not json'); self.refused()
        self.write({'proxmox-rog': ENTRIES['proxmox-rog']}); self.refused('homelab')
        self.write([ENTRIES['homelab']]); self.refused()
        for bad in ({'secret': ''}, {'fingerprint': 'zz'}, {'token_id': 'no-bang'}, {'secret': 'has space'},
                    {'extra': 'x'}, {'node': 'proxmox-rog'}, {'host': 'http://192.168.1.100:8006'}):
            self.write({'homelab': {**ENTRIES['homelab'], **bad}}); self.refused()
        self.write({'homelab': {**ENTRIES['homelab'], 'node': 'homelab'}})
        self.assertNotIn('node', op.read_config())

    def test_loose_mode_symlink_and_shared_pin_refused(self):
        for mode in (0o644, 0o640, 0o604, 0o700, 0o400):
            self.write(ENTRIES, mode); self.refused(pattern='0600')
        self.write(ENTRIES)
        link = Path(self.tmp.name) / 'link.json'; link.symlink_to(self.cfg)
        with patch.object(op, 'CONFIG', link): self.refused()
        self.write({'homelab': ENTRIES['homelab'], 'proxmox-rog': {**ENTRIES['proxmox-rog'], 'fingerprint': 'AA:' * 31 + 'AA'}})
        self.refused('proxmox-rog', 'share'); self.refused('homelab', 'share')


class TransportTests(unittest.TestCase):
    def test_delete_parameters_go_in_query_without_body(self):
        cert = b'valid-rog-cert'
        class FakeResponse:
            status = 200
            def read(self, size): return b'{"data":"UPID:proxmox-rog:test"}'
        class FakeConn:
            requests = []
            sock = type('Sock', (), {'getpeercert': lambda self, binary_form=False: cert})()
            def __init__(self, *a, **k): pass
            def connect(self): pass
            def request(self, method, target, body=None, headers=None):
                self.requests.append((method, target, body, headers))
            def getresponse(self): return FakeResponse()
            def close(self): pass
        entry = {**ENTRIES['proxmox-rog'], 'fingerprint': hashlib.sha256(cert).hexdigest()}
        c = op.PinnedPVE(entry, 'proxmox-rog')
        c._approved_write = True
        with patch.object(op.http.client, 'HTTPSConnection', FakeConn):
            c.write('DELETE', '/nodes/proxmox-rog/qemu/401', {'purge': 0, 'destroy-unreferenced-disks': 0})
        method, target, body, headers = FakeConn.requests[0]
        self.assertEqual(method, 'DELETE')
        self.assertEqual(target, '/api2/json/nodes/proxmox-rog/qemu/401?purge=0&destroy-unreferenced-disks=0')
        self.assertIsNone(body)
        self.assertNotIn('Content-Type', headers)

    def test_rog_pin_mismatch_sends_zero_requests(self):
        class FakeConn:
            requests = []
            sock = type('Sock', (), {'getpeercert': lambda self, binary_form=False: b'rotated-cert'})()
            def __init__(self, *a, **k): pass
            def connect(self): pass
            def request(self, *a, **k): self.requests.append(a)
            def close(self): pass
        c = op.PinnedPVE(ENTRIES['proxmox-rog'], 'proxmox-rog')
        with patch.object(op.http.client, 'HTTPSConnection', FakeConn):
            with self.assertRaisesRegex(op.SafeError, 'fingerprint'):
                c.get('/pools/agent-managed')
        self.assertEqual(FakeConn.requests, [])
        self.assertNotIn(SECRET, repr(c))


class GuardAndCloneTests(unittest.TestCase):
    def test_empty_rog_pool_refuses_normal_actions(self):
        s = rog_state(); s['members'] = []
        c = FakePVE('proxmox-rog', s)
        for action in ('start', 'stop', 'delete', 'backup'):
            with self.assertRaises(op.SafeError): op.operation_spec(c, action, 401, {}, 'proxmox-rog')
        self.assertEqual(c.writes, [])

    def test_rog_protected_and_out_of_pool_vms_denied_despite_privileges(self):
        s = rog_state()
        s['members'].append({'vmid': 200, 'type': 'qemu', 'node': 'proxmox-rog', 'template': 0})  # even if added
        c = FakePVE('proxmox-rog', s)
        for vmid in (102, 200, 400):
            with self.assertRaises(op.SafeError): op.guard_member(c, vmid, 'proxmox-rog')
            for action in ('start', 'shutdown', 'delete', 'config'):
                opts = {'settings': {'description': 'x'}} if action == 'config' else {}
                with self.assertRaises(op.SafeError): op.operation_spec(c, action, vmid, opts, 'proxmox-rog')
        s2 = rog_state(); s2['members'].append({'vmid': 102, 'type': 'qemu', 'node': 'proxmox-rog', 'template': 0})
        with self.assertRaisesRegex(op.SafeError, 'Protected'): op.guard_member(FakePVE('proxmox-rog', s2), 102, 'proxmox-rog')

    def test_rog_400_unprotected_template_flag_still_not_power_target(self):
        s = rog_state()
        with patch.dict(op.HOSTS['proxmox-rog'], protected=(200, 102)):
            with self.assertRaisesRegex(op.SafeError, 'emplate'): op.guard_member(FakePVE('proxmox-rog', s), 400, 'proxmox-rog')

    def test_member_on_other_node_refused(self):
        s = rog_state(); s['members'].append({'vmid': 401, 'type': 'qemu', 'node': 'homelab', 'template': 0})
        with self.assertRaisesRegex(op.SafeError, 'selected host'): op.guard_member(FakePVE('proxmox-rog', s), 401, 'proxmox-rog')
        h = hp_state(); h['members'][0]['node'] = 'proxmox-rog'
        with self.assertRaises(op.SafeError): op.guard_member(FakePVE('homelab', h), 301, 'homelab')
        self.assertEqual(op.guard_member(FakePVE('homelab', hp_state()), 301)['node'], 'homelab')

    def test_clone_sources_are_host_scoped(self):
        self.assertEqual(op.validate_clone(120, 401), (120, 401))
        self.assertEqual(op.validate_clone(9000, 499, 'homelab'), (9000, 499))
        self.assertEqual(op.validate_clone(400, 401, 'proxmox-rog'), (400, 401))
        for src, new, host in ((400, 401, 'homelab'), (120, 401, 'proxmox-rog'), (9000, 401, 'proxmox-rog'),
                               (400, 399, 'proxmox-rog'), (400, 500, 'proxmox-rog'), (400, 400, 'proxmox-rog'),
                               (102, 401, 'proxmox-rog'), (200, 401, 'proxmox-rog'), (120, 500, 'homelab')):
            with self.assertRaises(op.SafeError, msg=(src, new, host)): op.validate_clone(src, new, host)

    def test_rog_template_400_clone_spec_is_full_clone_into_pool(self):
        c = FakePVE('proxmox-rog', rog_state())
        spec = op.operation_spec(c, 'clone', 400, {'newid': 401, 'name': 'rog-test'}, 'proxmox-rog')
        self.assertEqual(spec['node'], 'proxmox-rog')
        self.assertEqual(spec['request'], {'method': 'POST', 'path': '/nodes/proxmox-rog/qemu/400/clone',
                                           'body': {'newid': 401, 'name': 'rog-test', 'pool': 'agent-managed', 'full': 1}})
        self.assertEqual(c.writes, [])
        # HP sources refused on ROG even if they appear there later; 400 refused on HP.
        s = rog_state(); s['vms'][120] = {'config': {'digest': 'x', 'template': 1}, 'status': 'stopped'}
        with self.assertRaises(op.SafeError):
            op.operation_spec(FakePVE('proxmox-rog', s), 'clone', 120, {'newid': 401, 'name': 'x'}, 'proxmox-rog')
        h = hp_state(); h['vms'][400] = {'config': {'digest': 'x', 'template': 1}, 'status': 'stopped'}
        with self.assertRaises(op.SafeError):
            op.operation_spec(FakePVE('homelab', h), 'clone', 400, {'newid': 401, 'name': 'x'}, 'homelab')
        self.assertEqual(op.operation_spec(FakePVE('homelab', hp_state()), 'clone', 120, {'newid': 450, 'name': 'hp'})['node'], 'homelab')

    def test_rog_clone_live_checks_fail_closed(self):
        s = rog_state(); s['vms'][400]['config']['template'] = 0
        with self.assertRaisesRegex(op.SafeError, 'template'):
            op.operation_spec(FakePVE('proxmox-rog', s), 'clone', 400, {'newid': 401, 'name': 'x'}, 'proxmox-rog')
        s = rog_state(); add_rog_vm(s, 401)
        with self.assertRaises(op.SafeError):
            op.operation_spec(FakePVE('proxmox-rog', s), 'clone', 400, {'newid': 401, 'name': 'x'}, 'proxmox-rog')
        s = rog_state(); s['privs'] = {k: v for k, v in ALL_PRIVS.items() if k != 'VM.Clone'}
        with self.assertRaisesRegex(op.SafeError, 'VM.Clone'):
            op.operation_spec(FakePVE('proxmox-rog', s), 'clone', 400, {'newid': 401, 'name': 'x'}, 'proxmox-rog')
        with self.assertRaises(op.SafeError):
            op.operation_spec(FakePVE('proxmox-rog', rog_state()), 'clone', 400, {'newid': 401, 'name': 'x', 'pool': 'other'}, 'proxmox-rog')


class PlanApplyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.plan_dir = Path(self.tmp.name) / 'plans'
        self.cfg = Path(self.tmp.name) / 'operator.json'
        self.cfg.write_text(json.dumps(ENTRIES)); os.chmod(self.cfg, 0o600)
        self.patches = [patch.object(op, 'PLAN_DIR', self.plan_dir), patch.object(op, 'CONFIG', self.cfg)]
        for p in self.patches: p.start()
        self.rog = rog_state(); add_rog_vm(self.rog, 401)
        self.hp = hp_state()
        self.clients = {}

    def tearDown(self):
        for p in self.patches: p.stop()
        self.tmp.cleanup()

    def connect(self, host):
        # Same config/identity checks as op.connect, with in-memory transport.
        c = FakePVE(host, self.rog if host == 'proxmox-rog' else self.hp, op.read_config(host))
        self.clients.setdefault(host, []).append(c)
        return c

    def writes(self):
        return sum(len(c.writes) for cs in self.clients.values() for c in cs)

    def plan(self, host, action='start', vmid=401, options=None):
        return op.save_plan(self.connect(host), action, vmid, options or {}, host)

    def rehash(self, path, mutate):
        p = Path(path); data = json.loads(p.read_text()); mutate(data)
        p.write_text(json.dumps(data)); os.chmod(p, 0o600)
        return hashlib.sha256(p.read_bytes()).hexdigest()

    def test_rog_plan_binds_host_endpoint_node_and_applies_once(self):
        r = self.plan('proxmox-rog')
        self.assertEqual((r['host'], r['node']), ('proxmox-rog', 'proxmox-rog'))
        self.assertEqual(Path(r['plan']).stat().st_mode & 0o777, 0o600)
        plan = json.loads(Path(r['plan']).read_text())
        self.assertEqual(plan['schema'], 2)
        self.assertEqual(plan['endpoint'], {'host': 'proxmox-rog', 'api': '192.168.1.12:8006', 'node': 'proxmox-rog', 'fingerprint_sha256': ROG_PIN})
        self.assertNotIn(SECRET, Path(r['plan']).read_text() + json.dumps(r))
        out = op.apply_plan(None, r['plan'], r['sha256'], True, connect=self.connect)
        self.assertEqual((out['host'], out['readback']), ('proxmox-rog', 'verified'))
        self.assertEqual(self.writes(), 1)
        self.assertEqual(self.clients['proxmox-rog'][-1].writes[0][1], '/nodes/proxmox-rog/qemu/401/status/start')
        self.assertNotIn('homelab', self.clients)
        receipt = json.loads((self.plan_dir / 'used' / (r['sha256'] + '.json')).read_text())
        self.assertEqual((receipt['host'], receipt['status']), ('proxmox-rog', 'task-started'))
        with self.assertRaisesRegex(op.SafeError, 'already used'):
            op.apply_plan(None, r['plan'], r['sha256'], True, connect=self.connect)
        self.assertEqual(self.writes(), 1)

    def test_rog_clone_plan_applies_and_reads_back_pool_member(self):
        r = self.plan('proxmox-rog', 'clone', 400, {'newid': 402, 'name': 'rog-clone'})
        out = op.apply_plan(None, r['plan'], r['sha256'], True, connect=self.connect)
        self.assertEqual(out['readback'], 'verified')
        self.assertEqual(self.clients['proxmox-rog'][-1].writes[0][2]['full'], 1)

    def test_hp_plan_cannot_execute_on_rog_and_vice_versa(self):
        hp = self.plan('homelab', vmid=301)
        rog = self.plan('proxmox-rog')
        with self.assertRaisesRegex(op.SafeError, 'bound'):
            op.apply_plan(FakePVE('proxmox-rog', self.rog), hp['plan'], hp['sha256'], True)
        with self.assertRaisesRegex(op.SafeError, 'bound'):
            op.apply_plan(FakePVE('homelab', self.hp), rog['plan'], rog['sha256'], True)
        self.assertEqual(self.writes(), 0)
        self.assertFalse((self.plan_dir / 'used').exists())

    def test_edited_plan_rejected(self):
        r = self.plan('proxmox-rog')
        p = Path(r['plan']); data = json.loads(p.read_text())
        data['operator'] = 'homelab'; p.write_text(json.dumps(data)); os.chmod(p, 0o600)
        with self.assertRaisesRegex(op.SafeError, 'SHA-256'):
            op.apply_plan(None, r['plan'], r['sha256'], True, connect=self.connect)
        # Even with a recomputed hash, the host/node/endpoint bindings disagree.
        h = self.rehash(r['plan'], lambda d: d.update(operator='homelab'))
        with self.assertRaisesRegex(op.SafeError, 'node'):
            op.apply_plan(None, r['plan'], h, True, connect=self.connect)

        def reroute(d):
            d['operator'] = 'homelab'; d['spec']['node'] = 'homelab'
        h = self.rehash(r['plan'], reroute)
        with self.assertRaisesRegex(op.SafeError, 'endpoint identity'):
            op.apply_plan(None, r['plan'], h, True, connect=self.connect)
        for bad in (lambda d: d.update(operator='other-node'), lambda d: d.update(schema=3), lambda d: d.update(extra=1),
                    lambda d: d.pop('endpoint')):
            r = self.plan('proxmox-rog'); h = self.rehash(r['plan'], bad)
            with self.assertRaises(op.SafeError):
                op.apply_plan(None, r['plan'], h, True, connect=self.connect)
        self.assertEqual(self.writes(), 0)

    def test_rotated_pin_after_plan_fails_closed(self):
        r = self.plan('proxmox-rog')
        self.cfg.write_text(json.dumps({**ENTRIES, 'proxmox-rog': {**ENTRIES['proxmox-rog'], 'fingerprint': 'cc' * 32}}))
        with self.assertRaisesRegex(op.SafeError, 'TLS pin'):
            op.apply_plan(None, r['plan'], r['sha256'], True, connect=self.connect)
        self.assertEqual(self.writes(), 0)

    def test_schema1_plans_are_hp_only(self):
        spec = op.operation_spec(FakePVE('homelab', self.hp), 'start', 301, {})
        def legacy(operator, s):
            p = self.plan_dir / ('legacy-' + operator + '.json'); self.plan_dir.mkdir(exist_ok=True)
            p.write_text(json.dumps({'schema': 1, 'operator': operator, 'nonce': 'n', 'created_at_utc': 't', 'spec': s}))
            os.chmod(p, 0o600); return p, hashlib.sha256(p.read_bytes()).hexdigest()
        p, h = legacy('homelab', spec)
        self.assertEqual(op.apply_plan(None, p, h, True, connect=self.connect)['host'], 'homelab')
        self.assertEqual(list(self.clients), ['homelab'])
        rog_spec = op.operation_spec(FakePVE('proxmox-rog', self.rog), 'start', 401, {}, 'proxmox-rog')
        for operator, s in (('proxmox-rog', rog_spec), ('homelab', rog_spec)):
            p, h = legacy(operator, s)
            with self.assertRaises(op.SafeError):
                op.apply_plan(None, p, h, True, connect=self.connect)
        with self.assertRaises(op.SafeError):
            op.apply_plan(FakePVE('proxmox-rog', self.rog), *legacy('homelab', spec), True)
        self.assertEqual(self.writes(), 1)

    def test_changed_live_state_denied_before_write_on_plan_host(self):
        r = self.plan('proxmox-rog')
        self.rog['vms'][401]['config']['digest'] = 'changed'
        with self.assertRaisesRegex(op.SafeError, 'preconditions changed'):
            op.apply_plan(None, r['plan'], r['sha256'], True, connect=self.connect)
        r = self.plan('proxmox-rog')
        self.rog['members'] = [m for m in self.rog['members'] if m['vmid'] != 401]
        with self.assertRaises(op.SafeError):
            op.apply_plan(None, r['plan'], r['sha256'], True, connect=self.connect)
        self.assertEqual(self.writes(), 0)

    def test_task_error_is_not_success_and_not_retried(self):
        r = self.plan('proxmox-rog'); self.rog['task_exit'] = 'ERROR: boom'
        with self.assertRaisesRegex(op.SafeError, 'without OK'):
            op.apply_plan(None, r['plan'], r['sha256'], True, connect=self.connect)
        with self.assertRaisesRegex(op.SafeError, 'already used'):
            op.apply_plan(None, r['plan'], r['sha256'], True, connect=self.connect)
        self.assertEqual(self.writes(), 1)

    def test_schema2_plan_with_mismatched_endpoint_block_or_fake_client_refused(self):
        r = self.plan('homelab', vmid=301)
        rog_ident = {'host': 'proxmox-rog', 'api': '192.168.1.12:8006', 'node': 'proxmox-rog', 'fingerprint_sha256': ROG_PIN}
        h = self.rehash(r['plan'], lambda d: d.update(endpoint=rog_ident))
        with self.assertRaisesRegex(op.SafeError, 'endpoint identity'):
            op.apply_plan(None, r['plan'], h, True, connect=self.connect)
        r = self.plan('homelab', vmid=301)
        with self.assertRaisesRegex(op.SafeError, 'endpoint identity'):
            op.apply_plan(unittest.mock.Mock(), r['plan'], r['sha256'], True)
        r = self.plan('homelab', vmid=301); h = self.rehash(r['plan'], lambda d: d.update(schema=True))
        with self.assertRaisesRegex(op.SafeError, 'Malformed'):
            op.apply_plan(None, r['plan'], h, True, connect=self.connect)
        self.assertEqual(self.writes(), 0)

    def test_loose_or_symlinked_plan_directory_refused(self):
        r = self.plan('proxmox-rog')
        os.chmod(self.plan_dir, 0o755)
        with self.assertRaisesRegex(op.SafeError, 'private directory'):
            op.apply_plan(None, r['plan'], r['sha256'], True, connect=self.connect)
        with self.assertRaisesRegex(op.SafeError, 'private directory'):
            self.plan('proxmox-rog')
        os.chmod(self.plan_dir, 0o700)
        link = Path(self.tmp.name) / 'plans-link'; link.symlink_to(self.plan_dir)
        with patch.object(op, 'PLAN_DIR', link):
            with self.assertRaisesRegex(op.SafeError, 'private directory'):
                op.apply_plan(None, link / Path(r['plan']).name, r['sha256'], True, connect=self.connect)
        self.assertEqual(self.writes(), 0)

    def test_loose_plan_mode_refused(self):
        r = self.plan('proxmox-rog'); os.chmod(r['plan'], 0o644)
        with self.assertRaisesRegex(op.SafeError, 'private'):
            op.apply_plan(None, r['plan'], r['sha256'], True, connect=self.connect)
        self.assertEqual(self.writes(), 0)


class CliTests(unittest.TestCase):
    def run_main(self, argv, client=None):
        seen = []
        def fake_connect(host):
            seen.append(host); return client
        out = io.StringIO()
        with patch.object(op, 'connect', fake_connect), patch.object(sys, 'argv', ['operator'] + argv), contextlib.redirect_stdout(out):
            code = op.main()
        return code, json.loads(out.getvalue()), seen

    def test_default_host_is_hp_and_rog_is_explicit(self):
        code, out, seen = self.run_main(['guard-check', '301'], FakePVE('homelab', hp_state()))
        self.assertEqual((code, seen, out['host']), (0, ['homelab'], 'homelab'))
        self.assertEqual(set(out), {'command', 'host', 'result'})
        self.assertEqual(out['result'], {'vmid': 301, 'member': {'vmid': 301, 'type': 'qemu', 'node': 'homelab', 'template': 0}})
        s = rog_state(); add_rog_vm(s)
        code, out, seen = self.run_main(['guard-check', '401', '--host', 'proxmox-rog'], FakePVE('proxmox-rog', s))
        self.assertEqual((code, seen, out['host'], out['result']['member']['node']), (0, ['proxmox-rog'], 'proxmox-rog', 'proxmox-rog'))
        self.assertEqual(set(out['result']), {'vmid', 'member'})
        code, out, _ = self.run_main(['pool', '--host', 'proxmox-rog'], FakePVE('proxmox-rog', s))
        self.assertEqual(out['host'], 'proxmox-rog')
        # Old pool keys kept; host/node inside result are additive.
        self.assertEqual(set(out['result']), {'pool', 'members', 'host', 'node'})
        self.assertEqual(set(out['result']['members'][0]), {'vmid', 'node', 'type'})

    def test_unknown_host_and_apply_host_override_rejected_by_cli(self):
        for argv in (['pool', '--host', 'other-node'], ['apply', '--plan', 'x', '--approved-sha256', '0' * 64, '--host', 'proxmox-rog']):
            with patch.object(sys, 'argv', ['operator'] + argv), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as ctx: op.main()
            self.assertEqual(ctx.exception.code, 2)

    def test_permissions_paths_are_host_relevant_and_filtered(self):
        s = rog_state(); s['privs'] = {**ALL_PRIVS, 'raw': {'nested': SECRET}}
        _, out, _ = self.run_main(['permissions', '--host', 'proxmox-rog'], FakePVE('proxmox-rog', s))
        # Old contract: result is a flat {path: {privilege: propagate-flag}} map.
        self.assertEqual(set(out['result']), {'/pool/agent-managed', '/vms/400', '/vms/200', '/vms/102', '/storage/pbs', '/storage/local-lvm', '/'})
        self.assertEqual(out['result']['/vms/400'], ALL_PRIVS)
        self.assertEqual(out['host'], 'proxmox-rog')
        self.assertNotIn(SECRET, json.dumps(out))
        _, out, _ = self.run_main(['permissions'], FakePVE('homelab', hp_state()))
        self.assertEqual(out['host'], 'homelab')
        self.assertEqual(set(out['result']), {'/pool/agent-managed', '/vms/301', '/vms/200', '/vms/120', '/vms/9000', '/storage/pbs', '/'})
        self.assertTrue(all(v == ALL_PRIVS for v in out['result'].values()))

    def test_plan_and_apply_cli_results_keep_old_shape(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(op, 'PLAN_DIR', Path(temp) / 'plans'):
            client = FakePVE('homelab', hp_state())
            code, out, seen = self.run_main(['plan', 'start', '301'], client)
            self.assertEqual((code, seen, out['host']), (0, ['homelab'], 'homelab'))
            self.assertEqual(set(out['result']), {'plan', 'sha256', 'action', 'vmid', 'node', 'request', 'rollback'})
            code, out, seen = self.run_main(['apply', '--plan', out['result']['plan'], '--approved-sha256', out['result']['sha256'],
                                             '--confirm-approved'], client)
            self.assertEqual((code, seen[-1], out['host']), (0, 'homelab', 'homelab'))
            self.assertEqual(set(out['result']), {'operation', 'vmid', 'task', 'readback'})
            self.assertEqual(len(client.writes), 1)

    def test_error_output_shape_unchanged(self):
        def boom(host): raise op.SafeError('Operator configuration invalid or unavailable')
        out = io.StringIO()
        with patch.object(op, 'connect', boom), patch.object(sys, 'argv', ['operator', 'permissions']), contextlib.redirect_stdout(out):
            self.assertEqual(op.main(), 2)
        self.assertEqual(json.loads(out.getvalue()), {'command': 'permissions', 'error': 'Operator configuration invalid or unavailable'})

    def test_help_smoke_without_credentials(self):
        env = {k: v for k, v in os.environ.items()}
        with tempfile.TemporaryDirectory() as home:
            env['HOME'] = home
            for argv in ([], ['plan'], ['apply']):
                res = subprocess.run([sys.executable, '-I', str(SCRIPT)] + argv + ['--help'], env=env, capture_output=True, text=True, timeout=30)
                self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn('proxmox-rog', subprocess.run([sys.executable, '-I', str(SCRIPT), 'plan', '--help'], env=env, capture_output=True, text=True).stdout)
            res = subprocess.run([sys.executable, '-I', str(SCRIPT), 'pool', '--host', 'proxmox-rog'], env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(res.returncode, 2)
            self.assertIn('configuration invalid or unavailable', res.stdout)


if __name__ == '__main__':
    unittest.main()
