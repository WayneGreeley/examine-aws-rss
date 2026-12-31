# AWS News Learning Agent

An AI-powered agent that reads AWS RSS feeds daily, filters them with Amazon Bedrock Ergo, and sends **one email digest per day**. Feedback links in the digest teach the filter which topics to avoid.

## Features

- **Daily digest**: One email containing all selected articles
- **Dual RSS feeds**: Monitors "What's New with AWS" and the AWS News Blog
- **Ergo filtering**: Uses Amazon Ergo 1.0 through a US cross-Region inference profile
- **Dynamic feedback options**: Ergo generates contextual "not interested" choices
- **Preference learning**: Negative feedback is included in later filtering decisions
- **Signed feedback links**: HMAC-SHA256, seven-day expiration, and atomic single-use enforcement
- **Local schedule**: Runs at 5 AM America/Chicago, including daylight-saving changes
- **Private deployment parameters**: Email is `NoEcho`, and `samconfig.toml` is gitignored

## Architecture

```
EventBridge Scheduler (5 AM America/Chicago)
    |
    v
Lambda: fetch-rss
    |
    +--> Fetch both RSS feeds (72 hours on first run, then 24 hours)
    +--> Read learned preferences from DynamoDB
    +--> Ask Amazon Ergo for a decision and feedback options per article
    +--> Build one digest and publish one SNS email
    +--> Mark articles processed with a 90-day TTL

User opens one signed feedback link
    |
    v
API Gateway -> Lambda: record-feedback
    |
    +--> GET: validate signature and show a confirmation form (no write)
    +--> POST: record the preference after the user confirms
    +--> Atomically write the preference once
    +--> Show an escaped, non-cacheable confirmation page

Next run: Ergo receives the learned negative preferences
```

The application uses two CloudFormation stacks:

- `aws-news-learning-agent-secrets`: generates and owns the signing key
- `aws-news-learning-agent`: contains the application resources

This keeps secret generation out of the application template.

## Security

- HMAC-SHA256 signs every mutable feedback field: article ID, timestamp, filter type, filter value, and key ID
- Seven-day expiration and a five-minute future-clock skew limit
- Active and previous signing keys support controlled rotation; secrets are cached for at most five minutes
- Deterministic DynamoDB keys with `attribute_not_exists` make feedback single-use under concurrency
- Signing keys stay in Secrets Manager, never in code, templates, logs, or git
- Email parameter is `NoEcho`; raw API Gateway events and feedback URLs are not logged
- HTML responses escape dynamic values and include CSP, HSTS, frame denial, MIME protection, and `Cache-Control: no-store`
- Least-privilege IAM statements for DynamoDB, SNS, Secrets Manager, and Bedrock
- API Gateway throttling and reserved feedback-Lambda concurrency limit abuse
- DynamoDB encryption at rest and point-in-time recovery

## Prerequisites

1. An AWS account with permission to deploy CloudFormation, Lambda, DynamoDB, SNS, API Gateway, EventBridge Scheduler, IAM, and Secrets Manager
2. [AWS SAM CLI](https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/install-sam-cli.html)
3. AWS CLI configured with a profile that can deploy to your AWS account
4. Python 3.12+
5. Amazon Bedrock access for Amazon Ergo 1.0 in a supported US cross-Region inference source Region, such as `us-east-1`
6. A valid email address

The default Region is `us-east-1`. The template's US inference-profile IAM permissions cover the Ergo US source and destination Regions documented by AWS.

Every AWS CLI and SAM deploy command below uses these shell variables. Set `AWS_PROFILE` to your own profile before deploying; the default is `default`.

```bash
export AWS_PROFILE="${AWS_PROFILE:-default}"
export AWS_REGION="${AWS_REGION:-us-east-1}"
```

## Cost Considerations

Bedrock cost depends on article count, prompt size, reasoning output, and generated filters. Estimate monthly spend from current prices and observed token usage.

| Service | Usage pattern | Cost consideration |
|---|---|---|
| Lambda | One scheduled fetch and feedback requests | Usually within Free Tier at this volume |
| DynamoDB | Low request volume, two on-demand tables | Requests plus storage and PITR backup storage |
| SNS | One digest email per day | Typically within Free Tier |
| API Gateway | Feedback clicks | Typically within Free Tier |
| EventBridge Scheduler | One schedule | Typically within Free Tier |
| Secrets Manager | One secret | $0.40/month after any applicable free trial |
| Bedrock Ergo | One filtering call per new article | Token-based; US and Global inference prices differ |
| CloudWatch Logs | Lambda logs with 30-day retention | Ingestion/storage after Free Tier |
| S3 | SAM deployment artifacts | Small storage cost may apply |

Amazon Ergo Global CRIS is listed at $1.00 per million input tokens and $3.00 per million output tokens; US CRIS is $1.10 and $3.30 respectively. Use actual input, output, and reasoning token metrics to estimate Bedrock spend.

Set an AWS Budget or cost-anomaly alert for production use.

## Deployment

### 1. Clone and enter the repository

```bash
git clone https://github.com/YOUR_GITHUB_USERNAME/examine-aws-rss.git
cd examine-aws-rss
```

### 2. Create the signing-key secret stack

```bash
aws cloudformation deploy \
  --template-file secret-template.yaml \
  --stack-name aws-news-learning-agent-secrets \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION"
```

Get the generated secret ARN:

```bash
SIGNING_KEY_SECRET_ARN=$(aws cloudformation describe-stacks \
  --stack-name aws-news-learning-agent-secrets \
  --query 'Stacks[0].Outputs[?OutputKey==`SigningKeySecretArn`].OutputValue' \
  --output text \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION")
```

### 3. Build the application

```bash
sam build
```

### 4. Deploy the application stack

```bash
sam deploy --guided \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION" \
  --parameter-overrides "UserEmail=your.email@example.com SigningKeySecretArn=$SIGNING_KEY_SECRET_ARN"
```

Use these values when prompted:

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

`UserEmail` is `NoEcho`, but a saved `samconfig.toml` still contains your email locally and is gitignored. Never commit it.

### 5. Confirm the SNS subscription

Open the SNS confirmation email and click the confirmation link. SNS requires this confirmation before it delivers the digest.

### 6. Test the digest

```bash
aws lambda invoke \
  --function-name aws-news-learning-agent-fetch-rss \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION" \
  response.json

cat response.json
```

To use a wider window for a one-off manual test, pass an `hours_back` value from 1 to 168:

```bash
aws lambda invoke \
  --function-name aws-news-learning-agent-fetch-rss \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION" \
  --cli-binary-format raw-in-base64-out \
  --payload '{"hours_back":120}' \
  response.json
```

A successful response has this general shape:

```json
{
  "statusCode": 200,
  "body": "{\"message\": \"Daily digest completed\", \"articles_in_digest\": 3, \"articles_filtered\": 1, \"digests_sent\": 1}"
}
```

If `articles_in_digest` is zero, no email is sent. Check the fetch-rss logs if you expected articles.

## How It Works

### Daily filtering

1. The Scheduler invokes the fetch Lambda at 5 AM Central.
2. The Lambda reads both feeds and loads all preferences, including paginated results.
3. Ergo evaluates each new article against negative preferences and returns up to five feedback options.
4. The Lambda sends one digest with all accepted articles.
5. If SNS publication succeeds, accepted articles are marked `sent`; rejected articles are marked `filtered`.
6. If SNS publication fails, accepted articles are marked `send_failed` and their IDs are saved in a retry-state item. The next run retries them even if they have fallen outside the RSS lookback window.

### Feedback learning

Each feedback link contains an article ID, filter type and value, timestamp, key ID, and signature. Opening a link sends a GET request that validates the fields and displays a confirmation form without writing to DynamoDB. Submitting the form sends a POST request that writes a deterministic preference ID with a conditional expression. This extra step prevents email scanners and link prefetchers from consuming feedback links automatically. Repeating a submission returns a friendly message without creating a duplicate.

The next run includes the stored negative preferences in the Ergo prompt. To keep model cost and context bounded, the prompt uses at most the 100 newest unique preferences within a 12,000-character budget. Feedback values are also length-limited and treated as untrusted model input.

## Operations

### Tail logs

```bash
aws logs tail /aws/lambda/aws-news-learning-agent-fetch-rss \
  --follow --profile "$AWS_PROFILE" --region "$AWS_REGION"

aws logs tail /aws/lambda/aws-news-learning-agent-record-feedback \
  --follow --profile "$AWS_PROFILE" --region "$AWS_REGION"
```

Raw API Gateway events, feedback URLs, signatures, and email addresses are intentionally not logged.

### Inspect learned preferences

```bash
aws dynamodb scan \
  --table-name aws-news-learning-agent-preferences \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION"
```

### Inspect processed articles

```bash
aws dynamodb scan \
  --table-name aws-news-learning-agent-articles \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION"
```

### Trigger a run manually

```bash
aws lambda invoke \
  --function-name aws-news-learning-agent-fetch-rss \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION" \
  response.json
```

The schedule has retries disabled to avoid duplicate digest delivery. A failed manual run can be retried after checking the logs.

## Customization

### Change the schedule

Edit `template.yaml`:

```yaml
Events:
  DailySchedule:
    Type: ScheduleV2
    Properties:
      ScheduleExpression: cron(0 5 * * ? *)
      ScheduleExpressionTimezone: America/Chicago
```

Use `ScheduleExpressionTimezone` to keep delivery at 5 AM local time across daylight-saving changes.

### Add RSS feeds

Edit `RSS_FEEDS` in `src/fetch_rss/app.py`, then run `sam build` and `sam deploy --profile "$AWS_PROFILE" --region "$AWS_REGION" --no-confirm-changeset`.

### Change lookback behavior

The first successful scheduled run uses 72 hours; later scheduled runs use 24 hours. A dedicated state item in the articles table tracks this, so an empty feed does not reset the first-run behavior. Manual invocations can override the window with an `hours_back` event value from 1 to 168.

## Troubleshooting

### No digest email

1. Confirm the SNS subscription.
2. Check the fetch Lambda logs for feed, Bedrock, or SNS errors.
3. Invoke the function manually and inspect `response.json`.
4. Verify Ergo model access and that the deployment Region supports the US inference profile.

### Feedback links fail

1. Check the feedback Lambda logs for validation or storage errors.
2. Confirm that the link is less than seven days old and has not been altered.
3. Verify that the secret stack still exists and its ARN matches the application parameter.
4. Remember that old links become invalid if their signing key is removed from both `signing-key` and `previous-signing-key`.

### Bedrock errors

The default configuration uses `us.amazon.ergo-1.0` through US cross-Region inference. To use `global.amazon.ergo-1.0`, update the IAM resources to cover the Global inference profile and all Global destination foundation-model ARNs.

### High costs

1. Check Bedrock input/output token usage and the number of new articles.
2. Reduce the feed count or add more selective preferences.
3. Disable the schedule temporarily using the EventBridge Scheduler console or AWS CLI.
4. Review CloudWatch Logs, DynamoDB PITR storage, and S3 artifact storage.

## Uninstall and Cost Cleanup

Delete both stacks. `sam delete` removes the application stack and its packaged deployment artifacts.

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

Secrets Manager schedules the secret for recovery rather than erasing it immediately. AWS does not charge for secrets marked for deletion, but the name cannot be reused until the recovery window ends unless you restore or force-delete it.

### Verify application resources are gone

```bash
aws cloudformation describe-stacks \
  --stack-name aws-news-learning-agent \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION"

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

A CloudFormation "stack does not exist" error is expected for the deleted application stack. The list commands should not show this project's resources.

Also check:

- CloudWatch log groups for both functions
- The SAM CLI managed S3 bucket and any remaining artifact versions
- The secret stack and secret deletion status
- AWS Cost Explorer after billing data refreshes

Deleting both stacks removes the resources created for this project. Check AWS Cost Explorer after billing data refreshes to confirm that no charges remain.

## Security Maintenance

- Never commit `samconfig.toml`, AWS credentials, secret values, real email addresses, or account-specific configuration.
- Rotate the signing key by storing the old value as `previous-signing-key` and a new value as `signing-key`, then allow warm Lambda caches to expire.
- Review CloudWatch logs periodically, but do not enable raw API Gateway event logging without redaction.
- Run `sam validate --lint`, the unit tests, and a secret scan before publishing changes.
- Use GitHub noreply addresses for commit metadata if you do not want author emails public.

## Contributing

This is a learning project. Useful extensions include positive feedback, Slack or Teams delivery, a preference-management page, and a weekly summary mode.

## License

MIT License

## Support

Check CloudWatch logs first, then open a GitHub issue with sanitized logs and the deployment Region. Do not include email addresses, account IDs, secret values, feedback URLs, or signatures in an issue.
