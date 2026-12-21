"""
Unit tests for assigning IAM Identity Center users and groups to the new Grafana workspace
"""
import json
import os
import sys
import unittest
from unittest.mock import MagicMock, Mock, patch

from botocore.exceptions import ClientError

sys.modules['cfnresponse'] = Mock()
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import lambda_function  # noqa: E402

HINT = lambda_function.MISMATCH_HINT
ADD_HINT = lambda_function.ADD_HINT
INVALID = "The GrafanaWorkspaceUsers parameter isn't valid, so no users or groups were assigned. "

BASE_ENV = {
    'WORKSPACE_NAME': 'test-amgws',
    'WORKSPACE_ROLE_ARN': 'arn:aws:iam::123456789012:role/grafana',
    'REGION': 'us-west-2',
    'AWS_ACCOUNT_ID': '123456789012',
    'PARTITION': 'aws',
}
USER = '9067d4c1a2-0a1b2c3d-1111-2222-3333-444455556666'
OTHER_USER = '0a1b2c3d-aaaa-bbbb-cccc-ddddeeeeffff'
GROUP = '9067d4c1a2-ffffffff-1111-2222-3333-444455556666'


def users(*entries):
    return json.dumps([{'id': i, 'type': t, 'role': r} for i, t, r in entries], separators=(',', ':'))


class TestWorkspaceUsers(unittest.TestCase):
    def _run(self, workspace_users=None, update_permissions=None):
        client = MagicMock()
        client.create_workspace.return_value = {'workspace': {'id': 'g-abc'}}
        client.describe_workspace.return_value = {'workspace': {'status': 'ACTIVE'}}
        if isinstance(update_permissions, Exception):
            client.update_permissions.side_effect = update_permissions
        else:
            client.update_permissions.return_value = update_permissions or {'errors': []}
        args = () if workspace_users is None else (workspace_users,)
        with patch.dict(os.environ, BASE_ENV, clear=True), patch.object(lambda_function.boto3, 'client', return_value=client):
            result = lambda_function.on_create(*args)
        return client, result

    def test_assigns_nobody_without_users(self):
        for workspace_users in (None, ''):
            client, result = self._run(workspace_users)

            client.update_permissions.assert_not_called()
            # Returned anyway: the stack's outputs read them whenever GrafanaWorkspaceUsers is set.
            self.assertEqual(result['UserAssignmentStatus'], 'Skipped')
            self.assertEqual(result['UserAssignmentReason'], 'GrafanaWorkspaceUsers is empty, so there are no users or groups to assign.')
            self.assertEqual(result['WorkspaceId'], 'g-abc')

    def test_adds_the_users_and_groups_once_active_grouped_by_role(self):
        client, result = self._run(users(
            (USER, 'SSO_USER', 'ADMIN'),
            (GROUP, 'SSO_GROUP', 'VIEWER'),
            (OTHER_USER, 'SSO_USER', 'ADMIN'),
        ))

        client.update_permissions.assert_called_once_with(workspaceId='g-abc', updateInstructionBatch=[
            {'action': 'ADD', 'role': 'ADMIN', 'users': [
                {'id': USER, 'type': 'SSO_USER'}, {'id': OTHER_USER, 'type': 'SSO_USER'}]},
            {'action': 'ADD', 'role': 'VIEWER', 'users': [{'id': GROUP, 'type': 'SSO_GROUP'}]},
        ])
        self.assertEqual(result['UserAssignmentStatus'], 'Assigned')
        self.assertEqual(result['UserAssignmentReason'], 'All users and groups are assigned to the workspace (3 in total).')

    def test_reports_the_users_that_update_permissions_could_not_add(self):
        _, result = self._run(
            users((USER, 'SSO_USER', 'EDITOR'), (GROUP, 'SSO_GROUP', 'VIEWER')),
            {'errors': [{
                'causedBy': {'action': 'ADD', 'role': 'VIEWER', 'users': [{'id': GROUP, 'type': 'SSO_GROUP'}]},
                'code': 404,
                'message': 'Group not found',
            }]},
        )

        self.assertEqual(result['UserAssignmentStatus'], 'PartiallyAssigned')
        self.assertEqual(result['UserAssignmentReason'], "1 of 2 users and groups were not assigned because of this error: 404: Group not found." + HINT)

    def test_lists_several_errors_as_one_sentence(self):
        _, result = self._run(
            users((USER, 'SSO_USER', 'EDITOR'), (GROUP, 'SSO_GROUP', 'VIEWER'), (OTHER_USER, 'SSO_USER', 'ADMIN')),
            {'errors': [
                {'causedBy': {'action': 'ADD', 'role': 'VIEWER', 'users': [{'id': GROUP, 'type': 'SSO_GROUP'}]},
                 'code': 404, 'message': 'Group not found.'},
                {'causedBy': {'action': 'ADD', 'role': 'ADMIN', 'users': [{'id': OTHER_USER, 'type': 'SSO_USER'}]},
                 'code': 400, 'message': 'Bad request.'},
            ]},
        )

        self.assertEqual(result['UserAssignmentStatus'], 'PartiallyAssigned')
        self.assertEqual(
            result['UserAssignmentReason'],
            '2 of 3 users and groups were not assigned because of these errors: 400: Bad request; 404: Group not found.'
            + HINT,
        )

    def test_reports_failed_when_the_errors_name_nobody_that_was_sent(self):
        _, result = self._run(
            users((USER, 'SSO_USER', 'EDITOR')),
            {'errors': [{'causedBy': {'action': 'ADD', 'role': 'ADMIN'}, 'code': 500, 'message': 'Internal error'}]},
        )

        self.assertEqual(result['UserAssignmentStatus'], 'Failed')
        self.assertEqual(result['UserAssignmentReason'], 'No users or groups were assigned because of this error: 500: Internal error.' + HINT)

    def test_reports_failed_when_update_permissions_adds_nobody(self):
        _, result = self._run(
            users((USER, 'SSO_USER', 'EDITOR')),
            {'errors': [{
                'causedBy': {'action': 'ADD', 'role': 'EDITOR', 'users': [{'id': USER, 'type': 'SSO_USER'}]},
                'code': 404,
                'message': 'User not found',
            }]},
        )

        self.assertEqual(result['UserAssignmentStatus'], 'Failed')
        self.assertEqual(result['UserAssignmentReason'], 'No users or groups were assigned because of this error: 404: User not found.' + HINT)

    def test_update_permissions_uses_short_timeouts_and_few_retries(self):
        with patch.dict(os.environ, BASE_ENV, clear=True), patch.object(lambda_function.boto3, 'client') as make:
            client = make.return_value
            client.create_workspace.return_value = {'workspace': {'id': 'g-abc'}}
            client.describe_workspace.return_value = {'workspace': {'status': 'ACTIVE'}}
            client.update_permissions.return_value = {'errors': []}
            lambda_function.on_create(users((USER, 'SSO_USER', 'ADMIN')))

        config = [c.kwargs['config'] for c in make.call_args_list if 'config' in c.kwargs]
        self.assertEqual(len(config), 1)
        self.assertEqual(config[0].read_timeout, 30)
        self.assertEqual(config[0].connect_timeout, 10)
        self.assertEqual(config[0].retries, {'max_attempts': 2, 'mode': 'standard'})

    def test_never_fails_the_workspace_when_update_permissions_raises(self):
        _, result = self._run(
            users((USER, 'SSO_USER', 'VIEWER')),
            ClientError({'Error': {'Code': 'AccessDeniedException', 'Message': 'Not authorized'}}, 'UpdatePermissions'),
        )

        self.assertEqual(result['WorkspaceId'], 'g-abc')
        self.assertEqual(result['UserAssignmentStatus'], 'Failed')
        self.assertEqual(result['UserAssignmentReason'], 'No users or groups were assigned because of this error: AccessDeniedException: Not authorized.' + HINT)

    def test_succeeds_the_custom_resource_when_the_assignment_fails(self):
        client = MagicMock()
        client.create_workspace.return_value = {'workspace': {'id': 'g-abc'}}
        client.describe_workspace.return_value = {'workspace': {'status': 'ACTIVE'}}
        client.update_permissions.side_effect = RuntimeError('boom')
        send = lambda_function.cfnresponse.send
        send.reset_mock()
        event = {'RequestType': 'Create', 'ResourceProperties': {'WorkspaceUsers': users((USER, 'SSO_USER', 'VIEWER'))}}
        with patch.dict(os.environ, BASE_ENV, clear=True), patch.object(lambda_function.boto3, 'client', return_value=client):
            lambda_function.lambda_handler(event, Mock(log_stream_name='stream'))

        self.assertIs(send.call_args[0][2], lambda_function.cfnresponse.SUCCESS)
        self.assertEqual(send.call_args[0][3]['UserAssignmentStatus'], 'Failed')
        self.assertEqual(send.call_args[0][3]['UserAssignmentReason'], 'No users or groups were assigned because of this error: RuntimeError: boom.' + HINT)

    def test_caps_a_long_reason(self):
        _, result = self._run(
            users((USER, 'SSO_USER', 'VIEWER')),
            ClientError({'Error': {'Code': 'ValidationException', 'Message': 'x' * 5000}}, 'UpdatePermissions'),
        )

        self.assertEqual(len(result['UserAssignmentReason']), lambda_function.MAX_USER_ASSIGNMENT_REASON_LENGTH)
        self.assertTrue(result['UserAssignmentReason'].endswith('.' + HINT))

    def test_cuts_a_long_reason_without_a_space_before_its_period(self):
        cut = lambda_function.MAX_USER_ASSIGNMENT_REASON_LENGTH - len(HINT) - 1
        # The cut lands just after a space.
        reason = lambda_function.with_hint('x' * (cut - 1) + ' more words')

        self.assertTrue(reason.endswith('x.' + HINT))
        self.assertLessEqual(len(reason), lambda_function.MAX_USER_ASSIGNMENT_REASON_LENGTH)

    def test_skips_invalid_users_without_calling_update_permissions(self):
        cases = {
            'not json': INVALID + "The value isn't valid JSON: Expecting value." + ADD_HINT,
            '{"id":"x"}': INVALID + "The value isn't a JSON array." + ADD_HINT,
            '["x"]': INVALID + "Entry 1 isn't a JSON object." + ADD_HINT,
            users(('not-an-id', 'SSO_USER', 'VIEWER')):
                INVALID + "Entry 1 doesn't have a valid IAM Identity Center user or group ID." + ADD_HINT,
            users((USER, 'IAM_USER', 'VIEWER')):
                INVALID + 'The type in entry 1 must be SSO_USER or SSO_GROUP.' + ADD_HINT,
            users((USER, 'SSO_USER', 'VIEWER'), (GROUP, 'SSO_GROUP', 'OWNER')):
                INVALID + 'The role in entry 2 must be ADMIN, EDITOR, or VIEWER.' + ADD_HINT,
        }
        for workspace_users, reason in cases.items():
            with self.subTest(workspace_users=workspace_users[:40]):
                client, result = self._run(workspace_users)

                client.update_permissions.assert_not_called()
                self.assertEqual(result['WorkspaceId'], 'g-abc')
                self.assertEqual(result['UserAssignmentStatus'], 'Skipped')
                self.assertEqual(result['UserAssignmentReason'], reason)

    def test_skips_an_empty_list(self):
        client, result = self._run('[]')

        client.update_permissions.assert_not_called()
        self.assertEqual(result['UserAssignmentStatus'], 'Skipped')

    def test_adds_a_repeated_entry_once(self):
        client, result = self._run(users((USER, 'SSO_USER', 'VIEWER'), (USER, 'SSO_USER', 'VIEWER')))

        client.update_permissions.assert_called_once_with(workspaceId='g-abc', updateInstructionBatch=[
            {'action': 'ADD', 'role': 'VIEWER', 'users': [{'id': USER, 'type': 'SSO_USER'}]},
        ])
        self.assertEqual(result['UserAssignmentReason'], 'All users and groups are assigned to the workspace (1 in total).')

    def test_skips_a_user_or_group_repeated_with_a_different_role(self):
        for workspace_users in (
            users((USER, 'SSO_USER', 'VIEWER'), (GROUP, 'SSO_GROUP', 'ADMIN'), (USER, 'SSO_USER', 'ADMIN')),
            users((USER, 'SSO_USER', 'VIEWER'), (GROUP, 'SSO_GROUP', 'ADMIN'), (USER, 'SSO_USER', 'VIEWER'),
                  (USER, 'SSO_USER', 'EDITOR')),
        ):
            client, result = self._run(workspace_users)

            client.update_permissions.assert_not_called()
            self.assertEqual(result['UserAssignmentStatus'], 'Skipped')
            number = len(json.loads(workspace_users))
            self.assertEqual(
                result['UserAssignmentReason'],
                INVALID + f'Entry {number} repeats a user or group with a different role. Use one entry for each user or group.' + ADD_HINT,
            )

    def test_adds_a_user_and_a_group_with_one_id_with_their_own_roles(self):
        client, _ = self._run(users((USER, 'SSO_USER', 'VIEWER'), (USER, 'SSO_GROUP', 'ADMIN')))

        client.update_permissions.assert_called_once_with(workspaceId='g-abc', updateInstructionBatch=[
            {'action': 'ADD', 'role': 'VIEWER', 'users': [{'id': USER, 'type': 'SSO_USER'}]},
            {'action': 'ADD', 'role': 'ADMIN', 'users': [{'id': USER, 'type': 'SSO_GROUP'}]},
        ])

    def test_logs_only_the_codes_and_messages_of_update_permissions_errors(self):
        with patch('builtins.print') as log:
            self._run(
                users((USER, 'SSO_USER', 'VIEWER'), (GROUP, 'SSO_GROUP', 'VIEWER')),
                {'errors': [{
                    'causedBy': {'action': 'ADD', 'role': 'VIEWER', 'users': [{'id': GROUP, 'type': 'SSO_GROUP'}]},
                    'code': 404,
                    'message': 'Group not found',
                }]},
            )

        logged = ' '.join(str(call.args) for call in log.call_args_list)
        self.assertNotIn(GROUP, logged)
        self.assertIn('UpdatePermissions returned 1 errors for 2 users and groups on Grafana workspace g-abc: '
                      '404: Group not found', logged)

    def test_logs_only_the_code_when_update_permissions_raises(self):
        with patch('builtins.print') as log:
            _, result = self._run(
                users((USER, 'SSO_USER', 'VIEWER')),
                ClientError({'Error': {'Code': 'ValidationException', 'Message': f'Bad user {USER}'}}, 'UpdatePermissions'),
            )

        logged = ' '.join(str(call.args) for call in log.call_args_list)
        self.assertNotIn(USER, logged)
        self.assertIn('Failed to assign users and groups to Grafana workspace g-abc: ValidationException', logged)
        self.assertEqual(result['UserAssignmentStatus'], 'Failed')

    def test_reports_a_repeated_entry_that_failed_as_failed(self):
        _, result = self._run(
            users((USER, 'SSO_USER', 'VIEWER'), (USER, 'SSO_USER', 'VIEWER')),
            {'errors': [{
                'causedBy': {'action': 'ADD', 'role': 'VIEWER', 'users': [{'id': USER, 'type': 'SSO_USER'}]},
                'code': 404,
                'message': 'User not found',
            }]},
        )

        self.assertEqual(result['UserAssignmentStatus'], 'Failed')

    def test_reports_failed_when_a_user_and_a_group_with_one_id_both_fail(self):
        _, result = self._run(
            users((USER, 'SSO_USER', 'VIEWER'), (USER, 'SSO_GROUP', 'VIEWER')),
            {'errors': [{
                'causedBy': {'action': 'ADD', 'role': 'VIEWER', 'users': [
                    {'id': USER, 'type': 'SSO_USER'}, {'id': USER, 'type': 'SSO_GROUP'}]},
                'code': 404,
                'message': 'Not found',
            }]},
        )

        self.assertEqual(result['UserAssignmentStatus'], 'Failed')

    def test_counts_an_error_without_its_users_against_every_entry_of_its_role(self):
        error = {'causedBy': {'action': 'ADD', 'role': 'VIEWER'}, 'code': 500, 'message': 'Internal error'}

        _, result = self._run(users((USER, 'SSO_USER', 'VIEWER'), (GROUP, 'SSO_GROUP', 'ADMIN')), {'errors': [error]})
        self.assertEqual(result['UserAssignmentStatus'], 'PartiallyAssigned')
        self.assertEqual(result['UserAssignmentReason'], "1 of 2 users and groups were not assigned because of this error: 500: Internal error." + HINT)

        _, result = self._run(users((USER, 'SSO_USER', 'VIEWER')), {'errors': [error]})
        self.assertEqual(result['UserAssignmentStatus'], 'Failed')


STACK_ID = 'arn:aws:cloudformation:us-west-2:123456789012:stack/obs/1234'


class TestHandler(unittest.TestCase):
    """The custom resource's requests: only Create reads WorkspaceUsers and adds anyone."""

    WORKSPACE = {'id': 'g-abc', 'name': 'test-amgws', 'status': 'ACTIVE', 'tags': {'hyperpod-observability-stack': 'obs'}}

    def _handle(self, event, workspaces=(), stack_tag='obs', outputs=()):
        client = MagicMock()
        client.create_workspace.return_value = {'workspace': {'id': 'g-abc'}}
        client.describe_workspace.return_value = {'workspace': {'status': 'ACTIVE'}}
        client.update_permissions.return_value = {'errors': []}
        client.get_paginator.return_value.paginate.return_value = [{'workspaces': list(workspaces[:1])},
                                                                   {'workspaces': list(workspaces[1:])}]
        send = lambda_function.cfnresponse.send
        send.reset_mock()
        client.describe_stacks.return_value = {'Stacks': [{'Outputs': list(outputs)}]}
        env = {**BASE_ENV, 'OBSERVABILITY_STACK_TAG': stack_tag} if stack_tag else BASE_ENV
        with patch.dict(os.environ, env, clear=True), patch.object(lambda_function.boto3, 'client', return_value=client):
            lambda_function.lambda_handler(event, Mock(log_stream_name='new-stream'))
        return client, send.call_args

    def _update(self, workspaces, stack_tag='obs', physical_id='old-stream', outputs=()):
        return self._handle({'RequestType': 'Update', 'PhysicalResourceId': physical_id, 'StackId': STACK_ID},
                            workspaces, stack_tag, outputs)

    def test_create_adds_the_users_in_the_resource_properties(self):
        workspace_users = users((USER, 'SSO_USER', 'VIEWER'))
        client, sent = self._handle({'RequestType': 'Create', 'ResourceProperties': {'WorkspaceUsers': workspace_users}})

        client.update_permissions.assert_called_once_with(workspaceId='g-abc', updateInstructionBatch=[
            {'action': 'ADD', 'role': 'VIEWER', 'users': [{'id': USER, 'type': 'SSO_USER'}]},
        ])
        self.assertIs(sent.args[2], lambda_function.cfnresponse.SUCCESS)
        self.assertEqual(sent.args[3]['UserAssignmentStatus'], 'Assigned')
        # The workspace ID, so an Update knows the workspace without looking it up.
        self.assertEqual(sent.kwargs['physicalResourceId'], 'g-abc')

    def test_a_create_that_fails_has_the_log_stream_as_its_physical_id(self):
        client = MagicMock()
        client.create_workspace.side_effect = RuntimeError('boom')
        send = lambda_function.cfnresponse.send
        send.reset_mock()
        with patch.dict(os.environ, BASE_ENV, clear=True), patch.object(lambda_function.boto3, 'client', return_value=client):
            lambda_function.lambda_handler({'RequestType': 'Create'}, Mock(log_stream_name='new-stream'))

        self.assertIs(send.call_args.args[2], lambda_function.cfnresponse.FAILED)
        self.assertIsNone(send.call_args.kwargs['physicalResourceId'])

    def test_create_without_the_property_adds_nobody(self):
        for event in ({'RequestType': 'Create', 'ResourceProperties': {'ServiceToken': 'arn'}}, {'RequestType': 'Create'}):
            client, sent = self._handle(event)

            client.update_permissions.assert_not_called()
            self.assertEqual(sent.args[3]['UserAssignmentStatus'], 'Skipped')
            self.assertEqual(sent.args[3]['WorkspaceId'], 'g-abc')

    def test_update_adds_nobody_and_returns_every_attribute_for_the_same_resource(self):
        other_stack = {**self.WORKSPACE, 'id': 'g-other', 'tags': {'hyperpod-observability-stack': 'other'}}
        other_name = {**self.WORKSPACE, 'id': 'g-name', 'name': 'other-amgws'}
        deleting = {**self.WORKSPACE, 'id': 'g-old', 'status': 'DELETING'}
        client, sent = self._handle(
            {
                'RequestType': 'Update',
                'PhysicalResourceId': 'old-stream',
                'ResourceProperties': {'WorkspaceUsers': users((USER, 'SSO_USER', 'ADMIN'))},
                'OldResourceProperties': {},
            },
            [other_stack, self.WORKSPACE, other_name, deleting],
        )

        client.create_workspace.assert_not_called()
        client.update_permissions.assert_not_called()
        self.assertIs(sent.args[2], lambda_function.cfnresponse.SUCCESS)
        self.assertEqual(sent.kwargs['physicalResourceId'], 'old-stream')
        data = sent.args[3]
        self.assertEqual(data['WorkspaceId'], 'g-abc')
        self.assertEqual(data['Arn'], 'arn:aws:grafana:us-west-2:123456789012:/workspaces/g-abc')
        self.assertEqual(data['Name'], 'test-amgws')
        self.assertEqual(data['UserAssignmentStatus'], 'Skipped')
        self.assertEqual(data['UserAssignmentReason'], "A stack update doesn't add users or groups." + ADD_HINT)

    def test_update_of_a_resource_with_a_workspace_id_calls_nothing(self):
        client, sent = self._update([], physical_id='g-abc123xyz')

        self.assertEqual(client.method_calls, [])
        self.assertIs(sent.args[2], lambda_function.cfnresponse.SUCCESS)
        self.assertEqual(sent.kwargs['physicalResourceId'], 'g-abc123xyz')
        self.assertEqual(sent.args[3]['WorkspaceId'], 'g-abc123xyz')
        self.assertEqual(sent.args[3]['Arn'], 'arn:aws:grafana:us-west-2:123456789012:/workspaces/g-abc123xyz')
        self.assertEqual(sent.args[3]['UserAssignmentStatus'], 'Skipped')

    def test_update_finds_a_workspace_created_before_the_stack_tag(self):
        untagged = {**self.WORKSPACE, 'id': 'g-untagged', 'tags': {'SageMaker': 'true'}}
        other_stack = {**self.WORKSPACE, 'id': 'g-other', 'tags': {'SageMaker': 'true', 'hyperpod-observability-stack': 'x'}}
        no_tags = {key: value for key, value in untagged.items() if key != 'tags'}
        for workspace in (untagged, no_tags):
            with self.subTest(tags='tags' in workspace):
                _, sent = self._update([other_stack, workspace])

                self.assertIs(sent.args[2], lambda_function.cfnresponse.SUCCESS)
                self.assertEqual(sent.args[3]['WorkspaceId'], 'g-untagged')

    def test_update_prefers_the_workspace_tagged_with_the_stack(self):
        untagged = {**self.WORKSPACE, 'id': 'g-untagged', 'tags': {'SageMaker': 'true'}}
        _, sent = self._update([untagged, self.WORKSPACE])

        self.assertEqual(sent.args[3]['WorkspaceId'], 'g-abc')

    def test_update_without_a_stack_tag_finds_the_workspace_by_name(self):
        # The EKS template uses the same function without OBSERVABILITY_STACK_TAG.
        untagged = {**self.WORKSPACE, 'tags': {'SageMaker': 'true'}}
        _, sent = self._update([untagged, {**self.WORKSPACE, 'id': 'g-name', 'name': 'other-amgws'}], stack_tag=None)

        self.assertIs(sent.args[2], lambda_function.cfnresponse.SUCCESS)
        self.assertEqual(sent.args[3]['WorkspaceId'], 'g-abc')

        _, sent = self._update([untagged, {**untagged, 'id': 'g-two'}], stack_tag=None)
        self.assertIs(sent.args[2], lambda_function.cfnresponse.FAILED)
        self.assertIn('The stack needs exactly one Grafana workspace named test-amgws, but it found 2', sent.kwargs['reason'])

    def test_update_fails_when_the_workspace_cannot_be_found(self):
        untagged = {**self.WORKSPACE, 'id': 'g-untagged', 'tags': {'SageMaker': 'true'}}
        for workspaces in (
            (),
            ({**self.WORKSPACE, 'tags': {'hyperpod-observability-stack': 'other'}},),
            (self.WORKSPACE, {**self.WORKSPACE, 'id': 'g-two'}),
            (untagged, {**untagged, 'id': 'g-two'}),
        ):
            with self.subTest(workspaces=[w['id'] for w in workspaces]):
                found = 0 if len(workspaces) < 2 else 2
                _, sent = self._update(workspaces)

                self.assertIs(sent.args[2], lambda_function.cfnresponse.FAILED)
                self.assertEqual(sent.kwargs['physicalResourceId'], 'old-stream')
                self.assertIn('The stack needs exactly one Grafana workspace named test-amgws tagged with stack obs or without a stack '
                              f'tag, but it found {found}', sent.kwargs['reason'])

    def test_update_keeps_the_deployed_workspace_id_when_the_workspace_cannot_be_found(self):
        # Deleted out of band, or two with the name: the update and its rollback still succeed, with nothing changed.
        outputs = [{'OutputKey': 'Other', 'OutputValue': 'g-nope'}, {'OutputKey': 'HyperpodGrafanaWorkspaceId', 'OutputValue': 'g-deployed'}]
        for workspaces in ((), (self.WORKSPACE, {**self.WORKSPACE, 'id': 'g-two'})):
            with self.subTest(found=len(workspaces)):
                client, sent = self._update(workspaces, outputs=outputs)

                client.describe_stacks.assert_called_once_with(StackName=STACK_ID)
                self.assertIs(sent.args[2], lambda_function.cfnresponse.SUCCESS)
                self.assertEqual(sent.kwargs['physicalResourceId'], 'old-stream')
                self.assertEqual(sent.args[3]['WorkspaceId'], 'g-deployed')
                self.assertEqual(sent.args[3]['Arn'], 'arn:aws:grafana:us-west-2:123456789012:/workspaces/g-deployed')
                self.assertEqual(sent.args[3]['UserAssignmentStatus'], 'Skipped')

    def test_update_fails_when_neither_the_workspace_nor_the_stack_output_is_found(self):
        for outputs in ((), ({'OutputKey': 'HyperpodGrafanaWorkspaceId', 'OutputValue': ''},)):
            with self.subTest(outputs=outputs):
                _, sent = self._update((), outputs=outputs)

                self.assertIs(sent.args[2], lambda_function.cfnresponse.FAILED)
                self.assertIn('but it found 0', sent.kwargs['reason'])

        client = MagicMock()
        client.get_paginator.return_value.paginate.return_value = [{'workspaces': []}]
        client.describe_stacks.side_effect = RuntimeError('AccessDenied')
        send = lambda_function.cfnresponse.send
        send.reset_mock()
        with patch.dict(os.environ, {**BASE_ENV, 'OBSERVABILITY_STACK_TAG': 'obs'}, clear=True), \
                patch.object(lambda_function.boto3, 'client', return_value=client):
            lambda_function.lambda_handler({'RequestType': 'Update', 'PhysicalResourceId': 'old-stream', 'StackId': STACK_ID},
                                           Mock(log_stream_name='new-stream'))
        self.assertIs(send.call_args.args[2], lambda_function.cfnresponse.FAILED)

    def test_delete_leaves_the_workspace_for_the_same_resource(self):
        client, sent = self._handle({'RequestType': 'Delete', 'PhysicalResourceId': 'old-stream'})

        self.assertEqual(client.method_calls, [])
        self.assertIs(sent.args[2], lambda_function.cfnresponse.SUCCESS)
        self.assertEqual(sent.kwargs['physicalResourceId'], 'old-stream')


if __name__ == '__main__':
    unittest.main()
