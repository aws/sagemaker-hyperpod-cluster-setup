"""
Unit tests for Grafana workspace creation in the observability Grafana creator Lambda function
"""
import os
import sys
import unittest
from unittest.mock import MagicMock, Mock, patch

from botocore.exceptions import ClientError

sys.modules['cfnresponse'] = Mock()
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import lambda_function  # noqa: E402

BASE_ENV = {
    'WORKSPACE_NAME': 'test-amgws',
    'WORKSPACE_ROLE_ARN': 'arn:aws:iam::123456789012:role/grafana',
    'REGION': 'us-west-2',
    'AWS_ACCOUNT_ID': '123456789012',
    'PARTITION': 'aws',
}


class TestOnCreate(unittest.TestCase):
    def _run(self, env):
        client = MagicMock()
        client.create_workspace.return_value = {'workspace': {'id': 'g-abc'}}
        client.describe_workspace.return_value = {'workspace': {'status': 'ACTIVE'}}
        with patch.dict(os.environ, env, clear=True), patch.object(lambda_function.boto3, 'client', return_value=client):
            result = lambda_function.on_create()
        return client.create_workspace.call_args.kwargs, result

    def test_passes_pinned_grafana_version(self):
        kwargs, result = self._run({**BASE_ENV, 'GRAFANA_VERSION': '13.2'})

        self.assertEqual(kwargs['grafanaVersion'], '13.2')
        self.assertEqual(result['WorkspaceId'], 'g-abc')
        self.assertEqual(result['Arn'], 'arn:aws:grafana:us-west-2:123456789012:/workspaces/g-abc')

    def test_omits_grafana_version_when_unset(self):
        kwargs, _ = self._run(BASE_ENV)

        self.assertNotIn('grafanaVersion', kwargs)
        self.assertEqual(kwargs['workspaceName'], 'test-amgws')
        self.assertEqual(kwargs['permissionType'], 'CUSTOMER_MANAGED')

    def test_tags_the_workspace_only_with_sagemaker_without_a_stack_tag(self):
        kwargs, _ = self._run(BASE_ENV)

        self.assertEqual(kwargs['tags'], {'SageMaker': 'true'})

    def test_adds_the_stack_tag_when_set(self):
        kwargs, _ = self._run({**BASE_ENV, 'OBSERVABILITY_STACK_TAG': 'p-observability-ObservabilityStack-ABC'})

        self.assertEqual(
            kwargs['tags'],
            {'SageMaker': 'true', 'hyperpod-observability-stack': 'p-observability-ObservabilityStack-ABC'},
        )


STACK_ID = 'arn:aws:cloudformation:us-west-2:123456789012:stack/p-ObservabilityStack/abc'


class TestStackTags(unittest.TestCase):
    """The workspace carries the owning stack's tags, which a customer tag SCP may require (P591382675)."""

    def _run(self, env, event, cfn):
        grafana = MagicMock()
        grafana.create_workspace.return_value = {'workspace': {'id': 'g-abc'}}
        grafana.describe_workspace.return_value = {'workspace': {'status': 'ACTIVE'}}
        clients = {'grafana': grafana, 'cloudformation': cfn}
        with patch.dict(os.environ, env, clear=True), \
                patch.object(lambda_function.boto3, 'client', side_effect=lambda name, **_: clients[name]):
            lambda_function.on_create(event=event)
        return grafana.create_workspace.call_args.kwargs['tags']

    @staticmethod
    def _cfn(tags):
        cfn = MagicMock()
        cfn.describe_stacks.return_value = {'Stacks': [{'Tags': tags}]}
        return cfn

    def test_copies_the_stack_tags(self):
        cfn = self._cfn([{'Key': 'service', 'Value': 'hp-obs2'}, {'Key': 'environment', 'Value': 'test'}])

        tags = self._run(BASE_ENV, {'StackId': STACK_ID}, cfn)

        cfn.describe_stacks.assert_called_once_with(StackName=STACK_ID)
        self.assertEqual(tags, {'SageMaker': 'true', 'service': 'hp-obs2', 'environment': 'test'})

    def test_drops_reserved_aws_keys(self):
        cfn = self._cfn([{'Key': 'aws:servicecatalog:productArn', 'Value': 'x'}, {'Key': 'team', 'Value': 'ml'}])

        self.assertEqual(self._run(BASE_ENV, {'StackId': STACK_ID}, cfn), {'SageMaker': 'true', 'team': 'ml'})

    def test_keeps_the_sagemaker_and_cleanup_tags_over_stack_tags(self):
        cfn = self._cfn([{'Key': 'SageMaker', 'Value': 'false'},
                         {'Key': 'hyperpod-observability-stack', 'Value': 'other'}])
        env = {**BASE_ENV, 'OBSERVABILITY_STACK_TAG': 'p-observability-ObservabilityStack-ABC'}

        self.assertEqual(
            self._run(env, {'StackId': STACK_ID}, cfn),
            {'SageMaker': 'true', 'hyperpod-observability-stack': 'p-observability-ObservabilityStack-ABC'},
        )

    def test_caps_the_tags_at_the_grafana_limit(self):
        cfn = self._cfn([{'Key': f'k{i}', 'Value': 'v'} for i in range(60)])

        tags = self._run(BASE_ENV, {'StackId': STACK_ID}, cfn)

        self.assertEqual(len(tags), lambda_function.MAX_WORKSPACE_TAGS)
        self.assertEqual(tags['SageMaker'], 'true')

    def test_still_creates_the_workspace_when_the_stack_cannot_be_read(self):
        cfn = MagicMock()
        cfn.describe_stacks.side_effect = ClientError(
            {'Error': {'Code': 'AccessDenied', 'Message': 'denied'}}, 'DescribeStacks')

        self.assertEqual(self._run(BASE_ENV, {'StackId': STACK_ID}, cfn), {'SageMaker': 'true'})

    def test_reads_nothing_without_a_stack_id(self):
        cfn = MagicMock()

        self.assertEqual(self._run(BASE_ENV, {}, cfn), {'SageMaker': 'true'})
        cfn.describe_stacks.assert_not_called()

    def test_handler_passes_the_event_to_on_create(self):
        with patch.object(lambda_function, 'on_create', return_value={'WorkspaceId': 'g-abc'}) as on_create:
            event = {'RequestType': 'Create', 'StackId': STACK_ID}
            lambda_function.lambda_handler(event, Mock(log_stream_name='s'))
        on_create.assert_called_once_with('', event)


class TestFailureReason(unittest.TestCase):
    def failed_reason(self, error):
        client = MagicMock()
        client.create_workspace.side_effect = error
        send = lambda_function.cfnresponse.send
        send.reset_mock()
        with patch.dict(os.environ, BASE_ENV, clear=True), patch.object(lambda_function.boto3, 'client', return_value=client):
            lambda_function.lambda_handler({'RequestType': 'Create'}, Mock(log_stream_name='2026/11/03/[$LATEST]abc'))
        self.assertIs(send.call_args[0][2], lambda_function.cfnresponse.FAILED)
        return send.call_args.kwargs['reason']

    def test_reports_the_service_error_in_the_stack_event(self):
        reason = self.failed_reason(ClientError(
            {'Error': {'Code': 'ServiceQuotaExceededException',
                       'Message': 'Account has exceeded workspace quota in region us-west-2'}},
            'CreateWorkspace',
        ))

        self.assertEqual(
            reason,
            'Failed to create Grafana workspace: ServiceQuotaExceededException: Account has exceeded workspace quota '
            'in region us-west-2 (log stream: 2026/11/03/[$LATEST]abc)',
        )

    def test_keeps_a_long_error_within_the_response_limit_and_the_log_stream(self):
        reason = self.failed_reason(RuntimeError('x' * 5000))

        self.assertEqual(len(reason), lambda_function.MAX_REASON_LENGTH)
        self.assertTrue(reason.startswith('Failed to create Grafana workspace: RuntimeError: xxx'))
        self.assertTrue(reason.endswith('(log stream: 2026/11/03/[$LATEST]abc)'))


if __name__ == '__main__':
    unittest.main()
