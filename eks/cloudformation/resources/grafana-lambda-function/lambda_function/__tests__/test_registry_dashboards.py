"""
Unit tests for the EKS create path installing every registry dashboard (P572923804)
"""
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, Mock, patch

sys.modules['cfnresponse'] = Mock()
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import lambda_function  # noqa: E402

ENV = {
    'GRAFANA_WORKSPACE_ID': 'g-abc',
    'PROMETHEUS_WORKSPACE_ID': 'ws-123',
    'GRAFANA_WORKSPACE_TOKEN_KEY': 'token',
    'REGION': 'us-west-2',
    'S3_BUCKET': 'bucket',
    'DASHBOARD_PREFIX_S3_KEY': 'prefix',
    'ORCHESTRATOR_TYPE': 'eks',
    'HYPERPOD_CLUSTER_NAME': 'my-cluster',
}

# The assets generate-assets.sh writes at npm install (postinstall).
GENERATED_ASSETS = os.path.join(os.path.dirname(__file__), '..', '..', '..', 'observability-assets-creation')

MANIFEST = {
    'folders': [{'uid': 'ray-folder', 'title': 'Ray'}, {'uid': 'inference-folder', 'title': 'Inference Dashboards'}],
    'dashboards': [
        {'uid': 'cluster', 'name': 'Cluster', 'file': 'cluster.json', 'folderUid': None, 'minAddonVersion': None},
        {'uid': 'ray-core', 'name': 'Ray Core', 'file': 'ray-core.json', 'folderUid': 'ray-folder',
         'minAddonVersion': None},
        {'uid': 'nccl', 'name': 'NCCL Profiler', 'file': 'nccl.json', 'folderUid': None, 'minAddonVersion': '1.3.0'},
        {'uid': 'logs', 'name': 'Cluster Logs', 'file': 'logs.json', 'folderUid': 'inference-folder',
         'minAddonVersion': '1.4.0'},
    ],
}


def response(status, body=None):
    r = MagicMock()
    r.status = status
    r.data = json.dumps(body or {}).encode('utf-8')
    return r


def write_assets(root, manifest=MANIFEST, cloudwatch=True):
    for directory in ['registry'] + (['registryCloudwatch'] if cloudwatch else []):
        os.makedirs(os.path.join(root, 'dashboards', directory))
        for entry in manifest['dashboards']:
            with open(os.path.join(root, 'dashboards', directory, entry['file']), 'w') as f:
                json.dump({'dashboard': {'uid': entry['uid'], 'title': f"{directory}:{entry['uid']}"}}, f)
    with open(os.path.join(root, 'dashboards', 'registry', 'manifest.json'), 'w') as f:
        json.dump(manifest, f)


class TestAddonVersionEligibility(unittest.TestCase):
    def test_parses_eks_versions(self):
        self.assertEqual(lambda_function.normalize_addon_version('v1.4.0-eksbuild.12'), (1, 4, 0))
        self.assertEqual(lambda_function.normalize_addon_version('1.3.0'), (1, 3, 0))
        self.assertIsNone(lambda_function.normalize_addon_version(''))
        self.assertIsNone(lambda_function.normalize_addon_version('latest'))

    def test_ungated_dashboard_always_eligible(self):
        self.assertTrue(lambda_function.is_dashboard_eligible({'minAddonVersion': None}, ''))

    def test_gated_dashboard_needs_known_version_not_older(self):
        entry = {'minAddonVersion': '1.4.0'}
        self.assertTrue(lambda_function.is_dashboard_eligible(entry, 'v1.4.0-eksbuild.1'))
        self.assertTrue(lambda_function.is_dashboard_eligible(entry, 'v1.10.0-eksbuild.1'))
        self.assertFalse(lambda_function.is_dashboard_eligible(entry, 'v1.3.9-eksbuild.1'))
        # EKS's default version is unknown here, as in the console: left to the upgrade prompt.
        self.assertFalse(lambda_function.is_dashboard_eligible(entry, ''))


class RegistryCase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.calls = []

    def tearDown(self):
        shutil.rmtree(self.root)

    def fake_request(self, endpoint, method, payload=None, additional_headers=None):
        self.calls.append((endpoint, method, payload))
        if endpoint.startswith('plugins/'):
            return response(200)
        if endpoint == 'folders' and payload['uid'] == 'aws-sm-hp-observability-rules':
            return response(409)
        return response(200, {'id': 1, 'uid': (payload or {}).get('uid')})

    def run_create(self, env):
        with patch.dict(os.environ, {**ENV, **env}, clear=True), \
                patch.object(lambda_function, 'make_grafana_request', self.fake_request), \
                patch.object(lambda_function, 'download_and_extract_assets', return_value=self.root), \
                patch.object(lambda_function, 'create_alert_rules', return_value=[]), \
                patch.object(lambda_function, 'cleanup_service_account'):
            return lambda_function.on_create()

    def posted_dashboards(self):
        return [p for e, m, p in self.calls if e == 'dashboards/db']


class TestRegistryDashboards(RegistryCase):
    def test_creates_every_eligible_dashboard_in_its_folder_after_the_folder(self):
        write_assets(self.root)
        result = self.run_create({'OBSERVABILITY_ADDON_VERSION': 'v1.4.0-eksbuild.1'})

        self.assertEqual(result['Status'], 'SUCCESS')
        posted = self.posted_dashboards()
        self.assertEqual([p['dashboard']['uid'] for p in posted], ['cluster', 'ray-core', 'nccl', 'logs'])
        self.assertNotIn('folderUid', posted[0])
        self.assertEqual(posted[1]['folderUid'], 'ray-folder')
        self.assertTrue(all(p['overwrite'] for p in posted))
        endpoints = [(e, (p or {}).get('uid')) for e, m, p in self.calls]
        for folder, dashboard in [('ray-folder', 'ray-core'), ('inference-folder', 'logs')]:
            first_dashboard = next(i for i, (e, m, p) in enumerate(self.calls)
                                   if e == 'dashboards/db' and p['dashboard']['uid'] == dashboard)
            self.assertLess(endpoints.index(('folders', folder)), first_dashboard)
        self.assertEqual([d['status'] for d in result['resources']['dashboards']], ['success'] * 4)

    def test_skips_dashboards_newer_than_the_addon_and_their_unused_folder(self):
        write_assets(self.root)
        result = self.run_create({'OBSERVABILITY_ADDON_VERSION': 'v1.3.0-eksbuild.1'})

        self.assertEqual([p['dashboard']['uid'] for p in self.posted_dashboards()], ['cluster', 'ray-core', 'nccl'])
        folders = [p['uid'] for e, m, p in self.calls if e == 'folders']
        self.assertNotIn('inference-folder', folders)
        self.assertEqual({d['template']: d['status'] for d in result['resources']['dashboards']}['logs'], 'skipped')

    def test_default_addon_version_gets_only_ungated_dashboards(self):
        write_assets(self.root)
        self.run_create({})
        self.assertEqual([p['dashboard']['uid'] for p in self.posted_dashboards()], ['cluster', 'ray-core'])

    def test_cloudwatch_destination_uses_cloudwatch_variants(self):
        write_assets(self.root)
        self.run_create({'PROMETHEUS_WORKSPACE_ID': '', 'OBSERVABILITY_ADDON_VERSION': 'v1.4.0-eksbuild.1'})
        titles = [p['dashboard']['title'] for p in self.posted_dashboards()]
        self.assertTrue(titles and all(t.startswith('registryCloudwatch:') for t in titles), titles)

    def test_amp_destination_uses_amp_variants(self):
        write_assets(self.root)
        self.run_create({'OBSERVABILITY_ADDON_VERSION': 'v1.4.0-eksbuild.1'})
        titles = [p['dashboard']['title'] for p in self.posted_dashboards()]
        self.assertTrue(titles and all(t.startswith('registry:') for t in titles), titles)

    def test_cloudwatch_destination_skips_a_dashboard_without_a_cloudwatch_variant(self):
        write_assets(self.root)
        os.remove(os.path.join(self.root, 'dashboards', 'registryCloudwatch', 'ray-core.json'))
        result = self.run_create({'PROMETHEUS_WORKSPACE_ID': '', 'OBSERVABILITY_ADDON_VERSION': 'v1.4.0-eksbuild.1'})
        self.assertEqual([p['dashboard']['uid'] for p in self.posted_dashboards()], ['cluster', 'nccl', 'logs'])
        self.assertEqual({d['template']: d['status'] for d in result['resources']['dashboards']}['ray-core'], 'skipped')

    def test_cloudwatch_destination_uses_amp_variants_when_assets_have_no_cloudwatch_registry(self):
        write_assets(self.root, cloudwatch=False)
        self.run_create({'PROMETHEUS_WORKSPACE_ID': '', 'OBSERVABILITY_ADDON_VERSION': 'v1.4.0-eksbuild.1'})
        titles = [p['dashboard']['title'] for p in self.posted_dashboards()]
        self.assertEqual(len(titles), 4)
        self.assertTrue(all(t.startswith('registry:') for t in titles), titles)

    def test_existing_folder_is_not_an_error(self):
        write_assets(self.root)
        default = self.fake_request
        self.fake_request = lambda e, m, p=None, h=None: response(409) if e == 'folders' else default(e, m, p, h)
        result = self.run_create({'OBSERVABILITY_ADDON_VERSION': 'v1.4.0-eksbuild.1'})
        self.assertEqual([d['status'] for d in result['resources']['dashboards']], ['success'] * 4)

    def test_failed_dashboard_is_reported_and_others_still_created(self):
        write_assets(self.root)
        default = self.fake_request

        def failing(e, m, p=None, h=None):
            if e == 'dashboards/db' and p['dashboard']['uid'] == 'ray-core':
                default(e, m, p, h)
                return response(400, {'message': 'folder not found'})
            return default(e, m, p, h)
        self.fake_request = failing
        result = self.run_create({'OBSERVABILITY_ADDON_VERSION': 'v1.4.0-eksbuild.1'})
        statuses = {d['template']: d['status'] for d in result['resources']['dashboards']}
        self.assertEqual(statuses, {'cluster': 'success', 'ray-core': 'error', 'nccl': 'success', 'logs': 'success'})
        failed = next(d for d in result['resources']['dashboards'] if d['template'] == 'ray-core')
        self.assertEqual(failed['error'], 'HTTP 400')

    def test_failed_dashboard_logs_the_stack_trace(self):
        write_assets(self.root)
        os.remove(os.path.join(self.root, 'dashboards', 'registry', 'ray-core.json'))
        with self.assertLogs(lambda_function.logger, level='ERROR') as logs:
            self.run_create({'OBSERVABILITY_ADDON_VERSION': 'v1.4.0-eksbuild.1'})
        record = next(r for r in logs.records if 'Error creating dashboard ray-core' in r.getMessage())
        self.assertIsNotNone(record.exc_info)

    def test_assets_without_manifest_keep_the_initial_dashboards(self):
        os.makedirs(os.path.join(self.root, 'dashboards', 'templates'))
        for name in ['cluster', 'efa', 'training', 'inference', 'tasks']:
            with open(os.path.join(self.root, 'dashboards', 'templates', f'{name}.json'), 'w') as f:
                json.dump({'dashboard': {'uid': name}}, f)
        result = self.run_create({'OBSERVABILITY_ADDON_VERSION': 'v1.4.0-eksbuild.1'})
        self.assertEqual([d['template'] for d in result['resources']['dashboards']],
                         ['cluster', 'efa', 'training', 'inference', 'tasks'])

    def test_slurm_ignores_the_registry(self):
        write_assets(self.root)
        with patch.object(lambda_function, 'check_slurm_dashboard_sets', return_value={}), \
                patch.object(lambda_function, 'create_dashboard', return_value={'message': 'ok'}) as create:
            self.run_create({'ORCHESTRATOR_TYPE': 'slurm', 'OBSERVABILITY_ADDON_VERSION': 'v1.4.0-eksbuild.1'})
        self.assertEqual([c.args[0] for c in create.call_args_list], ['clusters', 'jobs'])


@unittest.skipUnless(os.path.exists(os.path.join(GENERATED_ASSETS, 'dashboards', 'registry', 'manifest.json')),
                     'generate-assets.sh has not run')
class TestGeneratedAssets(RegistryCase):
    """The real assets: every registry dashboard is created, and the response fits CloudFormation's 4 KB."""

    def setUp(self):
        self.calls = []
        self.root = tempfile.mkdtemp()
        shutil.copytree(os.path.join(GENERATED_ASSETS, 'dashboards'), os.path.join(self.root, 'dashboards'))
        shutil.copytree(os.path.join(GENERATED_ASSETS, 'alerts'), os.path.join(self.root, 'alerts'))
        with open(os.path.join(self.root, 'dashboards', 'registry', 'manifest.json')) as f:
            self.manifest = json.load(f)

    def run_full_create(self, env):
        with patch.dict(os.environ, {**ENV, **env}, clear=True), \
                patch.object(lambda_function, 'make_grafana_request', self.fake_request), \
                patch.object(lambda_function, 'download_and_extract_assets', return_value=self.root), \
                patch.object(lambda_function, 'get_existing_rules', return_value=[]), \
                patch.object(lambda_function, 'cleanup_service_account'):
            return lambda_function.on_create()

    def test_every_registry_dashboard_is_created_with_a_new_addon(self):
        for env in [{}, {'PROMETHEUS_WORKSPACE_ID': ''}]:
            self.calls = []
            result = self.run_full_create({**env, 'OBSERVABILITY_ADDON_VERSION': 'v99.0.0-eksbuild.1'})
            self.assertEqual(result['Status'], 'SUCCESS')
            self.assertEqual(sorted(p['dashboard']['uid'] for p in self.posted_dashboards()),
                             sorted(d['uid'] for d in self.manifest['dashboards']))
            folders = {p['uid'] for e, m, p in self.calls if e == 'folders'}
            self.assertTrue({f['uid'] for f in self.manifest['folders']} <= folders)
            # cfnresponse sends Data to CloudFormation, which rejects a response over 4096 bytes.
            body = {'Status': 'SUCCESS', 'Reason': 'x' * 100, 'PhysicalResourceId': 'x' * 100, 'StackId': 'x' * 120,
                    'RequestId': 'x' * 36, 'LogicalResourceId': 'GrafanaHttpCustomResources', 'NoEcho': False,
                    'Data': result}
            self.assertLess(len(json.dumps(body)), 4096)

    def test_response_fits_when_every_dashboard_fails(self):
        default = self.fake_request
        self.fake_request = lambda e, m, p=None, h=None: (
            response(400, {'message': 'folder not found, create it first and retry ' * 10}) if e == 'dashboards/db'
            else default(e, m, p, h))
        result = self.run_full_create({'OBSERVABILITY_ADDON_VERSION': 'v99.0.0-eksbuild.1'})
        self.assertTrue(all(d['status'] == 'error' for d in result['resources']['dashboards']))
        # The rest of the cfnresponse body (ids, ARNs, reason) is under 600 bytes.
        self.assertLess(len(json.dumps(result)), 4096 - 600)

    def test_each_folder_has_its_dashboards_and_title(self):
        self.assertTrue(all(f['title'] for f in self.manifest['folders']))
        folder_uids = {f['uid'] for f in self.manifest['folders']}
        for entry in self.manifest['dashboards']:
            self.assertTrue(entry['folderUid'] is None or entry['folderUid'] in folder_uids, entry)
            self.assertTrue(os.path.exists(os.path.join(self.root, 'dashboards', 'registry', entry['file'])))


if __name__ == '__main__':
    unittest.main()
