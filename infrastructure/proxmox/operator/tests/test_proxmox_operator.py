import hashlib
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import proxmox_operator as op


class SafetyTests(unittest.TestCase):
    def setUp(self):
        self.client=Mock()
        self.client.get.return_value={'members':[{'vmid':100,'type':'qemu','node':'homelab','template':0}, {'vmid':301,'type':'qemu','node':'homelab','template':0}]}

    def test_live_membership_refuses_pbs_200_before_write(self):
        with self.assertRaises(op.SafeError): op.guard_member(self.client,200)
        self.client.write.assert_not_called()

    def test_tls_pin_mismatch_sends_no_token_or_http_bytes(self):
        class FakeConn:
            requests=[]
            sock=type('Sock',(),{'getpeercert':lambda self,binary_form=False:b'wrong'})()
            def __init__(self,*args,**kwargs):pass
            def connect(self):pass
            def request(self,*args,**kwargs):self.requests.append((args,kwargs))
            def close(self):pass
        c=op.PinnedPVE({'host':'192.168.1.100','token_id':'id','secret':'PRIVATE_TOKEN','fingerprint':'ab'*32})
        with patch.object(op.http.client,'HTTPSConnection',FakeConn):
            with self.assertRaisesRegex(op.SafeError,'fingerprint'):
                c.get('/access/permissions',{'path':'/vms/200'})
        self.assertEqual(FakeConn.requests,[])

    def test_live_membership_accepts_member_but_denies_nonmember(self):
        self.assertEqual(op.guard_member(self.client,100)['node'],'homelab')
        with self.assertRaises(op.SafeError):op.guard_member(self.client,201)
        self.assertEqual(self.client.get.call_args_list[0].args[0],'/pools/agent-managed')

    def test_nonpropagating_privilege_is_present_and_sufficient(self):
        self.client.get.return_value={'/vms/301':{'VM.Snapshot':0}}
        self.assertIsNone(op.require_priv(self.client,'/vms/301','VM.Snapshot'))

    def test_missing_privilege_is_refused(self):
        self.client.get.return_value={'/vms/301':{}}
        with self.assertRaises(op.SafeError):op.require_priv(self.client,'/vms/301','VM.Snapshot')

    def test_missing_template_flag_is_not_a_normal_vm(self):
        self.client.get.return_value={'members':[{'vmid':100,'type':'qemu','node':'homelab'}]}
        with self.assertRaises(op.SafeError):op.guard_member(self.client,100)

    def test_guard_check_cli_does_not_dump_unfiltered_member_data(self):
        member={'vmid':100,'type':'qemu','node':'homelab','template':0,'private_meta':'SECRET_META'}
        fake=Mock();fake.get.return_value={'members':[member]}
        out=io.StringIO()
        with patch.object(op,'PinnedPVE',return_value=fake),patch.object(op,'read_config',return_value={}),patch.object(sys,'argv',['operator','guard-check','100']),contextlib.redirect_stdout(out):
            self.assertEqual(op.main(),0)
        self.assertNotIn('SECRET_META',out.getvalue())

    def test_explicit_template_flag_is_not_a_normal_vm(self):
        self.client.get.return_value={'members':[{'vmid':100,'type':'qemu','node':'homelab','template':1}]}
        with self.assertRaises(op.SafeError):op.guard_member(self.client,100)

    def test_clone_allowlist_and_id_range(self):
        with self.assertRaises(op.SafeError):op.validate_clone(200,401)
        with self.assertRaises(op.SafeError):op.validate_clone(120,399)
        with self.assertRaises(op.SafeError):op.validate_clone(9000,500)
        self.assertEqual(op.validate_clone(120,400),(120,400))

    def test_hash_approval_not_enough_without_confirm(self):
        with tempfile.TemporaryDirectory() as temp:
            p=Path(temp)/'plan.json';p.write_text('{}')
            h=hashlib.sha256(p.read_bytes()).hexdigest()
            with self.assertRaises(op.SafeError):op.apply_plan(self.client,p,h,False)
            self.client.write.assert_not_called()

    def test_hash_mismatch_refuses_write(self):
        with tempfile.TemporaryDirectory() as temp:
            p=Path(temp)/'plan.json';p.write_text('{}')
            with self.assertRaises(op.SafeError):op.apply_plan(self.client,p,'0'*64,True)
            self.client.write.assert_not_called()

    def test_upid_poll_fails_closed_on_task_error(self):
        self.client.get.return_value={'status':'stopped','exitstatus':'ERROR: failed'}
        with self.assertRaises(op.SafeError):op.poll_task(self.client,'homelab','UPID:homelab:00001:00001:01:vzdump:100:user:',timeout=1)
        self.client.write.assert_not_called()

    def test_upid_poll_reports_ok(self):
        self.client.get.return_value={'status':'stopped','exitstatus':'OK'}
        self.assertEqual(op.poll_task(self.client,'homelab','UPID:homelab:00001:00001:01:vzdump:100:user:',timeout=1)['exitstatus'],'OK')

    def test_task_status_identity_mismatch_is_not_success(self):
        upid='UPID:homelab:00001:00001:01:vzdump:100:user:'
        self.client.get.return_value={'status':'stopped','exitstatus':'OK','upid':'UPID:homelab:DIFFERENT','type':'vzdump','id':'100'}
        with self.assertRaises(op.SafeError):op.poll_task(self.client,'homelab',upid,timeout=1)

    def test_snapshot_delete_plan_only_for_scoped_existing_snapshot(self):
        name='hermes-optest-20260929T1345'
        def fake_get(path,params=None):
            if path=='/pools/agent-managed':return {'members':[{'vmid':111,'type':'qemu','node':'homelab','template':0}]}
            if path.endswith('/config'):return {'digest':'abc'}
            if path.endswith('/status/current'):return {'status':'stopped'}
            if path=='/access/permissions':return {params['path']:{'VM.Snapshot':0}}
            if path.endswith('/snapshot'):return [{'name':'current'},{'name':name,'snaptime':123}]
            raise AssertionError(path)
        self.client.get.side_effect=fake_get
        spec=op.operation_spec(self.client,'snapshot-delete',111,{'snapname':name})
        self.assertEqual(spec['request'],{'method':'DELETE','path':'/nodes/homelab/qemu/111/snapshot/'+name,'body':{}})
        with self.assertRaises(op.SafeError):op.operation_spec(self.client,'snapshot-delete',111,{'snapname':'current'})

    def test_snapshot_delete_readback_must_show_absence(self):
        spec={'action':'snapshot-delete','node':'homelab','vmid':111,'options':{'snapname':'hermes-optest-20260929T1345'}}
        self.client.get.return_value=[{'name':'hermes-optest-20260929T1345'}]
        with self.assertRaises(op.SafeError):op.verify_effect(self.client,spec)
        self.client.get.return_value=[{'name':'current'}]
        self.assertIsNone(op.verify_effect(self.client,spec))

    def test_plan_output_does_not_echo_previous_vm_description(self):
        spec={'action':'config','vmid':100,'options':{'settings':{'description':'new'}},'node':'homelab',
              'before':{'settings':{'description':'OLD_PRIVATE_DESCRIPTION'}},'request':{'method':'POST','path':'/safe','body':{}},
              'rollback':'separate approval'}
        with tempfile.TemporaryDirectory() as temp, patch.object(op,'PLAN_DIR',Path(temp)), patch.object(op,'operation_spec',return_value=spec):
            result=op.save_plan(self.client,'config',100,{'settings':{'description':'new'}})
            self.assertNotIn('OLD_PRIVATE_DESCRIPTION',json.dumps(result))
            self.assertEqual(Path(result['plan']).stat().st_mode & 0o077,0)

    def test_apply_rechecks_live_spec_before_any_write(self):
        spec={'action':'start','vmid':100,'options':{},'node':'homelab',
              'before':{'digest':'old'},'request':{'method':'POST','path':'/nodes/homelab/qemu/100/status/start','body':{}},
              'rollback':'separate approval'}
        with tempfile.TemporaryDirectory() as temp, patch.object(op,'PLAN_DIR',Path(temp)):
            p=Path(temp)/'one.json'
            p.write_text(json.dumps({'schema':1,'operator':'homelab','nonce':'test','created_at_utc':'2026-09-29T00:00:00Z','spec':spec}))
            p.chmod(0o600)
            h=hashlib.sha256(p.read_bytes()).hexdigest()
            with patch.object(op,'operation_spec',return_value={**spec,'before':{'digest':'changed'}}):
                with self.assertRaisesRegex(op.SafeError,'preconditions changed'):
                    op.apply_plan(self.client,p,h,True)
            self.client.write.assert_not_called()

    def test_approved_plan_cannot_be_replayed(self):
        spec={'action':'start','vmid':100,'options':{},'node':'homelab',
              'before':{'digest':'old'},'request':{'method':'POST','path':'/nodes/homelab/qemu/100/status/start','body':{}},
              'rollback':'separate approval'}
        upid='UPID:homelab:00001:00001:01:qmstart:100:user:'
        self.client.write.return_value=upid
        with tempfile.TemporaryDirectory() as temp, patch.object(op,'PLAN_DIR',Path(temp)):
            p=Path(temp)/'one.json'
            p.write_text(json.dumps({'schema':1,'operator':'homelab','nonce':'test','created_at_utc':'2026-09-29T00:00:00Z','spec':spec}))
            p.chmod(0o600);h=hashlib.sha256(p.read_bytes()).hexdigest()
            with patch.object(op,'operation_spec',return_value=spec),patch.object(op,'poll_task',return_value={'upid':upid,'status':'stopped','exitstatus':'OK'}),patch.object(op,'verify_effect'):
                op.apply_plan(self.client,p,h,True)
                receipt=json.loads((Path(temp)/'used'/(h+'.json')).read_text())
                self.assertEqual(receipt['upid'],upid)
                with self.assertRaisesRegex(op.SafeError,'already used'):
                    op.apply_plan(self.client,p,h,True)
            self.assertEqual(self.client.write.call_count,1)


if __name__=='__main__':unittest.main()
