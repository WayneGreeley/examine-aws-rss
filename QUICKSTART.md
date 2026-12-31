# Quick Start

Deploy the daily AWS news digest in a few steps. See `DEPLOYMENT.md` for the full guide.

## Prerequisites

- AWS CLI configured with a profile that can deploy to your account
- AWS SAM CLI and Python 3.12+
- Permission to deploy the application and secret-stack resources
- Amazon Bedrock access for Amazon Ergo 1.0 in a supported US Region
- A valid notification email address

Set these shell variables before running the commands:

```bash
export AWS_PROFILE="${AWS_PROFILE:-default}"
export AWS_REGION="${AWS_REGION:-us-east-1}"
```

## Deploy

### 1. Create the signing-key stack

```bash
aws cloudformation deploy \
  --template-file secret-template.yaml \
  --stack-name aws-news-learning-agent-secrets \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION"

SIGNING_KEY_SECRET_ARN=$(aws cloudformation describe-stacks \
  --stack-name aws-news-learning-agent-secrets \
  --query 'Stacks[0].Outputs[?OutputKey==`SigningKeySecretArn`].OutputValue' \
  --output text \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION")
```

### 2. Build and deploy the application

```bash
sam build
sam deploy --guided \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION" \
  --parameter-overrides "UserEmail=your.email@example.com SigningKeySecretArn=$SIGNING_KEY_SECRET_ARN"
```

Use stack name `aws-news-learning-agent` and Region `us-east-1`. Save the configuration when prompted. `samconfig.toml` is gitignored.

## Confirm Email

Click the SNS subscription confirmation link. No digest arrives before confirmation.

## Test

```bash
aws lambda invoke \
  --function-name aws-news-learning-agent-fetch-rss \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION" \
  response.json

cat response.json
```

The function sends at most one digest per invocation. If no articles are selected, it sends no email.

## Use

1. Read the daily digest at 5 AM Central.
2. Click a feedback link to reject a topic, then press **Confirm feedback**.
3. Check later digests to see whether filtering improves.

## Monitor

```bash
aws logs tail /aws/lambda/aws-news-learning-agent-fetch-rss \
  --follow \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION"

aws dynamodb scan \
  --table-name aws-news-learning-agent-preferences \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION"
```

## Costs

Bedrock charges depend on article count and input/output tokens. Secrets Manager, PITR, logs, and artifact storage can also add small charges. Set a budget alert; the previous fixed monthly estimate is not reliable.

## Cleanup

Delete both stacks:

```bash
sam delete \
  --stack-name aws-news-learning-agent \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION" \
  --no-prompts

aws cloudformation delete-stack \
  --stack-name aws-news-learning-agent-secrets \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION"

aws cloudformation wait stack-delete-complete \
  --stack-name aws-news-learning-agent-secrets \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION"
```

Then verify the resources are gone:

```bash
aws lambda list-functions \
  --query 'Functions[?contains(FunctionName, `aws-news-learning-agent`)]' \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION"

aws dynamodb list-tables \
  --query 'TableNames[?contains(@, `aws-news-learning-agent`)]' \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION"
```

Also check API Gateway, EventBridge Scheduler, SNS, CloudWatch Logs, S3 artifacts, the secret stack, and Cost Explorer. Secrets marked for deletion are not charged, but their names remain reserved during the recovery window.

## Help

- [README.md](README.md)
- [SECURITY.md](SECURITY.md)
- [DEPLOYMENT.md](DEPLOYMENT.md)
