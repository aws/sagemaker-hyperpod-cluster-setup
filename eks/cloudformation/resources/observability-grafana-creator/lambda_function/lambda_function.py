import boto3
import botocore
import botocore.config
import cfnresponse
import os
import json
import re
from botocore.exceptions import ClientError
import time

# CloudFormation rejects a response body over 4096 bytes; this leaves room for the rest of it.
MAX_REASON_LENGTH = 1000
MAX_USER_ASSIGNMENT_REASON_LENGTH = 500
# End the reasons for users and groups that weren't assigned; with_hint keeps them when a long reason is cut.
ADD_HINT = ' To add them, use the workspace page in the Amazon Managed Grafana console.'
# UpdatePermissions isn't atomic: a failure can leave Grafana-side records without their IAM Identity Center side.
MISMATCH_HINT = (' To add them or resolve a permissions mismatch that the workspace might show, use the workspace page'
                 ' in the Amazon Managed Grafana console.')
USER_TYPES = ('SSO_USER', 'SSO_GROUP')
STACK_TAG_KEY = 'hyperpod-observability-stack'
# The physical ID on_create returns. Resources created before it did have their log stream name instead.
WORKSPACE_ID_PATTERN = re.compile(r'^g-[0-9a-z]+$')
# The stack output with the workspace ID, which an Update falls back on when it can't find the workspace.
WORKSPACE_ID_OUTPUT = 'HyperpodGrafanaWorkspaceId'
GRAFANA_ROLES = ('ADMIN', 'EDITOR', 'VIEWER')
# UpdatePermissions runs after the status wait: short timeouts and few retries keep the handler well inside the
# Lambda timeout, so CloudFormation always gets a response instead of waiting an hour.
PERMISSIONS_CLIENT_CONFIG = botocore.config.Config(connect_timeout=10, read_timeout=30,
                                                   retries={'max_attempts': 2, 'mode': 'standard'})
# The IAM Identity Center user or group ID pattern UpdatePermissions accepts.
USER_ID_PATTERN = re.compile(
    r'^([0-9a-fA-F]{10}-|)[A-Fa-f0-9]{8}-[A-Fa-f0-9]{4}-[A-Fa-f0-9]{4}-[A-Fa-f0-9]{4}-[A-Fa-f0-9]{12}$'
)


def with_hint(text, hint=MISMATCH_HINT):
    """The text as a sentence, cut to fit the reason's length limit, then the hint."""
    return text.rstrip('. ')[:MAX_USER_ASSIGNMENT_REASON_LENGTH - len(hint) - 1].rstrip('. ') + '.' + hint


def one_of(values):
    """'A or B', or 'A, B, or C'."""
    values = list(values)
    return ' or '.join(values) if len(values) < 3 else f"{', '.join(values[:-1])}, or {values[-1]}"

# Amazon Managed Grafana allows at most 50 tags per workspace.
MAX_WORKSPACE_TAGS = 50


def stack_tags(event):
    """User tags on the stack that owns this custom resource, as a dict.

    The workspace is created by this Lambda, not by CloudFormation, so the stack's tags do not reach it on
    their own. Reserved aws:-prefixed keys are dropped because CreateWorkspace rejects them. Returns {} when
    the stack cannot be read: a missing tag must not fail the workspace create, so it is logged at error level.
    """
    stack_id = (event or {}).get('StackId')
    if not stack_id:
        return {}
    try:
        stacks = boto3.client('cloudformation').describe_stacks(StackName=stack_id)['Stacks']
    except Exception as e:
        print(f"ERROR: could not read tags of stack {stack_id}; creating the workspace without them: {e}")
        return {}
    tags = stacks[0].get('Tags', []) if stacks else []
    return {t['Key']: t['Value'] for t in tags if not t['Key'].startswith('aws:')}


def failure_reason(request_type, error, context):
    """The error itself, so the stack event says why (for example the account's workspace quota), and the log stream."""
    if isinstance(error, ClientError):
        message = f"{error.response['Error'].get('Code')}: {error.response['Error'].get('Message')}"
    else:
        message = f"{type(error).__name__}: {error}"
    action = 'create' if request_type == 'Create' else 'process the request for'
    suffix = f" (log stream: {context.log_stream_name})"
    return f"Failed to {action} Grafana workspace: {message}"[:MAX_REASON_LENGTH - len(suffix)] + suffix


def lambda_handler(event, context):
    """
    Handle CloudFormation custom resource requests for managing SageMaker HyperPod Observability
    """
    request_type = event.get('RequestType')
    try: 
        print(f'boto3 version: {boto3.__version__}')
        print(f'botocore version: {botocore.__version__}')
 
        physical_id = event.get('PhysicalResourceId')
        if request_type == 'Create':
            response_data = on_create(event.get('ResourceProperties', {}).get('WorkspaceUsers', ''), event)
            physical_id = response_data['WorkspaceId']
        elif request_type == 'Update':
            response_data = on_update(physical_id or '', event.get('StackId', ''))
        elif request_type == 'Delete':
            response_data = on_delete()
        else:
            raise ValueError(f"Invalid request type: {request_type}")
 
        cfnresponse.send(
            event,
            context,
            cfnresponse.SUCCESS,
            response_data,
            physicalResourceId=physical_id
        )

    except Exception as e:
        print(f"Error: {str(e)}")
        cfnresponse.send(
            event,
            context,
            cfnresponse.FAILED,
            {
                "Status": "FAILED",
                "Reason": str(e)
            },
            physicalResourceId=event.get('PhysicalResourceId'),
            reason=failure_reason(request_type, e, context)
        )
 
 
def on_create(workspace_users='', event=None):
    """
    Handle Create request to create a new Grafana workspace, tagged with the owning stack's tags
    """
    try:
        response_data = {
            "Status": "SUCCESS",
            "Reason": "Grafana Workspace created successfully"
        }
        workspace_name = os.environ['WORKSPACE_NAME']
        workspace_role_arn = os.environ['WORKSPACE_ROLE_ARN']
 
        account_access_type = 'CURRENT_ACCOUNT'
        authentication_providers = ['AWS_SSO']
        permission_type = 'CUSTOMER_MANAGED'
        configuration = "{\"unifiedAlerting\":{\"enabled\":true}}"
        tags = {
            "SageMaker": "true"
        }
        # Set by the Slurm observability template, so a workspace can be traced to the stack that created it.
        stack_tag = os.environ.get('OBSERVABILITY_STACK_TAG')
        if stack_tag:
            tags['hyperpod-observability-stack'] = stack_tag
        # The customer's stack tags (for example, ones a tag SCP requires). The keys above win, since the
        # setup stack's cleanup and the IAM conditions depend on them.
        for key, value in stack_tags(event).items():
            if key not in tags and len(tags) < MAX_WORKSPACE_TAGS:
                tags[key] = value
        create_args = {
            'accountAccessType': account_access_type,
            'authenticationProviders': authentication_providers,
            'permissionType': permission_type,
            'configuration': configuration,
            'workspaceName': workspace_name,
            'workspaceRoleArn': workspace_role_arn,
            'tags': tags,
        }
        # Unset means AMG's default version; older templates don't pass this.
        grafana_version = os.environ.get('GRAFANA_VERSION')
        if grafana_version:
            create_args['grafanaVersion'] = grafana_version
        grafana = boto3.client('grafana')
        print(f"Creating Grafana Workspace: {workspace_name} (grafanaVersion={grafana_version or 'default'})")
        response = grafana.create_workspace(**create_args)
        print(f"Created Grafana Workspace: {workspace_name}")
        response_data['WorkspaceId'] = response['workspace']['id']
        retries = 0
        MAX_RETRIES = 30
        WAIT_SECONDS = 15
        while True:
            try:
                desc = grafana.describe_workspace(workspaceId=response_data['WorkspaceId'])
                status = desc['workspace']['status']
                print(f"[Attempt {retries + 1}] Workspace status: {status}")

                if status == 'ACTIVE':
                    break

                elif status in ['FAILED', 'DELETING']:
                    print(f"Workspace reached failed status: {response_data['WorkspaceId']}")
                    raise

                retries += 1
                if retries >= MAX_RETRIES:
                    print(f"Timed out creating Grafana Workspace: {response_data['WorkspaceId']}")
                    raise
                time.sleep(WAIT_SECONDS)
            except Exception as e:
                print(f"Error checking workspace status: {str(e)}")
                retries += 1
                if retries >= MAX_RETRIES:
                    print(f"Timed out creating Grafana Workspace: {response_data['WorkspaceId']}")
                    raise
                time.sleep(WAIT_SECONDS)


        response_data['Arn'] = workspace_arn(response['workspace']['id'])
        response_data['Name'] = workspace_name
        # Always returned, as on Update: the stack's outputs read them whenever GrafanaWorkspaceUsers is set.
        status, reason = assign_workspace_users(boto3.client('grafana', config=PERMISSIONS_CLIENT_CONFIG),
                                                response_data['WorkspaceId'], workspace_users)
        response_data['UserAssignmentStatus'] = status
        response_data['UserAssignmentReason'] = reason[:MAX_USER_ASSIGNMENT_REASON_LENGTH]
        return response_data
         
    except Exception as e:
        print(f"Failed to create Grafana Workspace: {str(e)}")
        raise
 
def parse_workspace_users(value):
    """
    The distinct users and groups to add, as {"id", "type", "role"} entries. Raises ValueError for anything else, with
    a sentence that numbers entries from 1.
    """
    try:
        entries = json.loads(value)
    except json.JSONDecodeError as e:
        raise ValueError(f"The value isn't valid JSON: {e.msg}") from e
    if not isinstance(entries, list):
        raise ValueError("The value isn't a JSON array")
    unique = {}
    for number, entry in enumerate(entries, start=1):
        if not isinstance(entry, dict):
            raise ValueError(f"Entry {number} isn't a JSON object")
        user_id = entry.get('id')
        if not isinstance(user_id, str) or not USER_ID_PATTERN.match(user_id):
            raise ValueError(f"Entry {number} doesn't have a valid IAM Identity Center user or group ID")
        if entry.get('type') not in USER_TYPES:
            raise ValueError(f"The type in entry {number} must be {one_of(USER_TYPES)}")
        if entry.get('role') not in GRAFANA_ROLES:
            raise ValueError(f"The role in entry {number} must be {one_of(GRAFANA_ROLES)}")
        # A user or group has one role in a workspace, so two would make the outcome depend on the order of the ADDs.
        previous = unique.setdefault((user_id, entry['type']), entry)
        if previous['role'] != entry['role']:
            raise ValueError(f"Entry {number} repeats a user or group with a different role. Use one entry for each user or group")
    return list(unique.values())


def assign_workspace_users(grafana, workspace_id, workspace_users):
    """
    Gives the users and groups their Grafana roles on the new workspace, as (status, reason). Never raises: the
    workspace is usable without them, and they can be added from the workspace's console page.
    """
    if not workspace_users:
        return 'Skipped', 'GrafanaWorkspaceUsers is empty, so there are no users or groups to assign.'
    try:
        entries = parse_workspace_users(workspace_users)
    except ValueError as e:
        print(f"Skipped assigning users and groups to Grafana workspace {workspace_id}: {e}")
        return 'Skipped', with_hint(f"The GrafanaWorkspaceUsers parameter isn't valid, so no users or groups were assigned. {e}", ADD_HINT)
    if not entries:
        return 'Skipped', 'GrafanaWorkspaceUsers is empty, so there are no users or groups to assign.'

    users_by_role = {}
    for entry in entries:
        users_by_role.setdefault(entry['role'], []).append({'id': entry['id'], 'type': entry['type']})
    instructions = [{'action': 'ADD', 'role': role, 'users': users} for role, users in users_by_role.items()]
    try:
        errors = grafana.update_permissions(workspaceId=workspace_id, updateInstructionBatch=instructions).get('errors', [])
    except Exception as e:
        # The type and code only: the message can name the users and groups.
        code = e.response['Error'].get('Code') if isinstance(e, ClientError) else type(e).__name__
        print(f"Failed to assign users and groups to Grafana workspace {workspace_id}: {code}")
        if isinstance(e, ClientError):
            error = f"{e.response['Error'].get('Code')}: {e.response['Error'].get('Message')}"
        else:
            error = f"{type(e).__name__}: {e}"
        return 'Failed', with_hint(f"No users or groups were assigned because of this error: {error}")

    if not errors:
        print(f"Assigned {len(entries)} users and groups to Grafana workspace {workspace_id}")
        return 'Assigned', f"All users and groups are assigned to the workspace ({len(entries)} in total)."
    distinct = sorted({f"{error.get('code')}: {str(error.get('message', '')).rstrip('. ')}" for error in errors})
    # Only codes and messages: causedBy names IAM Identity Center users and groups.
    print(f"UpdatePermissions returned {len(errors)} errors for {len(entries)} users and groups on Grafana workspace "
          f"{workspace_id}: {'; '.join(distinct)}")
    failed = set()
    for error in errors:
        caused_by = error.get('causedBy', {})
        users = caused_by.get('users')
        if users:
            failed.update((user.get('id'), user.get('type'), caused_by.get('role')) for user in users)
        else:
            # Not attributed to users: count every entry of the instruction's role, or every entry without one.
            role = caused_by.get('role')
            failed.update((e['id'], e['type'], e['role']) for e in entries if role is None or e['role'] == role)
    errors_text = f"this error: {distinct[0]}" if len(distinct) == 1 else f"these errors: {'; '.join(distinct)}"
    # Errors that name nobody who was sent leave no one known to be assigned, so nobody is counted as assigned.
    if not failed or len(failed) >= len(entries):
        return 'Failed', with_hint(f"No users or groups were assigned because of {errors_text}")
    not_assigned = f"{len(failed)} of {len(entries)} users and groups were not assigned"
    return 'PartiallyAssigned', with_hint(f"{not_assigned} because of {errors_text}")


def workspace_arn(workspace_id):
    return "arn:" + os.environ['PARTITION'] + ":grafana:" + os.environ['REGION'] + ":" + os.environ['AWS_ACCOUNT_ID'] + ":/workspaces/" + workspace_id


def find_workspace_id(grafana, workspace_name, stack_tag):
    """
    The ID of the workspace an older on_create made, which returned no workspace ID as the physical ID: its name, and
    the stack's tag when there is one. Workspaces created before the stack tag existed have none, so without a tagged
    one, an untagged one with the name is it. Raises unless exactly one.
    """
    tagged, untagged = [], []
    for page in grafana.get_paginator('list_workspaces').paginate():
        for workspace in page.get('workspaces', []):
            if workspace.get('name') != workspace_name or workspace.get('status') == 'DELETING':
                continue
            tags = workspace.get('tags') or {}
            if not stack_tag or tags.get(STACK_TAG_KEY) == stack_tag:
                tagged.append(workspace['id'])
            elif STACK_TAG_KEY not in tags:
                untagged.append(workspace['id'])
    matches = tagged or untagged
    if len(matches) != 1:
        tag_text = f' tagged with stack {stack_tag} or without a stack tag' if stack_tag else ''
        raise ValueError(f"The stack needs exactly one Grafana workspace named {workspace_name}{tag_text}, but it found {len(matches)}")
    return matches[0]


def deployed_workspace_id(stack_id):
    """The workspace ID in the stack's WORKSPACE_ID_OUTPUT, as last deployed, or None when it can't be read."""
    try:
        stacks = boto3.client('cloudformation').describe_stacks(StackName=stack_id).get('Stacks') or [{}]
    except Exception as e:
        print(f"Couldn't read the stack's outputs: {type(e).__name__}")
        return None
    for output in stacks[0].get('Outputs') or []:
        value = output.get('OutputValue') or ''
        if output.get('OutputKey') == WORKSPACE_ID_OUTPUT and WORKSPACE_ID_PATTERN.match(value):
            return value
    return None


def on_update(physical_id, stack_id=''):
    """
    Handle Update request to update an existing Grafana Workspace. The workspace is left as it is and nobody is added,
    but every attribute is returned again: CloudFormation replaces the resource's attributes with the response's.
    """
    try:
        workspace_name = os.environ['WORKSPACE_NAME']
        print(f"Request received for Updation of workspace: {workspace_name}")
        if WORKSPACE_ID_PATTERN.match(physical_id):
            workspace_id = physical_id
        else:
            try:
                workspace_id = find_workspace_id(boto3.client('grafana'), workspace_name,
                                                 os.environ.get('OBSERVABILITY_STACK_TAG'))
            except ValueError as e:
                # An update's rollback sends an Update too: failing both would leave the stack in
                # UPDATE_ROLLBACK_FAILED. The stack's output still has the workspace ID it was deployed with.
                workspace_id = deployed_workspace_id(stack_id) if stack_id else None
                if not workspace_id:
                    raise
                print(f"{e}. Keeping the workspace ID in the stack's {WORKSPACE_ID_OUTPUT} output.")
        return {
            "Status": "SUCCESS",
            "Reason": "Grafana Workspace updation skipped successfully",
            "WorkspaceId": workspace_id,
            "Arn": workspace_arn(workspace_id),
            "Name": workspace_name,
            "UserAssignmentStatus": "Skipped",
            "UserAssignmentReason": "A stack update doesn't add users or groups." + ADD_HINT,
        }
         
    except Exception as e:
        print(f"Failed to update Grafana cluster: {str(e)}")
        raise
 
def on_delete():
    """
    Handle Delete request to delete a Grafana Workspace
    """
    try:
        response_data = {
            "Status": "SUCCESS",
            "Reason": "Grafana Workspace deletion skipped successfully"
        }
        workspace_name = os.environ['WORKSPACE_NAME']
        print(f"Request received for Deletion of workspace: {workspace_name}")
        return response_data

    except Exception as e:
        print(f"Failed to delete Grafana Workspace: {str(e)}")
        raise