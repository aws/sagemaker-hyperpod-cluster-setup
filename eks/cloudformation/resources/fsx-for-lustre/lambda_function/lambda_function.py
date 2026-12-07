import boto3
import json
import os
import subprocess
import cfnresponse
from botocore.exceptions import ClientError
import yaml


def get_fsx_iam_role_name(cluster_name: str, region: str = None) -> str:
    """Construct FSx IAM role name, truncating to 64 chars if needed.
    Preserves the unique 8-char hex suffix in the cluster name and only
    truncates the user-provided portion."""
    IAM_ROLE_NAME_MAX_LENGTH = 64
    prefix = "FSXLCSI-"
    if region:
        full_name = f"{prefix}{cluster_name}-{region}"
    else:
        full_name = f"{prefix}{cluster_name}"
    if len(full_name) <= IAM_ROLE_NAME_MAX_LENGTH:
        return full_name
    # Cluster name format: <base>-<8hex>-eks. Preserve the unique suffix.
    parts = cluster_name.rsplit("-", 2)
    if len(parts) == 3 and len(parts[1]) == 8:
        unique_suffix = f"-{parts[1]}-{parts[2]}"
        base = parts[0]
        if region:
            available = IAM_ROLE_NAME_MAX_LENGTH - len(prefix) - len(unique_suffix) - 1 - len(region)
            return f"{prefix}{base[:available]}{unique_suffix}-{region}"
        else:
            available = IAM_ROLE_NAME_MAX_LENGTH - len(prefix) - len(unique_suffix)
            return f"{prefix}{base[:available]}{unique_suffix}"
    # Fallback for unexpected formats
    return full_name[:IAM_ROLE_NAME_MAX_LENGTH]

def lambda_handler(event, context):
    """
    Handle CloudFormation custom resource requests for managing FSx for Lustre file systems
    """
    # Echo the existing physical ID on Update and Delete. Left unset, cfnresponse uses the invocation's log
    # stream name, which changes between cold starts; CloudFormation then treats the Update as a replacement
    # and sends a cleanup Delete for the old ID, which removes the storage objects the Update just applied.
    # Create has no ID yet and keeps the log stream default, so existing resources keep their IDs.
    physical_resource_id = event.get('PhysicalResourceId')
    try: 
        request_type = event['RequestType']

        if request_type == 'Create':
            response_data = on_create(event)
        elif request_type == 'Update':
            response_data = on_update(event)
        elif request_type == 'Delete':
            response_data = on_delete(event)
        else:
            raise ValueError(f"Invalid request type: {request_type}")

        cfnresponse.send(
            event,
            context,
            cfnresponse.SUCCESS,
            response_data,
            physicalResourceId=physical_resource_id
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
            physicalResourceId=physical_resource_id
        )


def command_failed_message(error):
    """Readable text for a failed kubectl/eksctl call; the full output is already in the log."""
    cmd = error.cmd if isinstance(error.cmd, str) else ' '.join(str(part) for part in error.cmd)
    return f"Command failed with exit code {error.returncode}: {cmd}"

def write_kubeconfig(cluster_name, region):
    """
    Generate kubeconfig using boto3
    """
    # Initialize EKS client
    eks = boto3.client('eks', region_name=region)
    
    try:
        # Get cluster info
        cluster = eks.describe_cluster(name=cluster_name)['cluster']
        
        # Generate kubeconfig content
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
                'name': cluster_name
            }],
            'current-context': cluster_name,
            'preferences': {},
            'users': [{
                'name': cluster_name,
                'user': {
                    'exec': {
                        'apiVersion': 'client.authentication.k8s.io/v1beta1',
                        'command': 'aws-iam-authenticator',
                        'args': [
                            'token',
                            '-i',
                            cluster_name
                        ]
                    }
                }
            }]
        }
        
        # Use /tmp instead of ~/.kube
        kubeconfig_dir = '/tmp/.kube'
        os.makedirs(kubeconfig_dir, exist_ok=True)
        kubeconfig_path = os.path.join(kubeconfig_dir, 'config')
        
        with open(kubeconfig_path, 'w') as f:
            yaml.dump(kubeconfig, f, default_flow_style=False)
        
        # Make sure kubectl can read it
        os.chmod(kubeconfig_path, 0o600)
        
        # Set KUBECONFIG environment variable
        os.environ['KUBECONFIG'] = kubeconfig_path
        
        return True
        
    except ClientError as e:
        print(f"Error getting cluster info: {str(e)}")
        raise


def find_subnet_in_az(az_id, subnet_ids):
    """
    Find a subnet ID that is in the specified availability zone ID
    
    Args:
        az_id: The availability zone ID to search for
        subnet_ids: List of subnet IDs to search through
        
    Returns:
        The subnet ID that is in the specified AZ ID, or None if not found
    """
    if not az_id or not subnet_ids:
        return None
        
    try:
        ec2 = boto3.client('ec2', region_name=os.environ['AWS_REGION'])
        
        # Split comma-separated subnet IDs if provided as a string
        if isinstance(subnet_ids, str):
            subnet_list = [s.strip() for s in subnet_ids.split(',')]
        else:
            subnet_list = subnet_ids
            
        # Describe all subnets in the list
        response = ec2.describe_subnets(SubnetIds=subnet_list)
        
        # Find the subnet in the specified AZ ID
        for subnet in response['Subnets']:
            if subnet['AvailabilityZoneId'] == az_id:
                print(f"Found subnet {subnet['SubnetId']} in availability zone ID {az_id}")
                return subnet['SubnetId']
                
        print(f"No subnet found in availability zone ID {az_id}")
        return None
        
    except Exception as e:
        print(f"Error finding subnet in AZ ID {az_id}: {str(e)}")
        return None


def get_fsx_network_config(fsx_file_system_id, aws_region):
    """
    Get subnet ID and security group IDs from an existing FSx file system

    Args:
        fsx_file_system_id: The FSx file system ID
        aws_region: AWS region

    Returns:
        Tuple of (subnet_id, security_group_ids)
    """
    try:
        # Get FSx file system details using boto3
        fsx_client = boto3.client('fsx', region_name=aws_region)
        fsx_response = fsx_client.describe_file_systems(FileSystemIds=[fsx_file_system_id])

        if not fsx_response['FileSystems']:
            raise Exception(f"FSx file system {fsx_file_system_id} not found")

        fsx_details = fsx_response['FileSystems'][0]

        # Get network information
        subnet_id = fsx_details['SubnetIds'][0]  # Use first subnet if multiple

        # Look up security groups from the network interfaces attached to the FSx file system
        eni_ids = fsx_details.get('NetworkInterfaceIds', [])
        if not eni_ids:
            raise Exception(f"No network interfaces found for FSx file system {fsx_file_system_id}")

        ec2_client = boto3.client('ec2', region_name=aws_region)
        eni_response = ec2_client.describe_network_interfaces(NetworkInterfaceIds=eni_ids)

        sg_ids = set()
        for eni in eni_response['NetworkInterfaces']:
            for group in eni['Groups']:
                sg_ids.add(group['GroupId'])

        if not sg_ids:
            raise Exception(f"No security groups found on network interfaces for FSx file system {fsx_file_system_id}")

        security_group_ids = ','.join(sorted(sg_ids))

        return subnet_id, security_group_ids

    except Exception as e:
        print(f"Error getting FSx network configuration: {str(e)}")
        raise


LUSTRE_PORT = 988
LUSTRE_PORT_RANGE = (1018, 1023)


def _permission_covers(perm, from_port, to_port):
    """True when a security group ingress permission covers TCP from_port..to_port."""
    protocol = perm.get('IpProtocol')
    if protocol == '-1':
        return True
    if protocol != 'tcp':
        return False
    return perm.get('FromPort', -1) <= from_port and perm.get('ToPort', -1) >= to_port


def check_lustre_ingress(security_group_ids, aws_region):
    """
    Fail with a readable message when none of the file system's security groups allows
    inbound Lustre traffic. Clusters created by the setup template already have the rules;
    this catches customer-managed groups when storage is added to an existing cluster.
    """
    sg_list = [s.strip() for s in security_group_ids.split(',') if s.strip()]
    if not sg_list:
        return
    ec2 = boto3.client('ec2', region_name=aws_region)
    groups = ec2.describe_security_groups(GroupIds=sg_list)['SecurityGroups']
    permissions = [perm for group in groups for perm in group.get('IpPermissions', [])]

    if not any(_permission_covers(perm, LUSTRE_PORT, LUSTRE_PORT) for perm in permissions):
        raise Exception(
            f"Security group(s) {security_group_ids} do not allow inbound TCP {LUSTRE_PORT} for Lustre traffic. "
            f"Add inbound rules for TCP {LUSTRE_PORT} and {LUSTRE_PORT_RANGE[0]}-{LUSTRE_PORT_RANGE[1]} "
            f"from the HyperPod cluster security group, then retry."
        )
    if not any(_permission_covers(perm, *LUSTRE_PORT_RANGE) for perm in permissions):
        print(f"Warning: security group(s) {security_group_ids} allow TCP {LUSTRE_PORT} but not "
              f"{LUSTRE_PORT_RANGE[0]}-{LUSTRE_PORT_RANGE[1]}; some Lustre client operations may fail.")


def _kubectl_jsonpath(args, path):
    """
    Return a jsonpath lookup, or None when the object does not exist. Any other kubectl failure (API server
    unreachable, authorization) is raised so callers never mistake it for "absent".
    """
    result = subprocess.run(['kubectl', 'get', *args, f'-ojsonpath={path}'], capture_output=True, text=True)
    if result.returncode != 0:
        if 'NotFound' in (result.stderr or ''):
            return None
        raise Exception(f"kubectl get {' '.join(args)} failed: {(result.stderr or '').strip() or result.returncode}")
    return result.stdout.strip()


def manages_csi_service_account():
    """
    The IRSA service account for the CSI controller belongs to whoever installed the driver. When this stack
    did not install it (InstallFsxCsiDriver=false), leave the customer's service account alone on create and
    delete. Templates that predate the flag do not set the variable and keep installing.
    """
    return os.environ.get('INSTALL_FSX_CSI_DRIVER', 'true').lower() != 'false'


FSX_CSI_ADDON_NAME = 'aws-fsx-csi-driver'


def fail_if_csi_driver_already_installed(cluster_name, aws_region):
    """
    With InstallFsxCsiDriver=true the add-on creation would fail on an existing driver anyway, but only after
    Step1 had re-pointed the driver's service account. Refuse up front, before anything is touched.
    """
    eks = boto3.client('eks', region_name=aws_region)
    try:
        eks.describe_addon(clusterName=cluster_name, addonName=FSX_CSI_ADDON_NAME)
    except ClientError as e:
        if e.response.get('Error', {}).get('Code') == 'ResourceNotFoundException':
            return
        raise
    raise Exception(
        f"EKS cluster {cluster_name} already has the {FSX_CSI_ADDON_NAME} add-on. "
        f"Set InstallFsxCsiDriver=false to attach storage using the installed driver."
    )


FSX_CSI_DRIVER_NAME = 'fsx.csi.aws.com'


def fail_if_csi_driver_installed_outside_addon(cluster_name):
    """
    A Helm chart or a manual install registers the fsx.csi.aws.com CSIDriver object without going through
    the EKS add-on, so DescribeAddon does not see it. Installing the add-on on top of it collides; refuse
    up front and point the customer at InstallFsxCsiDriver=false. A missing CSIDriver means we may proceed;
    any other kubectl error is raised so we never mistake "unreadable" for "absent".
    """
    if _kubectl_jsonpath(['csidriver', FSX_CSI_DRIVER_NAME], '{.metadata.name}'):
        raise Exception(
            f"EKS cluster {cluster_name} already has the FSx CSI driver ({FSX_CSI_DRIVER_NAME}) installed "
            f"outside the EKS add-on. Set InstallFsxCsiDriver=false to attach storage using the installed driver."
        )


def owns_csi_service_account(cluster_name):
    """True when fsx-csi-controller-sa is annotated with the IAM role this Lambda creates."""
    role_arn = _kubectl_jsonpath(['sa', 'fsx-csi-controller-sa', '-n', 'kube-system'],
                                 '{.metadata.annotations.eks\\.amazonaws\\.com/role-arn}')
    return bool(role_arn) and role_arn.endswith('/' + get_fsx_iam_role_name(cluster_name))


def file_system_is_gone(fsx_file_system_id, aws_region):
    """True when the file system no longer exists or is on its way out."""
    fsx_client = boto3.client('fsx', region_name=aws_region)
    try:
        file_systems = fsx_client.describe_file_systems(FileSystemIds=[fsx_file_system_id])['FileSystems']
    except ClientError as e:
        if e.response.get('Error', {}).get('Code') == 'FileSystemNotFound':
            return True
        raise
    return not file_systems or file_systems[0].get('Lifecycle') in ('DELETING', 'FAILED')


def pods_using_claim(pvc_name, namespace):
    """Names of pods in the namespace that mount the claim; the pvc-protection finalizer blocks deletion while any exist."""
    result = subprocess.run(['kubectl', 'get', 'pods', '-n', namespace, '-ojson'], capture_output=True, text=True)
    if result.returncode != 0:
        # Fail closed: never treat a failed listing as "nothing mounts the claim".
        raise Exception(f"kubectl get pods -n {namespace} failed: {(result.stderr or '').strip() or result.returncode}")
    pods = json.loads(result.stdout or '{}').get('items', [])
    return [
        pod['metadata']['name']
        for pod in pods
        if any((volume.get('persistentVolumeClaim') or {}).get('claimName') == pvc_name
               for volume in pod.get('spec', {}).get('volumes', []))
    ]


def replace_stale_fsx_objects(fsx_file_system_id, aws_region, owned_old_id=None):
    """
    A PersistentVolume's source and a StorageClass's parameters are immutable, so objects left
    behind for a file system that no longer exists make `kubectl apply` fail. Remove them only when
    the file system they point at is gone; a live one means the cluster already has storage, and
    failing here is safer than taking its objects over. Matching objects are left alone so re-runs
    stay idempotent.

    `owned_old_id` is the file system this stack attached before an update. Objects that still point
    at it are ours to replace (subject to the pods-mounting check) even though it is still live.
    """
    current_handle = _kubectl_jsonpath(['pv', 'fsx-pv'], '{.spec.csi.volumeHandle}')
    current_sc_fs = _kubectl_jsonpath(['storageclass', 'fsx-sc'], '{.parameters.fileSystemId}')
    sc_name = _kubectl_jsonpath(['storageclass', 'fsx-sc'], '{.metadata.name}')
    claim_volume = _kubectl_jsonpath(['pvc', 'fsx-claim', '-n', 'default'], '{.spec.volumeName}')

    # On update we may legitimately replace the objects this stack created for the file system it
    # last attached, even though that file system is still live.
    owns_old = bool(owned_old_id) and (current_handle == owned_old_id or current_sc_fs == owned_old_id)

    if not owns_old:
        # r3p13: refuse to overwrite storage this stack did not create. A fsx-claim bound to a volume
        # other than our static fsx-pv (or still Pending with no volume), or a dynamic fsx-sc with no
        # fileSystemId, is the customer's own (often dynamically provisioned) storage. Applying our
        # static objects on top of it, or deleting it later, would strand or destroy their data.
        claim_is_foreign = claim_volume is not None and claim_volume != 'fsx-pv'
        sc_is_dynamic = bool(sc_name) and not current_sc_fs
        if claim_is_foreign or sc_is_dynamic:
            raise Exception(
                f"The cluster already has storage: fsx-claim/fsx-sc were not created by this stack "
                f"(a dynamically provisioned claim or a storage class with no fileSystemId). HyperPod "
                f"manages one FSx for Lustre file system per cluster; remove the existing fsx-claim, "
                f"fsx-pv and fsx-sc before attaching {fsx_file_system_id}."
            )

    # An empty jsonpath result means the field is unset, not a different file system.
    stale_pv = bool(current_handle) and current_handle != fsx_file_system_id
    stale_sc = bool(current_sc_fs) and current_sc_fs != fsx_file_system_id
    if not stale_pv and not stale_sc:
        return False

    previous_file_system_id = current_handle if stale_pv else current_sc_fs
    if not owns_old and not file_system_is_gone(previous_file_system_id, aws_region):
        raise Exception(
            f"The cluster already has FSx for Lustre file system {previous_file_system_id} attached "
            f"(fsx-pv/fsx-sc). HyperPod manages one file system per cluster; delete the storage stack "
            f"that attached {previous_file_system_id} before adding {fsx_file_system_id}."
        )
    mounted_by = pods_using_claim('fsx-claim', 'default')
    if mounted_by:
        raise Exception(
            f"Cannot replace the storage objects left behind for deleted file system {previous_file_system_id}: "
            f"fsx-claim is still mounted by pod(s) {', '.join(mounted_by)} in namespace default. "
            f"Delete those pods, then retry."
        )

    print(f"Replacing Kubernetes storage objects for {previous_file_system_id} with {fsx_file_system_id}...")
    subprocess.run(['kubectl', 'delete', 'pvc', 'fsx-claim', '-n', 'default', '--ignore-not-found=true',
                    '--wait=true', '--timeout=60s'], check=True)
    subprocess.run(['kubectl', 'delete', 'pv', 'fsx-pv', '--ignore-not-found=true', '--wait=true', '--timeout=60s'],
                   check=True)
    subprocess.run(['kubectl', 'delete', 'storageclass', 'fsx-sc', '--ignore-not-found=true'], check=True)
    return True


def create_fsx_csi_service_account(cluster_name, aws_region, role_name):
    """
    Create the IRSA service account for the FSx CSI controller. The add-on creates the
    service account itself when it is already installed, so existing accounts are overridden.
    """
    try:
        subprocess.run(['eksctl', 'create', 'iamserviceaccount',
                        '--name', 'fsx-csi-controller-sa',
                        '--namespace', 'kube-system',
                        '--cluster', cluster_name,
                        '--attach-policy-arn', 'arn:aws:iam::aws:policy/AmazonFSxFullAccess',
                        '--approve',
                        '--override-existing-serviceaccounts',
                        '--role-name', role_name,
                        '--region', aws_region], check=True)
    except subprocess.CalledProcessError as e:
        raise Exception(
            f"Could not create the FSx CSI controller service account with IAM role {role_name}. "
            f"If a role with this name exists outside eksctl, delete or rename it and retry. ({e})"
        )


def create_dynamic_fsx_resources(response_data):
    """
    Create Kubernetes resources for dynamic FSx provisioning
    """
    try:
        print("FSX_FILE_SYSTEM_ID is empty. Proceeding with dynamic provisioning...")
        
        # Dynamic Provisioning 
        print("Creating FSx for Lustre StorageClass...")
        
        # Determine the subnet ID to use based on FSX_SUBNETID or find in FSX_AVAILABILITY_ZONE
        subnet_id = ""
        
        # First check if FSX_SUBNETID is provided and not empty
        fsx_subnet_id = os.environ.get('FSX_SUBNETID', '').strip()
        fsx_az = os.environ.get('FSX_AVAILABILITY_ZONE', '').strip()
        private_subnets = os.environ.get('PRIVATE_SUBNET_IDS', '').strip()
        
        if fsx_subnet_id:
            # Use explicitly provided subnet ID
            subnet_id = fsx_subnet_id
            print(f"Using provided FSX_SUBNETID: {subnet_id}")
        elif fsx_az and private_subnets:
            # Find a subnet in the provided availability zone ID
            subnet_id = find_subnet_in_az(fsx_az, private_subnets)
            if subnet_id:
                print(f"Found subnet {subnet_id} in FSX_AVAILABILITY_ZONE ID {fsx_az}")
            else:
                print(f"Warning: No subnet found in FSX_AVAILABILITY_ZONE ID {fsx_az}. StorageClass creation may fail.")
        else:
            print("Warning: Neither FSX_SUBNETID nor both FSX_AVAILABILITY_ZONE and PRIVATE_SUBNET_IDS provided or they are empty. StorageClass creation may fail.")
        
        # Create StorageClass YAML content
        storage_class_content = f"""apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata:
  name: fsx-sc
provisioner: fsx.csi.aws.com
parameters:
  subnetId: {subnet_id}
  securityGroupIds: {os.environ['SECURITY_GROUP_ID']}
  deploymentType: {os.environ['DEPLOYMENT_TYPE']}
  automaticBackupRetentionDays: "0"
  copyTagsToBackups: "true"
  perUnitStorageThroughput: "{os.environ['PER_UNIT_STORAGE_THROUGHPUT']}"
  dataCompressionType: "{os.environ['DATA_COMPRESSION_TYPE']}"
  fileSystemTypeVersion: "{os.environ['FILE_SYSTEM_TYPE_VERSION']}"
mountOptions:
  - flock
"""
        
        # Write StorageClass YAML to a temporary file
        storage_class_path = '/tmp/storageclass.yaml'
        with open(storage_class_path, 'w') as f:
            f.write(storage_class_content)
            
        # Apply the StorageClass using kubectl
        print("Applying StorageClass to the cluster...")
        subprocess.run(['kubectl', 'apply', '-f', storage_class_path], check=True)
        
        # Verify StorageClass creation
        print("Verifying StorageClass creation...")
        result = subprocess.run(['kubectl', 'get', 'storageclass', 'fsx-sc', '-o', 'yaml'], 
                              check=True, capture_output=True, text=True)
        print(f"StorageClass verification:\n{result.stdout}")
        
        # Add StorageClass name to response data
        response_data["StorageClassName"] = "fsx-sc"
        
        # Create a sample PersistentVolumeClaim using the StorageClass
        print("Creating a sample PersistentVolumeClaim...")
        
        # Get storage capacity and ensure it's properly formatted
        storage_capacity = os.environ['STORAGE_CAPACITY']
        
        pvc_content = f"""apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: fsx-claim
  namespace: default
spec:
  accessModes:
    - ReadWriteMany
  storageClassName: fsx-sc
  resources:
    requests:
      storage: {storage_capacity}Gi
"""
        
        # Write PVC YAML to a temporary file
        pvc_path = '/tmp/pvc.yaml'
        with open(pvc_path, 'w') as f:
            f.write(pvc_content)
            
        # Apply the PVC using kubectl
        print("Applying PersistentVolumeClaim to the cluster...")
        subprocess.run(['kubectl', 'apply', '-f', pvc_path], check=True)
        
        # Add PVC information to response data
        response_data["PersistentVolumeClaimName"] = "fsx-claim"
        response_data["PVCNamespace"] = "default"
        
        print("This PVC will kick off the dynamic provisioning of an FSx for Lustre file system based on the specifications provided in the storage class.")
        
        # View the status of the PVC
        print("\nChecking PVC status:")
        pvc_status = subprocess.run(['kubectl', 'describe', 'pvc', 'fsx-claim'], 
                                  check=True, capture_output=True, text=True)
        print(pvc_status.stdout)
        
        # Check if the PVC is in Pending or Bound state
        print("\nChecking PVC phase:")
        try:
            pvc_phase = subprocess.run(['kubectl', 'get', 'pvc', 'fsx-claim', '-n', 'default', '-ojsonpath={.status.phase}'],
                                     check=True, capture_output=True, text=True)
            print(f"PVC Status: {pvc_phase.stdout}")
            response_data["PVCStatus"] = pvc_phase.stdout
        except subprocess.CalledProcessError as e:
            print(f"Warning: Failed to get PVC phase: {e}")
            response_data["PVCStatus"] = "Unknown"
        
        # Try to get volume info if PVC is bound (this might fail initially as provisioning takes time)
        if response_data.get("PVCStatus") == "Bound":
            try:
                # Get the PV name first
                pv_name = subprocess.run(['kubectl', 'get', 'pvc', 'fsx-claim', '-n', 'default', '-ojsonpath={.spec.volumeName}'],
                                       check=True, capture_output=True, text=True)
                
                # Get the FSx volume ID
                volume_id = subprocess.run(['kubectl', 'get', 'pv', pv_name.stdout, '-ojsonpath={.spec.csi.volumeHandle}'],
                                        check=True, capture_output=True, text=True)
                
                print(f"\nFSx Volume ID: {volume_id.stdout}")
                response_data["FSxVolumeId"] = volume_id.stdout
            except subprocess.CalledProcessError as e:
                print(f"Note: FSx volume ID not yet available. Provisioning may still be in progress: {e}")
                response_data["FSxVolumeId"] = "Provisioning"
        else:
            print("\nNote: FSx provisioning may take up to 10 minutes. Check status later with:")
            print("  kubectl describe pvc fsx-claim")
            print("  kubectl get pvc fsx-claim -n default -ojsonpath={.status.phase}")
            print("\nOnce bound, retrieve volume ID with:")
            print("  kubectl get pv $(kubectl get pvc fsx-claim -n default -ojsonpath={.spec.volumeName}) -ojsonpath={.spec.csi.volumeHandle}")
            
    except Exception as e:
        print(f"Error creating Kubernetes resources for dynamic FSx provisioning: {str(e)}")
        raise


def create_existing_fsx_resources(response_data, owned_old_id=None):
    """
    Create Kubernetes resources for existing FSx file system
    """
    try:
        fsx_file_system_id = os.environ['FSX_FILE_SYSTEM_ID']
        aws_region = os.environ['AWS_REGION']
        
        # Get subnet ID and security group IDs from the existing FSx file system
        subnet_id, security_group_ids = get_fsx_network_config(fsx_file_system_id, aws_region)
        check_lustre_ingress(security_group_ids, aws_region)
        # Create unique resource names to avoid conflicts
        pvc_name = "fsx-claim"
        pv_name = "fsx-pv"
        sc_name = "fsx-sc"
        
        # Get FSx file system details using boto3
        fsx_client = boto3.client('fsx', region_name=aws_region)
        try:
            fsx_response = fsx_client.describe_file_systems(FileSystemIds=[fsx_file_system_id])
        except ClientError as e:
            raise Exception(f"Failed to describe FSx file system {fsx_file_system_id}: {str(e)}")
        
        if not fsx_response['FileSystems']:
            raise Exception(f"FSx file system {fsx_file_system_id} not found")
            
        fsx_details = fsx_response['FileSystems'][0]
        
        # Verify it's a Lustre file system
        if fsx_details['FileSystemType'] != 'LUSTRE':
            raise Exception(f"File system {fsx_file_system_id} is not a Lustre file system. Type: {fsx_details['FileSystemType']}")
            
        # Check file system state
        if fsx_details['Lifecycle'] != 'AVAILABLE':
            raise Exception(f"FSx file system {fsx_file_system_id} is not available. Current state: {fsx_details['Lifecycle']}")
            
        # Get storage capacity directly from FSx API instead of environment variable
        storage_capacity = str(fsx_details['StorageCapacity'])
            
        dns_name = fsx_details['DNSName']
        mount_name = fsx_details['LustreConfiguration']['MountName']
        
        print(f"Found FSx file system: {fsx_file_system_id}")
        print(f"DNS Name: {dns_name}")
        print(f"Mount Name: {mount_name}")

        # Only after the new file system has passed validation: objects left behind for a deleted file
        # system would make the applies below fail, and removing them earlier could leave nothing behind.
        replace_stale_fsx_objects(fsx_file_system_id, aws_region, owned_old_id=owned_old_id)
        
        # 1. Create StorageClass for existing FSx
        print("Creating StorageClass for existing FSx file system...")
        storage_class_content = f"""apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata:
  name: {sc_name}
provisioner: fsx.csi.aws.com
parameters:
  fileSystemId: {fsx_file_system_id}
  subnetId: {subnet_id}
  securityGroupIds: {security_group_ids}
"""
        
        storage_class_path = '/tmp/storageclass.yaml'
        with open(storage_class_path, 'w') as f:
            f.write(storage_class_content)
            
        subprocess.run(['kubectl', 'apply', '-f', storage_class_path], check=True)
        print("StorageClass created successfully")
        
        # 2. Create PersistentVolume for existing FSx
        print("Creating PersistentVolume for existing FSx file system...")
        pv_content = f"""apiVersion: v1
kind: PersistentVolume
metadata:
  name: {pv_name}
spec:
  capacity:
    storage: {storage_capacity}Gi
  volumeMode: Filesystem
  accessModes:
    - ReadWriteMany
  persistentVolumeReclaimPolicy: Retain
  storageClassName: {sc_name}
  csi:
    driver: fsx.csi.aws.com
    volumeHandle: {fsx_file_system_id}
    volumeAttributes:
      dnsname: {dns_name}
      mountname: {mount_name}
"""
        
        pv_path = '/tmp/pv.yaml'
        with open(pv_path, 'w') as f:
            f.write(pv_content)
            
        subprocess.run(['kubectl', 'apply', '-f', pv_path], check=True)
        print("PersistentVolume created successfully")
        
        # 3. Create PersistentVolumeClaim
        print("Creating PersistentVolumeClaim for existing FSx file system...")
        pvc_content = f"""apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: {pvc_name}
spec:
  accessModes:
    - ReadWriteMany
  storageClassName: {sc_name}
  resources:
    requests:
      storage: {storage_capacity}Gi
"""
        
        pvc_path = '/tmp/pvc.yaml'
        with open(pvc_path, 'w') as f:
            f.write(pvc_content)
            
        subprocess.run(['kubectl', 'apply', '-f', pvc_path], check=True)
        print("PersistentVolumeClaim created successfully")
        
        # Verify resources were created
        print("\nVerifying created resources...")
        
        # Check StorageClass
        try:
            result = subprocess.run(['kubectl', 'get', 'storageclass', sc_name], 
                                  check=True, capture_output=True, text=True)
            print(f"StorageClass status:\n{result.stdout}")
        except subprocess.CalledProcessError as e:
            print(f"Warning: Failed to verify StorageClass: {e}")
            
        # Check PV
        try:
            result = subprocess.run(['kubectl', 'get', 'pv', pv_name], 
                                  check=True, capture_output=True, text=True)
            print(f"PersistentVolume status:\n{result.stdout}")
        except subprocess.CalledProcessError as e:
            print(f"Warning: Failed to verify PersistentVolume: {e}")
            
        # Check PVC
        try:
            result = subprocess.run(['kubectl', 'get', 'pvc', pvc_name], 
                                  check=True, capture_output=True, text=True)
            print(f"PersistentVolumeClaim status:\n{result.stdout}")
        except subprocess.CalledProcessError as e:
            print(f"Warning: Failed to verify PersistentVolumeClaim: {e}")
        
        # Update response data
        response_data.update({
            "StorageClassName": sc_name,
            "PersistentVolumeName": pv_name, 
            "PersistentVolumeClaimName": pvc_name,
            "PVCNamespace": "default",
            "FSxDNSName": dns_name,
            "FSxMountName": mount_name
        })
        
        print("\nKubernetes resources for existing FSx file system created successfully!")
        print(f"You can now use the PVC '{pvc_name}' in your applications to mount the FSx volume.")
        
    except Exception as e:
        print(f"Error creating Kubernetes resources for existing FSx: {str(e)}")
        raise


def on_create(event):
    """
    Handle Set Up an FSx for Lustre File System
    """
    try:
        # Initialize response data
        response_data = {
            "Status": "SUCCESS",
            "Reason": "FSx is set up successfully"
        }

        resourceId = event['LogicalResourceId']
        # Ensure required environment variables are set
        required_env_vars = [
            'CLUSTER_NAME',
            'PER_UNIT_STORAGE_THROUGHPUT',
            'DATA_COMPRESSION_TYPE',
            'FILE_SYSTEM_TYPE_VERSION',
            'FSX_FILE_SYSTEM_ID',
            'PATH',
            'GIT_EXEC_PATH',
            'KUBECONFIG',
            'LD_LIBRARY_PATH'
        ]
        
        # STORAGE_CAPACITY is only required for dynamic provisioning
        if os.environ['FSX_FILE_SYSTEM_ID'] == '' and 'STORAGE_CAPACITY' not in os.environ:
            raise ValueError("Missing required environment variable: STORAGE_CAPACITY for dynamic provisioning")
        
        for var in required_env_vars:
            if var not in os.environ:
                raise ValueError(f"Missing required environment variable: {var}")

        # Configure kubectl using boto3
        write_kubeconfig(os.environ['CLUSTER_NAME'], os.environ['AWS_REGION'])

        if resourceId == 'FsxCustomResourceStep1':
            if manages_csi_service_account():
                fail_if_csi_driver_already_installed(os.environ['CLUSTER_NAME'], os.environ['AWS_REGION'])
                fail_if_csi_driver_installed_outside_addon(os.environ['CLUSTER_NAME'])

                # Associate IAM OIDC provider with the cluster
                subprocess.run(['eksctl', 'utils', 'associate-iam-oidc-provider', '--cluster', os.environ['CLUSTER_NAME'], '--approve'], check=True)

                # Create IAM service account for FSx CSI controller
                create_fsx_csi_service_account(os.environ['CLUSTER_NAME'], os.environ['AWS_REGION'],
                                               get_fsx_iam_role_name(os.environ['CLUSTER_NAME']))
            else:
                print("InstallFsxCsiDriver is false: leaving the existing FSx CSI driver and its service account as they are.")

            # Verify proper annotation of the service account with the IAM role ARN
            try:
                result = subprocess.run(['kubectl', 'get', 'sa', 'fsx-csi-controller-sa', '-n', 'kube-system', '-oyaml'], 
                                    check=True, capture_output=True, text=True)
                print(f"Service account verification:\n{result.stdout}")
            except subprocess.CalledProcessError as e:
                print(f"Warning: Failed to verify service account: {e}")
                
            # Verify installation of the FSx for Lustre CSI driver
            try:
                result = subprocess.run(['kubectl', 'get', 'pods', '-n', 'kube-system', '-l', 'app.kubernetes.io/name=aws-fsx-csi-driver'], 
                                    check=True, capture_output=True, text=True)
                print(f"FSx for Lustre CSI driver verification:\n{result.stdout}")
            except subprocess.CalledProcessError as e:
                print(f"Warning: Failed to verify FSx for Lustre CSI driver installation: {e}")
        elif resourceId == 'FsxCustomResourceStep2':
            # Choose between dynamic provisioning or existing FSx
            if os.environ['FSX_FILE_SYSTEM_ID'] == '':
                # Create Kubernetes resources for dynamic FSx provisioning
                create_dynamic_fsx_resources(response_data)
            else:
                print(f"Using existing FSx for Lustre file system with ID: {os.environ['FSX_FILE_SYSTEM_ID']}")
                response_data["FSxVolumeId"] = os.environ['FSX_FILE_SYSTEM_ID']
                
                # Create Kubernetes resources for existing FSx file system
                create_existing_fsx_resources(response_data)
        
        return response_data

    except subprocess.CalledProcessError as e:
        raise Exception(command_failed_message(e))
    except Exception as e:
        raise Exception(f"FSx for Lustre storage setup failed: {str(e)}")


def on_update(event):
    """
    Handle Update request to upgrade the AWS FSx CSI driver and update StorageClass
    """
    try:
        response_data = {
            "Status": "SUCCESS",
            "Reason": "FSx CSI driver updated successfully"
        }

        # Verify required environment variables
        required_env_vars = [
            'CLUSTER_NAME',
            'AWS_REGION',
            'PER_UNIT_STORAGE_THROUGHPUT',
            'DATA_COMPRESSION_TYPE',
            'FILE_SYSTEM_TYPE_VERSION'
        ]
        
        # STORAGE_CAPACITY is only required for dynamic provisioning
        if os.environ['FSX_FILE_SYSTEM_ID'] == '' and 'STORAGE_CAPACITY' not in os.environ:
            raise ValueError("Missing required environment variable: STORAGE_CAPACITY for dynamic provisioning")
        
        for var in required_env_vars:
            if var not in os.environ:
                raise ValueError(f"Missing required environment variable: {var}")
        

        # Configure kubectl using boto3
        write_kubeconfig(os.environ['CLUSTER_NAME'], os.environ['AWS_REGION'])

        if manages_csi_service_account():
            # Associate IAM OIDC provider with the cluster (if not already done)
            try:
                subprocess.run(['eksctl', 'utils', 'associate-iam-oidc-provider', '--cluster', os.environ['CLUSTER_NAME'], '--approve'], check=True)
            except subprocess.CalledProcessError as e:
                # This might fail if already exists, which is fine
                print(f"Note: OIDC provider association: {e}")

            # Create or update IAM service account for FSx CSI controller
            # Same role name as on_create; the region-suffixed form never matched the role Create made.
            create_fsx_csi_service_account(os.environ['CLUSTER_NAME'], os.environ['AWS_REGION'],
                                           get_fsx_iam_role_name(os.environ['CLUSTER_NAME']))
        else:
            print("InstallFsxCsiDriver is false: leaving the existing FSx CSI driver and its service account as they are.")

        # Verify proper annotation of the service account with the IAM role ARN
        try:
            result = subprocess.run(['kubectl', 'get', 'sa', 'fsx-csi-controller-sa', '-n', 'kube-system', '-oyaml'], 
                                   check=True, capture_output=True, text=True)
            print(f"Service account verification:\n{result.stdout}")
        except subprocess.CalledProcessError as e:
            print(f"Warning: Failed to verify service account: {e}")
            
        # Verify installation of the FSx for Lustre CSI driver
        try:
            result = subprocess.run(['kubectl', 'get', 'pods', '-n', 'kube-system', '-l', 'app.kubernetes.io/name=aws-fsx-csi-driver'], 
                                   check=True, capture_output=True, text=True)
            print(f"FSx for Lustre CSI driver verification:\n{result.stdout}")
        except subprocess.CalledProcessError as e:
            print(f"Warning: Failed to verify FSx for Lustre CSI driver installation: {e}")
            
        # Choose between dynamic provisioning or existing FSx for updates
        if os.environ['FSX_FILE_SYSTEM_ID'] == '':
            # Update StorageClass for dynamic provisioning
            create_dynamic_fsx_resources(response_data)
        else:
            print(f"Using existing FSx for Lustre file system with ID: {os.environ.get('FSX_FILE_SYSTEM_ID', 'Not provided')}")
            if 'FSX_FILE_SYSTEM_ID' in os.environ:
                response_data["FSxVolumeId"] = os.environ['FSX_FILE_SYSTEM_ID']
                # The file system this stack attached before the update; objects still pointing at it
                # are ours to replace rather than a sign the cluster already has foreign storage.
                owned_old_id = (event.get('OldResourceProperties') or {}).get('FsxFileSystemId')
                # Update Kubernetes resources for existing FSx file system
                create_existing_fsx_resources(response_data, owned_old_id=owned_old_id)
            
        return response_data

    except subprocess.CalledProcessError as e:
        raise Exception(command_failed_message(e))
    except Exception as e:
        raise Exception(f"FSx for Lustre storage update failed: {str(e)}")


class DeleteMustFail(Exception):
    """
    Raised in on_delete when the stack cannot prove it is safe to remove its Kubernetes objects (the
    cluster API server is unreachable). The handler re-raises it so CloudFormation reports DELETE_FAILED
    and the customer can retry, rather than silently succeeding and orphaning another stack's storage
    or the eksctl-managed IAM role.
    """


def delete_irsa_stack(cluster_name, aws_region):
    """Delete the eksctl-managed IRSA CloudFormation stack for the FSx CSI controller service account.
    Used when the EKS cluster is already gone, so eksctl cannot. A missing stack is fine."""
    stack_name = f"eksctl-{cluster_name}-addon-iamserviceaccount-kube-system-fsx-csi-controller-sa"
    try:
        boto3.client('cloudformation', region_name=aws_region).delete_stack(StackName=stack_name)
        print(f"Requested deletion of IRSA stack {stack_name}.")
    except ClientError as e:
        print(f"Could not delete IRSA stack {stack_name} (continuing): {e}")


def delete_owned_attach_objects(own_file_system_id, pvc_name, pv_name, sc_name):
    """
    Remove the Kubernetes storage objects for an attached file system, but only the ones this stack
    provably owns (r3p13). Reading ownership is fail-closed: a kubectl error that is not a clean NotFound
    means the cluster is unreachable, so we raise DeleteMustFail instead of guessing (r3p15).

    Returns True when fsx-pv belongs to another live stack, meaning the caller should also leave the
    shared service account alone.
    """
    try:
        pv_handle = _kubectl_jsonpath(['pv', pv_name], '{.spec.csi.volumeHandle}')
        sc_fs = _kubectl_jsonpath(['storageclass', sc_name], '{.parameters.fileSystemId}')
        claim_volume = _kubectl_jsonpath(['pvc', pvc_name, '-n', 'default'], '{.spec.volumeName}')
    except Exception as e:
        raise DeleteMustFail(
            f"Could not determine whether the Kubernetes storage objects belong to this stack ({e}). "
            f"Retry the delete once the cluster's API server is reachable."
        )

    # If fsx-pv points at a different, present file system, another storage stack owns this cluster's
    # storage (and shares the service account): leave everything alone.
    if pv_handle and pv_handle != own_file_system_id:
        print(f"{pv_name} points at {pv_handle}, not {own_file_system_id}; leaving the Kubernetes storage "
              f"objects and service account for the stack that owns them.")
        return True

    if claim_volume == pv_name and pv_handle == own_file_system_id:
        try:
            print(f"Deleting PersistentVolumeClaim {pvc_name}...")
            subprocess.run(['kubectl', 'delete', 'pvc', pvc_name, '-n', 'default', '--ignore-not-found=true',
                            '--timeout=60s'], check=True)
            print("Successfully deleted PVC")
        except subprocess.CalledProcessError as e:
            print(f"Warning: Failed to delete PVC: {e}")
    else:
        print(f"{pvc_name} is not bound to this stack's {pv_name} "
              f"(volumeName={claim_volume!r}, {pv_name} handle={pv_handle!r}); leaving it.")

    if pv_handle == own_file_system_id:
        try:
            print(f"Deleting PersistentVolume {pv_name}...")
            subprocess.run(['kubectl', 'delete', 'pv', pv_name, '--ignore-not-found=true', '--timeout=60s'],
                           check=True)
            print("Successfully deleted PV")
        except subprocess.CalledProcessError as e:
            print(f"Warning: Failed to delete PV: {e}")
    else:
        print(f"{pv_name} handle is {pv_handle!r}, not {own_file_system_id}; leaving it.")

    if sc_fs == own_file_system_id:
        try:
            print(f"Deleting StorageClass {sc_name}...")
            subprocess.run(['kubectl', 'delete', 'storageclass', sc_name, '--ignore-not-found=true'], check=True)
            print("Successfully deleted StorageClass")
        except subprocess.CalledProcessError as e:
            print(f"Warning: Failed to delete StorageClass: {e}")
    else:
        print(f"{sc_name} fileSystemId is {sc_fs!r}, not {own_file_system_id}; leaving it.")
    return False


def on_delete(event):
    """
    Handle Delete request to uninstall the AWS FSx CSI driver
    """
    try:
        response_data = {
            "Status": "SUCCESS",
            "Reason": "FSx CSI driver uninstalled successfully"
        }

        # Verify required environment variables
        required_env_vars = [
            'CLUSTER_NAME',
            'AWS_REGION'
        ]
        
        for var in required_env_vars:
            if var not in os.environ:
                raise ValueError(f"Missing required environment variable: {var}")

        cluster_name = os.environ['CLUSTER_NAME']
        aws_region = os.environ['AWS_REGION']

        # If the EKS cluster itself is gone there is nothing left to clean up in Kubernetes and retrying
        # can never help: succeed, and remove the eksctl-managed IRSA stack we would otherwise orphan.
        try:
            write_kubeconfig(cluster_name, aws_region)
        except ClientError as e:
            if e.response.get('Error', {}).get('Code') == 'ResourceNotFoundException':
                print(f"EKS cluster {cluster_name} no longer exists; skipping Kubernetes cleanup.")
                if manages_csi_service_account():
                    delete_irsa_stack(cluster_name, aws_region)
                return response_data
            # Throttling, AccessDenied or a transient DescribeCluster failure: the cluster may still exist, so
            # fail closed like an unreachable API server instead of reporting SUCCESS and orphaning resources.
            raise DeleteMustFail(
                f"Could not reach EKS cluster {cluster_name} to clean up FSx storage objects ({e}). "
                f"Retry the stack deletion once the cluster is reachable."
            )

        # Delete Kubernetes resources (both for dynamic and existing FSx)
        pvc_name = "fsx-claim"
        pv_name = "fsx-pv"
        sc_name = "fsx-sc"

        own_file_system_id = os.environ.get('FSX_FILE_SYSTEM_ID', '')
        if own_file_system_id:
            if delete_owned_attach_objects(own_file_system_id, pvc_name, pv_name, sc_name):
                # Another stack owns the storage objects and the shared service account; leave both.
                return response_data
        else:
            # Dynamic / legacy main-stack path: dynamic provisioning owns the PV, so only the claim and
            # storage class are this stack's to remove. Behaviour unchanged.
            try:
                print(f"Deleting PersistentVolumeClaim {pvc_name}...")
                subprocess.run(['kubectl', 'delete', 'pvc', pvc_name, '-n', 'default', '--ignore-not-found=true',
                                '--timeout=60s'], check=True)
                print("Successfully deleted PVC")
            except subprocess.CalledProcessError as e:
                print(f"Warning: Failed to delete PVC: {e}")
            try:
                print(f"Deleting StorageClass {sc_name}...")
                subprocess.run(['kubectl', 'delete', 'storageclass', sc_name, '--ignore-not-found=true'], check=True)
                print("Successfully deleted StorageClass")
            except subprocess.CalledProcessError as e:
                print(f"Warning: Failed to delete StorageClass: {e}")

        # Delete the IAM service account, unless the driver (and so its service account) is not ours
        if not manages_csi_service_account():
            print("InstallFsxCsiDriver is false: keeping the existing FSx CSI driver service account.")
            return response_data
        if not owns_csi_service_account(cluster_name):
            print("fsx-csi-controller-sa is missing or not annotated with this stack's IAM role; leaving it alone.")
            return response_data
        try:
            print("Deleting IAM service account...")
            subprocess.run(['eksctl', 'delete', 'iamserviceaccount',
                          '--name', 'fsx-csi-controller-sa',
                          '--namespace', 'kube-system',
                          '--cluster', cluster_name,
                          '--region', aws_region], check=True)
            print("Successfully deleted IAM service account")
        except subprocess.CalledProcessError as e:
            print(f"Warning: Failed to delete service account: {e}")

        return response_data

    except DeleteMustFail:
        # The stack could not prove it was safe to delete its Kubernetes objects. Surface the failure so
        # CloudFormation reports DELETE_FAILED and the customer can retry once the cluster is reachable.
        raise
    except Exception as e:
        print(f"Error during deletion: {str(e)}")
        # Return SUCCESS anyway to allow stack deletion to proceed
        return {
            "Status": "SUCCESS",
            "Reason": f"Proceeding with deletion despite error: {str(e)}"
        }
