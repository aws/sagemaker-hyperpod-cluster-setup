import json
import os
import subprocess
import sys
import unittest
from unittest.mock import patch, Mock, MagicMock

from botocore.exceptions import ClientError

sys.modules['cfnresponse'] = Mock()
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import lambda_function  # noqa: E402


def _sg_response(permissions):
    return {'SecurityGroups': [{'GroupId': 'sg-1', 'IpPermissions': permissions}]}


def _tcp(from_port, to_port):
    return {'IpProtocol': 'tcp', 'FromPort': from_port, 'ToPort': to_port}


@patch('lambda_function.boto3.client')
class TestCheckLustreIngress(unittest.TestCase):
    def test_self_referencing_lustre_rules_pass(self, mock_client):
        mock_client.return_value.describe_security_groups.return_value = _sg_response([_tcp(988, 988), _tcp(1018, 1023)])
        lambda_function.check_lustre_ingress('sg-1', 'us-west-2')

    def test_all_traffic_rule_passes(self, mock_client):
        mock_client.return_value.describe_security_groups.return_value = _sg_response([{'IpProtocol': '-1'}])
        lambda_function.check_lustre_ingress('sg-1', 'us-west-2')

    def test_missing_988_fails_with_guidance(self, mock_client):
        mock_client.return_value.describe_security_groups.return_value = _sg_response([_tcp(22, 22)])
        with self.assertRaises(Exception) as ctx:
            lambda_function.check_lustre_ingress('sg-1', 'us-west-2')
        self.assertIn('TCP 988', str(ctx.exception))
        self.assertIn('1018-1023', str(ctx.exception))

    def test_udp_988_does_not_count(self, mock_client):
        mock_client.return_value.describe_security_groups.return_value = _sg_response(
            [{'IpProtocol': 'udp', 'FromPort': 988, 'ToPort': 988}])
        with self.assertRaises(Exception):
            lambda_function.check_lustre_ingress('sg-1', 'us-west-2')

    def test_missing_range_only_warns(self, mock_client):
        mock_client.return_value.describe_security_groups.return_value = _sg_response([_tcp(988, 988)])
        lambda_function.check_lustre_ingress('sg-1', 'us-west-2')

    def test_comma_separated_groups_are_all_described(self, mock_client):
        mock_client.return_value.describe_security_groups.return_value = _sg_response([_tcp(988, 988)])
        lambda_function.check_lustre_ingress('sg-1, sg-2', 'us-west-2')
        mock_client.return_value.describe_security_groups.assert_called_once_with(GroupIds=['sg-1', 'sg-2'])

    def test_empty_group_list_is_a_noop(self, mock_client):
        lambda_function.check_lustre_ingress('', 'us-west-2')
        mock_client.assert_not_called()


def _run_side_effect(lookups, pods=None):
    """Build a subprocess.run stub. `lookups` maps a resource kind to the value its jsonpath lookup returns:
       'pv' -> fsx-pv .spec.csi.volumeHandle
       'storageclass' -> fsx-sc .parameters.fileSystemId (its presence also makes the metadata.name probe succeed)
       'sc_name' -> override for the fsx-sc existence (metadata.name) probe
       'pvc' -> fsx-claim .spec.volumeName ('' = Pending)
       'sa' -> fsx-csi-controller-sa role-arn annotation
       'csidriver' -> fsx.csi.aws.com .metadata.name
    A missing key means the object is NotFound. `kubectl get pods -ojson` returns `pods`, everything else succeeds."""
    def side_effect(cmd, **kwargs):
        if cmd[:3] == ['kubectl', 'get', 'pods'] and '-ojson' in cmd:
            return MagicMock(returncode=0, stdout=json.dumps({'items': pods or []}))
        if cmd[:2] == ['kubectl', 'get']:
            kind = cmd[2]
            jsonpath = cmd[-1] if cmd[-1].startswith('-ojsonpath=') else ''
            if kind == 'storageclass' and 'metadata.name' in jsonpath:
                present = 'storageclass' in lookups or 'sc_name' in lookups
                value = (lookups.get('sc_name') or 'fsx-sc') if present else None
            else:
                value = lookups.get(kind)
            if value is None:
                return MagicMock(returncode=1, stdout='', stderr=f'Error from server (NotFound): {kind} "x" not found')
            return MagicMock(returncode=0, stdout=value, stderr='')
        return MagicMock(returncode=0, stdout='', stderr='')
    return side_effect


def _kubectl_unreachable(cmd, **kwargs):
    if cmd[:2] == ['kubectl', 'get']:
        return MagicMock(returncode=1, stdout='', stderr='Unable to connect to the server: dial tcp: i/o timeout')
    return MagicMock(returncode=0, stdout='', stderr='')


def _delete_calls(mock_run):
    return [call[0][0][:3] for call in mock_run.call_args_list if call[0][0][:2] == ['kubectl', 'delete']]


def _pod_mounting(name, claim):
    return {'metadata': {'name': name}, 'spec': {'volumes': [{'name': 'v', 'persistentVolumeClaim': {'claimName': claim}}]}}


def _fsx_not_found():
    return ClientError({'Error': {'Code': 'FileSystemNotFound', 'Message': 'gone'}}, 'DescribeFileSystems')


def _fsx_with_lifecycle(lifecycle):
    return {'FileSystems': [{'FileSystemId': 'fs-old', 'Lifecycle': lifecycle}]}


@patch('lambda_function.boto3.client')
@patch('lambda_function.subprocess.run')
class TestReplaceStaleFsxObjects(unittest.TestCase):
    def test_no_objects_is_a_noop(self, mock_run, mock_client):
        mock_run.side_effect = _run_side_effect({})
        self.assertFalse(lambda_function.replace_stale_fsx_objects('fs-new', 'us-west-2'))
        self.assertEqual(_delete_calls(mock_run), [])
        mock_client.assert_not_called()

    def test_matching_objects_are_kept(self, mock_run, mock_client):
        mock_run.side_effect = _run_side_effect({'pv': 'fs-new', 'storageclass': 'fs-new'})
        self.assertFalse(lambda_function.replace_stale_fsx_objects('fs-new', 'us-west-2'))
        self.assertEqual(_delete_calls(mock_run), [])

    def test_objects_for_a_deleted_file_system_are_replaced(self, mock_run, mock_client):
        mock_run.side_effect = _run_side_effect({'pv': 'fs-old', 'storageclass': 'fs-old'})
        mock_client.return_value.describe_file_systems.side_effect = _fsx_not_found()
        self.assertTrue(lambda_function.replace_stale_fsx_objects('fs-new', 'us-west-2'))
        self.assertEqual(_delete_calls(mock_run), [
            ['kubectl', 'delete', 'pvc'],
            ['kubectl', 'delete', 'pv'],
            ['kubectl', 'delete', 'storageclass'],
        ])
        mock_client.return_value.describe_file_systems.assert_called_once_with(FileSystemIds=['fs-old'])

    def test_objects_for_a_deleting_file_system_are_replaced(self, mock_run, mock_client):
        mock_run.side_effect = _run_side_effect({'pv': 'fs-old'})
        mock_client.return_value.describe_file_systems.return_value = _fsx_with_lifecycle('DELETING')
        self.assertTrue(lambda_function.replace_stale_fsx_objects('fs-new', 'us-west-2'))
        self.assertEqual(len(_delete_calls(mock_run)), 3)

    def test_objects_for_a_live_file_system_fail_without_touching_them(self, mock_run, mock_client):
        mock_run.side_effect = _run_side_effect({'pv': 'fs-old', 'storageclass': 'fs-old'})
        mock_client.return_value.describe_file_systems.return_value = _fsx_with_lifecycle('AVAILABLE')
        with self.assertRaises(Exception) as ctx:
            lambda_function.replace_stale_fsx_objects('fs-new', 'us-west-2')
        self.assertIn('already has FSx for Lustre file system fs-old', str(ctx.exception))
        self.assertEqual(_delete_calls(mock_run), [])

    def test_other_describe_errors_propagate(self, mock_run, mock_client):
        mock_run.side_effect = _run_side_effect({'pv': 'fs-old'})
        mock_client.return_value.describe_file_systems.side_effect = ClientError(
            {'Error': {'Code': 'AccessDeniedException', 'Message': 'no'}}, 'DescribeFileSystems')
        with self.assertRaises(ClientError):
            lambda_function.replace_stale_fsx_objects('fs-new', 'us-west-2')
        self.assertEqual(_delete_calls(mock_run), [])

    def test_mounted_claim_fails_fast_naming_the_pods(self, mock_run, mock_client):
        mock_run.side_effect = _run_side_effect(
            {'pv': 'fs-old'}, pods=[_pod_mounting('trainer-0', 'fsx-claim'), _pod_mounting('other', 'ebs-claim')])
        mock_client.return_value.describe_file_systems.side_effect = _fsx_not_found()
        with self.assertRaises(Exception) as ctx:
            lambda_function.replace_stale_fsx_objects('fs-new', 'us-west-2')
        self.assertIn('trainer-0', str(ctx.exception))
        self.assertNotIn('other', str(ctx.exception))
        self.assertEqual(_delete_calls(mock_run), [])

    def test_deletes_are_bounded_by_a_timeout(self, mock_run, mock_client):
        mock_run.side_effect = _run_side_effect({'pv': 'fs-old'})
        mock_client.return_value.describe_file_systems.side_effect = _fsx_not_found()
        lambda_function.replace_stale_fsx_objects('fs-new', 'us-west-2')
        waited = [call[0][0] for call in mock_run.call_args_list if '--wait=true' in call[0][0]]
        self.assertEqual(len(waited), 2)
        for cmd in waited:
            self.assertIn('--timeout=60s', cmd)

    def test_kubectl_failures_other_than_not_found_propagate(self, mock_run, mock_client):
        mock_run.side_effect = _kubectl_unreachable
        with self.assertRaises(Exception) as ctx:
            lambda_function.replace_stale_fsx_objects('fs-new', 'us-west-2')
        self.assertIn('Unable to connect', str(ctx.exception))
        self.assertEqual(_delete_calls(mock_run), [])

    def test_failed_pod_listing_blocks_the_replacement(self, mock_run, mock_client):
        stale = _run_side_effect({'pv': 'fs-old'})

        def side_effect(cmd, **kwargs):
            if cmd[:3] == ['kubectl', 'get', 'pods']:
                return MagicMock(returncode=1, stdout='', stderr='error: You must be logged in to the server')
            return stale(cmd, **kwargs)
        mock_run.side_effect = side_effect
        mock_client.return_value.describe_file_systems.side_effect = _fsx_not_found()
        with self.assertRaises(Exception) as ctx:
            lambda_function.replace_stale_fsx_objects('fs-new', 'us-west-2')
        self.assertIn('kubectl get pods', str(ctx.exception))
        self.assertEqual(_delete_calls(mock_run), [])

    def test_empty_pv_handle_is_not_stale(self, mock_run, mock_client):
        # fsx-pv exists but its handle is unset: kubectl prints '' with exit 0. Not a different file system,
        # and with no claim or dynamic storage class there is nothing foreign to refuse.
        mock_run.side_effect = _run_side_effect({'pv': ''})
        self.assertFalse(lambda_function.replace_stale_fsx_objects('fs-new', 'us-west-2'))
        self.assertEqual(_delete_calls(mock_run), [])

    def test_dynamic_storage_class_is_refused(self, mock_run, mock_client):
        # fsx-sc exists with no fileSystemId (dynamic provisioning): refuse rather than overwrite it.
        mock_run.side_effect = _run_side_effect({'storageclass': ''})
        with self.assertRaises(Exception) as ctx:
            lambda_function.replace_stale_fsx_objects('fs-new', 'us-west-2')
        self.assertIn('already has storage', str(ctx.exception))
        self.assertEqual(_delete_calls(mock_run), [])
        mock_client.assert_not_called()

    def test_claim_bound_to_a_foreign_volume_is_refused(self, mock_run, mock_client):
        # A dynamically provisioned claim is bound to an auto-named PV, not our static fsx-pv.
        mock_run.side_effect = _run_side_effect({'pvc': 'pvc-1234'})
        with self.assertRaises(Exception) as ctx:
            lambda_function.replace_stale_fsx_objects('fs-new', 'us-west-2')
        self.assertIn('already has storage', str(ctx.exception))
        self.assertEqual(_delete_calls(mock_run), [])

    def test_pending_claim_is_refused(self, mock_run, mock_client):
        # A claim still Pending has an empty volumeName, which is not fsx-pv.
        mock_run.side_effect = _run_side_effect({'pvc': ''})
        with self.assertRaises(Exception) as ctx:
            lambda_function.replace_stale_fsx_objects('fs-new', 'us-west-2')
        self.assertIn('already has storage', str(ctx.exception))
        self.assertEqual(_delete_calls(mock_run), [])

    def test_our_own_static_objects_are_not_refused_as_foreign(self, mock_run, mock_client):
        # Idempotent re-run: our claim is bound to fsx-pv and our sc carries the new file system id.
        mock_run.side_effect = _run_side_effect({'pv': 'fs-new', 'storageclass': 'fs-new', 'pvc': 'fsx-pv'})
        self.assertFalse(lambda_function.replace_stale_fsx_objects('fs-new', 'us-west-2'))
        self.assertEqual(_delete_calls(mock_run), [])

    def test_owned_old_id_is_replaced_without_the_already_has_storage_refusal(self, mock_run, mock_client):
        # On update: objects still point at the file system this stack attached before (fs-old), which is
        # still live. We own it, so replace rather than refuse.
        mock_run.side_effect = _run_side_effect({'pv': 'fs-old', 'storageclass': 'fs-old', 'pvc': 'fsx-pv'})
        mock_client.return_value.describe_file_systems.return_value = _fsx_with_lifecycle('AVAILABLE')
        self.assertTrue(lambda_function.replace_stale_fsx_objects('fs-new', 'us-west-2', owned_old_id='fs-old'))
        self.assertEqual(len(_delete_calls(mock_run)), 3)
        # The live refusal is skipped for an owned old id, so describe_file_systems is never consulted.
        mock_client.return_value.describe_file_systems.assert_not_called()

    def test_owned_old_id_still_honours_the_mounted_claim_check(self, mock_run, mock_client):
        mock_run.side_effect = _run_side_effect(
            {'pv': 'fs-old', 'storageclass': 'fs-old', 'pvc': 'fsx-pv'},
            pods=[_pod_mounting('trainer-0', 'fsx-claim')])
        with self.assertRaises(Exception) as ctx:
            lambda_function.replace_stale_fsx_objects('fs-new', 'us-west-2', owned_old_id='fs-old')
        self.assertIn('trainer-0', str(ctx.exception))
        self.assertEqual(_delete_calls(mock_run), [])


def _available_fsx(fs_id):
    return {'FileSystems': [{
        'FileSystemId': fs_id, 'FileSystemType': 'LUSTRE', 'Lifecycle': 'AVAILABLE', 'StorageCapacity': 1200,
        'DNSName': f'{fs_id}.fsx.us-west-2.amazonaws.com', 'SubnetIds': ['subnet-1'], 'NetworkInterfaceIds': [],
        'LustreConfiguration': {'MountName': 'abcd'},
    }]}


@patch.dict(os.environ, {'FSX_FILE_SYSTEM_ID': 'fs-new', 'AWS_REGION': 'us-west-2'})
@patch('lambda_function.replace_stale_fsx_objects')
@patch('lambda_function.check_lustre_ingress')
@patch('lambda_function.get_fsx_network_config', return_value=('subnet-1', 'sg-1'))
@patch('lambda_function.boto3.client')
@patch('lambda_function.subprocess.run')
class TestCreateExistingFsxResourcesOrder(unittest.TestCase):
    def test_stale_objects_are_replaced_only_after_the_file_system_is_validated(
            self, mock_run, mock_client, _network, _ingress, mock_replace):
        mock_client.return_value.describe_file_systems.return_value = _available_fsx('fs-new')
        lambda_function.create_existing_fsx_resources({})
        mock_replace.assert_called_once_with('fs-new', 'us-west-2', owned_old_id=None)
        applies = [i for i, call in enumerate(mock_run.call_args_list) if call[0][0][:2] == ['kubectl', 'apply']]
        self.assertTrue(applies, 'expected kubectl apply calls')

    def test_unavailable_file_system_fails_before_touching_existing_objects(
            self, mock_run, mock_client, _network, _ingress, mock_replace):
        fsx = _available_fsx('fs-new')
        fsx['FileSystems'][0]['Lifecycle'] = 'CREATING'
        mock_client.return_value.describe_file_systems.return_value = fsx
        with self.assertRaises(Exception) as ctx:
            lambda_function.create_existing_fsx_resources({})
        self.assertIn('not available', str(ctx.exception))
        mock_replace.assert_not_called()


def _eksctl_calls(mock_run):
    return [call[0][0][:3] for call in mock_run.call_args_list if call[0][0][0] == 'eksctl']


_BASE_ENV = {
    'CLUSTER_NAME': 'eks-c', 'AWS_REGION': 'us-west-2', 'PER_UNIT_STORAGE_THROUGHPUT': '250',
    'DATA_COMPRESSION_TYPE': 'NONE', 'FILE_SYSTEM_TYPE_VERSION': '2.15', 'FSX_FILE_SYSTEM_ID': 'fs-mine',
    'PATH': '/bin', 'GIT_EXEC_PATH': '/x', 'KUBECONFIG': '/tmp/k', 'LD_LIBRARY_PATH': '/l',
}


def _addon_missing():
    return ClientError({'Error': {'Code': 'ResourceNotFoundException', 'Message': 'no'}}, 'DescribeAddon')


OUR_SA_ROLE = 'arn:aws:iam::123456789012:role/' + lambda_function.get_fsx_iam_role_name('eks-c')
THEIR_SA_ROLE = 'arn:aws:iam::123456789012:role/customer-fsx-csi-role'


@patch('lambda_function.create_existing_fsx_resources')
@patch('lambda_function.boto3.client')
@patch('lambda_function.write_kubeconfig')
@patch('lambda_function.subprocess.run')
class TestUpdatePassesOwnedOldId(unittest.TestCase):
    """r3p14: a stack update that changes FsxFileSystemId must invoke the Lambda and replace the objects
    pointing at the file system this stack attached before, rather than refusing because storage exists."""

    def test_on_update_threads_the_old_file_system_id_from_old_resource_properties(
            self, mock_run, _kubeconfig, mock_client, mock_create):
        with patch.dict(os.environ, {**_BASE_ENV, 'FSX_FILE_SYSTEM_ID': 'fs-new', 'INSTALL_FSX_CSI_DRIVER': 'false'},
                        clear=True):
            lambda_function.on_update({
                'LogicalResourceId': 'FsxCustomResourceStep2',
                'OldResourceProperties': {'FsxFileSystemId': 'fs-old'},
            })
        mock_create.assert_called_once()
        self.assertEqual(mock_create.call_args.kwargs.get('owned_old_id'), 'fs-old')

    def test_on_update_without_old_properties_passes_none(self, mock_run, _kubeconfig, mock_client, mock_create):
        with patch.dict(os.environ, {**_BASE_ENV, 'FSX_FILE_SYSTEM_ID': 'fs-new', 'INSTALL_FSX_CSI_DRIVER': 'false'},
                        clear=True):
            lambda_function.on_update({'LogicalResourceId': 'FsxCustomResourceStep2'})
        mock_create.assert_called_once()
        self.assertIsNone(mock_create.call_args.kwargs.get('owned_old_id'))


@patch('lambda_function.boto3.client')
@patch('lambda_function.write_kubeconfig')
@patch('lambda_function.subprocess.run')
class TestCsiServiceAccountOwnership(unittest.TestCase):
    def test_step1_creates_the_service_account_when_installing_the_driver(self, mock_run, _kubeconfig, mock_client):
        mock_run.side_effect = _run_side_effect({})  # no CSIDriver object present
        mock_client.return_value.describe_addon.side_effect = _addon_missing()
        with patch.dict(os.environ, {**_BASE_ENV, 'INSTALL_FSX_CSI_DRIVER': 'true'}, clear=True):
            lambda_function.on_create({'LogicalResourceId': 'FsxCustomResourceStep1'})
        self.assertIn(['eksctl', 'create', 'iamserviceaccount'], _eksctl_calls(mock_run))
        mock_client.return_value.describe_addon.assert_called_once_with(clusterName='eks-c', addonName='aws-fsx-csi-driver')

    def test_step1_refuses_when_the_csi_driver_is_installed_outside_the_addon(self, mock_run, _kubeconfig, mock_client):
        # Helm or a manual install registers the CSIDriver object; DescribeAddon does not see it.
        mock_run.side_effect = _run_side_effect({'csidriver': 'fsx.csi.aws.com'})
        mock_client.return_value.describe_addon.side_effect = _addon_missing()
        with patch.dict(os.environ, {**_BASE_ENV, 'INSTALL_FSX_CSI_DRIVER': 'true'}, clear=True):
            with self.assertRaises(Exception) as ctx:
                lambda_function.on_create({'LogicalResourceId': 'FsxCustomResourceStep1'})
        self.assertIn('installed outside the EKS add-on', str(ctx.exception))
        self.assertIn('InstallFsxCsiDriver=false', str(ctx.exception))
        self.assertEqual(_eksctl_calls(mock_run), [])

    def test_step1_proceeds_when_no_csi_driver_object_exists(self, mock_run, _kubeconfig, mock_client):
        mock_run.side_effect = _run_side_effect({})
        mock_client.return_value.describe_addon.side_effect = _addon_missing()
        with patch.dict(os.environ, {**_BASE_ENV, 'INSTALL_FSX_CSI_DRIVER': 'true'}, clear=True):
            lambda_function.on_create({'LogicalResourceId': 'FsxCustomResourceStep1'})
        self.assertIn(['eksctl', 'create', 'iamserviceaccount'], _eksctl_calls(mock_run))

    def test_step1_does_not_check_the_csi_driver_when_not_installing(self, mock_run, _kubeconfig, mock_client):
        mock_run.side_effect = _run_side_effect({'csidriver': 'fsx.csi.aws.com'})
        with patch.dict(os.environ, {**_BASE_ENV, 'INSTALL_FSX_CSI_DRIVER': 'false'}, clear=True):
            lambda_function.on_create({'LogicalResourceId': 'FsxCustomResourceStep1'})
        self.assertEqual(_eksctl_calls(mock_run), [])
        mock_client.return_value.describe_addon.assert_not_called()

    def test_step1_refuses_to_install_over_an_existing_driver_before_touching_the_service_account(
            self, mock_run, _kubeconfig, mock_client):
        mock_client.return_value.describe_addon.return_value = {'addon': {'addonName': 'aws-fsx-csi-driver'}}
        with patch.dict(os.environ, {**_BASE_ENV, 'INSTALL_FSX_CSI_DRIVER': 'true'}, clear=True):
            with self.assertRaises(Exception) as ctx:
                lambda_function.on_create({'LogicalResourceId': 'FsxCustomResourceStep1'})
        self.assertIn('InstallFsxCsiDriver=false', str(ctx.exception))
        self.assertEqual(_eksctl_calls(mock_run), [])

    def test_step1_leaves_the_customer_service_account_when_not_installing(self, mock_run, _kubeconfig, mock_client):
        with patch.dict(os.environ, {**_BASE_ENV, 'INSTALL_FSX_CSI_DRIVER': 'false'}, clear=True):
            lambda_function.on_create({'LogicalResourceId': 'FsxCustomResourceStep1'})
        self.assertEqual(_eksctl_calls(mock_run), [])
        mock_client.return_value.describe_addon.assert_not_called()

    def test_templates_without_the_flag_keep_installing(self, mock_run, _kubeconfig, mock_client):
        with patch.dict(os.environ, _BASE_ENV, clear=True):
            self.assertTrue(lambda_function.manages_csi_service_account())

    def test_delete_keeps_the_service_account_when_not_installing(self, mock_run, _kubeconfig, mock_client):
        mock_run.side_effect = _run_side_effect({'pv': 'fs-mine', 'storageclass': 'fs-mine', 'pvc': 'fsx-pv',
                                                 'sa': OUR_SA_ROLE})
        with patch.dict(os.environ, {**_BASE_ENV, 'INSTALL_FSX_CSI_DRIVER': 'false'}, clear=True):
            lambda_function.on_delete({'LogicalResourceId': 'FsxCustomResourceStep2'})
        self.assertEqual(len(_delete_calls(mock_run)), 3)
        self.assertEqual(_eksctl_calls(mock_run), [])

    def test_delete_removes_own_objects_and_service_account_when_installing(self, mock_run, _kubeconfig, mock_client):
        mock_run.side_effect = _run_side_effect({'pv': 'fs-mine', 'storageclass': 'fs-mine', 'pvc': 'fsx-pv',
                                                 'sa': OUR_SA_ROLE})
        with patch.dict(os.environ, {**_BASE_ENV, 'INSTALL_FSX_CSI_DRIVER': 'true'}, clear=True):
            lambda_function.on_delete({'LogicalResourceId': 'FsxCustomResourceStep2'})
        self.assertEqual(len(_delete_calls(mock_run)), 3)
        self.assertEqual(_eksctl_calls(mock_run), [['eksctl', 'delete', 'iamserviceaccount']])

    def test_delete_leaves_a_dynamic_claim_it_does_not_own(self, mock_run, _kubeconfig, mock_client):
        # r3p13: a dynamically provisioned claim is bound to an auto-named PV, with no fsx-pv and no fsx-sc
        # fileSystemId matching ours. Deleting fsx-claim would delete the customer's file system; leave it.
        mock_run.side_effect = _run_side_effect({'pvc': 'pvc-1234', 'sa': OUR_SA_ROLE})
        with patch.dict(os.environ, {**_BASE_ENV, 'INSTALL_FSX_CSI_DRIVER': 'true'}, clear=True):
            result = lambda_function.on_delete({'LogicalResourceId': 'FsxCustomResourceStep2'})
        self.assertEqual(result['Status'], 'SUCCESS')
        self.assertEqual(_delete_calls(mock_run), [])
        # The service account is still ours, so it is still removed.
        self.assertEqual(_eksctl_calls(mock_run), [['eksctl', 'delete', 'iamserviceaccount']])

    def test_delete_keeps_a_service_account_annotated_with_another_role(self, mock_run, _kubeconfig, mock_client):
        # Rollback after Step1 refused to install over the customer's driver: their SA must survive.
        mock_run.side_effect = _run_side_effect({'sa': THEIR_SA_ROLE})
        with patch.dict(os.environ, {**_BASE_ENV, 'INSTALL_FSX_CSI_DRIVER': 'true'}, clear=True):
            lambda_function.on_delete({'LogicalResourceId': 'FsxCustomResourceStep1'})
        self.assertEqual(_eksctl_calls(mock_run), [])

    def test_delete_leaves_objects_owned_by_another_file_system(self, mock_run, _kubeconfig, mock_client):
        mock_run.side_effect = _run_side_effect({'pv': 'fs-theirs', 'sa': OUR_SA_ROLE})
        with patch.dict(os.environ, {**_BASE_ENV, 'INSTALL_FSX_CSI_DRIVER': 'true'}, clear=True):
            result = lambda_function.on_delete({'LogicalResourceId': 'FsxCustomResourceStep2'})
        self.assertEqual(result['Status'], 'SUCCESS')
        self.assertEqual(_delete_calls(mock_run), [])
        self.assertEqual(_eksctl_calls(mock_run), [])

    def test_delete_bounds_the_pvc_and_pv_deletes_by_a_timeout(self, mock_run, _kubeconfig, mock_client):
        mock_run.side_effect = _run_side_effect({'pv': 'fs-mine', 'storageclass': 'fs-mine', 'pvc': 'fsx-pv',
                                                 'sa': OUR_SA_ROLE})
        with patch.dict(os.environ, {**_BASE_ENV, 'INSTALL_FSX_CSI_DRIVER': 'true'}, clear=True):
            lambda_function.on_delete({'LogicalResourceId': 'FsxCustomResourceStep2'})
        self.assertEqual(len(_delete_calls(mock_run)), 3)
        self.assertEqual(_eksctl_calls(mock_run), [['eksctl', 'delete', 'iamserviceaccount']])
        for kind in ('pvc', 'pv'):
            cmd = next(call[0][0] for call in mock_run.call_args_list if call[0][0][:3] == ['kubectl', 'delete', kind])
            self.assertIn('--timeout=60s', cmd)

    def test_delete_fails_closed_when_ownership_cannot_be_read(self, mock_run, _kubeconfig, mock_client):
        # r3p15: kubectl cannot reach the API server. Fail the delete so the customer can retry, instead of
        # silently succeeding and orphaning another stack's storage or the IAM role.
        mock_run.side_effect = _kubectl_unreachable
        with patch.dict(os.environ, {**_BASE_ENV, 'INSTALL_FSX_CSI_DRIVER': 'true'}, clear=True):
            with self.assertRaises(lambda_function.DeleteMustFail):
                lambda_function.on_delete({'LogicalResourceId': 'FsxCustomResourceStep2'})
        self.assertEqual(_delete_calls(mock_run), [])
        self.assertEqual(_eksctl_calls(mock_run), [])

    def test_delete_must_fail_is_surfaced_as_failed_by_the_handler(self, mock_run, _kubeconfig, mock_client):
        # The handler must send FAILED, not swallow DeleteMustFail into a SUCCESS.
        mock_run.side_effect = _kubectl_unreachable
        with patch.dict(os.environ, {**_BASE_ENV, 'INSTALL_FSX_CSI_DRIVER': 'true'}, clear=True):
            lambda_function.cfnresponse.reset_mock()
            lambda_function.lambda_handler({'RequestType': 'Delete', 'LogicalResourceId': 'FsxCustomResourceStep2'},
                                           Mock())
        args, _ = lambda_function.cfnresponse.send.call_args
        self.assertEqual(args[2], lambda_function.cfnresponse.FAILED)

    def test_delete_when_cluster_is_gone_succeeds_and_deletes_the_irsa_stack(self, mock_run, _kubeconfig, mock_client):
        _kubeconfig.side_effect = ClientError(
            {'Error': {'Code': 'ResourceNotFoundException', 'Message': 'gone'}}, 'DescribeCluster')
        with patch.dict(os.environ, {**_BASE_ENV, 'INSTALL_FSX_CSI_DRIVER': 'true'}, clear=True):
            result = lambda_function.on_delete({'LogicalResourceId': 'FsxCustomResourceStep2'})
        self.assertEqual(result['Status'], 'SUCCESS')
        self.assertEqual(_delete_calls(mock_run), [])
        self.assertEqual(_eksctl_calls(mock_run), [])
        mock_client.return_value.delete_stack.assert_called_once_with(
            StackName='eksctl-eks-c-addon-iamserviceaccount-kube-system-fsx-csi-controller-sa')

    def test_delete_when_cluster_is_gone_skips_the_irsa_stack_when_not_installing(self, mock_run, _kubeconfig, mock_client):
        _kubeconfig.side_effect = ClientError(
            {'Error': {'Code': 'ResourceNotFoundException', 'Message': 'gone'}}, 'DescribeCluster')
        with patch.dict(os.environ, {**_BASE_ENV, 'INSTALL_FSX_CSI_DRIVER': 'false'}, clear=True):
            result = lambda_function.on_delete({'LogicalResourceId': 'FsxCustomResourceStep2'})
        self.assertEqual(result['Status'], 'SUCCESS')
        mock_client.return_value.delete_stack.assert_not_called()

    def test_delete_when_cluster_is_gone_ignores_a_missing_irsa_stack(self, mock_run, _kubeconfig, mock_client):
        _kubeconfig.side_effect = ClientError(
            {'Error': {'Code': 'ResourceNotFoundException', 'Message': 'gone'}}, 'DescribeCluster')
        mock_client.return_value.delete_stack.side_effect = ClientError(
            {'Error': {'Code': 'ValidationError', 'Message': 'does not exist'}}, 'DeleteStack')
        with patch.dict(os.environ, {**_BASE_ENV, 'INSTALL_FSX_CSI_DRIVER': 'true'}, clear=True):
            result = lambda_function.on_delete({'LogicalResourceId': 'FsxCustomResourceStep2'})
        self.assertEqual(result['Status'], 'SUCCESS')

    def test_delete_fails_closed_when_the_cluster_cannot_be_described(self, mock_run, _kubeconfig, mock_client):
        for code in ('ThrottlingException', 'AccessDeniedException', 'ServiceUnavailableException'):
            mock_run.reset_mock()
            mock_client.return_value.delete_stack.reset_mock()
            _kubeconfig.side_effect = ClientError({'Error': {'Code': code, 'Message': 'x'}}, 'DescribeCluster')
            with patch.dict(os.environ, {**_BASE_ENV, 'INSTALL_FSX_CSI_DRIVER': 'true'}, clear=True):
                with self.assertRaises(lambda_function.DeleteMustFail) as ctx:
                    lambda_function.on_delete({'LogicalResourceId': 'FsxCustomResourceStep2'})
            self.assertIn('Retry the stack deletion', str(ctx.exception))
            self.assertEqual(_delete_calls(mock_run), [])
            self.assertEqual(_eksctl_calls(mock_run), [])
            mock_client.return_value.delete_stack.assert_not_called()

    def test_handler_reports_failed_when_the_cluster_cannot_be_described(self, mock_run, _kubeconfig, mock_client):
        _kubeconfig.side_effect = ClientError({'Error': {'Code': 'ThrottlingException', 'Message': 'x'}}, 'DescribeCluster')
        event = {'RequestType': 'Delete', 'LogicalResourceId': 'FsxCustomResourceStep2', 'PhysicalResourceId': 'pid'}
        with patch.dict(os.environ, {**_BASE_ENV, 'INSTALL_FSX_CSI_DRIVER': 'true'}, clear=True):
            lambda_function.lambda_handler(event, Mock())
        args, _ = lambda_function.cfnresponse.send.call_args
        self.assertEqual(args[2], lambda_function.cfnresponse.FAILED)

    def test_delete_without_a_service_account_skips_eksctl(self, mock_run, _kubeconfig, mock_client):
        mock_run.side_effect = _run_side_effect({})
        with patch.dict(os.environ, {**_BASE_ENV, 'INSTALL_FSX_CSI_DRIVER': 'true'}, clear=True):
            lambda_function.on_delete({'LogicalResourceId': 'FsxCustomResourceStep2'})
        self.assertEqual(_eksctl_calls(mock_run), [])


class TestPhysicalResourceId(unittest.TestCase):
    """A changed physical ID makes CloudFormation replace the resource and send a cleanup Delete for the old one."""

    def _sent_physical_id(self):
        _, kwargs = lambda_function.cfnresponse.send.call_args
        return kwargs.get('physicalResourceId')

    def test_create_leaves_the_default(self):
        with patch('lambda_function.on_create', return_value={}):
            lambda_function.lambda_handler({'RequestType': 'Create', 'LogicalResourceId': 'FsxCustomResourceStep2'}, Mock())
        self.assertIsNone(self._sent_physical_id())

    def test_update_echoes_the_existing_id(self):
        event = {'RequestType': 'Update', 'LogicalResourceId': 'FsxCustomResourceStep2',
                 'PhysicalResourceId': '2026/11/17/[$LATEST]23d55b93'}
        with patch('lambda_function.on_update', return_value={}):
            lambda_function.lambda_handler(event, Mock())
        self.assertEqual(self._sent_physical_id(), '2026/11/17/[$LATEST]23d55b93')

    def test_failed_update_echoes_the_existing_id(self):
        event = {'RequestType': 'Update', 'LogicalResourceId': 'FsxCustomResourceStep2', 'PhysicalResourceId': 'pid-1'}
        with patch('lambda_function.on_update', side_effect=Exception('boom')):
            lambda_function.lambda_handler(event, Mock())
        args, _ = lambda_function.cfnresponse.send.call_args
        self.assertEqual(args[2], lambda_function.cfnresponse.FAILED)
        self.assertEqual(self._sent_physical_id(), 'pid-1')

    def test_delete_echoes_the_existing_id(self):
        event = {'RequestType': 'Delete', 'LogicalResourceId': 'FsxCustomResourceStep2', 'PhysicalResourceId': 'pid-2'}
        with patch('lambda_function.on_delete', return_value={}):
            lambda_function.lambda_handler(event, Mock())
        self.assertEqual(self._sent_physical_id(), 'pid-2')


class TestFailureMessages(unittest.TestCase):
    """What the customer reads in the CloudWatch log the stack event points at."""

    def test_handler_reports_the_error_text_in_the_response_data(self):
        event = {'RequestType': 'Create', 'LogicalResourceId': 'FsxCustomResourceStep1'}
        with patch('lambda_function.on_create', side_effect=Exception('cluster already has storage')):
            lambda_function.lambda_handler(event, Mock())
        args, _ = lambda_function.cfnresponse.send.call_args
        self.assertEqual(args[2], lambda_function.cfnresponse.FAILED)
        self.assertEqual(args[3]['Reason'], 'cluster already has storage')

    @patch('lambda_function.boto3.client')
    @patch('lambda_function.write_kubeconfig')
    def test_step1_errors_are_not_blamed_on_helm(self, _kubeconfig, mock_client):
        mock_client.return_value.describe_addon.return_value = {'addon': {}}
        with patch.dict(os.environ, {**_BASE_ENV, 'INSTALL_FSX_CSI_DRIVER': 'true'}, clear=True):
            with self.assertRaises(Exception) as ctx:
                lambda_function.on_create({'LogicalResourceId': 'FsxCustomResourceStep1'})
        self.assertNotIn('Helm', str(ctx.exception))
        self.assertTrue(str(ctx.exception).startswith('FSx for Lustre storage setup failed: '))

    def test_failed_commands_are_rendered_as_a_command_line(self):
        error = subprocess.CalledProcessError(2, ['eksctl', 'create', 'iamserviceaccount', '--cluster', 'eks-c'])
        self.assertEqual(lambda_function.command_failed_message(error),
                         'Command failed with exit code 2: eksctl create iamserviceaccount --cluster eks-c')


if __name__ == '__main__':
    unittest.main()
