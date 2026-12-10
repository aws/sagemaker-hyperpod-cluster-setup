"""Deletes the FSx storage add-on stack (fsx-storage-addon-template.yaml) when its HyperPod cluster is deleted.

An EventBridge rule in the stack invokes this function on the cluster's "SageMaker HyperPod Cluster State Change"
event with ClusterStatus Deleting. When the stack's DeleteFileSystemWithCluster parameter is true, the function calls
DeleteStack on its own stack, which deletes the nested stacks and the file system the stack created (an attached
existing file system is not a stack resource and survives). When it is false, the function logs and exits.

Idempotent: a second event while the stack is already deleting, or gone, does nothing. DeleteStack runs with this
function's role, whose policy allows deleting exactly the stack's resources.
"""
import json
import logging
import os

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

logger = logging.getLogger()
logger.setLevel(logging.INFO)

DELETING_STATUS = 'Deleting'
# Stack states in which a DeleteStack is already under way or finished.
DELETED_OR_DELETING = ('DELETE_IN_PROGRESS', 'DELETE_COMPLETE')
CLIENT_CONFIG = Config(connect_timeout=5, read_timeout=10, retries={'max_attempts': 3})


def env(name):
    value = os.environ.get(name, '')
    if not value:
        raise RuntimeError(f'{name} is not set')
    return value


def is_true(value):
    return str(value).strip().lower() == 'true'


def stack_status(cloudformation, stack_id):
    """The stack's status, or None when CloudFormation no longer knows the stack."""
    try:
        return cloudformation.describe_stacks(StackName=stack_id)['Stacks'][0]['StackStatus']
    except ClientError as e:
        if e.response['Error']['Code'] == 'ValidationError' and 'does not exist' in e.response['Error']['Message']:
            return None
        raise


def lambda_handler(event, context):
    logger.info(f'Received event: {json.dumps(event)}')
    stack_id = env('STACK_ID')
    cluster_name = env('HYPERPOD_CLUSTER_NAME')
    detail = event.get('detail') or {}

    # The rule already matches these; checked again so a stray invocation can't delete the stack.
    if detail.get('ClusterName') != cluster_name or detail.get('ClusterStatus') != DELETING_STATUS:
        logger.info(f'Ignoring event for cluster {detail.get("ClusterName")} status {detail.get("ClusterStatus")}')
        return {'action': 'ignored'}

    if not is_true(os.environ.get('DELETE_FILE_SYSTEM_WITH_CLUSTER', 'false')):
        logger.info(f'Cluster {cluster_name} is deleting; DeleteFileSystemWithCluster is false, keeping stack {stack_id}')
        return {'action': 'kept'}

    cloudformation = boto3.client('cloudformation', config=CLIENT_CONFIG)
    status = stack_status(cloudformation, stack_id)
    if status is None or status in DELETED_OR_DELETING:
        logger.info(f'Stack {stack_id} is already {status or "gone"}')
        return {'action': 'already_deleting', 'status': status}

    logger.info(f'Cluster {cluster_name} is deleting; deleting stack {stack_id} (status {status})')
    try:
        cloudformation.delete_stack(StackName=stack_id)
    except ClientError as e:
        # Another invocation got there first; anything else (an operation in progress) raises so EventBridge retries.
        if stack_status(cloudformation, stack_id) in (None,) + DELETED_OR_DELETING:
            logger.info(f'Stack {stack_id} is already deleting: {e}')
            return {'action': 'already_deleting'}
        logger.error(f'DeleteStack failed for {stack_id}: {e}')
        raise
    return {'action': 'deleted', 'stack_id': stack_id}
