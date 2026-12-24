# AWS Auto-Tagger for Control Tower

Tags new resources across your AWS Organization within a few minutes of creation. Serverless, event-driven, and deployed with CloudFormation StackSets.

## Architecture

```mermaid
flowchart LR
  subgraph M["Member accounts × governed Regions (StackSet)"]
    A[Resource created] --> CT[CloudTrail event]
    CT --> R[4 EventBridge rules<br/>default bus]
    ROLE[IAM tagging role]
  end
  subgraph H["Hub account, home Region"]
    BUS[Central event bus] --> Q[SQS queue<br/>60 s delay]
    Q --> L[Lambda<br/>Python, arm64]
    Q -. 5 failed attempts .-> DLQ[Dead-letter queue]
    DLQ --> AL[CloudWatch alarm] --> SNS[SNS email]
    L --> LOG[CloudWatch Logs]
    L -- tagging digest --> N[SNS email]
    SCH[Schedule] --> SW[Sweep Lambda]
    SW --> S3[S3 CSV report]
    SW -- summary --> N2[SNS email]
  end
  R -- cross-account / cross-Region --> BUS
  L -- sts:AssumeRole --> ROLE
  ROLE -- adds missing tags --> A
  SW -- read-only search --> ROLE
```

**Tags applied:** `CreatedBy`, `CreatedOn`, plus any static tags you set. Existing keys are never overwritten.

**Notifications:** set `NotifyEmail` to get a digest of newly tagged resources (account, Region, creator, resource IDs), batched over up to 60 seconds. Dry-run events are labeled. A separate `AlarmEmail` is alerted when messages land in the dead-letter queue.

**Coverage:** EC2 (instances with their volumes and network interfaces, volumes, snapshots, images, VPC networking, Elastic IPs), S3, Lambda, DynamoDB, RDS, SQS, SNS, ECS, ECR, EKS, ALB/NLB, CloudWatch Logs, Secrets Manager, KMS, EFS, IAM roles and users.

## AWS services used

| Service | Role in the solution |
|---|---|
| AWS Control Tower | Manages the multi-account environment |
| AWS Organizations | Provides OUs and limits access to your organization |
| AWS CloudFormation and StackSets | Deploys the hub and member account resources |
| AWS CloudTrail | Records resource creation API calls |
| Amazon EventBridge | Matches events and forwards them to the central bus |
| Amazon SQS | Buffers events, with a dead-letter queue for failures |
| AWS Lambda | Applies the tags |
| AWS IAM and AWS STS | Provide roles and temporary cross-account access |
| AWS Resource Groups Tagging API | Tags most non-EC2, non-IAM resources |
| Amazon SNS | Sends tagging digests and failure alerts |
| Amazon CloudWatch | Stores logs and raises the dead-letter queue alarm |
| Amazon S3 | Holds the packaged Lambda code and sweep reports |
| AWS Resource Explorer | Finds resources missing the marker tag |

The services whose resources get tagged are listed under **Coverage**.

## Why this design

| Choice | Reason |
|---|---|
| CloudTrail + EventBridge | No polling, and no dependence on AWS Config recording costs |
| One central Lambda | One codebase to patch and one place for logs |
| SQS with a dead-letter queue | Absorbs bursts, retries, and keeps failures visible |
| Service-managed StackSet | New accounts in a targeted OU are covered automatically |

## Prerequisites

- AWS Control Tower with its organization CloudTrail trail enabled (or another trail logging write management events).
- A hub account. Use a shared-services or tooling account, not the management account.
- StackSets trusted access enabled, and AWS CLI v2.
- SCPs that allow these roles and rules in every target Region.

## Deploy

Set your values:

```bash
export HOME_REGION=us-east-1
export ORG_ID=o-xxxxxxxxxx
export HUB_ACCOUNT=111122223333
export OU_ID=ou-xxxx-xxxxxxxx
export REGIONS="us-east-1 us-west-2"   # home Region FIRST; always include us-east-1 (IAM events)
```

**1. Hub** (credentials for the hub account). It starts in dry-run mode.

```bash
aws cloudformation package --template-file templates/hub.yaml \
  --s3-bucket YOUR_ARTIFACT_BUCKET --output-template-file packaged.yaml --region $HOME_REGION

aws cloudformation deploy --template-file packaged.yaml --stack-name auto-tagger-hub \
  --capabilities CAPABILITY_NAMED_IAM --region $HOME_REGION \
  --parameter-overrides OrganizationId=$ORG_ID AlarmEmail=you@example.com NotifyEmail=you@example.com
```

**2. Member accounts** (credentials for the management account). If you use a StackSets delegated administrator, add `--call-as DELEGATED_ADMIN` to these commands.

```bash
export BUS_ARN=arn:aws:events:$HOME_REGION:$HUB_ACCOUNT:event-bus/auto-tagger

aws cloudformation create-stack-set --stack-set-name auto-tagger-spoke \
  --template-body file://templates/spoke.yaml --permission-model SERVICE_MANAGED \
  --auto-deployment Enabled=true,RetainStacksOnAccountRemoval=false \
  --capabilities CAPABILITY_NAMED_IAM --region $HOME_REGION \
  --parameters ParameterKey=CentralBusArn,ParameterValue=$BUS_ARN \
    ParameterKey=HubAccountId,ParameterValue=$HUB_ACCOUNT \
    ParameterKey=HomeRegion,ParameterValue=$HOME_REGION

aws cloudformation create-stack-instances --stack-set-name auto-tagger-spoke \
  --deployment-targets OrganizationalUnitIds=$OU_ID --regions $REGIONS --region $HOME_REGION \
  --operation-preferences "RegionConcurrencyType=SEQUENTIAL,RegionOrder=$(echo $REGIONS | tr ' ' ','),MaxConcurrentPercentage=25,FailureTolerancePercentage=10"
```

**3. Management account** (optional). Service-managed StackSets skip it, so deploy `spoke.yaml` there as a normal stack in each Region, home Region first.

**4. Go live.** Create a test bucket in a member account, check the Lambda logs, then repeat the step 1 `deploy` command with `DryRun=false` added.

## Scheduled sweep

A weekly job lists resources that support tags but lack `ManagedBy`, saves a CSV to S3 (kept 90 days) and emails a summary to `NotifyEmail`, or `AlarmEmail` if that is blank. It does not tag anything.

To turn it on, add these to the hub `--parameter-overrides`:

```bash
SweepAccountIds=111122223333,444455556666 SweepRegions=us-east-1,us-west-2
```

- Each account and Region needs a Resource Explorer index and a default view that includes tags. Pairs that fail are listed in the email as incomplete.
- The account list is manual, so add new accounts to it.
- IAM tags are not searchable in Resource Explorer, so ignore IAM entries in the report.
- The report includes resources that predate deployment, even if they carry other tags.
- If you change `StaticTags`, set `SweepTagKey` to a key you still apply.

## Upgrading an existing deployment

Run the hub `package` and `deploy` commands again, then update the StackSet (management or delegated administrator credentials, with `BUS_ARN` set):

```bash
aws cloudformation update-stack-set --stack-set-name auto-tagger-spoke \
  --template-body file://templates/spoke.yaml --capabilities CAPABILITY_NAMED_IAM --region $HOME_REGION \
  --parameters ParameterKey=CentralBusArn,ParameterValue=$BUS_ARN \
    ParameterKey=HubAccountId,ParameterValue=$HUB_ACCOUNT \
    ParameterKey=HomeRegion,ParameterValue=$HOME_REGION
```

The single forwarding rule is replaced by four, so avoid creating resources during the update or check the sweep afterward. Update any management account stacks too.

## Cost estimate

For about 100,000 creation events a month, expect **roughly $1 or less**. Cross-account delivery is about $1 per million events, and Lambda and SQS usage at this volume is very small. This assumes your existing Control Tower trail; an extra trail, high log volume, or different Region pricing will change the total. Check current AWS pricing.

## Limitations

- It does **not** tag every AWS resource type. Each service needs an extractor in `src/handler.py`, an event in `spoke.yaml`, and a tag permission.
- It does not backfill resources that existed before deployment.
- Tagging happens after creation, so SCPs that require tags *at creation* will still block untagged requests. Use IaC default tags and Organizations tag policies alongside this.
- If your access control relies on tags (ABAC), review the tagging role first: it can write tags on any resource of the listed services.
- `CreatedBy` contains IAM principal names, which can include email addresses.

## Extending and testing

```bash
pip install boto3 pytest && pytest -q
```

## Removing it

Delete the stack instances, then the StackSet, any management-account stacks, and the hub stack. Tags already applied stay in place.
