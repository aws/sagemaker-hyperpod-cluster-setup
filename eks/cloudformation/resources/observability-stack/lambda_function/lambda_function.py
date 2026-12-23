import boto3
import botocore
import cfnresponse
import os
import json
from botocore.exceptions import ClientError
import time

def lambda_handler(event, context):
    """
    Handle CloudFormation custom resource requests for managing SageMaker HyperPod Observability
    """
    try:
        reject_untrusted_invocation(event)
        print(f'boto3 version: {boto3.__version__}')
        print(f'botocore version: {botocore.__version__}')
        request_type = event['RequestType']
 
        if request_type == 'Create':
            response_data = on_create(event)
        elif request_type == 'Update':
            response_data = on_update(event)
        elif request_type == 'Delete':
            response_data = on_delete(event)
        else:
            raise ValueError(f"Invalid request type: {request_type}")
 
        # Without a physical id cfnresponse sends the log stream name, which changes between invocations, so
        # CloudFormation would treat an Update as a replacement and send a Delete for the old id, deleting the stack
        # that was just updated. Keep the id on Update and Delete; use the stack id on Create.
        cfnresponse.send(
            event,
            context,
            cfnresponse.SUCCESS,
            response_data,
            response_data.get('StackId') if request_type == 'Create' else event.get('PhysicalResourceId')
        )

    except Exception as e:
        print(f"Error: {str(e)}")
        # The reason goes in both the data and the stack event; the whole response must stay under 4 KB, or
        # CloudFormation shows only "Response object is too long".
        reason = failure_reason(e, context)
        cfnresponse.send(
            event,
            context,
            cfnresponse.FAILED,
            {
                "Status": "FAILED",
                "Reason": reason
            },
            event.get('PhysicalResourceId'),
            reason=reason
        )
 
 
def failure_reason(error, context):
    """The reason for a FAILED response, shown in the stack events: the error and the log stream, within CloudFormation's limit."""
    return f"{str(error)[:800]} (log stream: {getattr(context, 'log_stream_name', '-')})"

def reject_untrusted_invocation(event):
    """Defense in depth: reject an invocation that is not this stack's CloudFormation custom-resource lifecycle, so a
    principal that can only invoke the function cannot drive it directly. EXPECTED_STACK_ID is set by the stack that
    deploys this function; a genuine custom-resource event carries the same StackId and a ResponseURL. The real
    control against a forged event is that the template URL comes from the environment, not the event (on_create and
    on_update). When EXPECTED_STACK_ID is unset (unit tests), the check is skipped."""
    expected_stack_id = os.environ.get('EXPECTED_STACK_ID')
    if not expected_stack_id:
        return
    if event.get('StackId') != expected_stack_id or not event.get('ResponseURL'):
        raise ValueError('Invocation is not a CloudFormation custom-resource request for this stack')

OPTIONAL_PARAMETERS = ['HyperPodClusterName', 'MetricsDestination', 'ObservabilityAddonVersion', 'HostProfiling']

def rolling_back(cfn, event):
    """Whether this Update is CloudFormation rolling the parent stack back to the previous properties."""
    try:
        status = cfn.describe_stacks(StackName=event['StackId'])['Stacks'][0].get('StackStatus', '')
    except Exception as e:
        print(f"Could not read the parent stack's status: {str(e)}")
        return False
    return status.endswith('ROLLBACK_IN_PROGRESS')

def optional_parameters(cfn, template_url, props, event=None):
    """
    Parameters newer than some observability templates, passed only when the template declares them: CloudFormation
    rejects an undeclared parameter, e.g. when StackTemplateUrl points at an older template in a customer bucket.
    If the template's parameters can't be read, they are left out (without the cluster name, the Grafana Lambda
    only skips the CloudWatch alert rules; without ObservabilityAddonVersion, EKS installs its default add-on version;
    without HostProfiling, the template's default leaves host profiling off).
    MetricsDestination cloudwatch is the exception: without it the template's default is AMP, which would create an
    Amazon Managed Service for Prometheus workspace the customer didn't choose, so the request fails instead. Two
    Updates are exceptions, where a template that doesn't declare it is used as before: one that keeps both
    MetricsDestination and the template URL (the nested stack was already deployed from that template without it, so
    nothing changes), and a rollback (it restores what was deployed; failing it would leave the parent stack in
    UPDATE_ROLLBACK_FAILED). A template that can't be read always fails: it may declare MetricsDestination, and leaving
    it out would move a CloudWatch nested stack to AMP.
    """
    keys = [key for key in OPTIONAL_PARAMETERS if props.get(key)]
    if not keys:
        return []
    cloudwatch = props.get('MetricsDestination') == 'cloudwatch'
    try:
        declared = {p['ParameterKey'] for p in cfn.get_template_summary(TemplateURL=template_url).get('Parameters', [])}
    except Exception as e:
        if cloudwatch:
            raise RuntimeError(
                f"MetricsDestination is cloudwatch, but the observability template's parameters couldn't be read "
                f"({str(e)}), so the stack can't check that the template accepts it. Retry the stack operation."
            ) from e
        print(f"Could not read the observability template's parameters: {str(e)}")
        return []
    if cloudwatch and 'MetricsDestination' not in declared:
        old_props = (event or {}).get('OldResourceProperties') or {}
        unchanged = old_props.get('MetricsDestination') == 'cloudwatch' and \
            old_props.get('StackTemplateUrl') == template_url
        if not (event and (unchanged or rolling_back(cfn, event))):
            raise RuntimeError(
                f"MetricsDestination is cloudwatch, but the observability template at {template_url} doesn't declare "
                f"MetricsDestination, so it would send metrics to Amazon Managed Service for Prometheus. Use the "
                f"observability template from this release, or set MetricsDestination to amp."
            )
        print(f"The observability template at {template_url} doesn't declare MetricsDestination; it is left out, "
              f"as in the deployed stack.")
    return [{'ParameterKey': key, 'ParameterValue': props[key]} for key in keys if key in declared]

def parent_stack_tags(cfn, event):
    """The parent (main) stack's tags, to propagate to the observability child stack, or
    None if they can't be determined.

    The child stack is created by this SDK call rather than as a nested
    AWS::CloudFormation::Stack, so CloudFormation does not propagate the parent's
    stack-level tags automatically -- its resources (Lambdas, Grafana/Prometheus
    workspaces, roles, VPC endpoints, the EKS add-on) would otherwise be untagged
    even when the parent stack is tagged, breaking tag-enforcement SCPs and cost
    allocation (P591382675). event['StackId'] is the parent stack that holds this
    custom resource (the same id reject_untrusted_invocation checks).

    Returns the tag list (possibly []) when the parent stack was read, or None when it
    could not be (no StackId, or describe_stacks failed). The None case is distinct from
    an empty list on purpose: on update, Tags=[] tells CloudFormation to remove every
    stack-level tag, so the caller must omit the kwarg rather than strip tags on a
    transient read failure. The failure is logged at error level so a dropped-tags
    regression is detectable from the log group (e.g. a metric filter on 'ERROR
    parent stack tags') rather than silent.

    Tag keys with the reserved 'aws:' prefix are dropped: a parent stack launched through
    Service Catalog carries aws:servicecatalog:* stack tags, and CreateStack/UpdateStack
    reject tag keys with the aws: prefix, so copying them would fail the child stack.
    """
    stack_id = event.get('StackId')
    if not stack_id:
        return None
    try:
        tags = cfn.describe_stacks(StackName=stack_id)['Stacks'][0].get('Tags', [])
        return [t for t in tags if not t['Key'].startswith('aws:')]
    except Exception as e:
        print(f"ERROR could not read parent stack tags for {stack_id}; child stack tags "
              f"left unchanged on update / untagged on create: {str(e)}")
        return None

def on_create(event):
    """
    Handle Create request to create a new HyperPod cluster
    """
    try:
        response_data = {
            "Status": "SUCCESS",
            "Reason": "Observability Stack created successfully"
        }
        props = event.get('ResourceProperties', {})
        stack_name = props.get('ResourceNamePrefix') + "-ObservabilityStack"
        # The template to deploy comes from the function's environment, set by the stack, not from the invocation
        # event: a caller must not be able to point the function at an arbitrary template and have it created with
        # the function's permissions (see reject_untrusted_invocation).
        template_url = os.environ['STACK_TEMPLATE_URL']
        subnet_string = props.get('PrivateSubnetIds')

        cfn = boto3.client('cloudformation')
        print(f"Creating Cloudformation Stack: {stack_name}")
        response = cfn.create_stack(
            StackName=stack_name,
            TemplateURL=template_url,
            OnFailure='DELETE',
            EnableTerminationProtection=False,
            Parameters=[
                {
                'ParameterKey': 'ResourceNamePrefix',
                'ParameterValue': props.get('ResourceNamePrefix')
                },
                {
                'ParameterKey': 'CustomResourceS3Bucket',
                'ParameterValue': props.get('CustomResourceS3Bucket')
                },      
                {
                'ParameterKey': 'EKSClusterName',
                'ParameterValue': props.get('EKSClusterName')
                },                
                {
                'ParameterKey': 'TrainingMetricLevel',
                'ParameterValue': props.get('TrainingMetricLevel')
                },
                {
                'ParameterKey': 'TaskGovernanceMetricLevel',
                'ParameterValue': props.get('TaskGovernanceMetricLevel')
                },  
                {
                'ParameterKey': 'ClusterMetricLevel',
                'ParameterValue': props.get('ClusterMetricLevel')
                },
                {
                'ParameterKey': 'NodeMetricLevel',
                'ParameterValue': props.get('NodeMetricLevel')
                },
                {
                'ParameterKey': 'AcceleratedComputeMetricLevel',
                'ParameterValue': props.get('AcceleratedComputeMetricLevel')
                },
                {
                'ParameterKey': 'ScalingMetricLevel',
                'ParameterValue': props.get('ScalingMetricLevel')
                },
                {
                'ParameterKey': 'NetworkMetricLevel',
                'ParameterValue': props.get('NetworkMetricLevel')
                },
                {
                'ParameterKey': 'RayMetricLevel',
                'ParameterValue': props.get('RayMetricLevel')
                },
                {
                'ParameterKey': 'Logging',
                'ParameterValue': props.get('Logging')
                },
                {
                'ParameterKey': 'VpcId',
                'ParameterValue': props.get('VpcId')
                },
                {
                'ParameterKey': 'SecurityGroupId',
                'ParameterValue': props.get('SecurityGroupId')
                },                
                {
                'ParameterKey': 'PrivateSubnetIds',
                'ParameterValue': subnet_string
                },           
                {
                'ParameterKey': 'GrafanaWorkspaceName',
                'ParameterValue': props.get('GrafanaWorkspaceName')
                }, 
                {
                'ParameterKey': 'GrafanaWorkspaceId',
                'ParameterValue': props.get('GrafanaWorkspaceId')
                },
                {
                'ParameterKey': 'GrafanaWorkspaceArn',
                'ParameterValue': props.get('GrafanaWorkspaceArn')
                },                
                {
                'ParameterKey': 'PrometheusWorkspaceId',
                'ParameterValue': props.get('PrometheusWorkspaceId')
                },           
                {
                'ParameterKey': 'PrometheusWorkspaceArn',
                'ParameterValue': props.get('PrometheusWorkspaceArn')
                },
                {
                'ParameterKey': 'PrometheusWorkspaceEndpoint',
                'ParameterValue': props.get('PrometheusWorkspaceEndpoint')
                },           
                {
                'ParameterKey': 'HyperPodObservabilityRole',
                'ParameterValue': props.get('HyperPodObservabilityRole')
                },
                {
                'ParameterKey': 'GrafanaRole',
                'ParameterValue': props.get('GrafanaRole')
                }, 
                {
                'ParameterKey': 'CreateHyperPodObservabilityRole',
                'ParameterValue': props.get('CreateHyperPodObservabilityRole')
                },
                {
                'ParameterKey': 'CreateGrafanaRole',
                'ParameterValue': props.get('CreateGrafanaRole')
                },                
                {
                'ParameterKey': 'CreatePrometheusWorkspace',
                'ParameterValue': props.get('CreatePrometheusWorkspace')
                },                
                {
                'ParameterKey': 'CreateGrafanaWorkspace',
                'ParameterValue': props.get('CreateGrafanaWorkspace')
                },
                {
                'ParameterKey': 'IsRIG',
                'ParameterValue': props.get('IsRIG', 'false')
                },
                {
                'ParameterKey': 'ExecutionRoleName',
                'ParameterValue': props.get('ExecutionRoleName', '')
                },
            ] + optional_parameters(cfn, template_url, props),
            Capabilities=['CAPABILITY_IAM', 'CAPABILITY_NAMED_IAM', 'CAPABILITY_AUTO_EXPAND'],
            # Create: a brand new stack, so an empty list (parent has no tags, or the read
            # failed and parent_stack_tags returned None) is harmless -- nothing to strip.
            Tags=parent_stack_tags(cfn, event) or [],
        )
        print(f"Stack creation initiated: {response['StackId']}")
        response_data['StackId'] = response['StackId']
        return response_data
    except Exception as e:
        print(f"Failed to create Cloudformation Workspace: {str(e)}")
        raise
          
def on_update(event):
    """
    Handle Update request to update an existing Grafana Workspace
    """
    try:
        response_data = {
            "Status": "SUCCESS",
            "Reason": "Observability Stack updated successfully"
        }
        print(f"Request received for Updation of CFN")
        props = event.get('ResourceProperties', {})
        stack_name = props.get('ResourceNamePrefix') + "-ObservabilityStack"
        # The template to deploy comes from the function's environment, set by the stack, not from the invocation
        # event: a caller must not be able to point the function at an arbitrary template and have it created with
        # the function's permissions (see reject_untrusted_invocation).
        template_url = os.environ['STACK_TEMPLATE_URL']
        subnet_string = props.get('PrivateSubnetIds')

        cfn = boto3.client('cloudformation')
        # Update: Tags=[] would tell CloudFormation to remove every stack-level tag, so when
        # the parent tags can't be read (None) the Tags kwarg is omitted below and the child
        # stack keeps its current tags, rather than being stripped on a transient read failure.
        update_tags = parent_stack_tags(cfn, event)
        print(f"Updating Cloudformation Stack: {stack_name}")
        response = cfn.update_stack(
            StackName=stack_name,
            TemplateURL=template_url,
            Parameters=[
                {
                'ParameterKey': 'ResourceNamePrefix',
                'ParameterValue': props.get('ResourceNamePrefix')
                },
                {
                'ParameterKey': 'CustomResourceS3Bucket',
                'ParameterValue': props.get('CustomResourceS3Bucket')
                },
                {
                'ParameterKey': 'EKSClusterName',
                'ParameterValue': props.get('EKSClusterName')
                },                
                {
                'ParameterKey': 'TrainingMetricLevel',
                'ParameterValue': props.get('TrainingMetricLevel')
                },
                {
                'ParameterKey': 'TaskGovernanceMetricLevel',
                'ParameterValue': props.get('TaskGovernanceMetricLevel')
                },  
                {
                'ParameterKey': 'ClusterMetricLevel',
                'ParameterValue': props.get('ClusterMetricLevel')
                },
                {
                'ParameterKey': 'NodeMetricLevel',
                'ParameterValue': props.get('NodeMetricLevel')
                },
                {
                'ParameterKey': 'AcceleratedComputeMetricLevel',
                'ParameterValue': props.get('AcceleratedComputeMetricLevel')
                },
                {
                'ParameterKey': 'ScalingMetricLevel',
                'ParameterValue': props.get('ScalingMetricLevel')
                },
                {
                'ParameterKey': 'NetworkMetricLevel',
                'ParameterValue': props.get('NetworkMetricLevel')
                },
                {
                'ParameterKey': 'RayMetricLevel',
                'ParameterValue': props.get('RayMetricLevel')
                },
                {
                'ParameterKey': 'Logging',
                'ParameterValue': props.get('Logging')
                },
                {
                'ParameterKey': 'VpcId',
                'ParameterValue': props.get('VpcId')
                },
                {
                'ParameterKey': 'SecurityGroupId',
                'ParameterValue': props.get('SecurityGroupId')
                },                
                {
                'ParameterKey': 'PrivateSubnetIds',
                'ParameterValue': subnet_string
                },           
                {
                'ParameterKey': 'GrafanaWorkspaceName',
                'ParameterValue': props.get('GrafanaWorkspaceName')
                }, 
                {
                'ParameterKey': 'GrafanaWorkspaceId',
                'ParameterValue': props.get('GrafanaWorkspaceId')
                },
                {
                'ParameterKey': 'GrafanaWorkspaceArn',
                'ParameterValue': props.get('GrafanaWorkspaceArn')
                },                
                {
                'ParameterKey': 'PrometheusWorkspaceId',
                'ParameterValue': props.get('PrometheusWorkspaceId')
                },           
                {
                'ParameterKey': 'PrometheusWorkspaceArn',
                'ParameterValue': props.get('PrometheusWorkspaceArn')
                },
                {
                'ParameterKey': 'PrometheusWorkspaceEndpoint',
                'ParameterValue': props.get('PrometheusWorkspaceEndpoint')
                },           
                {
                'ParameterKey': 'HyperPodObservabilityRole',
                'ParameterValue': props.get('HyperPodObservabilityRole')
                },
                {
                'ParameterKey': 'GrafanaRole',
                'ParameterValue': props.get('GrafanaRole')
                }, 
                {
                'ParameterKey': 'CreateHyperPodObservabilityRole',
                'ParameterValue': props.get('CreateHyperPodObservabilityRole')
                },
                {
                'ParameterKey': 'CreateGrafanaRole',
                'ParameterValue': props.get('CreateGrafanaRole')
                },                
                {
                'ParameterKey': 'CreatePrometheusWorkspace',
                'ParameterValue': props.get('CreatePrometheusWorkspace')
                },                
                {
                'ParameterKey': 'CreateGrafanaWorkspace',
                'ParameterValue': props.get('CreateGrafanaWorkspace')
                },
                {
                'ParameterKey': 'IsRIG',
                'ParameterValue': props.get('IsRIG', 'false')
                },
                {
                'ParameterKey': 'ExecutionRoleName',
                'ParameterValue': props.get('ExecutionRoleName', '')
                },
            ] + optional_parameters(cfn, template_url, props, event),
            Capabilities=['CAPABILITY_IAM', 'CAPABILITY_NAMED_IAM', 'CAPABILITY_AUTO_EXPAND'],
            **({'Tags': update_tags} if update_tags is not None else {}),
        )
        print(f"Stack creation initiated: {response['StackId']}")
        response_data['StackId'] = response['StackId']
        return response_data
    except ClientError as e:
        # A property change (e.g. HyperPodClusterName) that leaves the nested stack's template and parameters as they
        # are is a no-op for CloudFormation, not a failure.
        if 'No updates are to be performed' in str(e):
            print(f"No updates to the observability stack: {str(e)}")
            # The main stack reads the StackId attribute.
            response_data['StackId'] = cfn.describe_stacks(StackName=stack_name)['Stacks'][0]['StackId']
            return response_data
        print(f"Failed to create Cloudformation Workspace: {str(e)}")
        raise
    except Exception as e:
        print(f"Failed to create Cloudformation Workspace: {str(e)}")
        raise

def on_delete(event):
    """
    Handle Delete request to delete a Grafana Workspace
    """
    try:
        response_data = {
            "Status": "SUCCESS",
            "Reason": "Observability Stack deleted successfully"
        }
        print(f"Request received for Deletion of CFN")
        props = event.get('ResourceProperties', {})
        stack_name = props.get('ResourceNamePrefix') + "-ObservabilityStack"
        cfn = boto3.client('cloudformation')
        cfn.delete_stack(
            StackName=stack_name
        )
        # Wait for stack to be deleted
        while True:
            response = cfn.describe_stacks(StackName=stack_name)
            status = response['Stacks'][0]['StackStatus']
            print(f"Waiting for stack {stack_name} to be deleted, current status: {status}")
            if status in ['DELETE_COMPLETE']:
                break
            elif status in ['DELETE_FAILED', 'ROLLBACK_FAILED']:
                raise Exception(f"Stack deletion failed: {status}")
            time.sleep(10)

    except Exception as e:
        print(f"Failed to delete Observability stack: {str(e)}")
        if "does not exist" in str(e):
            return response_data
        else:
            raise e
