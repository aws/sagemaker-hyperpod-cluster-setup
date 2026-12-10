"""Unit tests for the FSx storage add-on delete-with-cluster Lambda function."""
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

from botocore.exceptions import ClientError

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import lambda_function  # noqa: E402

STACK_ID = 'arn:aws:cloudformation:us-west-2:123456789012:stack/sagemaker-c1-storage-abcd1234/uuid-1'
CLUSTER = 'c1'
ENV = {'STACK_ID': STACK_ID, 'HYPERPOD_CLUSTER_NAME': CLUSTER, 'DELETE_FILE_SYSTEM_WITH_CLUSTER': 'true'}


def event(cluster_name=CLUSTER, status='Deleting'):
    return {
        'detail-type': 'SageMaker HyperPod Cluster State Change',
        'source': 'aws.sagemaker',
        'detail': {'ClusterName': cluster_name, 'ClusterStatus': status, 'ClusterArn': 'arn:cluster'},
    }


def does_not_exist():
    return ClientError(
        {'Error': {'Code': 'ValidationError', 'Message': f'Stack with id {STACK_ID} does not exist'}}, 'DescribeStacks'
    )


class TestHandler(unittest.TestCase):
    def setUp(self):
        self.cfn = MagicMock()
        self.cfn.describe_stacks.return_value = {'Stacks': [{'StackId': STACK_ID, 'StackStatus': 'CREATE_COMPLETE'}]}
        patcher = patch.object(lambda_function.boto3, 'client', return_value=self.cfn)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_handler(self, evt=None, **env_overrides):
        with patch.dict(os.environ, {**ENV, **env_overrides}, clear=True):
            return lambda_function.lambda_handler(event() if evt is None else evt, None)

    def test_deletes_its_own_stack_when_the_cluster_is_deleting(self):
        self.assertEqual(self.run_handler(), {'action': 'deleted', 'stack_id': STACK_ID})
        self.cfn.describe_stacks.assert_called_once_with(StackName=STACK_ID)
        self.cfn.delete_stack.assert_called_once_with(StackName=STACK_ID)

    def test_keeps_the_stack_when_the_parameter_is_false(self):
        for value in ('false', 'False', ''):
            self.cfn.reset_mock()
            self.assertEqual(self.run_handler(DELETE_FILE_SYSTEM_WITH_CLUSTER=value), {'action': 'kept'})
            self.cfn.delete_stack.assert_not_called()
            self.cfn.describe_stacks.assert_not_called()

    def test_ignores_another_cluster_or_status(self):
        for evt in (event(cluster_name='other'), event(status='InService'), {'detail': {}}, {}):
            self.assertEqual(self.run_handler(evt), {'action': 'ignored'})
        self.cfn.delete_stack.assert_not_called()

    def test_a_second_event_while_deleting_does_nothing(self):
        for status in lambda_function.DELETED_OR_DELETING:
            self.cfn.describe_stacks.return_value = {'Stacks': [{'StackStatus': status}]}
            self.assertEqual(self.run_handler(), {'action': 'already_deleting', 'status': status})
        self.cfn.delete_stack.assert_not_called()

    def test_a_stack_that_no_longer_exists_does_nothing(self):
        self.cfn.describe_stacks.side_effect = does_not_exist()
        self.assertEqual(self.run_handler(), {'action': 'already_deleting', 'status': None})
        self.cfn.delete_stack.assert_not_called()

    def test_a_delete_that_lost_the_race_is_not_an_error(self):
        self.cfn.delete_stack.side_effect = ClientError(
            {'Error': {'Code': 'ValidationError', 'Message': 'is in DELETE_IN_PROGRESS state'}}, 'DeleteStack'
        )
        self.cfn.describe_stacks.side_effect = [
            {'Stacks': [{'StackStatus': 'CREATE_COMPLETE'}]},
            {'Stacks': [{'StackStatus': 'DELETE_IN_PROGRESS'}]},
        ]
        self.assertEqual(self.run_handler(), {'action': 'already_deleting'})

    def test_a_delete_rejected_for_another_reason_raises_so_eventbridge_retries(self):
        self.cfn.delete_stack.side_effect = ClientError(
            {'Error': {'Code': 'ValidationError', 'Message': 'is in UPDATE_IN_PROGRESS state and can not be deleted'}},
            'DeleteStack',
        )
        self.cfn.describe_stacks.return_value = {'Stacks': [{'StackStatus': 'UPDATE_IN_PROGRESS'}]}
        with self.assertRaises(ClientError):
            self.run_handler()

    def test_other_describe_errors_raise(self):
        self.cfn.describe_stacks.side_effect = ClientError(
            {'Error': {'Code': 'AccessDenied', 'Message': 'not authorized'}}, 'DescribeStacks'
        )
        with self.assertRaises(ClientError):
            self.run_handler()
        self.cfn.delete_stack.assert_not_called()

    def test_requires_the_stack_id_and_cluster_name(self):
        with self.assertRaises(RuntimeError):
            self.run_handler(STACK_ID='')
        with self.assertRaises(RuntimeError):
            self.run_handler(HYPERPOD_CLUSTER_NAME='')


if __name__ == '__main__':
    unittest.main()
