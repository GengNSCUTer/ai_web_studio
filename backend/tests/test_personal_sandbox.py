"""历史作业不可再审批、领取执行，已交付产物保留现有归属校验。"""

import json
import unittest

from app.models.plugin import SandboxJob
from app.services.sandbox_service import PluginError, SandboxService
from app.services.sandbox_policy import SandboxPolicyError
from backend.tests import test_plugin_center as fixture, test_sandbox_python as workerfixture


class PersonalSandboxTest(unittest.TestCase):
    setUp = fixture.PluginCenterTest.setUp
    tearDown = fixture.PluginCenterTest.tearDown
    preview = fixture.PluginCenterTest.preview
    queue = workerfixture.SandboxWorkerTest.queue
    worker = workerfixture.SandboxWorkerTest.worker

    def test_legacy_approvals_never_run_through_generic_entry(self):
        service = SandboxService(self.db)
        for value in (None, {}, {'run_id': 'old', 'call_id': 'c', 'revisions': {}}):
            row = SandboxJob(user_id='u', project_id='p', plugin_key='builtin.python', release_id='builtin',
                script_key='python', plan_json=json.dumps(dict(personal=value, tool_key='sandbox.execute',
                    kind='code', files=[], limits={'input_bytes': 4096})))
            self.db.add(row)
            self.db.commit()
            with self.assertRaisesRegex(PluginError, '历史'):
                service.confirm('u', row.id)
            self.assertEqual(row.status, 'awaiting_approval')
            row.status = 'queued'
            with self.assertRaisesRegex(PluginError, '历史'):
                service.authorize_execution(row, copy_inputs=True)
            row.status = 'succeeded'
            row.result_json = json.dumps(dict(artifacts=[dict(name='result.txt', content='old-data')]))
            self.db.commit()
            self.assertEqual(service.artifact(service.get('u', row.id), 0)[2], b'old-data')
            with self.assertRaises(PluginError):
                service.get('other', row.id)

    def test_worker_blocks_legacy_dispatch_and_lease_extension(self):
        def mark(key):
            self.db.expire_all()
            row = self.db.get(SandboxJob, key)
            row.plan_json = json.dumps(dict(json.loads(row.plan_json), personal={}))
            self.db.commit()

        worker = self.worker()
        key = self.queue()
        mark(key)
        self.assertIsNone(worker.claim())
        self.db.expire_all()
        self.assertEqual(self.db.get(SandboxJob, key).status, 'failed')
        key = self.queue()
        claim = worker.claim()
        mark(key)
        with self.assertRaises(SandboxPolicyError):
            worker.extend(key, claim[1])
