"""Deletes the FSx storage add-on stack (fsx-storage-addon-template.yaml) when its HyperPod cluster is deleted.

Three EventBridge rules in the stack invoke this function. Two match the cluster's own events and are enabled only
while the stack's DeleteFileSystemWithCluster parameter is true: "SageMaker HyperPod Cluster State Change" with
ClusterStatus Deleting, which HyperPod sends for clusters that are not on continuous provisioning, and "SageMaker
HyperPod Cluster Event", which it sends for clusters that are. The third matches this stack's own status changes,
UPDATE_COMPLETE and DELETE_FAILED, so a parameter change made while the cluster is already deleting is acted on, and
a failed delete is tried again.

Whatever the trigger, the function decides from the stack and the cluster, not from the event: when the parameter is
true and the cluster named by HyperPodClusterArn is Deleting, or no longer exists, it calls DeleteStack on its own
stack. That deletes the nested stacks and the file system the stack created (an attached existing file system is not
a stack resource and survives).

Idempotent: an event while the stack is already deleting, or gone, does nothing. DeleteStack runs with this
function's role, whose policy allows deleting exactly the stack's resources.
"""
import json
import logging
import os
import time

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

logger = logging.getLogger()
logger.setLevel(logging.INFO)

DELETE_WITH_CLUSTER_PARAMETER = 'DeleteFileSystemWithCluster'
CLUSTER_ARN_PARAMETER = 'HyperPodClusterArn'
CLUSTER_NAME_PARAMETER = 'HyperPodClusterName'
# Stack states in which a DeleteStack is already under way or finished.
DELETED_OR_DELETING = ('DELETE_IN_PROGRESS', 'DELETE_COMPLETE')
DELETE_FAILED = 'DELETE_FAILED'
# A delete that keeps failing sends DELETE_FAILED each time; stop after this many retries.
MAX_DELETE_RETRIES = 3
DELETING_CLUSTER_STATUS = 'Deleting'
# A cluster read can miss a record that is moving between HyperPod's tables, so not-found is read twice.
RECHECK_SECONDS = 30
CLIENT_CONFIG = Config(connect_timeout=5, read_timeout=10, retries={'max_attempts': 3})

CLUSTER_EXISTS = 'exists'
CLUSTER_DELETING = 'deleting'
CLUSTER_GONE = 'gone'
CLUSTER_UNKNOWN = 'unknown'


def env(name):
    value = os.environ.get(name, '')
    if not value:
        raise RuntimeError(f'{name} is not set')
    return value


def is_true(value):
    return str(value).strip().lower() == 'true'


def describe_stack(cloudformation, stack_id):
    """The stack, or None when CloudFormation no longer knows it."""
    try:
        return cloudformation.describe_stacks(StackName=stack_id)['Stacks'][0]
    except ClientError as e:
        if e.response['Error']['Code'] == 'ValidationError' and 'does not exist' in e.response['Error']['Message']:
            return None
        raise


def parameter(stack, key):
    return next((p.get('ParameterValue', '') for p in stack.get('Parameters', []) if p['ParameterKey'] == key), '')


def cluster_state(sagemaker, cluster):
    """The state of a cluster given by ARN or by name.

    Only ResourceNotFound means the cluster is gone. Throttling, AccessDenied or a timeout mean nothing.
    """
    try:
        status = sagemaker.describe_cluster(ClusterName=cluster).get('ClusterStatus')
        logger.info(f'Cluster {cluster} is {status}')
        return CLUSTER_DELETING if status == DELETING_CLUSTER_STATUS else CLUSTER_EXISTS
    except ClientError as e:
        if e.response.get('Error', {}).get('Code') == 'ResourceNotFound':
            return CLUSTER_GONE
        logger.warning(f'Could not describe cluster {cluster}: {e}')
    except BotoCoreError as e:
        logger.warning(f'Could not describe cluster {cluster}: {e}')
    return CLUSTER_UNKNOWN


def stack_cluster_state(sagemaker, cluster_arn, cluster_name):
    """Gone only when neither the ARN nor the name finds a cluster.

    A HyperPodClusterArn that names no cluster must not delete the file system of a cluster that still exists.
    """
    state = cluster_state(sagemaker, cluster_arn)
    if state != CLUSTER_GONE:
        return state
    state = cluster_state(sagemaker, cluster_name)
    if state in (CLUSTER_EXISTS, CLUSTER_DELETING):
        logger.warning(f'Cluster {cluster_arn} is not found, but cluster {cluster_name} exists: keeping the stack')
        return CLUSTER_EXISTS
    return state


def failed_delete_count(cloudformation, stack_id):
    """How many times a delete of this stack has failed."""
    count = 0
    for page in cloudformation.get_paginator('describe_stack_events').paginate(StackName=stack_id):
        count += sum(
            1
            for event in page['StackEvents']
            if event.get('PhysicalResourceId') == stack_id and event.get('ResourceStatus') == DELETE_FAILED
        )
    return count


def lambda_handler(event, context):
    logger.info(f'Received event: {json.dumps(event)}')
    stack_id = env('STACK_ID')

    cloudformation = boto3.client('cloudformation', config=CLIENT_CONFIG)
    stack = describe_stack(cloudformation, stack_id)
    status = stack['StackStatus'] if stack else None
    if stack is None or status in DELETED_OR_DELETING:
        logger.info(f'Stack {stack_id} is already {status or "gone"}')
        return {'action': 'already_deleting', 'status': status}

    # The stack's own status events arrive whatever the parameter is; read it so only a stack set to true is deleted.
    if not is_true(parameter(stack, DELETE_WITH_CLUSTER_PARAMETER)):
        logger.info(f'{DELETE_WITH_CLUSTER_PARAMETER} is not true, keeping stack {stack_id}')
        return {'action': 'kept'}
    cluster_arn = parameter(stack, CLUSTER_ARN_PARAMETER)
    cluster_name = parameter(stack, CLUSTER_NAME_PARAMETER)
    if not cluster_arn or not cluster_name:
        logger.error(f'{CLUSTER_ARN_PARAMETER} or {CLUSTER_NAME_PARAMETER} is empty, keeping stack {stack_id}')
        return {'action': 'kept'}

    sagemaker = boto3.client('sagemaker', config=CLIENT_CONFIG)
    state = stack_cluster_state(sagemaker, cluster_arn, cluster_name)
    if state == CLUSTER_GONE:
        time.sleep(RECHECK_SECONDS)
        state = stack_cluster_state(sagemaker, cluster_arn, cluster_name)
    if state == CLUSTER_UNKNOWN:
        # No later event repeats this one, so fail the invocation: Lambda then retries it.
        raise RuntimeError(f'Could not read the state of cluster {cluster_arn}')
    if state not in (CLUSTER_DELETING, CLUSTER_GONE):
        return {'action': 'kept', 'cluster': state}

    if status == DELETE_FAILED:
        failures = failed_delete_count(cloudformation, stack_id)
        if failures > MAX_DELETE_RETRIES:
            logger.error(f'Deleting stack {stack_id} has failed {failures} times, not trying again')
            return {'action': 'gave_up', 'failures': failures}

    logger.info(f'Cluster {cluster_arn} is {state}; deleting stack {stack_id} (status {status})')
    try:
        cloudformation.delete_stack(StackName=stack_id)
    except ClientError as e:
        error = e.response.get('Error', {})
        # An operation in progress: the stack's UPDATE_COMPLETE event invokes this function again.
        if error.get('Code') == 'ValidationError' and '_IN_PROGRESS' in error.get('Message', ''):
            logger.warning(f'DeleteStack was not accepted for {stack_id}: {e}')
            return {'action': 'kept', 'cluster': state, 'stack': 'delete_rejected'}
        # No later event repeats this one, so fail the invocation: Lambda then retries it.
        logger.error(f'DeleteStack failed for {stack_id}: {e}')
        raise
    return {'action': 'deleted', 'stack_id': stack_id}
