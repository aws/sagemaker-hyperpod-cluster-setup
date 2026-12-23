"""Unit tests for the FSx storage add-on delete-with-cluster Lambda function."""
import os
import sys
import unittest
from unittest.mock import MagicMock, call, patch

from botocore.exceptions import ClientError, ReadTimeoutError

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import lambda_function  # noqa: E402

STACK_ID = 'arn:aws:cloudformation:us-west-2:123456789012:stack/sagemaker-c1-storage/uuid-1'
NESTED_STACK_ID = 'arn:aws:cloudformation:us-west-2:123456789012:stack/sagemaker-c1-storage-FsxFilesystemStack-1/uuid-2'
CLUSTER_ARN = 'arn:aws:sagemaker:us-west-2:123456789012:cluster/abcdefghijkl'
CLUSTER_NAME = 'c1'
ENV = {'STACK_ID': STACK_ID}
# The function decides from the stack and the cluster, so every trigger is handled the same way.
STATE_CHANGE_EVENT = {
    'detail-type': 'SageMaker HyperPod Cluster State Change',
    'source': 'aws.sagemaker',
    'detail': {'ClusterName': CLUSTER_NAME, 'ClusterArn': CLUSTER_ARN, 'ClusterStatus': 'Deleting'},
}
CLUSTER_EVENT = {
    'detail-type': 'SageMaker HyperPod Cluster Event',
    'source': 'aws.sagemaker',
    'detail': {'EventDetails': {'ClusterName': CLUSTER_NAME, 'ClusterArn': CLUSTER_ARN, 'ResourceType': 'Cluster'}},
}
STACK_STATUS_EVENT = {
    'detail-type': 'CloudFormation Stack Status Change',
    'source': 'aws.cloudformation',
    'detail': {'stack-id': STACK_ID, 'status-details': {'status': 'UPDATE_COMPLETE'}},
}


def stack(status='UPDATE_COMPLETE', delete_with_cluster='true', cluster_arn=CLUSTER_ARN, cluster_name=CLUSTER_NAME):
    return {
        'StackId': STACK_ID,
        'StackStatus': status,
        'Parameters': [
            {'ParameterKey': 'DeleteFileSystemWithCluster', 'ParameterValue': delete_with_cluster},
            {'ParameterKey': 'HyperPodClusterArn', 'ParameterValue': cluster_arn},
            {'ParameterKey': 'HyperPodClusterName', 'ParameterValue': cluster_name},
        ],
    }


def client_error(code, operation, message='message'):
    return ClientError({'Error': {'Code': code, 'Message': message}}, operation)


def cluster_not_found():
    # The live response for a deleted cluster's ARN.
    return client_error('ResourceNotFound', 'DescribeCluster', 'Specified cluster not found')


def failed_deletes(count):
    """Stack events of `count` failed deletes of the stack, with a nested stack's failures among them."""
    own = {'PhysicalResourceId': STACK_ID, 'ResourceStatus': 'DELETE_FAILED'}
    others = [
        {'PhysicalResourceId': NESTED_STACK_ID, 'ResourceStatus': 'DELETE_FAILED'},
        {'PhysicalResourceId': STACK_ID, 'ResourceStatus': 'DELETE_IN_PROGRESS'},
    ]
    return [{'StackEvents': others + [own] * count}]


class TestHandler(unittest.TestCase):
    def setUp(self):
        self.cfn = MagicMock()
        self.sagemaker = MagicMock()
        self.cfn.describe_stacks.return_value = {'Stacks': [stack()]}
        self.sagemaker.describe_cluster.return_value = {'ClusterStatus': 'Deleting'}
        clients = {'cloudformation': self.cfn, 'sagemaker': self.sagemaker}
        for patcher in (
            patch.object(lambda_function.boto3, 'client', side_effect=lambda name, **_: clients[name]),
            patch.object(lambda_function.time, 'sleep'),
        ):
            mock = patcher.start()
            self.addCleanup(patcher.stop)
        self.sleep = mock

    def run_handler(self, event=STATE_CHANGE_EVENT, **env_overrides):
        with patch.dict(os.environ, {**ENV, **env_overrides}, clear=True):
            return lambda_function.lambda_handler(event, None)

    def test_deletes_its_own_stack_when_the_cluster_is_deleting_whatever_the_trigger(self):
        for event in (STATE_CHANGE_EVENT, CLUSTER_EVENT, STACK_STATUS_EVENT):
            self.cfn.delete_stack.reset_mock()
            self.assertEqual(self.run_handler(event), {'action': 'deleted', 'stack_id': STACK_ID})
            self.cfn.delete_stack.assert_called_once_with(StackName=STACK_ID)
        self.sagemaker.describe_cluster.assert_called_with(ClusterName=CLUSTER_ARN)
        self.sleep.assert_not_called()

    def test_keeps_the_stack_while_the_cluster_is_not_deleting(self):
        # A continuous provisioning cluster sends cluster events all its life, and the stack's own updates arrive too.
        for status in ('Creating', 'InService', 'Updating', 'Failed'):
            self.sagemaker.describe_cluster.return_value = {'ClusterStatus': status}
            for event in (CLUSTER_EVENT, STACK_STATUS_EVENT):
                self.assertEqual(self.run_handler(event), {'action': 'kept', 'cluster': 'exists'})
        self.cfn.delete_stack.assert_not_called()

    def test_deletes_once_neither_the_arn_nor_the_name_finds_a_cluster_twice(self):
        # The parameter was set to true after the cluster was already gone.
        self.sagemaker.describe_cluster.side_effect = cluster_not_found()
        self.assertEqual(self.run_handler(STACK_STATUS_EVENT), {'action': 'deleted', 'stack_id': STACK_ID})
        self.assertEqual(
            self.sagemaker.describe_cluster.call_args_list,
            [call(ClusterName=CLUSTER_ARN), call(ClusterName=CLUSTER_NAME)] * 2,
        )
        self.sleep.assert_called_once_with(lambda_function.RECHECK_SECONDS)

    def test_keeps_the_stack_while_a_cluster_with_its_name_exists(self):
        # A HyperPodClusterArn that names no cluster: the named cluster still uses the file system.
        for name_status in ('InService', 'Deleting'):
            def describe(ClusterName, status=name_status):
                if ClusterName == CLUSTER_NAME:
                    return {'ClusterStatus': status}
                raise cluster_not_found()

            self.sagemaker.describe_cluster.side_effect = describe
            self.assertEqual(self.run_handler(), {'action': 'kept', 'cluster': 'exists'})
        self.sleep.assert_not_called()
        self.cfn.delete_stack.assert_not_called()

    def test_a_cluster_found_on_the_second_read_is_not_gone(self):
        self.sagemaker.describe_cluster.side_effect = [
            cluster_not_found(), cluster_not_found(), {'ClusterStatus': 'Updating'},
        ]
        self.assertEqual(self.run_handler(), {'action': 'kept', 'cluster': 'exists'})
        self.cfn.delete_stack.assert_not_called()

    def test_only_resource_not_found_counts_as_gone_and_an_unreadable_cluster_fails_the_invocation(self):
        # No later event repeats this one, so the invocation fails and Lambda retries it.
        errors = (
            client_error('ThrottlingException', 'DescribeCluster'),
            client_error('AccessDeniedException', 'DescribeCluster'),
            client_error('ValidationException', 'DescribeCluster'),
            client_error('InternalFailure', 'DescribeCluster'),
            ReadTimeoutError(endpoint_url='https://api.sagemaker.us-west-2.amazonaws.com'),
        )
        for error in errors:
            self.sagemaker.describe_cluster.side_effect = error
            with self.assertRaises(RuntimeError):
                self.run_handler()
        # An unreadable name, or an unreadable second read, is not gone either.
        for reads in ([cluster_not_found(), errors[0]], [cluster_not_found(), cluster_not_found(), errors[0]]):
            self.sagemaker.describe_cluster.side_effect = reads
            with self.assertRaises(RuntimeError):
                self.run_handler()
        self.cfn.delete_stack.assert_not_called()

    def test_keeps_the_stack_when_the_parameter_is_not_true(self):
        for value in ('false', 'False', ''):
            self.cfn.describe_stacks.return_value = {'Stacks': [stack(delete_with_cluster=value)]}
            for event in (STATE_CHANGE_EVENT, STACK_STATUS_EVENT):
                self.assertEqual(self.run_handler(event), {'action': 'kept'})
        self.sagemaker.describe_cluster.assert_not_called()
        self.cfn.delete_stack.assert_not_called()

    def test_keeps_the_stack_without_a_cluster_arn_or_name(self):
        for incomplete in (stack(cluster_arn=''), stack(cluster_name='')):
            self.cfn.describe_stacks.return_value = {'Stacks': [incomplete]}
            self.assertEqual(self.run_handler(), {'action': 'kept'})
        self.sagemaker.describe_cluster.assert_not_called()
        self.cfn.delete_stack.assert_not_called()

    def test_an_event_while_deleting_does_nothing(self):
        for status in lambda_function.DELETED_OR_DELETING:
            self.cfn.describe_stacks.return_value = {'Stacks': [stack(status=status)]}
            self.assertEqual(self.run_handler(), {'action': 'already_deleting', 'status': status})
        self.sagemaker.describe_cluster.assert_not_called()
        self.cfn.delete_stack.assert_not_called()

    def test_a_stack_whose_delete_failed_is_deleted_again(self):
        self.cfn.describe_stacks.return_value = {'Stacks': [stack(status='DELETE_FAILED')]}
        self.sagemaker.describe_cluster.side_effect = cluster_not_found()
        for failures in range(1, lambda_function.MAX_DELETE_RETRIES + 1):
            self.cfn.get_paginator.return_value.paginate.return_value = failed_deletes(failures)
            self.assertEqual(self.run_handler(STACK_STATUS_EVENT), {'action': 'deleted', 'stack_id': STACK_ID})
        self.cfn.get_paginator.assert_called_with('describe_stack_events')
        self.cfn.get_paginator.return_value.paginate.assert_called_with(StackName=STACK_ID)
        self.assertEqual(self.cfn.delete_stack.call_count, lambda_function.MAX_DELETE_RETRIES)

    def test_a_delete_that_keeps_failing_is_given_up(self):
        failures = lambda_function.MAX_DELETE_RETRIES + 1
        self.cfn.describe_stacks.return_value = {'Stacks': [stack(status='DELETE_FAILED')]}
        self.cfn.get_paginator.return_value.paginate.return_value = failed_deletes(failures)
        self.assertEqual(self.run_handler(STACK_STATUS_EVENT), {'action': 'gave_up', 'failures': failures})
        self.cfn.delete_stack.assert_not_called()

    def test_a_failed_delete_is_not_retried_when_the_parameter_is_not_true(self):
        # The customer's own DeleteStack failed; the stack is theirs to retry.
        self.cfn.describe_stacks.return_value = {
            'Stacks': [stack(status='DELETE_FAILED', delete_with_cluster='false')]
        }
        self.assertEqual(self.run_handler(STACK_STATUS_EVENT), {'action': 'kept'})
        self.cfn.delete_stack.assert_not_called()

    def test_a_stack_that_no_longer_exists_does_nothing(self):
        self.cfn.describe_stacks.side_effect = client_error(
            'ValidationError', 'DescribeStacks', f'Stack with id {STACK_ID} does not exist'
        )
        self.assertEqual(self.run_handler(), {'action': 'already_deleting', 'status': None})
        self.cfn.delete_stack.assert_not_called()

    def test_a_rejected_delete_is_left_to_the_update_complete_event(self):
        self.cfn.describe_stacks.return_value = {'Stacks': [stack(status='UPDATE_IN_PROGRESS')]}
        self.cfn.delete_stack.side_effect = client_error(
            'ValidationError', 'DeleteStack', 'is in UPDATE_IN_PROGRESS state and can not be deleted'
        )
        self.assertEqual(
            self.run_handler(CLUSTER_EVENT), {'action': 'kept', 'cluster': 'deleting', 'stack': 'delete_rejected'}
        )

    def test_any_other_delete_failure_fails_the_invocation(self):
        # Throttling or a missing permission produces no later stack event, so Lambda has to retry this one.
        for error in (
            client_error('Throttling', 'DeleteStack', 'Rate exceeded'),
            client_error('AccessDenied', 'DeleteStack', 'not authorized'),
            client_error('ValidationError', 'DeleteStack', 'Role is invalid or cannot be assumed'),
        ):
            self.cfn.delete_stack.side_effect = error
            with self.assertRaises(ClientError):
                self.run_handler()

    def test_other_describe_stack_errors_raise(self):
        self.cfn.describe_stacks.side_effect = client_error('AccessDenied', 'DescribeStacks', 'not authorized')
        with self.assertRaises(ClientError):
            self.run_handler()
        self.cfn.delete_stack.assert_not_called()

    def test_requires_the_stack_id(self):
        with self.assertRaises(RuntimeError):
            self.run_handler(STACK_ID='')


if __name__ == '__main__':
    unittest.main()
