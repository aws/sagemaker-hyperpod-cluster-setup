"""Security tests for the observability-stack custom resource (FF-1006130 / P588621767).

The function must deploy only the template named in its environment, never one supplied in the invocation event,
and must reject invocations that are not this stack's CloudFormation custom-resource lifecycle.
"""
import os
import sys
import unittest
from unittest.mock import Mock, patch

sys.modules['cfnresponse'] = Mock()
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

ENV_TEMPLATE_URL = 'https://trusted-bucket.s3.eu-north-1.amazonaws.com/templates/observability-template.yaml'

import lambda_function  # noqa: E402
from lambda_function import lambda_handler, on_create, on_update  # noqa: E402

STACK_ID = 'arn:aws:cloudformation:eu-north-1:212061259294:stack/my-stack/abc-123'


class TestTemplateUrlComesFromEnvironment(unittest.TestCase):
    def setUp(self):
        # Pin the env here (not only at module import) so another test module's import can't change it first.
        env = patch.dict(os.environ, {'STACK_TEMPLATE_URL': ENV_TEMPLATE_URL})
        env.start()
        self.addCleanup(env.stop)
        self.cloudformation = Mock()
        self.cloudformation.create_stack.return_value = {'StackId': 'nested-stack-id'}
        self.cloudformation.update_stack.return_value = {'StackId': 'nested-stack-id'}
        self.cloudformation.describe_stacks.return_value = {'Stacks': [{'StackId': 'nested-stack-id'}]}
        self.cloudformation.get_template_summary.return_value = {'Parameters': []}
        patcher = patch('lambda_function.boto3.client', return_value=self.cloudformation)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _event(self):
        # A hostile StackTemplateUrl, as a direct caller would supply (the attacker's own template).
        return {
            'ResourceProperties': {
                'ResourceNamePrefix': 'test',
                'StackTemplateUrl': 'https://attacker-bucket.s3.amazonaws.com/make-me-admin.yaml',
                'PrivateSubnetIds': 'subnet-1',
            }
        }

    def test_on_create_ignores_the_event_template_url(self):
        on_create(self._event())
        self.assertEqual(self.cloudformation.create_stack.call_args.kwargs['TemplateURL'], ENV_TEMPLATE_URL)

    def test_on_update_ignores_the_event_template_url(self):
        on_update(self._event())
        self.assertEqual(self.cloudformation.update_stack.call_args.kwargs['TemplateURL'], ENV_TEMPLATE_URL)


class TestInvocationSourceIsValidated(unittest.TestCase):
    def setUp(self):
        lambda_function.cfnresponse.send.reset_mock()
        self.context = Mock(log_stream_name='2026/12/12/[$LATEST]stream')
        self.cloudformation = Mock()
        self.cloudformation.create_stack.return_value = {'StackId': 'nested-stack-id'}
        self.cloudformation.get_template_summary.return_value = {'Parameters': []}
        patcher = patch('lambda_function.boto3.client', return_value=self.cloudformation)
        patcher.start()
        self.addCleanup(patcher.stop)
        env = patch.dict(os.environ, {'EXPECTED_STACK_ID': STACK_ID, 'STACK_TEMPLATE_URL': ENV_TEMPLATE_URL})
        env.start()
        self.addCleanup(env.stop)

    def _event(self, **overrides):
        event = {
            'RequestType': 'Create',
            'StackId': STACK_ID,
            'ResponseURL': 'https://cloudformation-custom-resource-response.example/abc',
            'ResourceProperties': {'ResourceNamePrefix': 'test', 'PrivateSubnetIds': 'subnet-1'},
        }
        event.update(overrides)
        return event

    def test_a_genuine_invocation_proceeds(self):
        lambda_handler(self._event(), self.context)
        self.cloudformation.create_stack.assert_called_once()

    def test_a_direct_invocation_with_a_different_stack_id_is_rejected(self):
        lambda_handler(self._event(StackId='arn:aws:cloudformation:eu-north-1:212061259294:stack/other/xyz'),
                       self.context)
        self.cloudformation.create_stack.assert_not_called()

    def test_an_invocation_without_a_stack_id_is_rejected(self):
        event = self._event()
        del event['StackId']
        lambda_handler(event, self.context)
        self.cloudformation.create_stack.assert_not_called()

    def test_an_invocation_without_a_response_url_is_rejected(self):
        event = self._event()
        del event['ResponseURL']
        lambda_handler(event, self.context)
        self.cloudformation.create_stack.assert_not_called()


if __name__ == '__main__':
    unittest.main()
