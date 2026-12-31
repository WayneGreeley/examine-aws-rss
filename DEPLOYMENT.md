# Deployment Guide

This guide deploys the AWS News Learning Agent as two CloudFormation stacks. It defaults to Region `us-east-1` and the AWS CLI profile selected by `AWS_PROFILE`.

## Prerequisites

- AWS CLI configured with a profile that can deploy to your account
- AWS SAM CLI 1.150.0+
- Python 3.12+
- Permission to create the application and secret-stack resources
- Amazon Bedrock access for Amazon Ergo 1.0 through US cross-Region inference
- A valid email address
- An AWS Budget or cost alert if deploying beyond a short experiment

Set these shell variables before running the commands. If you already export them, your values are preserved.

```bash
export AWS_PROFILE="${AWS_PROFILE:-default}"
export AWS_REGION="${AWS_REGION:-us-east-1}"
```

Run local validation before deployment:

```bash
sam validate --lint --template template.yaml
sam validate --lint --template secret-template.yaml
sam build
```

## 1. Review the security design

Read `SECURITY.md`. The application creates a public, signed feedback endpoint, so review the throttling, logging, and key-rotation decisions before exposing it.

## 2. Create the secret stack

The signing key is generated in a separate template. No secret value is placed in the repository or passed through a command-line argument.

```bash
aws cloudformation deploy \
  --template-file secret-template.yaml \
  --stack-name aws-news-learning-agent-secrets \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION"
```

Retrieve the generated ARN:

```bash
SIGNING_KEY_SECRET_ARN=$(aws cloudformation describe-stacks \
  --stack-name aws-news-learning-agent-secrets \
  --query 'Stacks[0].Outputs[?OutputKey==`SigningKeySecretArn`].OutputValue' \
  --output text \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION")
```

If this stack already exists with a different secret name, use its existing ARN instead of creating another secret.

## 3. Build the application

```bash
sam build
```

Expected result:

```text
Build Succeeded
```

## 4. Deploy the application

```bash
sam deploy --guided \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION" \
  --parameter-overrides "UserEmail=your.email@example.com SigningKeySecretArn=$SIGNING_KEY_SECRET_ARN"
```

Use these values:

| Prompt | Value |
|---|---|
| Stack Name | `aws-news-learning-agent` |
| AWS Region | `us-east-1` |
| UserEmail | Your notification address |
| SigningKeySecretArn | The ARN from step 2 |
| Confirm changes before deploy | `Y` |
| Allow SAM CLI IAM role creation | `Y` |
| Disable rollback | `N` |
| Save arguments to configuration file | `Y` |
| SAM configuration file | `samconfig.toml` |
| SAM configuration environment | `default` |

The stack creates:

- Two DynamoDB tables
- One SNS email topic
- The feedback API and its `Prod` stage
- Two Lambda functions and IAM roles
- Two CloudWatch log groups
- An EventBridge Scheduler schedule
- A Lambda invoke permission for the scheduler

It does not create another signing key; it references the secret stack.

## 5. Confirm the SNS subscription

Check the email inbox for the SNS subscription confirmation and click the confirmation link. The application cannot deliver a digest before confirmation.

## 6. Verify the deployment

### Stack status

```bash
aws cloudformation describe-stacks \
  --stack-name aws-news-learning-agent \
  --query 'Stacks[0].StackStatus' \
  --output text \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION"
```

Expected: `CREATE_COMPLETE`.

### Stack outputs

```bash
aws cloudformation describe-stacks \
  --stack-name aws-news-learning-agent \
  --query 'Stacks[0].Outputs' \
  --output table \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION"
```

Expected outputs include `FeedbackApiUrl`, `SNSTopicArn`, `PreferencesTableName`, and `ArticlesTableName`.

### Lambda functions

```bash
aws lambda list-functions \
  --query 'Functions[?contains(FunctionName, `aws-news-learning-agent`)].FunctionName' \
  --output table \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION"
```

Expected:

- `aws-news-learning-agent-fetch-rss`
- `aws-news-learning-agent-record-feedback`

### Schedule

```bash
aws scheduler list-schedules \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION"
```

Find the schedule associated with `aws-news-learning-agent-fetch-rss`. Its expression should be `cron(0 5 * * ? *)` with timezone `America/Chicago`.

## 7. Test the application

Invoke the fetch function:

```bash
aws lambda invoke \
  --function-name aws-news-learning-agent-fetch-rss \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION" \
  response.json

cat response.json
```

A healthy response has `statusCode` 200. Its body includes `articles_found`, `articles_in_digest`, `articles_filtered`, `digests_sent`, and `preferences_count`.

- `digests_sent: 1` means one digest email was published.
- `digests_sent: 0` means no article was selected and no email was sent.
- A non-200 response means no successful digest run occurred; check the logs.

### Verify feedback

Open the digest and click one feedback link. The GET request shows a confirmation form without recording anything. Press **Confirm feedback** to submit the POST request. A first submission should show a confirmation. Submitting the same link again should show an "already used" message and must not create another preference.

Inspect preferences:

```bash
aws dynamodb scan \
  --table-name aws-news-learning-agent-preferences \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION"
```

### Inspect logs

```bash
aws logs tail /aws/lambda/aws-news-learning-agent-fetch-rss \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION"

aws logs tail /aws/lambda/aws-news-learning-agent-record-feedback \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION"
```

The logs should not contain raw API Gateway events, query strings, signatures, or email addresses.

## Updating

After code or template changes:

```bash
sam build
sam deploy --profile "$AWS_PROFILE" --region "$AWS_REGION" --no-confirm-changeset
```

Changing `UserEmail` creates a new SNS subscription that must be confirmed. Changing `SigningKeySecretArn` changes key lookup; keep old keys available until outstanding links expire.

## Cost Monitoring

### Lambda error alarm

```bash
aws cloudwatch put-metric-alarm \
  --alarm-name aws-news-agent-fetch-errors \
  --alarm-description "Alert on digest Lambda errors" \
  --namespace AWS/Lambda \
  --metric-name Errors \
  --dimensions Name=FunctionName,Value=aws-news-learning-agent-fetch-rss \
  --statistic Sum \
  --period 300 \
  --evaluation-periods 1 \
  --threshold 1 \
  --comparison-operator GreaterThanThreshold \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION"
```

For AWS Billing metrics, enable billing alerts first and use the `us-east-1` billing metric Region. A service-level Bedrock estimate alone does not show article count or token efficiency, so also inspect Bedrock usage metrics.

## Troubleshooting

### Deployment fails

```bash
aws cloudformation describe-stack-events \
  --stack-name aws-news-learning-agent \
  --max-items 20 \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION"
```

Common causes:

- `SigningKeySecretArn` does not match the account/Region or is malformed
- Ergo is not available from the selected source Region
- The deployer lacks IAM or service permissions
- An SNS email address is invalid

### No email

1. Check the SNS subscription state.
2. Check the fetch Lambda logs.
3. Invoke the function manually and inspect `response.json`.
4. Confirm `articles_in_digest` is greater than zero.

### Feedback link returns an error

1. Check that the full URL was copied without truncation.
2. Check that it is less than seven days old.
3. Check that no query parameter was edited.
4. Check the feedback Lambda logs for signing-key or storage failures.

### Bedrock returns AccessDeniedException

- Confirm the Lambda uses `us.amazon.ergo-1.0`, not the base model ID.
- Confirm the deployment Region is a supported US inference-profile source Region.
- Confirm the role has the inference-profile ARN and all four US destination foundation-model ARNs.
- If you switch to `global.amazon.ergo-1.0`, expand IAM to the Global profile and destination resources.

## Cleanup

### Delete the application stack

```bash
sam delete \
  --stack-name aws-news-learning-agent \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION" \
  --no-prompts
```

This removes the application stack and SAM deployment artifacts. It does not delete the separate secret stack.

### Delete the secret stack

```bash
aws cloudformation delete-stack \
  --stack-name aws-news-learning-agent-secrets \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION"

aws cloudformation wait stack-delete-complete \
  --stack-name aws-news-learning-agent-secrets \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION"
```

The secret remains scheduled for recovery for a period and cannot be charged after being marked for deletion. To recreate the same name during that window, restore the secret or choose a different name.

### Verify cleanup

```bash
aws lambda list-functions \
  --query 'Functions[?contains(FunctionName, `aws-news-learning-agent`)]' \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION"

aws dynamodb list-tables \
  --query 'TableNames[?contains(@, `aws-news-learning-agent`)]' \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION"

aws sns list-topics \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION"

aws apigateway get-rest-apis \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION"

aws scheduler list-schedules \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION"
```

Also inspect CloudWatch log groups, S3 SAM artifact buckets, the secret stack, and Cost Explorer after billing data refreshes. No document can guarantee a $0 account-wide bill without that final check.

## Troubleshooting Deletion

If `sam delete` fails:

```bash
aws cloudformation describe-stacks \
  --stack-name aws-news-learning-agent \
  --query 'Stacks[0].{Status:StackStatus,Protection:EnableTerminationProtection}' \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION"
```

Resolve the resources shown in the CloudFormation events, then retry `sam delete --no-prompts`. Do not delete the secret stack until the application stack is gone, because the Lambdas reference that secret.

## Next Steps

1. Confirm the SNS subscription.
2. Invoke the function once and inspect the digest.
3. Click a feedback link and verify that a second click is idempotent.
4. Review the next scheduled run and the resulting preferences.
5. Check actual Bedrock token usage and costs after one week.
