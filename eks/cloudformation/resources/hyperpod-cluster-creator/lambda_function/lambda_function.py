import boto3
import botocore
import cfnresponse
import os
import json
import yaml

from urllib.parse import quote

from botocore.exceptions import ClientError

class NoAliasDumper(yaml.SafeDumper):
    def ignore_aliases(self, data):
        return True
        
def lambda_handler(event, context):
    try:
        print(f"Event received: {json.dumps(event)}")
        request_type = event['RequestType']

        if request_type == 'Create':
            response_data = on_create(event)
        elif request_type == 'Update':
            response_data = on_create(event)
        elif request_type == 'Delete':
            response_data = on_delete(event)
        else:
            raise ValueError(f"Unsupported request type: {request_type}")

        cfnresponse.send(event, context, cfnresponse.SUCCESS, response_data)
    except Exception as e:
        print(f"Exception: {str(e)}")
        cfnresponse.send(event, context, cfnresponse.FAILED, {'Reason': str(e)})

def combine_settings(settings_prefix="INSTANCE_GROUP_SETTINGS"):
    """
    Combine all settings with the given prefix into a single array
    
    Parameters:
    settings_prefix (str): The prefix for environment variables to look for (e.g., "INSTANCE_GROUP_SETTINGS", "RIG_SETTINGS")
    
    Returns:
    list: Combined settings from all environment variables with the specified prefix
    """
    combined_settings = []
    
    # Get number of instance groups from environment variable or default to 20
    num_groups = int(os.environ.get('NUMBER_OF_INSTANCE_GROUPS', 20))
    
    # Parse and merge each settings object
    for i in range(1, num_groups + 1):
        setting_key = f'{settings_prefix}{i}'
        if setting_key in os.environ and os.environ[setting_key] and os.environ[setting_key] != '[]':
            try:
                settings_json = json.loads(os.environ[setting_key])
                if isinstance(settings_json, list):
                    if settings_json:
                        # Process each item in settings_json
                        for item in settings_json:
                            # If the item is itself a list, extend with its contents
                            if isinstance(item, list):
                                combined_settings.extend(item)
                            else:
                                # Otherwise, just add the item directly
                                combined_settings.append(item)
                        print(f"Added settings from {setting_key}, current length: {len(combined_settings)}")
                else:
                    print(f"Warning: Expected list format for {setting_key}, but received {type(settings_json)}")
            except json.JSONDecodeError:
                print(f"Warning: Could not parse {setting_key} as JSON")
    
    return combined_settings

def enrich_instance_groups(instance_groups, isRig=False):
    """
    Enrich instance groups with additional configuration
    
    Parameters:
    instance_groups (list): List of instance group configurations to enrich
    isRig (bool): Whether this is a restricted instance group (default: False)
    """
    sagemaker_iam_role_name = os.environ.get('SAGEMAKER_IAM_ROLE_NAME')
    
    # Parse security group IDs for potential OverrideVpcConfig
    security_group_ids_str = os.environ.get('SECURITY_GROUP_IDS', '')
    security_group_ids = security_group_ids_str.split(',') if security_group_ids_str and ',' in security_group_ids_str else [security_group_ids_str] if security_group_ids_str else []
    
    # Parse subnet IDs
    private_subnet_ids_str = os.environ.get('PRIVATE_SUBNET_IDS', '')
    private_subnet_ids = private_subnet_ids_str.split(',') if private_subnet_ids_str and ',' in private_subnet_ids_str else [private_subnet_ids_str] if private_subnet_ids_str else []
    
    # Check if any instance group has TargetAvailabilityZoneId or TargetAvailabilityZoneIds
    has_target_az = any('TargetAvailabilityZoneId' in group or 'TargetAvailabilityZoneIds' in group for group in instance_groups)

    # Get subnet to AZ mapping from AWS if needed and if we have subnets
    subnet_to_az_mapping = {}
    if has_target_az and private_subnet_ids:
        try:
            ec2 = boto3.client('ec2')
            response = ec2.describe_subnets(SubnetIds=private_subnet_ids)
            for subnet in response.get('Subnets', []):
                subnet_to_az_mapping[subnet['SubnetId']] = subnet['AvailabilityZoneId']
            print(f"Retrieved subnet to AZ mapping: {subnet_to_az_mapping}")
        except Exception as e:
            print(f"Warning: Could not retrieve subnet to AZ mapping: {str(e)}")
    
    for instance_group in instance_groups:
        # Only add parameters if they are provided and not already in the configuration
        if sagemaker_iam_role_name and 'ExecutionRole' not in instance_group:
            instance_group['ExecutionRole'] = sagemaker_iam_role_name
            
        # Add lifecycle script configuration if not a RIG and not already present
        if not isRig:
            s3_bucket_name = os.environ.get('S3_BUCKET_NAME')
            on_create_path = os.environ.get('ON_CREATE_PATH')
            on_init_complete_path = os.environ.get('ON_INIT_COMPLETE_PATH')

            # If IG has a LifeCycleConfig with all empty values, it means the user
            # explicitly overrode this IG to "default only, no extensions".
            # Remove it so it doesn't get sent to the API with empty strings,
            # and skip inheriting the global LCS config.
            existing_lcs = instance_group.get('LifeCycleConfig')
            if existing_lcs is not None and not any(existing_lcs.values()):
                del instance_group['LifeCycleConfig']

            if s3_bucket_name and 'LifeCycleConfig' not in instance_group and existing_lcs is None:
                lifecycle_config = {}
                path_source = on_create_path or on_init_complete_path

                if path_source:
                    # Split path into directory and filename in one pass
                    directory, filename = (path_source.rsplit('/', 1) if '/' in path_source
                                           else ('', path_source))

                    lifecycle_config['SourceS3Uri'] = (f's3://{s3_bucket_name}/{directory}'
                                                       if directory else f's3://{s3_bucket_name}')

                    if on_create_path:
                        lifecycle_config['OnCreate'] = filename
                    elif on_init_complete_path:
                        lifecycle_config['OnInitComplete'] = filename

                    instance_group['LifeCycleConfig'] = lifecycle_config

                else:
                    # Allowlisted Slurm customers can create clusters with only SourceS3Uri
                    # in their LifeCycleConfig, without specifying OnCreate or OnInitComplete
                    # hooks. This lets the SageMaker platform apply its own default lifecycle
                    # management for the cluster. The SageMaker API enforces an allowlist on
                    # the backend, so non-allowlisted customers will get a validation error
                    # if this flag is set. This flag is controlled by Console via a feature
                    # flag and should never be set to true by default.
                    is_source_s3_uri_only_enabled = os.environ.get('ENABLE_SOURCE_S3_URI_ONLY', 'false').lower() == 'true'
                    is_slurm_orchestrator = os.environ.get('ORCHESTRATOR_TYPE', 'EKS') == 'SLURM'

                    if is_source_s3_uri_only_enabled and is_slurm_orchestrator:
                        lifecycle_config['SourceS3Uri'] = f's3://{s3_bucket_name}'
                        instance_group['LifeCycleConfig'] = lifecycle_config
        # Check if OverrideVpcConfig already exists
        if 'OverrideVpcConfig' in instance_group:
            # Only update the Subnets part, keep existing SecurityGroupIds if present
            if 'SecurityGroupIds' not in instance_group['OverrideVpcConfig']:
                instance_group['OverrideVpcConfig']['SecurityGroupIds'] = security_group_ids
        
        # Check if instance group has TargetAvailabilityZoneIds (plural)
        if 'TargetAvailabilityZoneIds' in instance_group:
            if not subnet_to_az_mapping or not security_group_ids:
                raise ValueError("When using TargetAvailabilityZoneIds, both subnet mappings and security group IDs must be provided")

            target_azs = instance_group['TargetAvailabilityZoneIds']
            print(f"Instance group has TargetAvailabilityZoneIds: {target_azs}")

            # Find the first subnet in each target AZ
            target_subnets = []
            for target_az in target_azs:
                for subnet_id, az in subnet_to_az_mapping.items():
                    if az == target_az:
                        target_subnets.append(subnet_id)
                        break
                else:
                    print(f"Warning: No subnet found in AZ {target_az}")

            if target_subnets:
                print(f"Found subnets {target_subnets} for AZs {target_azs}")

                if 'OverrideVpcConfig' in instance_group:
                    if 'SecurityGroupIds' not in instance_group['OverrideVpcConfig']:
                        instance_group['OverrideVpcConfig']['SecurityGroupIds'] = security_group_ids
                    instance_group['OverrideVpcConfig']['Subnets'] = target_subnets
                    print(f"Updated Subnets in existing OverrideVpcConfig: {instance_group['OverrideVpcConfig']}")
                else:
                    instance_group['OverrideVpcConfig'] = {
                        'SecurityGroupIds': security_group_ids,
                        'Subnets': target_subnets
                    }
                    print(f"Created new OverrideVpcConfig: {instance_group['OverrideVpcConfig']}")

            del instance_group['TargetAvailabilityZoneIds']
            print(f"Removed TargetAvailabilityZoneIds from instance group after processing")

        # Check if instance group has TargetAvailabilityZoneId (singular)
        elif 'TargetAvailabilityZoneId' in instance_group:
            if not subnet_to_az_mapping or not security_group_ids:
                raise ValueError("When using TargetAvailabilityZoneId, both subnet mappings and security group IDs must be provided")
            
            target_az = instance_group['TargetAvailabilityZoneId']
            print(f"Instance group has TargetAvailabilityZoneId: {target_az}")
            
            # Find the first subnet in the target AZ
            target_subnet = None
            for subnet_id, az in subnet_to_az_mapping.items():
                if az == target_az:
                    target_subnet = subnet_id
                    break
            
            if target_subnet:
                print(f"Found subnet {target_subnet} in AZ {target_az}")
                
                # Check if OverrideVpcConfig already exists
                if 'OverrideVpcConfig' in instance_group:
                    # Only update the Subnets part, keep existing SecurityGroupIds if present
                    if 'SecurityGroupIds' not in instance_group['OverrideVpcConfig']:
                        instance_group['OverrideVpcConfig']['SecurityGroupIds'] = security_group_ids
                    
                    # Update the Subnets with the target subnet
                    instance_group['OverrideVpcConfig']['Subnets'] = [target_subnet]
                    print(f"Updated Subnets in existing OverrideVpcConfig: {instance_group['OverrideVpcConfig']}")
                else:
                    # Create new OverrideVpcConfig
                    instance_group['OverrideVpcConfig'] = {
                        'SecurityGroupIds': security_group_ids,
                        'Subnets': [target_subnet]
                    }
                    print(f"Created new OverrideVpcConfig: {instance_group['OverrideVpcConfig']}")
                
                # Remove the TargetAvailabilityZoneId key after processing to prevent it from being sent to the API
                del instance_group['TargetAvailabilityZoneId']
                print(f"Removed TargetAvailabilityZoneId from instance group after processing")
            else:
                print(f"Warning: No subnet found in AZ {target_az}")
                del instance_group['TargetAvailabilityZoneId']
                print(f"Removed TargetAvailabilityZoneId from instance group after processing")
    
    return instance_groups

def get_tiered_storage_config_from_env():
    """
    Get tiered storage configuration from environment variables
    
    Expected format:
    {
        "InstanceMemoryAllocationPercentage": Integer (0-100),
        "Mode": String ("Enabled" or "Disabled")
    }
    
    Returns:
    dict: Tiered storage configuration dictionary, or None if not provided or invalid
    """
    tiered_storage_config_str = os.environ.get('TIERED_STORAGE_CONFIG', '')
    
    if tiered_storage_config_str:
        try:
            tiered_storage_config = json.loads(tiered_storage_config_str)
            print(f"Parsed tiered storage config: {tiered_storage_config}")
            
            # Validate the structure
            if not isinstance(tiered_storage_config, dict):
                print(f"Error: TieredStorageConfig must be a dictionary, got {type(tiered_storage_config)}")
                return None
            
            # Validate required fields
            if 'InstanceMemoryAllocationPercentage' in tiered_storage_config:
                percentage = tiered_storage_config['InstanceMemoryAllocationPercentage']
                if not isinstance(percentage, int) or percentage < 0 or percentage > 100:
                    print(f"Error: InstanceMemoryAllocationPercentage must be an integer between 0 and 100, got {percentage}")
                    return None
            
            if 'Mode' in tiered_storage_config:
                mode = tiered_storage_config['Mode']
                if mode not in ['Enable', 'Disable']:
                    print(f"Error: Mode must be 'Enable' or 'Disable', got {mode}")
                    return None
            
            # Check for unexpected fields
            valid_fields = {'InstanceMemoryAllocationPercentage', 'Mode'}
            unexpected_fields = set(tiered_storage_config.keys()) - valid_fields
            if unexpected_fields:
                print(f"Warning: Unexpected fields in TieredStorageConfig: {unexpected_fields}")
            
            return tiered_storage_config
        except json.JSONDecodeError as e:
            print(f"Error parsing tiered storage config JSON: {str(e)}")
            return None
    
    return None

# The cluster tag naming the stack that sets up the cluster's observability. SETUP_STACK_TAG (Slurm, when the stack sets
# up observability after the cluster) creates the cluster with it, so the console shows the setup in progress from the
# start; the setup stack's launcher then sets it to the setup stack's ID.
SETUP_STACK_TAG_KEY = 'hyperpod-cluster-extensions-stack'


def get_tags_from_env():
    """
    Get tags from environment variables and automatically add required SageMaker tag for HPTO

    - In JSON format: `CLUSTER_TAGS=[{"Key":"Environment","Value":"Production"}]`
    - Or as key-value pairs: `CLUSTER_TAGS=Environment=Production,Team=MLOps`
    
    Returns:
    list: List of tags dictionaries with Key and Value pairs
    """
    tags = []
    tags_str = os.environ.get('CLUSTER_TAGS', '')
    
    if tags_str:
        try:
            # Try parsing as JSON
            tag_list = json.loads(tags_str)
            if isinstance(tag_list, list):
                tags = tag_list
            elif isinstance(tag_list, dict):
                # Convert dict format to list of Key/Value dictionaries
                tags = [{'Key': k, 'Value': v} for k, v in tag_list.items()]
        except json.JSONDecodeError:
            # If not valid JSON, try parsing as comma-separated key=value pairs
            try:
                tag_pairs = tags_str.split(',')
                for pair in tag_pairs:
                    if '=' in pair:
                        key, value = pair.split('=', 1)
                        tags.append({'Key': key.strip(), 'Value': value.strip()})
            except Exception as e:
                print(f"Error parsing tags string: {str(e)}")
    
    # Check if HPTO is enabled and automatically add SageMaker=true tag if needed
    # The main stack only passes 'true' when EnableHPTrainingOperatorFeatureCondition is met
    is_hpto_enabled = os.environ.get('ENABLE_HP_TRAINING_OPERATOR_FEATURE', 'false').lower() == 'true'
    
    if is_hpto_enabled:
        # Check if SageMaker tag already exists
        sagemaker_tag_exists = False
        for tag in tags:
            if tag.get('Key') == 'SageMaker':
                sagemaker_tag_exists = True
                if tag.get('Value') != 'true':
                    print(f"Warning: SageMaker tag exists with value '{tag.get('Value')}', but HPTO requires 'true'")
                    # Update the existing tag to 'true'
                    tag['Value'] = 'true'
                    print("Updated SageMaker tag value to 'true' for HPTO compatibility")
                else:
                    print("SageMaker=true tag already present")
                break
        
        # Add SageMaker=true tag if it doesn't exist
        if not sagemaker_tag_exists:
            tags.append({'Key': 'SageMaker', 'Value': 'true'})
            print("Added required SageMaker=true tag as HP training operator requires it.")

    setup_stack_tag = os.environ.get('SETUP_STACK_TAG', '')
    if setup_stack_tag:
        tags = [tag for tag in tags if tag.get('Key') != SETUP_STACK_TAG_KEY]
        tags.append({'Key': SETUP_STACK_TAG_KEY, 'Value': setup_stack_tag})
    
    return tags

def get_accounting_database_config_from_env():
    """
    Parse the external Slurm accounting database config from the ACCOUNTING_DATABASE_CONFIG env var
    (a JSON object set by the console). Returns a dict shaped for the CreateCluster
    Orchestrator.Slurm.AccountingDatabase property, or None when not configured.

    Endpoint and SecretArn are required; Port and Name are optional (the service defaults them to
    3306 / slurm_acct_db). Credentials are never handled here -- only the Secrets Manager ARN.
    """
    config_str = os.environ.get('ACCOUNTING_DATABASE_CONFIG', '')
    if not config_str:
        return None
    try:
        config = json.loads(config_str)
    except json.JSONDecodeError as e:
        print(f"Error parsing ACCOUNTING_DATABASE_CONFIG: {e}")
        return None

    endpoint = config.get('Endpoint')
    secret_arn = config.get('SecretArn')
    if not endpoint or not secret_arn:
        print("ACCOUNTING_DATABASE_CONFIG missing required Endpoint/SecretArn; skipping accounting database")
        return None

    accounting_database = {
        'Endpoint': endpoint,
        'SecretArn': secret_arn,
    }
    port = config.get('Port')
    if port is not None:
        try:
            accounting_database['Port'] = int(port)
        except (TypeError, ValueError):
            print(f"ACCOUNTING_DATABASE_CONFIG has invalid Port: {port!r}; skipping accounting database")
            return None
    if config.get('Name'):
        accounting_database['Name'] = config['Name']
    return accounting_database

def create_hyperpod_cluster(instance_groups):
    """
    Create a SageMaker HyperPod cluster
    """
    # Get cluster parameters from environment variables
    cluster_name = os.environ.get('HYPER_POD_CLUSTER_NAME')
    if not cluster_name:
        raise ValueError("HYPER_POD_CLUSTER_NAME environment variable is required")
    
    node_recovery = os.environ.get('NODE_RECOVERY')
    if not node_recovery:
        raise ValueError("NODE_RECOVERY environment variable is required")
    if node_recovery not in ['Automatic', 'None']:
        raise ValueError("NODE_RECOVERY must be either 'Automatic' or 'None'")
        
    # Check if we're using SLURM orchestrator
    orchestrator_type = __get_orchestrator_type()
    if orchestrator_type == 'SLURM':
        # Check if we're using the new API fields (SlurmConfig already exists in instance groups)
        using_new_api = any('SlurmConfig' in group for group in instance_groups) if instance_groups else False
        
        if not using_new_api:
            # Upload provisioning parameters JSON for legacy approach
            upload_slurm_provisioning_parameters_json(instance_groups)
        else:
            __override_fsx_config_in_instance_groups(instance_groups)
            __override_openzfs_config_in_instance_groups(instance_groups)
        
        
        # Remove InstanceGroupType from instance groups for SLURM
        if instance_groups:
            for instance_group in instance_groups:
                if 'InstanceGroupType' in instance_group:
                    del instance_group['InstanceGroupType']
    

    # Parse security group IDs more robustly
    security_group_ids_str = os.environ.get('SECURITY_GROUP_IDS', '')
    security_group_ids = security_group_ids_str.split(',') if security_group_ids_str and ',' in security_group_ids_str else [security_group_ids_str] if security_group_ids_str else []
    
    # Parse subnet IDs more robustly 
    private_subnet_ids_str = os.environ.get('PRIVATE_SUBNET_IDS', '')
    private_subnet_ids = private_subnet_ids_str.split(',') if private_subnet_ids_str and ',' in private_subnet_ids_str else [private_subnet_ids_str] if private_subnet_ids_str else []
    
    # Validate VPC configuration
    if not security_group_ids and orchestrator_type == 'EKS':
        raise ValueError("At least one security group ID is required")
    if not private_subnet_ids and orchestrator_type == 'EKS':
        raise ValueError("At least one subnet ID is required")
    
    # Create cluster using SageMaker API
    print(f"Creating HyperPod cluster: {cluster_name}")
    create_params = {
        'ClusterName': cluster_name,
        'NodeRecovery': node_recovery
    }
    
    # Only include VpcConfig if we have subnets
    if private_subnet_ids:
        vpc_config = {
            'SecurityGroupIds': security_group_ids,
            'Subnets': private_subnet_ids
        }
        create_params['VpcConfig'] = vpc_config
    
    # Only add orchestrator for EKS type (not for SLURM)
    if orchestrator_type != 'SLURM':
        eks_cluster_arn = os.environ.get('EKS_CLUSTER_ARN')
        if not eks_cluster_arn:
            raise ValueError("EKS_CLUSTER_ARN environment variable is required")
        orchestrator = {
            'Eks': {
                'ClusterArn': eks_cluster_arn
            }
        }
        create_params['Orchestrator'] = orchestrator
    else:
        # For SLURM orchestrator, assemble the Slurm config from whichever pieces are present.
        # (SlurmConfigStrategy is omitted on the V2/continuous path, but an external accounting
        # database may still be configured there, so build the block from both inputs.)
        slurm_config = {}

        slurm_config_strategy = os.environ.get('SLURM_CONFIG_STRATEGY', '')
        if slurm_config_strategy:
            slurm_config['SlurmConfigStrategy'] = slurm_config_strategy
            print(f"Adding Slurm orchestrator with config strategy: {slurm_config_strategy}")

        accounting_database = get_accounting_database_config_from_env()
        if accounting_database:
            slurm_config['AccountingDatabase'] = accounting_database
            print(f"Adding external accounting database to Slurm orchestrator: endpoint={accounting_database.get('Endpoint')}")

        if slurm_config:
            create_params['Orchestrator'] = {'Slurm': slurm_config}
    
    # Only add instance groups if they exist
    if instance_groups:
        create_params['InstanceGroups'] = instance_groups
    
    # Get tags if available
    tags = get_tags_from_env()
    if tags:
        create_params['Tags'] = tags
        print(f"Adding tags to cluster: {tags}")
    
    # Get restricted instance groups if available
    rig_groups = combine_settings("RIG_SETTINGS")
    if rig_groups:
        rig_groups = enrich_instance_groups(rig_groups, isRig=True)  # Only add execution role
        create_params['RestrictedInstanceGroups'] = rig_groups

    # Get tiered storage configuration if available (only for EKS orchestrator)
    if orchestrator_type != 'SLURM':
        tiered_storage_config = get_tiered_storage_config_from_env()
        if tiered_storage_config:
            create_params['TieredStorageConfig'] = tiered_storage_config
            print(f"Adding tiered storage config to EKS cluster: {tiered_storage_config}")
    else:
        # Log warning if TieredStorageConfig is provided for SLURM
        if os.environ.get('TIERED_STORAGE_CONFIG', ''):
            print("Warning: TieredStorageConfig is only supported for EKS-based HyperPod clusters and will be ignored for SLURM clusters")

    # Get restricted instance groups config if available
    rig_config_str = os.environ.get('RESTRICTED_INSTANCE_GROUPS_CONFIG', '')
    if rig_config_str:
        try:
            rig_config = json.loads(rig_config_str)
            create_params['RestrictedInstanceGroupsConfig'] = rig_config
            print(f"Adding RestrictedInstanceGroupsConfig: {rig_config}")
        except json.JSONDecodeError as e:
            print(f"Error parsing RESTRICTED_INSTANCE_GROUPS_CONFIG: {e}")

    # Add NodeProvisioningMode if provided (for both EKS and SLURM)
    node_provisioning_mode = os.environ.get('NODE_PROVISIONING_MODE', '')
    if node_provisioning_mode and node_provisioning_mode == 'Continuous':
        create_params['NodeProvisioningMode'] = node_provisioning_mode
        print(f"Adding NodeProvisioningMode: {node_provisioning_mode}")
        
        # AutoScaling and ClusterRole are only for EKS clusters
        if orchestrator_type != 'SLURM':
            autoscaler_type = os.environ.get('AUTOSCALER_TYPE')
            if autoscaler_type != 'None':
                create_params['AutoScaling'] = {
                    'Mode': 'Enable',
                    'AutoScalerType': autoscaler_type
                }
                create_params['ClusterRole'] = os.environ.get('CLUSTER_ROLE')

        
    print(f"Creating yaml with parameters: {create_params}")
    yaml_str = generate_cluster_template_yaml(create_params, cluster_name)
    template_url = upload_cluster_template_to_s3(yaml_str)        
         
    return {
        'ClusterName': cluster_name,
        'TemplateUrl': template_url,    
    }

def delete_hyperpod_cluster():
    """
    Delete a SageMaker HyperPod cluster and wait until it's fully deleted
    """
    sagemaker = boto3.client('sagemaker')
    cluster_name = os.environ.get('HYPER_POD_CLUSTER_NAME')
    
    try:
        # Check if the cluster exists
        describe_response = sagemaker.describe_cluster(ClusterName=cluster_name)
        cluster_status = describe_response.get('ClusterStatus', '')
        print(f"Current cluster status: {cluster_status}")
        
        # Delete the cluster
        print(f"Deleting HyperPod cluster: {cluster_name}")
        response = sagemaker.delete_cluster(ClusterName=cluster_name)
        print(f"Delete cluster response: {response}")
        
        # Poll until cluster is deleted
        print(f"Starting to poll for cluster deletion completion...")
        wait_time_seconds = 15  # Initial wait time between polls
        
        while True:
            try:
                describe_response = sagemaker.describe_cluster(ClusterName=cluster_name)
                cluster_status = describe_response.get('ClusterStatus', '')
                print(f"Cluster still exists. Current status: {cluster_status}")
                print(f"Waiting {wait_time_seconds} seconds before checking again...")
                import time
                time.sleep(wait_time_seconds)
            
            except ClientError as e:
                if e.response['Error']['Code'] == 'ResourceNotFound':
                    # Resource no longer exists - deletion is complete
                    print(f"Cluster {cluster_name} has been successfully deleted")
                    return {
                        'Message': f'Cluster {cluster_name} successfully deleted'
                    }
                else:
                    # For other client errors, log and re-raise
                    print(f"Client error while polling: {str(e)}")
                    raise
            except Exception as e:
                print(f"Error while polling for deletion: {str(e)}")
                raise
    
    except ClientError as e:
        if e.response['Error']['Code'] == 'ResourceNotFound':
            # Resource already doesn't exist
            print(f"Cluster {cluster_name} not found, nothing to delete")
            return {
                'Message': f'Cluster {cluster_name} not found, nothing to delete'
            }
        else:
            # For other client errors, log and re-raise
            print(f"Client error during deletion: {str(e)}")
            raise
    except Exception as e:
        print(f"Error deleting cluster: {str(e)}")
        raise


def empty_versioned_bucket(s3, bucket):
    objects = []
    try:
        for page in s3.get_paginator('list_object_versions').paginate(Bucket=bucket):
            for obj in page.get('Versions', []) + page.get('DeleteMarkers', []):
                objects.append({'Key': obj['Key'], 'VersionId': obj['VersionId']})
    except ClientError as e:
        if e.response['Error']['Code'] == 'NoSuchBucket':
            return
        raise
    for i in range(0, len(objects), 1000):
        response = s3.delete_objects(Bucket=bucket, Delete={'Objects': objects[i:i + 1000], 'Quiet': True})
        if response.get('Errors'):
            raise RuntimeError(f"Failed to empty s3://{bucket}: {response['Errors'][:3]}")


def on_delete(event):
    """
    Handle Delete request to clean up files created during cluster creation
    """
    # Raises so the stack delete fails and can be retried, instead of leaving the bucket undeletable
    template_bucket = os.environ.get('CLUSTER_TEMPLATE_BUCKET_NAME')
    if template_bucket:
        empty_versioned_bucket(boto3.client('s3'), template_bucket)

    try:
        s3 = boto3.client('s3')
        bucket = os.environ.get('S3_BUCKET_NAME')
        if not bucket:
            print("S3_BUCKET_NAME environment variable not found")
            return {'Message': 'S3 bucket name not provided, nothing to delete'}
            
        deleted_files = []
        
        # Delete the cluster template yaml file
        template_key = 'hyperpod-cluster-template.yaml'

        # Stacks created before the template moved to its own bucket left it in the lifecycle bucket
        try:
            s3.delete_object(Bucket=bucket, Key=template_key)
            deleted_files.append(f"s3://{bucket}/{template_key}")
            print(f"Successfully deleted s3://{bucket}/{template_key}")
        except ClientError as e:
            if e.response['Error']['Code'] == '404':
                print(f"File s3://{bucket}/{template_key} not found, nothing to delete")
            else:
                print(f"Error checking/deleting s3://{bucket}/{template_key}: {str(e)}")
        
        # Delete provisioning parameters JSON file if it exists
        # For SLURM orchestrator, this file is uploaded during cluster creation
        orchestrator_type = __get_orchestrator_type()
        if orchestrator_type == 'SLURM':
            # Determine the path for the provisioning_parameters.json file
            on_create_path = os.environ.get('ON_CREATE_PATH', '')
            path_prefix = ""
            if on_create_path:
                path_parts = on_create_path.rsplit('/', 1)
                if len(path_parts) > 1:
                    path_prefix = path_parts[0]
            
            # Set the file key with path prefix if available
            if path_prefix:
                params_key = f"{path_prefix}/provisioning_parameters.json"
            else:
                params_key = "provisioning_parameters.json"
                
            try:
                s3.delete_object(Bucket=bucket, Key=params_key)
                deleted_files.append(f"s3://{bucket}/{params_key}")
                print(f"Successfully deleted s3://{bucket}/{params_key}")
            except ClientError as e:
                if e.response['Error']['Code'] == '404':
                    print(f"File s3://{bucket}/{params_key} not found, nothing to delete")
                else:
                    print(f"Error checking/deleting s3://{bucket}/{params_key}: {str(e)}")
        
        if deleted_files:
            return {'Message': f'Successfully deleted files: {", ".join(deleted_files)}'}
        else:
            return {'Message': 'No files found to delete'}
            
    except Exception as e:
        print(f"Error in on_delete: {str(e)}")
        # Don't raise the exception, just return a message about it
        # This ensures CloudFormation deletion continues even if file cleanup fails
        return {'Message': f'Error deleting files: {str(e)}'}

def on_create(event):
    """
    Handle Create request to create a new HyperPod cluster
    """
    try:
        # Initialize response data
        response_data = {
            "Status": "SUCCESS",
            "Reason": "HyperPod cluster creation initiated successfully"
        }
        
        # Combine instance group settings
        instance_groups = combine_settings("INSTANCE_GROUP_SETTINGS")
        
        # Enrich instance groups with additional configuration
        if instance_groups:
            instance_groups = enrich_instance_groups(instance_groups, isRig=False)
        
        # Create the HyperPod cluster
        cluster_info = create_hyperpod_cluster(instance_groups)
        
        # Update response data with cluster information
        response_data.update(cluster_info)
        
        # Add status information
        response_data.update({
            'ClusterStatus': 'Creating',
            'Message': f'Cluster {cluster_info["ClusterName"]} creation initiated'
        })
        
        return response_data
        
    except Exception as e:
        print(f"Failed to create HyperPod cluster: {str(e)}")
        raise

def __get_orchestrator_type():
    """
    Get the orchestrator type from environment variables
    
    Returns:
    str: Orchestrator type ('EKS' or 'SLURM')
    """
    return os.environ.get('ORCHESTRATOR_TYPE', 'EKS')

def __override_fsx_config_in_instance_groups(instance_groups):
    """
    Add FSx configuration in InstanceStorageConfigs when FSx environment variables are provided.
    This handles the case where CreateFsxStack=true and FSx outputs need to be used for FsxLustreConfig
    or existing FSx configuration from the FileSystemId should be provided to FsxLustreConfig.
    
    Parameters:
    instance_groups (list): List of instance group configurations
    """
    if not instance_groups:
        return
    
    # Get FSx configuration from environment variables (from FSx stack outputs)
    enabled_fsx = os.environ.get('ENABLED_FSX', 'false').lower() == 'true'
    fsx_dns_name = os.environ.get('FSX_DNS_NAME', '')
    fsx_mount_name = os.environ.get('FSX_MOUNT_NAME', '')
    
    # Only process if FSx is enabled and we have values from FSx stack
    if not enabled_fsx or not fsx_dns_name or not fsx_mount_name:
        return
    
    for instance_group in instance_groups:
        instance_storage_configs = instance_group.get('InstanceStorageConfigs', [])
        
        # Find if FsxLustreConfig already exists
        fsx_config_found = False
        for storage_config in instance_storage_configs:
            if 'FsxLustreConfig' in storage_config:
                # Override with values from FSx stack outputs
                storage_config['FsxLustreConfig']['DnsName'] = fsx_dns_name
                storage_config['FsxLustreConfig']['MountName'] = fsx_mount_name
                fsx_config_found = True
        
        # If FsxLustreConfig doesn't exist, add it
        if not fsx_config_found:
            fsx_lustre_config = {
                'DnsName': fsx_dns_name,
                'MountName': fsx_mount_name
            }
            # Add to existing InstanceStorageConfigs or create new one
            if instance_storage_configs:
                instance_storage_configs.append({'FsxLustreConfig': fsx_lustre_config})
            else:
                instance_group['InstanceStorageConfigs'] = [{'FsxLustreConfig': fsx_lustre_config}]
            print(f"Added FsxLustreConfig to instance group {instance_group.get('InstanceGroupName')} with FSx stack outputs: DnsName={fsx_dns_name}, MountName={fsx_mount_name}")

def __override_openzfs_config_in_instance_groups(instance_groups):
    """
    Add FSx for OpenZFS configuration in InstanceStorageConfigs when OpenZFS environment variables are provided.
    This handles the case where CreateOpenZfsStack=true and the OpenZFS stack output (new or existing
    file system) needs to be used for FsxOpenZfsConfig.

    Parameters:
    instance_groups (list): List of instance group configurations
    """
    if not instance_groups:
        return

    # Get OpenZFS configuration from environment variables (from OpenZFS stack outputs)
    enabled_openzfs = os.environ.get('ENABLED_OPENZFS', 'false').lower() == 'true'
    openzfs_dns_name = os.environ.get('OPENZFS_DNS_NAME', '')
    openzfs_mount_path = os.environ.get('OPENZFS_MOUNT_PATH', '') or '/home'

    # Only process if OpenZFS is enabled and we have a value from the OpenZFS stack
    if not enabled_openzfs or not openzfs_dns_name:
        return

    for instance_group in instance_groups:
        instance_storage_configs = instance_group.get('InstanceStorageConfigs', [])

        # Find if FsxOpenZfsConfig already exists
        openzfs_config_found = False
        for storage_config in instance_storage_configs:
            if 'FsxOpenZfsConfig' in storage_config:
                # Override with values from OpenZFS stack outputs
                storage_config['FsxOpenZfsConfig']['DnsName'] = openzfs_dns_name
                storage_config['FsxOpenZfsConfig']['MountPath'] = openzfs_mount_path
                openzfs_config_found = True

        # If FsxOpenZfsConfig doesn't exist, add it
        if not openzfs_config_found:
            openzfs_config = {
                'DnsName': openzfs_dns_name,
                'MountPath': openzfs_mount_path
            }
            # Add to existing InstanceStorageConfigs or create new one
            if instance_storage_configs:
                instance_storage_configs.append({'FsxOpenZfsConfig': openzfs_config})
            else:
                instance_group['InstanceStorageConfigs'] = [{'FsxOpenZfsConfig': openzfs_config}]
            print(f"Added FsxOpenZfsConfig to instance group {instance_group.get('InstanceGroupName')} with OpenZFS stack outputs: DnsName={openzfs_dns_name}, MountPath={openzfs_mount_path}")

def __get_provisioning_parameters_file(instance_groups):
    config_data = {
        "version": "1.0.0",
        "workload_manager": "slurm",
        "login_group": "my-login-group",
        "worker_groups": []
    }
    login_group = []
    compute_group = []
    controller_group = []
    compute_group_to_type = {}
    
    for instance_group in instance_groups:
        if "Login" == instance_group.get("InstanceGroupType"):
            login_group.append(instance_group["InstanceGroupName"])
        elif "Compute" == instance_group.get("InstanceGroupType"):
            compute_group.append(instance_group["InstanceGroupName"])
            compute_group_to_type[instance_group["InstanceGroupName"]] = instance_group["InstanceType"]
        elif "Controller" == instance_group.get("InstanceGroupType"):
            controller_group.append(instance_group["InstanceGroupName"])
        else:
            raise Exception(f"invalid type for instance group {instance_group['InstanceGroupName']}")

    if len(login_group) > 1 or len(controller_group) != 1:
        raise Exception(f"wrong number of instance group for login and controller type with config {instance_groups}")
    config_data = {
        "version": "1.0.0",
        "workload_manager": "slurm",
        "controller_group": controller_group[0],
        "worker_groups": [{"instance_group_name": groupName, "partition_name": compute_group_to_type[groupName]} for groupName in compute_group]
    }
    if login_group:
        config_data["login_group"] = login_group[0]
    enabled_fsx = os.environ.get('ENABLED_FSX', 'false').lower() == 'true'
    if enabled_fsx:
        config_data["fsx_dns_name"] = os.environ.get('FSX_DNS_NAME', '')
        config_data["fsx_mountname"] = os.environ.get('FSX_MOUNT_NAME', '')
        
        # Check if FSX values are provided
        if not config_data["fsx_dns_name"] or not config_data["fsx_mountname"]:
            print("Warning: FSX is enabled but FSX_DNS_NAME or FSX_MOUNT_NAME is missing")

    return json.dumps(config_data, indent=2)


def upload_slurm_provisioning_parameters_json(instance_groups):
    """
    Upload the generated provisioning_parameters json file, this file needs to reference the instanceGroup name.
    """
    if "SLURM" != __get_orchestrator_type():
        return
    s3 = boto3.client('s3')
    s3_bucket_name = os.environ.get("S3_BUCKET_NAME", "")
    if not s3_bucket_name:
        print("No S3 bucket provided, skipping provisioning parameters upload")
        return
    on_create_path = os.environ.get('ON_CREATE_PATH', '')
    
    # Get path prefix from ON_CREATE_PATH if available
    path_prefix = ""
    if on_create_path:
        path_parts = on_create_path.rsplit('/', 1)
        if len(path_parts) > 1:
            path_prefix = path_parts[0]
    
    # Set the file key with path prefix if available
    if path_prefix:
        s3_file_key = f"{path_prefix}/provisioning_parameters.json"
    else:
        s3_file_key = "provisioning_parameters.json"
    
    s3.put_object(
        Bucket=s3_bucket_name,
        Key=s3_file_key,
        Body=__get_provisioning_parameters_file(instance_groups)
    )
    print(f"Uploaded provisioning_parameters.json to s3://{s3_bucket_name}/{s3_file_key}")

def generate_cluster_template_yaml(create_params, cluster_name):
    template = {
        "AWSTemplateFormatVersion": "2010-09-09",
        "Resources": {
            "NewHyperPodCluster": {
                "Type": "AWS::SageMaker::Cluster",
                "Properties": create_params
            }
        },
        "Outputs": {
            "HyperPodClusterArn": {
                "Description": "The ARN of the created SageMaker HyperPod cluster",
                "Value": {"Fn::GetAtt": ["NewHyperPodCluster", "ClusterArn"]}
            },
            "HyperPodClusterName": {
                "Description": "The name of the created SageMaker HyperPod cluster",
                "Value": cluster_name
            }
        }
    }
    return yaml.dump(template, sort_keys=False, default_flow_style=False, Dumper=NoAliasDumper)

def upload_cluster_template_to_s3(yaml_str):
    s3 = boto3.client('s3')
    bucket = os.environ['CLUSTER_TEMPLATE_BUCKET_NAME']
    key = 'hyperpod-cluster-template.yaml'

    response = s3.put_object(Bucket=bucket, Key=key, Body=yaml_str.encode('utf-8'), ContentType='text/yaml')
    version_id = response.get('VersionId')
    if not version_id or version_id == 'null':
        raise RuntimeError(
            f"S3 bucket {bucket} must have versioning enabled so the generated cluster template "
            "can be pinned to the exact object version that was uploaded."
        )
    return f"https://{bucket}.s3.amazonaws.com/{key}?versionId={quote(version_id, safe='')}"
