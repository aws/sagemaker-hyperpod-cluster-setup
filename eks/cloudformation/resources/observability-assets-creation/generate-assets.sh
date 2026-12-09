#!/bin/bash
set -e

SCRIPT_DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"

echo "Loading observability assets..."

# Write to current package directories
echo "Writing assets to current package..."
cd "$SCRIPT_DIR"
node -e "
const fs = require('fs');
const {
  clusterJson, efaJson, inferenceJson, tasksJson, trainingJson, rulesYaml, cloudwatchRulesYaml,
  slurmClustersJson, slurmJobsJson, cloudwatchDashboardRegistry, cloudwatchSlurmClustersJson, cloudwatchSlurmJobsJson
} = require('@amzn/hyperpod-observability-assets');

// Create directories
fs.mkdirSync('dashboards/templates', { recursive: true });
fs.mkdirSync('dashboards/slurmTemplates', { recursive: true });
fs.mkdirSync('alerts', { recursive: true });

// Write EKS dashboard files
fs.writeFileSync('dashboards/templates/cluster.json', JSON.stringify(clusterJson, null, 2));
fs.writeFileSync('dashboards/templates/efa.json', JSON.stringify(efaJson, null, 2));
fs.writeFileSync('dashboards/templates/inference.json', JSON.stringify(inferenceJson, null, 2));
fs.writeFileSync('dashboards/templates/tasks.json', JSON.stringify(tasksJson, null, 2));
fs.writeFileSync('dashboards/templates/training.json', JSON.stringify(trainingJson, null, 2));

// Write the CloudWatch versions of the EKS dashboards (same uids), for clusters whose metrics go to CloudWatch.
// Assets versions before cloudwatchDashboardRegistry have only the AMP dashboards.
if (cloudwatchDashboardRegistry) {
  fs.mkdirSync('dashboards/cloudwatchTemplates', { recursive: true });
  const dashboards = { cluster: clusterJson, efa: efaJson, inference: inferenceJson, tasks: tasksJson, training: trainingJson };
  Object.entries(dashboards).forEach(([name, json]) => {
    const entry = cloudwatchDashboardRegistry.find((e) => e.uid === json.dashboard.uid);
    fs.writeFileSync('dashboards/cloudwatchTemplates/' + name + '.json', JSON.stringify(entry.template, null, 2));
  });
}

// Every EKS dashboard in the registry, with a manifest, so the create path installs what the console does without a
// code change per dashboard. templates/ and cloudwatchTemplates/ stay for Lambdas already deployed in customer stacks.
const assets = require('@amzn/hyperpod-observability-assets');
if (assets.dashboardRegistry) {
  const folderTitles = {
    [assets.rayFolderUid]: assets.rayFolderTitle,
    [assets.inferenceFolderUid]: assets.inferenceFolderTitle,
  };
  const folders = {};
  const writeRegistry = (registry, dir) => {
    fs.mkdirSync('dashboards/' + dir, { recursive: true });
    registry.forEach((entry) => fs.writeFileSync('dashboards/' + dir + '/' + entry.uid + '.json', JSON.stringify(entry.template, null, 2)));
  };
  writeRegistry(assets.dashboardRegistry, 'registry');
  if (cloudwatchDashboardRegistry) {
    writeRegistry(cloudwatchDashboardRegistry, 'registryCloudwatch');
  }
  const dashboards = assets.dashboardRegistry.map((entry) => {
    const folderUid = entry.template.folderUid;
    if (folderUid) {
      // Grafana rejects a dashboard whose folder doesn't exist, so the Lambda creates each folder first.
      if (!folderTitles[folderUid]) {
        throw new Error('No folder title for ' + folderUid + ' (dashboard ' + entry.uid + '): add it to generate-assets.sh');
      }
      folders[folderUid] = folderTitles[folderUid];
    }
    return {
      uid: entry.uid,
      name: entry.name,
      file: entry.uid + '.json',
      folderUid: folderUid || null,
      minAddonVersion: entry.minAddonVersion || null,
    };
  });
  const manifest = {
    folders: Object.entries(folders).map(([uid, title]) => ({ uid, title })),
    dashboards,
  };
  fs.writeFileSync('dashboards/registry/manifest.json', JSON.stringify(manifest, null, 2));
}

// Write Slurm dashboard files
fs.writeFileSync('dashboards/slurmTemplates/clusters.json', JSON.stringify(slurmClustersJson, null, 2));
fs.writeFileSync('dashboards/slurmTemplates/jobs.json', JSON.stringify(slurmJobsJson, null, 2));

// The CloudWatch versions of the Slurm dashboards (same uids). Assets versions before them have only the AMP ones.
if (cloudwatchSlurmClustersJson && cloudwatchSlurmJobsJson) {
  fs.mkdirSync('dashboards/slurmCloudwatchTemplates', { recursive: true });
  fs.writeFileSync('dashboards/slurmCloudwatchTemplates/clusters.json', JSON.stringify(cloudwatchSlurmClustersJson, null, 2));
  fs.writeFileSync('dashboards/slurmCloudwatchTemplates/jobs.json', JSON.stringify(cloudwatchSlurmJobsJson, null, 2));
}

// Write rules files. Assets versions before cloudwatchRulesYaml have only the AMP rules.
fs.writeFileSync('alerts/alert-rules.yaml', rulesYaml);
if (cloudwatchRulesYaml) {
  fs.writeFileSync('alerts/alert-rules-cloudwatch.yaml', cloudwatchRulesYaml);
}

console.log('Assets written to current package');
"

echo "Observability assets created in current package"

# Create zip file excluding the script
echo "Creating zip file..."
cd "$SCRIPT_DIR"
mkdir -p "../../resources4/artifacts"
zip -r "../../resources4/artifacts/observability-assets.zip" dashboards/ alerts/
echo "Zip file created at: ../../resources4/artifacts/observability-assets.zip"
