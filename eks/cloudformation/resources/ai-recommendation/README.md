# SageMaker AI recommendations setup templates

Each Region directory holds one CloudFormation template, `sagemaker-ai-recommendation-hyperpod-cluster.template.json`. A customer launches it once per HyperPod EKS cluster namespace to set the cluster up for SageMaker AI recommendations. The template creates the execution role the recommendation jobs run as. It also creates a separate role for the benchmark pods, `<execution role name>-Pods`, which they assume through the cluster's OIDC provider. It creates the policy the callers need, the load generator's security group and the namespace's Kubernetes RBAC. It creates the cluster's IAM OIDC provider when the cluster has none.

Regions: ap-northeast-1, ap-southeast-1, eu-central-1, eu-west-1, us-east-1, us-east-2, us-west-2.

Each file names the service account, the IAM role the service calls from and the role path of its benchmarking service in that Region. They are AWS account IDs, a role ARN and a role ARN pattern. None of them is a secret.

A file works only in its own Region. The `ClusterArn` parameter accepts only a cluster in the file's Region. The `ClusterFacts` custom resource refuses to run outside the file's Region.

## Where they are published

`TemplateUploaderStack` uploads this directory to `resources/ai-recommendation/` in each Region's bucket through its own `BucketDeployment`. There is no copy under `<version>/resources/`. The upload is behind `aiRecommendationUploadEnabled`, which is on in every stage. Prod's bucket is public, so the prod upload publishes the files. The deployment prunes and does not retain, so each Region's bucket holds exactly what this directory holds, which is all seven Region files. The gamma copies are the prod render and trust the prod service roles. They exist to check the upload and the URLs.

## Withdrawing them

Turn the upload off in `aiRecommendationUploadEnabled` and deploy. CloudFormation deletes the deployment, which deletes the current version of every file under `resources/ai-recommendation/`. To withdraw one Region's file, delete that Region's directory here. Remove its entry from `MANIFEST.json`'s `files`, from the Regions line above and from the `AIRPORT` and `ACCOUNT` tables in `test/resources/ai-recommendation-templates.test.ts`, so the tests check the Regions that remain. Then deploy. The prune removes the file from every bucket.

The bucket is versioned, so earlier versions stay behind delete markers. They are not public: the public grant is `s3:GetObject` and `s3:ListBucket`, which serve only current versions. To remove them too, the bucket's owner deletes each version with `aws s3api delete-object --version-id`.

Contact for a withdrawal: the SageMaker AI recommendations team, CTI AWS/SageMaker/Lumen.

## How they are generated

Do not edit these files by hand. They are rendered from the control plane's template. Each Region's values are filled in by the renderer in `SageMakerLumenCDK`:

```
node dist/tools/render-hyperpod-onboarding.js <SageMakerLumenControlPlaneService>/build/onboarding <out> <SageMakerLumenControlPlaneService>
```

`MANIFEST.json` records each file's SHA-256, the source commit, the template's version and the digest of the source template (`sourceSha256`). The test `test/resources/ai-recommendation-templates.test.ts` checks every file against it. It also checks that putting each file's three values back as tokens gives the pinned source digest. A version is frozen once this package publishes it. Any change to the template needs a new version.

These files are excluded from Prettier (`.prettierignore`), because reformatting them would change their digests.
