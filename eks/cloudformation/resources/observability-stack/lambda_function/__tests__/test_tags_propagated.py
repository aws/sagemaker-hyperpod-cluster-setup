"""The observability child stack is created by an SDK call, not as a nested
AWS::CloudFormation::Stack, so CloudFormation does not propagate the parent's
stack-level tags. The function must copy them onto create_stack and update_stack,
or the child stack's resources are untagged and tag-enforcement SCPs / cost
allocation break (P591382675).
"""
import os
import sys
import unittest
from unittest.mock import Mock, patch

sys.modules['cfnresponse'] = Mock()
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

ENV_TEMPLATE_URL = 'https://trusted-bucket.s3.eu-north-1.amazonaws.com/templates/observability-template.yaml'
STACK_ID = 'arn:aws:cloudformation:eu-north-1:212061259294:stack/my-stack/abc-123'
PARENT_TAGS = [{'Key': 'service', 'Value': 'hp-obs'}, {'Key': 'environment', 'Value': 'test'}]

import lambda_function  # noqa: E402
from lambda_function import on_create, on_update  # noqa: E402


class TestParentTagsPropagated(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {'STACK_TEMPLATE_URL': ENV_TEMPLATE_URL})
        env.start()
        self.addCleanup(env.stop)
        self.cloudformation = Mock()
        self.cloudformation.create_stack.return_value = {'StackId': 'nested-stack-id'}
        self.cloudformation.update_stack.return_value = {'StackId': 'nested-stack-id'}
        self.cloudformation.describe_stacks.return_value = {'Stacks': [{'StackId': STACK_ID, 'Tags': PARENT_TAGS}]}
        self.cloudformation.get_template_summary.return_value = {'Parameters': []}
        patcher = patch('lambda_function.boto3.client', return_value=self.cloudformation)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _event(self):
        return {
            'StackId': STACK_ID,
            'ResourceProperties': {'ResourceNamePrefix': 'test', 'PrivateSubnetIds': 'subnet-1'},
        }

    def test_on_create_passes_the_parent_stack_tags(self):
        on_create(self._event())
        self.cloudformation.describe_stacks.assert_called_once_with(StackName=STACK_ID)
        self.assertEqual(self.cloudformation.create_stack.call_args.kwargs['Tags'], PARENT_TAGS)

    def test_on_update_passes_the_parent_stack_tags(self):
        on_update(self._event())
        self.assertEqual(self.cloudformation.update_stack.call_args.kwargs['Tags'], PARENT_TAGS)

    def test_create_without_a_stack_id_sends_no_tags(self):
        event = self._event()
        del event['StackId']
        on_create(event)
        self.cloudformation.describe_stacks.assert_not_called()
        self.assertEqual(self.cloudformation.create_stack.call_args.kwargs['Tags'], [])

    def test_create_still_proceeds_when_parent_tags_cannot_be_read(self):
        self.cloudformation.describe_stacks.side_effect = Exception('AccessDenied')
        on_create(self._event())
        self.cloudformation.create_stack.assert_called_once()
        self.assertEqual(self.cloudformation.create_stack.call_args.kwargs['Tags'], [])

    def test_update_omits_tags_when_parent_tags_cannot_be_read(self):
        # Tags=[] on update_stack would strip every existing tag, so on a read failure the
        # kwarg must be omitted entirely, leaving the child stack's current tags untouched.
        self.cloudformation.describe_stacks.side_effect = Exception('AccessDenied')
        on_update(self._event())
        self.cloudformation.update_stack.assert_called_once()
        self.assertNotIn('Tags', self.cloudformation.update_stack.call_args.kwargs)

    def test_update_omits_tags_when_there_is_no_stack_id(self):
        event = self._event()
        del event['StackId']
        on_update(event)
        self.cloudformation.describe_stacks.assert_not_called()
        self.assertNotIn('Tags', self.cloudformation.update_stack.call_args.kwargs)

    def test_update_with_an_empty_parent_tag_set_still_sends_tags(self):
        # Parent genuinely has no tags (read succeeded, []): send Tags=[] so the child stays
        # in sync with the parent. This is distinct from the read-failure case above.
        self.cloudformation.describe_stacks.return_value = {'Stacks': [{'StackId': STACK_ID, 'Tags': []}]}
        on_update(self._event())
        self.assertEqual(self.cloudformation.update_stack.call_args.kwargs['Tags'], [])

    def test_reserved_aws_prefixed_tags_are_dropped(self):
        # A Service Catalog parent carries aws:servicecatalog:* stack tags; CreateStack/UpdateStack
        # reject tag keys with the reserved 'aws:' prefix, so they must not be copied to the child.
        self.cloudformation.describe_stacks.return_value = {
            'Stacks': [{'StackId': STACK_ID, 'Tags': [
                {'Key': 'aws:servicecatalog:provisioningPrincipalArn', 'Value': 'arn:...'},
                {'Key': 'aws:cloudformation:stack-name', 'Value': 'parent'},
                {'Key': 'service', 'Value': 'hp-obs'},
            ]}]
        }
        on_create(self._event())
        self.assertEqual(
            self.cloudformation.create_stack.call_args.kwargs['Tags'],
            [{'Key': 'service', 'Value': 'hp-obs'}],
        )


if __name__ == '__main__':
    unittest.main()
