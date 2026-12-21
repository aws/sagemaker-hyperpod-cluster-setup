"""
CloudFormation custom resource that grants data scientist IAM roles access to HyperPod EKS namespaces.

For each configured role it maintains:
  * the HyperPod UI inline IAM policy HyperPodDataScientistUI-<cluster>,
  * an EKS access entry that maps the role to this setup's Kubernetes groups, and
  * a ClusterRole/ClusterRoleBinding plus a Role/RoleBinding in each configured namespace.

Create, Update and Delete all reconcile the cluster to the desired state: missing access is granted, and access
that is no longer configured (a removed namespace, a removed or replaced role, or everything on Delete) is revoked.
The UI policy is put by this function, not by the template, so the stack's deployer needs no IAM permissions on the
data scientist roles. The function's IAM permissions only cover configured roles, and CloudFormation drops a removed
role from them before invoking it, so a role removed by an Update keeps the UI policy (removal is attempted and a
failure is logged). It still loses its access entry and RBAC, so it can no longer reach Kubernetes. On Delete the
policy is removed from every configured role.

The desired roles and namespaces are always read from this function's environment, which the template sets from
the stack parameters. CloudFormation updates the function, and so its environment, before it sends the custom
resource an Update, both forward and on rollback, so the environment matches every genuine event. The same values are
also custom resource properties, but only so that a change sends an Update: the event's mapping is never trusted,
because this function is a cluster admin and a forged event could otherwise bind a role to any namespace.

Kubernetes objects and groups are numbered by parameter slot: DataScientistRole1-10 use 1-10 and the domain user
profile role uses 11. Objects from older versions, which numbered by list position, are found by name and revoked
when they no longer match the desired state.
"""
import json
import os
import re
import subprocess

import boto3
import cfnresponse
import yaml
from botocore.exceptions import ClientError

# Environment variables
CLUSTER_NAME = 'CLUSTER_NAME'
REGION = 'REGION'
ACCOUNT_ID = 'ACCOUNT_ID'
HYPERPOD_CLUSTER_ARN = 'HYPERPOD_CLUSTER_ARN'
EKS_CLUSTER_ARN = 'EKS_CLUSTER_ARN'

UI_POLICY_PREFIX = 'HyperPodDataScientistUI'

NUM_DATA_SCIENTIST_SLOTS = 10
DOMAIN_ROLE_SLOT = NUM_DATA_SCIENTIST_SLOTS + 1
DEFAULT_NAMESPACE = 'default'

NAMESPACE_GROUP_PREFIX = 'hyperpod-data-scientist-namespace-level'
CLUSTER_GROUP_PREFIX = 'hyperpod-data-scientist-cluster-level'
NAMESPACE_ROLE_PREFIX = 'hyperpod-data-scientist-namespace-role'
NAMESPACE_ROLE_BINDING_PREFIX = 'hyperpod-data-scientist-namespace-role-binding'
CLUSTER_ROLE_PREFIX = 'hyperpod-data-scientist-cluster-role'
CLUSTER_ROLE_BINDING_PREFIX = 'hyperpod-data-scientist-cluster-role-binding'

# Kubernetes groups this setup owns inside an access entry. Any other group on the entry belongs to the customer.
MANAGED_GROUP_PATTERN = re.compile(r'hyperpod-data-scientist-(?:namespace|cluster)-level-\d+')
# RFC 1123 label, the format Kubernetes requires for namespace names.
NAMESPACE_NAME_PATTERN = re.compile(r'[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?')


class ReconcileError(Exception):
    """Raised when the cluster could not be brought to the desired state."""


# ---------------------------------------------------------------------------------------------------------------
# Desired state
# ---------------------------------------------------------------------------------------------------------------

def slot_parameter_keys(slot):
    """Returns the (role, namespaces) CloudFormation parameter names for a slot."""
    if slot == DOMAIN_ROLE_SLOT:
        return 'DomainUserProfileRole', 'DomainUserProfileRoleNamespaces'
    return f'DataScientistRole{slot}', f'DataScientistRole{slot}Namespaces'


def slot_environment_keys(slot):
    """Returns the (role, namespaces) Lambda environment variable names for a slot."""
    if slot == DOMAIN_ROLE_SLOT:
        return 'DOMAIN_USER_PROFILE_ROLE', 'DOMAIN_USER_PROFILE_ROLE_NAMESPACES'
    return f'DATA_SCIENTIST_ROLE_{slot}', f'DATA_SCIENTIST_ROLE_{slot}_NAMESPACES'


def parse_namespaces(value):
    """
    Splits a comma-separated namespace list. An empty value means the 'default' namespace.

    Names Kubernetes would reject are skipped with a warning instead of failing: no access could ever be granted
    there, and failing would skip every other role on Create, or roll back an Update. They are never inserted into
    the RBAC manifests.
    """
    if not (value or '').strip(' ,'):
        return [DEFAULT_NAMESPACE]
    namespaces = []
    for raw in value.split(','):
        namespace = raw.strip()
        if not namespace or namespace in namespaces:
            continue
        if not NAMESPACE_NAME_PATTERN.fullmatch(namespace):
            print(f"Warning: skipping invalid Kubernetes namespace name {namespace!r}")
            continue
        namespaces.append(namespace)
    return namespaces


def desired_mappings():
    """Returns {slot: {'roleName': str, 'namespaces': [str]}} for every configured slot, from the environment."""
    mappings = {}
    for slot in range(1, DOMAIN_ROLE_SLOT + 1):
        role_key, namespaces_key = slot_environment_keys(slot)
        role_name = os.environ.get(role_key, '').strip()
        if role_name:
            mappings[slot] = {'roleName': role_name, 'namespaces': parse_namespaces(os.environ.get(namespaces_key, ''))}
    return mappings


def previous_role_names(properties):
    """
    Role names in an Update's OldResourceProperties; empty for stacks created before they were properties. Only used
    to remove the UI policy from roles that were dropped, which the function's IAM permissions limit to configured
    roles, so a forged value cannot reach any other role.
    """
    properties = properties or {}
    names = [str(properties.get(slot_parameter_keys(slot)[0], '')).strip() for slot in range(1, DOMAIN_ROLE_SLOT + 1)]
    return [name for name in names if name]


def kubernetes_groups_for_slot(slot):
    return [f'{NAMESPACE_GROUP_PREFIX}-{slot}', f'{CLUSTER_GROUP_PREFIX}-{slot}']


def resolve_role_arn(role_name):
    """
    Returns the role's ARN, or None when the role no longer exists in IAM. A deleted role cannot use its access entry
    (EKS ties it to the role's unique ID), so it is treated as not configured and its access is revoked. Any other
    error (throttling, AccessDenied) is raised.
    """
    try:
        return boto3.client('iam').get_role(RoleName=role_name)['Role']['Arn']
    except ClientError as e:
        if e.response['Error']['Code'] == 'NoSuchEntity':
            print(f"Warning: IAM role {role_name!r} does not exist; treating it as not configured")
            return None
        raise


def role_identity(principal_arn):
    """
    Key used to compare IAM role principals. Access entries may store a role ARN without its path, so roles are
    matched on account and role name; other principal types are matched on the full ARN.
    """
    match = re.fullmatch(r'arn:[^:]+:iam::(\d+):role/(?:.*/)?([^/]+)', principal_arn or '')
    if match:
        return f'role:{match.group(1)}:{match.group(2).lower()}'
    return principal_arn


# ---------------------------------------------------------------------------------------------------------------
# Kubernetes
# ---------------------------------------------------------------------------------------------------------------

def setup_kubeconfig(cluster_name, region):
    """Writes a kubeconfig for the cluster to /tmp and points KUBECONFIG at it."""
    eks = boto3.client('eks', region_name=region)
    cluster = eks.describe_cluster(name=cluster_name)['cluster']
    cluster_arn = cluster['arn']

    kubeconfig = {
        'apiVersion': 'v1',
        'kind': 'Config',
        'clusters': [{
            'cluster': {
                'server': cluster['endpoint'],
                'certificate-authority-data': cluster['certificateAuthority']['data']
            },
            'name': cluster_name
        }],
        'contexts': [{
            'context': {
                'cluster': cluster_name,
                'user': cluster_name
            },
            'name': cluster_arn
        }],
        # rig script get region from current-context value, expected to be cluster arn
        'current-context': cluster_arn,
        'preferences': {},
        'users': [{
            'name': cluster_name,
            'user': {
                'exec': {
                    'apiVersion': 'client.authentication.k8s.io/v1beta1',
                    'command': 'aws-iam-authenticator',
                    'args': ['token', '-i', cluster_name]
                }
            }
        }]
    }

    kubeconfig_dir = '/tmp/.kube'
    os.makedirs(kubeconfig_dir, exist_ok=True)
    kubeconfig_path = os.path.join(kubeconfig_dir, 'config')
    with open(kubeconfig_path, 'w') as f:
        yaml.dump(kubeconfig, f, default_flow_style=False)
    os.chmod(kubeconfig_path, 0o600)
    os.environ['KUBECONFIG'] = kubeconfig_path


def kubectl(*args, input_text=None):
    """Runs kubectl and returns stdout. Raises ReconcileError with kubectl's stderr on failure."""
    try:
        result = subprocess.run(
            ['kubectl', *args],
            input=input_text,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    except subprocess.CalledProcessError as e:
        raise ReconcileError(f"kubectl {' '.join(args)} failed: {e.stderr}") from e
    return result.stdout


def ensure_namespace(namespace):
    try:
        kubectl('create', 'namespace', namespace)
        print(f"Created namespace: {namespace}")
    except ReconcileError as e:
        if 'AlreadyExists' not in str(e):
            raise


def list_managed_objects(kind, name_prefix, namespaced):
    """Returns [(namespace, name, slot)] for objects of `kind` named '<name_prefix>-<slot>'."""
    pattern = re.compile(rf'{re.escape(name_prefix)}-(\d+)')
    args = ['get', kind, '-o', 'json']
    if namespaced:
        args.insert(2, '--all-namespaces')
    items = json.loads(kubectl(*args) or '{}').get('items') or []

    objects = []
    for item in items:
        metadata = item.get('metadata') or {}
        match = pattern.fullmatch(metadata.get('name', ''))
        if match:
            objects.append((metadata.get('namespace'), metadata['name'], int(match.group(1))))
    return objects


def delete_object(kind, name, namespace=None):
    args = ['delete', kind, name, '--ignore-not-found']
    if namespace:
        args += ['-n', namespace]
    kubectl(*args)
    print(f"Deleted {kind} {namespace + '/' if namespace else ''}{name}")


def yield_cluster_rbac_yaml(cluster_group: str, group_index: int) -> str:
    return f"""
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: {CLUSTER_ROLE_PREFIX}-{group_index}
rules:
- apiGroups: [""]
  resources: ["pods"]
  verbs: ["get", "list"]
- apiGroups: [""]
  resources: ["nodes"]
  verbs: ["get", "list"]
- apiGroups: [""]
  resources: ["namespaces"]
  verbs: ["get", "list"]
- apiGroups: [""]
  resources: ["events"]
  verbs: ["get", "list"]
- apiGroups: ["apiextensions.k8s.io"]
  resources: ["customresourcedefinitions"]
  verbs: ["get"]
- apiGroups: ["authorization.k8s.io"]
  resources: ["selfsubjectaccessreviews"]
  verbs: ["create"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata:
  name: {CLUSTER_ROLE_BINDING_PREFIX}-{group_index}
subjects:
- kind: Group
  name: {cluster_group}
  apiGroup: rbac.authorization.k8s.io
roleRef:
  kind: ClusterRole
  name: {CLUSTER_ROLE_PREFIX}-{group_index}
  apiGroup: rbac.authorization.k8s.io
"""


def yield_namespace_rbac_yaml(
    namespace: str,
    namespace_group: str,
    group_index: int,
) -> str:
    return f"""
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  namespace: {namespace}
  name: {NAMESPACE_ROLE_PREFIX}-{group_index}
rules:
- apiGroups: [""]
  resources: ["pods"]
  verbs: ["create", "get"]
- apiGroups: [""]
  resources: ["nodes"]
  verbs: ["get", "list"]
- apiGroups: [""]
  resources: ["pods/log"]
  verbs: ["get", "list"]
- apiGroups: [""]
  resources: ["pods/exec"]
  verbs: ["get", "create"]
- apiGroups: ["kubeflow.org"]
  resources: ["pytorchjobs", "pytorchjobs/status"]
  verbs: ["get", "list", "create", "delete", "update", "describe"]
- apiGroups: [""]
  resources: ["configmaps"]
  verbs: ["create", "update", "get", "list", "delete"]
- apiGroups: [""]
  resources: ["secrets"]
  verbs: ["create", "get", "list", "delete"]
- apiGroups: ["inference.sagemaker.aws.amazon.com"]
  resources: ["inferenceendpointconfigs", "jumpstartmodels"]
  verbs: ["get", "list", "create", "delete", "update", "describe"]
- apiGroups: ["inference.sagemaker.aws.amazon.com"]
  resources: ["sagemakerendpointregistrations"]
  verbs: ["get", "list", "describe"]
- apiGroups: ["autoscaling"]
  resources: ["horizontalpodautoscalers"]
  verbs: ["get", "list", "watch", "create", "update", "patch", "delete"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  namespace: {namespace}
  name: {NAMESPACE_ROLE_BINDING_PREFIX}-{group_index}
subjects:
- kind: Group
  name: {namespace_group}
  apiGroup: rbac.authorization.k8s.io
roleRef:
  kind: Role
  name: {NAMESPACE_ROLE_PREFIX}-{group_index}
  apiGroup: rbac.authorization.k8s.io
"""


def apply_rbac(slot, namespaces):
    """Creates the slot's ClusterRole/Binding and a Role/RoleBinding in each namespace. Namespaces are created if
    missing; they are never deleted, since they may hold customer workloads."""
    namespace_group, cluster_group = kubernetes_groups_for_slot(slot)
    kubectl('apply', '-f', '-', input_text=yield_cluster_rbac_yaml(cluster_group, slot))
    for namespace in namespaces:
        ensure_namespace(namespace)
        kubectl('apply', '-f', '-', input_text=yield_namespace_rbac_yaml(namespace, namespace_group, slot))
    print(f"Applied RBAC for slot {slot} in namespaces {namespaces}")


def remove_stale_rbac(desired):
    """Deletes every RBAC object this setup owns that is not part of the desired state."""
    wanted_namespaced = {(namespace, slot) for slot, m in desired.items() for namespace in m['namespaces']}
    wanted_slots = set(desired)

    for kind, prefix in (('role', NAMESPACE_ROLE_PREFIX), ('rolebinding', NAMESPACE_ROLE_BINDING_PREFIX)):
        for namespace, name, slot in list_managed_objects(kind, prefix, namespaced=True):
            if (namespace, slot) not in wanted_namespaced:
                delete_object(kind, name, namespace)

    for kind, prefix in (('clusterrole', CLUSTER_ROLE_PREFIX), ('clusterrolebinding', CLUSTER_ROLE_BINDING_PREFIX)):
        for _, name, slot in list_managed_objects(kind, prefix, namespaced=False):
            if slot not in wanted_slots:
                delete_object(kind, name)


# ---------------------------------------------------------------------------------------------------------------
# EKS access entries
# ---------------------------------------------------------------------------------------------------------------

def list_access_entry_principals(eks, cluster_name):
    principals, token = [], None
    while True:
        kwargs = {'clusterName': cluster_name}
        if token:
            kwargs['nextToken'] = token
        response = eks.list_access_entries(**kwargs)
        principals.extend(response.get('accessEntries', []))
        token = response.get('nextToken')
        if not token:
            return principals


def reconcile_access_entries(eks, cluster_name, desired_groups):
    """
    Brings the setup's Kubernetes groups on every access entry in the cluster to the desired state.

    desired_groups maps role_identity(principal) -> {'arn': role ARN, 'groups': set of groups}. Groups this setup
    does not own are always kept. An entry is deleted only when it ends up with no groups and no associated access
    policies; otherwise only its groups are updated, so access entries the customer created are preserved.
    """
    seen = set()
    for principal_arn in list_access_entry_principals(eks, cluster_name):
        identity = role_identity(principal_arn)
        entry = eks.describe_access_entry(clusterName=cluster_name, principalArn=principal_arn)['accessEntry']
        current = entry.get('kubernetesGroups') or []
        wanted = desired_groups.get(identity, {}).get('groups', set())
        if identity in desired_groups:
            seen.add(identity)

        if entry.get('type', 'STANDARD') != 'STANDARD':
            if wanted:
                raise ReconcileError(f"Access entry for {principal_arn} has type {entry['type']}, expected STANDARD")
            continue

        kept = [group for group in current if not MANAGED_GROUP_PATTERN.fullmatch(group)]
        new_groups = kept + sorted(wanted)
        if sorted(new_groups) == sorted(current):
            continue

        if not new_groups:
            policies = eks.list_associated_access_policies(clusterName=cluster_name, principalArn=principal_arn)
            if not policies.get('associatedAccessPolicies'):
                eks.delete_access_entry(clusterName=cluster_name, principalArn=principal_arn)
                print(f"Deleted access entry for {principal_arn}")
                continue

        eks.update_access_entry(clusterName=cluster_name, principalArn=principal_arn, kubernetesGroups=new_groups)
        print(f"Updated access entry groups for {principal_arn}: {current} -> {new_groups}")

    for identity, wanted in desired_groups.items():
        if identity not in seen:
            eks.create_access_entry(
                clusterName=cluster_name, principalArn=wanted['arn'], kubernetesGroups=sorted(wanted['groups'])
            )
            print(f"Created access entry for {wanted['arn']} with groups {sorted(wanted['groups'])}")


# ---------------------------------------------------------------------------------------------------------------
# HyperPod UI IAM policy
# ---------------------------------------------------------------------------------------------------------------

def ui_policy_name(cluster_name):
    return f'{UI_POLICY_PREFIX}-{cluster_name}'


def ui_policy_document():
    region, account = os.environ[REGION], os.environ[ACCOUNT_ID]
    return {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "DescribeHyperpodClusterPermissions",
                "Effect": "Allow",
                "Action": ["sagemaker:DescribeCluster"],
                "Resource": os.environ[HYPERPOD_CLUSTER_ARN]
            },
            {
                "Sid": "AllowK8SMutateViaConsole",
                "Effect": "Allow",
                "Action": ["eks:AccessKubernetesApi", "eks:MutateViaKubernetesApi"],
                "Resource": os.environ[EKS_CLUSTER_ARN]
            },
            {
                "Sid": "ListPermission",
                "Effect": "Allow",
                "Action": ["sagemaker:ListClusters"],
                "Resource": f"arn:aws:sagemaker:{region}:{account}:cluster/*"
            },
            {
                "Sid": "SageMakerEndpointAccess",
                "Effect": "Allow",
                "Action": ["sagemaker:DescribeEndpoint", "sagemaker:InvokeEndpoint", "sagemaker:ListEndpoints"],
                "Resource": f"arn:aws:sagemaker:{region}:{account}:endpoint/*"
            }
        ]
    }


def put_ui_policy(role_name, cluster_name):
    boto3.client('iam').put_role_policy(
        RoleName=role_name, PolicyName=ui_policy_name(cluster_name), PolicyDocument=json.dumps(ui_policy_document())
    )
    print(f"Put policy {ui_policy_name(cluster_name)} on role {role_name}")


def remove_ui_policy(role_names, cluster_name):
    """Best-effort removal; a role CloudFormation already dropped from our permissions gets AccessDenied."""
    iam = boto3.client('iam')
    for role_name in sorted(set(role_names)):
        try:
            iam.delete_role_policy(RoleName=role_name, PolicyName=ui_policy_name(cluster_name))
            print(f"Removed policy {ui_policy_name(cluster_name)} from role {role_name}")
        except ClientError as e:
            if e.response['Error']['Code'] != 'NoSuchEntity':
                print(f"Warning: could not remove {ui_policy_name(cluster_name)} from role {role_name}: {e}")


# ---------------------------------------------------------------------------------------------------------------
# Reconcile
# ---------------------------------------------------------------------------------------------------------------

def reconcile(desired, all_or_nothing, previous_roles=()):
    """
    Grants everything in `desired` and revokes every other access this setup owns in the cluster.

    Grants are applied before revocations so a role that keeps its access never loses it mid-update. Returns the
    list of per-slot errors. With all_or_nothing (Update and Delete), a role that cannot be resolved aborts the
    reconcile before anything changes, so a transient IAM error can never revoke a role that should keep access. A
    role that no longer exists in IAM is skipped, so its remaining access is revoked; on Create it is also reported
    in the result, since it is most likely a typo in the role name.
    previous_roles are role names that were configured before; their UI policy is removed if they are no longer used.
    """
    cluster_name = os.environ[CLUSTER_NAME]
    errors = []

    # Resolve role ARNs first; a slot whose role cannot be resolved is not granted.
    granted = {}
    desired_groups = {}
    for slot, mapping in sorted(desired.items()):
        try:
            role_arn = resolve_role_arn(mapping['roleName'])
        except Exception as e:  # noqa: BLE001 - reported per slot
            errors.append(f"slot {slot} ({mapping['roleName']}): {e}")
            continue
        if role_arn is None:
            if not all_or_nothing:
                errors.append(f"slot {slot} ({mapping['roleName']}): IAM role not found")
            continue
        granted[slot] = mapping
        identity = role_identity(role_arn)
        desired_groups.setdefault(identity, {'arn': role_arn, 'groups': set()})
        desired_groups[identity]['groups'].update(kubernetes_groups_for_slot(slot))

    if errors and all_or_nothing:
        raise ReconcileError('; '.join(errors))

    setup_kubeconfig(cluster_name, os.environ[REGION])

    for slot, mapping in sorted(granted.items()):
        try:
            put_ui_policy(mapping['roleName'], cluster_name)
            apply_rbac(slot, mapping['namespaces'])
        except Exception as e:  # noqa: BLE001 - reported per slot
            errors.append(f"slot {slot} ({mapping['roleName']}): {e}")

    reconcile_access_entries(boto3.client('eks'), cluster_name, desired_groups)
    remove_stale_rbac(granted)
    kept_roles = {m['roleName'] for m in desired.values()}
    remove_ui_policy([r for r in previous_roles if r not in kept_roles], cluster_name)
    return errors


def eks_cluster_exists(cluster_name):
    try:
        boto3.client('eks').describe_cluster(name=cluster_name)
        return True
    except ClientError as e:
        if e.response['Error']['Code'] == 'ResourceNotFoundException':
            return False
        raise


def on_create(event):
    desired = desired_mappings()
    if not desired:
        return {'Status': 'SUCCESS', 'Reason': 'No data scientist roles specified. Skipping setup.'}
    errors = reconcile(desired, all_or_nothing=False)
    if errors:
        raise ReconcileError('; '.join(errors))
    return {'Status': 'SUCCESS', 'Reason': f'Set up {len(desired)} data scientist role(s)'}


def role_names(mappings):
    return [m['roleName'] for m in mappings.values()]


def on_update(event):
    desired = desired_mappings()
    previous = previous_role_names(event.get('OldResourceProperties'))
    errors = reconcile(desired, all_or_nothing=True, previous_roles=previous)
    if errors:
        raise ReconcileError('; '.join(errors))
    return {'Status': 'SUCCESS', 'Reason': f'Reconciled {len(desired)} data scientist role(s)'}


def on_delete(event):
    cluster_name = os.environ[CLUSTER_NAME]
    configured = role_names(desired_mappings())
    if not eks_cluster_exists(cluster_name):
        remove_ui_policy(configured, cluster_name)
        return {'Status': 'SUCCESS', 'Reason': f'EKS cluster {cluster_name} not found, removed the UI policy only'}
    reconcile({}, all_or_nothing=True, previous_roles=configured)
    return {'Status': 'SUCCESS', 'Reason': 'Removed all data scientist access'}


def lambda_handler(event, context):
    """
    Handles CloudFormation custom resource requests for data scientist setup.

    Create always reports SUCCESS to CloudFormation: this is the last step of cluster creation and a failure must
    not roll back the whole cluster, so the outcome is returned in the response data instead. Update and Delete
    report FAILED when access could not be reconciled, so a revocation is never reported as done when it was not.
    """
    request_type = event['RequestType']
    # Keep the physical ID stable. A changed ID makes CloudFormation treat an Update as a replacement and send a
    # Delete with the old properties, which would revoke access that should remain.
    physical_id = event.get('PhysicalResourceId') or f"{os.environ.get(CLUSTER_NAME, 'cluster')}-data-scientist-setup"

    try:
        if request_type == 'Create':
            data = on_create(event)
        elif request_type == 'Update':
            data = on_update(event)
        elif request_type == 'Delete':
            data = on_delete(event)
        else:
            raise ValueError(f"Invalid request type: {request_type}")
        status, reason = cfnresponse.SUCCESS, None
    except Exception as e:  # noqa: BLE001 - every failure must be reported to CloudFormation
        print(f"Error handling {request_type}: {e}")
        reason = f"Data scientist setup {request_type} failed: {e}"[:1000]
        data = {'Status': 'FAILED', 'Reason': reason}
        status = cfnresponse.SUCCESS if request_type == 'Create' else cfnresponse.FAILED

    cfnresponse.send(event, context, status, data, physicalResourceId=physical_id, reason=reason)
