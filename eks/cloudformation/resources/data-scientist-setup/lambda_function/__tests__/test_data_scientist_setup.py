"""Unit tests for the data scientist setup custom resource (P591074055: revoked namespace access was kept)."""
import json
import os
import subprocess
import sys
import types
import unittest
from unittest.mock import MagicMock, patch

import yaml
from botocore.exceptions import ClientError

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
# cfnresponse is bundled into the Lambda zip but is not a test dependency; stub it like the other Lambda tests do.
sys.modules.setdefault('cfnresponse', types.SimpleNamespace(SUCCESS='SUCCESS', FAILED='FAILED', send=MagicMock()))

import lambda_function  # noqa: E402

ACCOUNT = '123456789012'
CLUSTER = 'eks-cluster'
ENV = {'CLUSTER_NAME': CLUSTER, 'REGION': 'us-west-2', 'ACCOUNT_ID': ACCOUNT,
       'HYPERPOD_CLUSTER_ARN': f'arn:aws:sagemaker:us-west-2:{ACCOUNT}:cluster/hp',
       'EKS_CLUSTER_ARN': f'arn:aws:eks:us-west-2:{ACCOUNT}:cluster/{CLUSTER}'}
PHYSICAL_ID = f'{CLUSTER}-data-scientist-setup'
UI_POLICY = f'HyperPodDataScientistUI-{CLUSTER}'


def role_arn(name, path='/'):
    return f'arn:aws:iam::{ACCOUNT}:role{path}{name}'


def ns_groups(slot):
    return [f'hyperpod-data-scientist-cluster-level-{slot}', f'hyperpod-data-scientist-namespace-level-{slot}']


def properties(**slots):
    """properties(r1=('ds-a', 'old,keep'), domain=('studio', 'ns')) -> full custom resource properties."""
    props = {'ServiceToken': 'arn:aws:lambda:us-west-2:123456789012:function:ds-setup'}
    for slot in range(1, 11):
        role, namespaces = slots.get(f'r{slot}', ('', ''))
        props[f'DataScientistRole{slot}'] = role
        props[f'DataScientistRole{slot}Namespaces'] = namespaces
    role, namespaces = slots.get('domain', ('', ''))
    props['DomainUserProfileRole'] = role
    props['DomainUserProfileRoleNamespaces'] = namespaces
    return props


def environment(props):
    """The Lambda environment CloudFormation sets from the same stack parameters as the properties."""
    env = {}
    for slot in range(1, 11):
        env[f'DATA_SCIENTIST_ROLE_{slot}'] = props.get(f'DataScientistRole{slot}', '')
        env[f'DATA_SCIENTIST_ROLE_{slot}_NAMESPACES'] = props.get(f'DataScientistRole{slot}Namespaces', '')
    env['DOMAIN_USER_PROFILE_ROLE'] = props.get('DomainUserProfileRole', '')
    env['DOMAIN_USER_PROFILE_ROLE_NAMESPACES'] = props.get('DomainUserProfileRoleNamespaces', '')
    return env


def client_error(code, operation):
    return ClientError({'Error': {'Code': code, 'Message': code}}, operation)


class FakeKubernetes:
    """Just enough of kubectl for this Lambda: create namespace, apply -f -, get -o json, delete."""

    def __init__(self):
        self.namespaces = set()
        self.objects = {}  # (kind, namespace, name) -> manifest
        self.fail_on = None  # substring of the command line that should fail

    def run(self, args, input=None, **_):
        assert args[0] == 'kubectl'
        command = args[1:]
        if self.fail_on and self.fail_on in ' '.join(command):
            raise subprocess.CalledProcessError(1, args, output='', stderr=f'injected failure: {self.fail_on}')
        verb = command[0]
        stdout = ''
        if verb == 'create' and command[1] == 'namespace':
            if command[2] in self.namespaces:
                raise subprocess.CalledProcessError(1, args, output='', stderr='AlreadyExists')
            self.namespaces.add(command[2])
        elif verb == 'apply':
            for doc in yaml.safe_load_all(input):
                if doc:
                    meta = doc['metadata']
                    self.objects[(doc['kind'].lower(), meta.get('namespace'), meta['name'])] = doc
        elif verb == 'get':
            kind = command[1]
            items = [
                {'metadata': {'name': name, **({'namespace': ns} if ns else {})}}
                for (k, ns, name) in self.objects
                if k == kind
            ]
            stdout = json.dumps({'items': items})
        elif verb == 'delete':
            kind, name = command[1], command[2]
            namespace = command[command.index('-n') + 1] if '-n' in command else None
            self.objects.pop((kind, namespace, name), None)
        else:
            raise AssertionError(f'unexpected kubectl command {command}')
        return subprocess.CompletedProcess(args, 0, stdout=stdout, stderr='')

    def names(self, kind):
        return sorted((ns, name) if ns else name for (k, ns, name) in self.objects if k == kind)

    def bound_group(self, kind, name, namespace=None):
        return self.objects[(kind, namespace, name)]['subjects'][0]['name']


class FakeEks:
    def __init__(self):
        self.entries = {}  # principalArn -> {'type', 'kubernetesGroups', 'policies'}
        self.cluster_exists = True

    def describe_cluster(self, name):
        if not self.cluster_exists:
            raise client_error('ResourceNotFoundException', 'DescribeCluster')
        return {'cluster': {'arn': f'arn:aws:eks:us-west-2:{ACCOUNT}:cluster/{name}', 'endpoint': 'https://x',
                            'certificateAuthority': {'data': 'Y2E='}}}

    def list_access_entries(self, clusterName, nextToken=None):
        return {'accessEntries': list(self.entries)}

    def describe_access_entry(self, clusterName, principalArn):
        entry = self.entries[principalArn]
        return {'accessEntry': {'principalArn': principalArn, 'type': entry['type'],
                                'kubernetesGroups': list(entry['kubernetesGroups'])}}

    def list_associated_access_policies(self, clusterName, principalArn):
        return {'associatedAccessPolicies': [{'policyArn': p} for p in self.entries[principalArn]['policies']]}

    def create_access_entry(self, clusterName, principalArn, kubernetesGroups):
        if principalArn in self.entries:
            raise client_error('ResourceInUseException', 'CreateAccessEntry')
        self.entries[principalArn] = {'type': 'STANDARD', 'kubernetesGroups': list(kubernetesGroups), 'policies': []}

    def update_access_entry(self, clusterName, principalArn, kubernetesGroups):
        self.entries[principalArn]['kubernetesGroups'] = list(kubernetesGroups)

    def delete_access_entry(self, clusterName, principalArn):
        del self.entries[principalArn]

    def groups(self, principal_arn):
        return sorted(self.entries[principal_arn]['kubernetesGroups'])


class FakeIam:
    def __init__(self, roles):
        self.roles = roles  # name -> arn
        self.inline_policies = {}  # role name -> set of policy names
        self.denied_roles = set()  # roles CloudFormation already dropped from the Lambda's permissions
        self.get_role_errors = {}  # role name -> error code, e.g. AccessDenied or Throttling

    def put_role_policy(self, RoleName, PolicyName, PolicyDocument):
        json.loads(PolicyDocument)
        self.inline_policies.setdefault(RoleName, set()).add(PolicyName)

    def get_role(self, RoleName):
        if RoleName in self.get_role_errors:
            raise client_error(self.get_role_errors[RoleName], 'GetRole')
        if RoleName not in self.roles:
            raise client_error('NoSuchEntity', 'GetRole')
        return {'Role': {'Arn': self.roles[RoleName]}}

    def delete_role_policy(self, RoleName, PolicyName):
        if RoleName in self.denied_roles:
            raise client_error('AccessDenied', 'DeleteRolePolicy')
        if PolicyName not in self.inline_policies.get(RoleName, set()):
            raise client_error('NoSuchEntity', 'DeleteRolePolicy')
        self.inline_policies[RoleName].remove(PolicyName)


class DataScientistSetupTest(unittest.TestCase):
    def setUp(self):
        self.k8s = FakeKubernetes()
        self.eks = FakeEks()
        self.iam = FakeIam({name: role_arn(name) for name in ('ds-a', 'ds-b', 'studio')})
        self.responses = []

        clients = {'eks': self.eks, 'iam': self.iam}
        for target, kwargs in (
            (lambda_function.boto3, {'attribute': 'client', 'side_effect': lambda service, **_: clients[service]}),
            (lambda_function.subprocess, {'attribute': 'run', 'side_effect': self.k8s.run}),
            (lambda_function.cfnresponse, {'attribute': 'send', 'side_effect': self.capture}),
            (lambda_function, {'attribute': 'setup_kubeconfig', 'return_value': None}),
        ):
            patcher = patch.object(target, kwargs.pop('attribute'), **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)
        env = patch.dict(os.environ, ENV, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def capture(self, event, context, status, data, physicalResourceId=None, reason=None):
        self.responses.append({'status': status, 'data': data, 'physical_id': physicalResourceId, 'reason': reason})

    def send(self, request_type, props=None, old_props=None, physical_id=PHYSICAL_ID, env_props=None):
        """Sends a custom resource event. The Lambda environment is set from env_props, or from props as
        CloudFormation does; pass a different env_props to model a forged event."""
        event = {'RequestType': request_type, 'ResponseURL': 'https://cfn', 'StackId': 's', 'RequestId': 'r',
                 'LogicalResourceId': 'DataScientistSetupCustomResource'}
        if props is not None:
            event['ResourceProperties'] = props
        if old_props is not None:
            event['OldResourceProperties'] = old_props
        if request_type != 'Create':
            event['PhysicalResourceId'] = physical_id
        with patch.dict(os.environ, environment(env_props if env_props is not None else (props or {}))):
            lambda_function.lambda_handler(event, MagicMock(log_stream_name='changing-log-stream'))
        return self.responses[-1]

    # --- Create -------------------------------------------------------------------------------------------------

    def test_create_grants_access_entry_and_rbac_per_namespace(self):
        response = self.send('Create', properties(r1=('ds-a', 'old,keep')))

        self.assertEqual(response['status'], 'SUCCESS')
        self.assertEqual(response['data']['Status'], 'SUCCESS')
        self.assertEqual(response['physical_id'], PHYSICAL_ID)
        self.assertEqual(self.eks.groups(role_arn('ds-a')), ns_groups(1))
        self.assertEqual(self.k8s.names('role'), [('keep', 'hyperpod-data-scientist-namespace-role-1'),
                                                  ('old', 'hyperpod-data-scientist-namespace-role-1')])
        self.assertEqual(self.k8s.names('clusterrolebinding'), ['hyperpod-data-scientist-cluster-role-binding-1'])
        self.assertEqual(self.k8s.namespaces, {'old', 'keep'})

    def test_create_numbers_objects_by_parameter_slot(self):
        self.send('Create', properties(r3=('ds-b', 'team'), domain=('studio', 'studio-ns')))

        self.assertEqual(self.eks.groups(role_arn('ds-b')), ns_groups(3))
        self.assertEqual(self.eks.groups(role_arn('studio')), ns_groups(11))
        self.assertEqual(self.k8s.bound_group('rolebinding', 'hyperpod-data-scientist-namespace-role-binding-11',
                                              'studio-ns'), 'hyperpod-data-scientist-namespace-level-11')

    def test_create_failure_still_reports_success_so_the_cluster_does_not_roll_back(self):
        response = self.send('Create', properties(r1=('missing-role', 'team')))

        self.assertEqual(response['status'], 'SUCCESS')
        self.assertEqual(response['data']['Status'], 'FAILED')
        self.assertIn('missing-role', response['data']['Reason'])

    def test_create_without_roles_is_a_no_op(self):
        response = self.send('Create', properties())

        self.assertEqual(response['status'], 'SUCCESS')
        self.assertEqual(self.k8s.objects, {})
        self.assertEqual(self.eks.entries, {})

    # --- Update: revocation -------------------------------------------------------------------------------------

    def test_update_removing_a_namespace_revokes_only_that_namespace(self):
        """The researcher's proof: scope changed from 'old,keep' to 'keep'."""
        old = properties(r1=('ds-a', 'old,keep'))
        self.send('Create', old)

        response = self.send('Update', properties(r1=('ds-a', 'keep')), old)

        self.assertEqual(response['status'], 'SUCCESS')
        self.assertEqual(response['physical_id'], PHYSICAL_ID)
        self.assertEqual(self.k8s.names('role'), [('keep', 'hyperpod-data-scientist-namespace-role-1')])
        self.assertEqual(self.k8s.names('rolebinding'), [('keep', 'hyperpod-data-scientist-namespace-role-binding-1')])
        self.assertEqual(self.eks.groups(role_arn('ds-a')), ns_groups(1))
        self.assertIn('old', self.k8s.namespaces, 'namespaces must never be deleted')

    def test_update_removing_a_role_revokes_its_access_entry_and_all_rbac(self):
        old = properties(r1=('ds-a', 'a'), r2=('ds-b', 'b'))
        self.send('Create', old)

        self.send('Update', properties(r1=('ds-a', 'a')), old)

        self.assertNotIn(role_arn('ds-b'), self.eks.entries)
        self.assertEqual(self.k8s.names('role'), [('a', 'hyperpod-data-scientist-namespace-role-1')])
        self.assertEqual(self.k8s.names('clusterrole'), ['hyperpod-data-scientist-cluster-role-1'])
        self.assertEqual(self.k8s.names('clusterrolebinding'), ['hyperpod-data-scientist-cluster-role-binding-1'])

    def test_update_removing_slot_1_does_not_move_slot_2(self):
        old = properties(r1=('ds-a', 'a'), r2=('ds-b', 'b'))
        self.send('Create', old)

        self.send('Update', properties(r2=('ds-b', 'b')), old)

        self.assertNotIn(role_arn('ds-a'), self.eks.entries)
        self.assertEqual(self.eks.groups(role_arn('ds-b')), ns_groups(2))
        self.assertEqual(self.k8s.names('role'), [('b', 'hyperpod-data-scientist-namespace-role-2')])

    def test_update_replacing_the_role_in_a_slot_moves_access_to_the_new_role(self):
        old = properties(r1=('ds-a', 'a'))
        self.send('Create', old)

        self.send('Update', properties(r1=('ds-b', 'a')), old)

        self.assertNotIn(role_arn('ds-a'), self.eks.entries)
        self.assertEqual(self.eks.groups(role_arn('ds-b')), ns_groups(1))

    def test_update_removing_every_role_revokes_everything(self):
        old = properties(r1=('ds-a', 'a'), domain=('studio', 's'))
        self.send('Create', old)

        self.send('Update', properties(), old)

        self.assertEqual(self.k8s.objects, {})
        self.assertEqual(self.eks.entries, {})

    def test_update_adding_a_namespace_grants_it(self):
        old = properties(r1=('ds-a', 'a'))
        self.send('Create', old)

        self.send('Update', properties(r1=('ds-a', 'a,b')), old)

        self.assertEqual(self.k8s.names('role'), [('a', 'hyperpod-data-scientist-namespace-role-1'),
                                                  ('b', 'hyperpod-data-scientist-namespace-role-1')])

    # --- Update: failures ---------------------------------------------------------------------------------------

    def test_update_reports_failed_when_a_revocation_fails(self):
        old = properties(r1=('ds-a', 'old,keep'))
        self.send('Create', old)
        self.k8s.fail_on = 'delete role'

        response = self.send('Update', properties(r1=('ds-a', 'keep')), old)

        self.assertEqual(response['status'], 'FAILED')
        self.assertIn('injected failure', response['reason'])

    def test_update_with_an_unresolvable_role_fails_without_revoking_anything(self):
        old = properties(r1=('ds-a', 'a'), r2=('ds-b', 'b'))
        self.send('Create', old)
        self.iam.get_role_errors['ds-a'] = 'AccessDenied'  # a transient or permission error, not a deleted role
        before = (dict(self.k8s.objects), {k: dict(v) for k, v in self.eks.entries.items()})

        response = self.send('Update', properties(r1=('ds-a', 'a')), old)

        self.assertEqual(response['status'], 'FAILED')
        self.assertEqual((self.k8s.objects, self.eks.entries), before)

    def test_update_with_a_role_deleted_in_iam_revokes_it_and_keeps_the_others(self):
        old = properties(r1=('ds-a', 'a'), r2=('ds-b', 'b'))
        self.send('Create', old)
        del self.iam.roles['ds-a']  # deleted in IAM but still named in DataScientistRole1

        response = self.send('Update', properties(r1=('ds-a', 'a'), r2=('ds-b', 'b,c')), old)

        self.assertEqual(response['status'], 'SUCCESS')
        self.assertNotIn(role_arn('ds-a'), self.eks.entries)
        self.assertEqual(self.eks.groups(role_arn('ds-b')), ns_groups(2))
        self.assertEqual(self.k8s.names('role'), [('b', 'hyperpod-data-scientist-namespace-role-2'),
                                                  ('c', 'hyperpod-data-scientist-namespace-role-2')])

    def test_update_skips_an_invalid_namespace_and_applies_the_rest(self):
        old = properties(r1=('ds-a', 'a'))
        self.send('Create', old)

        response = self.send('Update', properties(r1=('ds-a', 'a,Bad_Name,b')), old)

        self.assertEqual(response['status'], 'SUCCESS')
        self.assertEqual(self.k8s.names('role'), [('a', 'hyperpod-data-scientist-namespace-role-1'),
                                                  ('b', 'hyperpod-data-scientist-namespace-role-1')])

    def test_create_with_an_invalid_namespace_still_sets_up_the_other_roles(self):
        response = self.send('Create', properties(r1=('ds-a', 'Bad_Name'), r2=('ds-b', 'b')))

        self.assertEqual(response['data']['Status'], 'SUCCESS')
        self.assertEqual(self.k8s.names('role'), [('b', 'hyperpod-data-scientist-namespace-role-2')])
        self.assertEqual(self.eks.groups(role_arn('ds-b')), ns_groups(2))

    # --- Forged events ----------------------------------------------------------------------------------------

    def test_event_properties_cannot_change_what_is_granted(self):
        """A direct invoke with its own properties must not bind a configured role to another namespace."""
        configured = properties(r1=('ds-a', 'a'))
        self.send('Create', configured)

        forged = properties(r1=('ds-a', 'kube-system'), r2=('ds-b', 'kube-system'))
        self.send('Update', forged, configured, env_props=configured)

        self.assertEqual(self.k8s.names('role'), [('a', 'hyperpod-data-scientist-namespace-role-1')])
        self.assertNotIn(role_arn('ds-b'), self.eks.entries)

    def test_update_keeps_the_existing_physical_id(self):
        old = properties(r1=('ds-a', 'a'))

        response = self.send('Update', properties(r1=('ds-a', 'b')), old, physical_id='2025/10/13/[$LATEST]abc')

        self.assertEqual(response['physical_id'], '2025/10/13/[$LATEST]abc')

    # --- Pre-existing access entries ----------------------------------------------------------------------------

    def test_customer_access_entry_keeps_its_own_groups_and_policies(self):
        self.eks.entries[role_arn('ds-a')] = {'type': 'STANDARD', 'kubernetesGroups': ['team-admins'],
                                              'policies': []}
        old = properties(r1=('ds-a', 'a'))
        self.send('Create', old)
        self.assertEqual(self.eks.groups(role_arn('ds-a')), sorted(['team-admins'] + ns_groups(1)))

        self.send('Delete', old)

        self.assertEqual(self.eks.groups(role_arn('ds-a')), ['team-admins'])

    def test_access_entry_with_an_access_policy_is_not_deleted(self):
        self.eks.entries[role_arn('ds-a')] = {'type': 'STANDARD', 'kubernetesGroups': [],
                                              'policies': ['AmazonEKSViewPolicy']}
        old = properties(r1=('ds-a', 'a'))
        self.send('Create', old)

        self.send('Update', properties(), old)

        self.assertEqual(self.eks.groups(role_arn('ds-a')), [])

    def test_non_standard_access_entries_are_left_alone(self):
        node_role = role_arn('node-role')
        self.eks.entries[node_role] = {'type': 'EC2_LINUX', 'kubernetesGroups': ['system:nodes'], 'policies': []}

        self.send('Create', properties(r1=('ds-a', 'a')))
        self.send('Delete', properties(r1=('ds-a', 'a')))

        self.assertEqual(self.eks.groups(node_role), ['system:nodes'])

    def test_role_with_a_path_matches_an_entry_stored_without_it(self):
        self.iam.roles['ds-a'] = role_arn('ds-a', path='/service-role/')
        self.eks.entries[role_arn('ds-a')] = {'type': 'STANDARD', 'kubernetesGroups': ns_groups(1), 'policies': []}

        response = self.send('Update', properties(r1=('ds-a', 'a')), properties())

        self.assertEqual(response['status'], 'SUCCESS')
        self.assertEqual(list(self.eks.entries), [role_arn('ds-a')])

    # --- Delete -------------------------------------------------------------------------------------------------

    def test_delete_removes_rbac_and_access_entries_but_not_namespaces(self):
        props = properties(r1=('ds-a', 'a,b'), domain=('studio', 's'))
        self.send('Create', props)

        response = self.send('Delete', props)

        self.assertEqual(response['status'], 'SUCCESS')
        self.assertEqual(self.k8s.objects, {})
        self.assertEqual(self.eks.entries, {})
        self.assertEqual(self.k8s.namespaces, {'a', 'b', 's'})

    def test_delete_reports_failed_when_a_revocation_fails(self):
        props = properties(r1=('ds-a', 'a'))
        self.send('Create', props)
        self.k8s.fail_on = 'delete clusterrole'

        response = self.send('Delete', props)

        self.assertEqual(response['status'], 'FAILED')

    def test_delete_succeeds_when_the_cluster_is_already_gone(self):
        self.eks.cluster_exists = False

        response = self.send('Delete', properties(r1=('ds-a', 'a')))

        self.assertEqual(response['status'], 'SUCCESS')

    # --- HyperPod UI policy -----------------------------------------------------------------------------------

    def test_create_puts_the_ui_policy_on_every_configured_role(self):
        self.send('Create', properties(r1=('ds-a', 'a'), domain=('studio', 's')))

        self.assertEqual(self.iam.inline_policies, {'ds-a': {UI_POLICY}, 'studio': {UI_POLICY}})

    def test_update_removes_the_ui_policy_from_a_removed_role_when_still_permitted(self):
        old = properties(r1=('ds-a', 'a'), r2=('ds-b', 'b'))
        self.send('Create', old)

        self.send('Update', properties(r1=('ds-a', 'a')), old)

        self.assertEqual(self.iam.inline_policies['ds-a'], {UI_POLICY})
        self.assertEqual(self.iam.inline_policies['ds-b'], set())

    def test_update_still_succeeds_when_the_removed_role_is_no_longer_permitted(self):
        """CloudFormation drops a removed role from the Lambda's IAM permissions before invoking it."""
        old = properties(r1=('ds-a', 'a'), r2=('ds-b', 'b'))
        self.send('Create', old)
        self.iam.denied_roles.add('ds-b')

        response = self.send('Update', properties(r1=('ds-a', 'a')), old)

        self.assertEqual(response['status'], 'SUCCESS')
        self.assertEqual(self.iam.inline_policies['ds-b'], {UI_POLICY}, 'known limitation: the policy stays')
        self.assertNotIn(role_arn('ds-b'), self.eks.entries, 'but Kubernetes access is revoked')

    def test_update_moving_a_role_between_slots_keeps_its_ui_policy(self):
        old = properties(r1=('ds-a', 'a'))
        self.send('Create', old)

        self.send('Update', properties(r2=('ds-a', 'a')), old)

        self.assertEqual(self.iam.inline_policies['ds-a'], {UI_POLICY})

    def test_delete_removes_the_ui_policy_but_not_other_inline_policies(self):
        props = properties(r1=('ds-a', 'a'))
        self.iam.inline_policies = {'ds-a': {'customer-policy'}}
        self.send('Create', props)

        self.send('Delete', props)

        self.assertEqual(self.iam.inline_policies['ds-a'], {'customer-policy'})

    def test_delete_removes_the_ui_policy_even_when_the_cluster_is_gone(self):
        props = properties(r1=('ds-a', 'a'))
        self.send('Create', props)
        self.eks.cluster_exists = False

        response = self.send('Delete', props)

        self.assertEqual(response['status'], 'SUCCESS')
        self.assertEqual(self.iam.inline_policies['ds-a'], set())

    def test_failing_to_put_the_ui_policy_fails_the_update(self):
        self.iam.put_role_policy = MagicMock(side_effect=client_error('AccessDenied', 'PutRolePolicy'))

        response = self.send('Update', properties(r1=('ds-a', 'a')), properties())

        self.assertEqual(response['status'], 'FAILED')

    # --- Stacks created by the previous version -----------------------------------------------------------------

    def legacy_state(self):
        """What the previous Lambda left after Create with role ds-a ('old,keep') and domain role studio ('s'):
        objects numbered by list position, so the domain role used index 2."""
        for slot, namespaces in ((1, ['old', 'keep']), (2, ['s'])):
            lambda_function.apply_rbac(slot, namespaces)
        self.eks.entries[role_arn('ds-a')] = {'type': 'STANDARD', 'kubernetesGroups': ns_groups(1), 'policies': []}
        self.eks.entries[role_arn('studio')] = {'type': 'STANDARD', 'kubernetesGroups': ns_groups(2),
                                                'policies': []}

    def test_first_update_after_upgrade_revokes_access_removed_earlier_and_renumbers_the_domain_role(self):
        self.legacy_state()
        # Old templates sent no mapping properties; the admin had already removed 'old' with a stack update.
        legacy_props = {'ServiceToken': 'arn:aws:lambda:us-west-2:123456789012:function:ds-setup'}

        response = self.send('Update', properties(r1=('ds-a', 'keep'), domain=('studio', 's')), legacy_props,
                             physical_id='2025/10/13/[$LATEST]abc')

        self.assertEqual(response['status'], 'SUCCESS')
        self.assertEqual(self.k8s.names('role'), [('keep', 'hyperpod-data-scientist-namespace-role-1'),
                                                  ('s', 'hyperpod-data-scientist-namespace-role-11')])
        self.assertEqual(self.k8s.names('clusterrole'), ['hyperpod-data-scientist-cluster-role-1',
                                                         'hyperpod-data-scientist-cluster-role-11'])
        self.assertEqual(self.eks.groups(role_arn('studio')), ns_groups(11))

    def test_desired_mappings_come_from_the_environment(self):
        with patch.dict(os.environ, {'DATA_SCIENTIST_ROLE_1': 'ds-a', 'DATA_SCIENTIST_ROLE_1_NAMESPACES': 'a',
                                     'DOMAIN_USER_PROFILE_ROLE': 'studio'}):
            mappings = lambda_function.desired_mappings()

        self.assertEqual(mappings, {1: {'roleName': 'ds-a', 'namespaces': ['a']},
                                    11: {'roleName': 'studio', 'namespaces': ['default']}})


class ParseNamespacesTest(unittest.TestCase):
    def test_strips_drops_empty_and_duplicates(self):
        self.assertEqual(lambda_function.parse_namespaces(' a, ,b,a,'), ['a', 'b'])

    def test_defaults_to_default_namespace(self):
        self.assertEqual(lambda_function.parse_namespaces(''), ['default'])

    def test_skips_names_kubernetes_would_reject(self):
        for bad in ('UPPER', 'under_score', '-leading', 'x' * 64, 'a\nkind: ClusterRole'):
            self.assertEqual(lambda_function.parse_namespaces(f'good,{bad}'), ['good'])

    def test_only_invalid_names_grant_no_namespace_rather_than_default(self):
        self.assertEqual(lambda_function.parse_namespaces('Bad_Name'), [])


if __name__ == '__main__':
    unittest.main()
