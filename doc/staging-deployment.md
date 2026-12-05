# Scan backend: staging deployment

This workflow runs backend tests on pull requests and on main. It never deploys
production, the website, or the iOS app. It updates **existing** staging resources;
it does not provision them or import any production resources. No AWS access key
is stored in GitHub.

## One-time setup

1. Provision an isolated staging stack, preferably in a separate AWS account.
   This repository only manages DNS and remote state in Terraform today. The
   minimum staging resources are:
   - DynamoDB table **awsornot-staging-scans**, with a String partition key named
     **url**. Do not copy production data.
   - ZIP/Python Lambda **awsornot-staging-scan**, with handler
     **check_url.lambda_handler** and staging dependencies/layers containing
     **requests** and **aws-xray-sdk**. Give it outbound DNS and HTTPS access
     for the published AWS IP ranges. The workflow updates the code only.
   - ZIP/Python Lambda **awsornot-staging-check-ttl** with the existing
     **lambda/functions/check_ttl.py** logic. Its code is not updated by this
     workflow.
   - Express Step Functions state machine **awsornot-staging-scan**. Its
     execution role should only invoke those two staging functions and get/put
     items in the staging table (plus scoped logging if configured). The
     initial definition can be a harmless placeholder; invoke it synchronously
     for smoke tests. API Gateway is not required for this first stage.
2. In GitHub create the **awsornot-staging** environment *before* granting IAM
   trust. Allow deployments only from the **main** and **deploy/staging**
   branches using selected deployment branches. Restrict who can update those
   branches; require PR review on **main**, and restrict **deploy/staging** to
   the intended deploy actors. Set the environment variables
   **STAGING_ACCOUNT_ID**, **STAGING_AWS_REGION**, and **STAGING_ROLE_ARN**.
   Add a staging reviewer if you want an approval per run.
3. In the staging AWS account, add the GitHub OIDC identity provider with
   audience **sts.amazonaws.com**, and create the role
   **awsornot-staging-github-deploy**. Scope its trust to the exact repo and
   GitHub environment. For a repository with the default subject format, the
   trust relationship is below. If the repository uses immutable subject claims,
   use the corresponding exact subject instead. Do not wildcard the subject.
   See [GitHub OIDC in AWS](https://docs.github.com/en/actions/how-tos/secure-your-work/security-harden-deployments/oidc-in-aws).

Replace **ACCOUNT** and **REGION** before applying any policy. Trust policy:

~~~json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Principal": {"Federated": "arn:aws:iam::ACCOUNT:oidc-provider/token.actions.githubusercontent.com"},
    "Action": "sts:AssumeRoleWithWebIdentity",
    "Condition": {
      "StringEquals": {
        "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
        "token.actions.githubusercontent.com:sub": "repo:tigpt/AWSorNOT:environment:awsornot-staging"
      }
    }
  }]
}
~~~

Deploy role permission policy. Keep it separate from the Step Functions and
Lambda execution roles; it does not need IAM write or role-passing permissions.

~~~json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": ["lambda:GetFunctionConfiguration", "lambda:UpdateFunctionCode"],
      "Resource": "arn:aws:lambda:REGION:ACCOUNT:function:awsornot-staging-scan"
    },
    {
      "Effect": "Allow",
      "Action": ["states:DescribeStateMachine", "states:UpdateStateMachine", "states:StartSyncExecution"],
      "Resource": "arn:aws:states:REGION:ACCOUNT:stateMachine:awsornot-staging-scan"
    },
    {
      "Effect": "Allow",
      "Action": "states:ValidateStateMachineDefinition",
      "Resource": "*"
    }
  ]
}
~~~

## Run and verify

- Once this workflow is on **main**, run **Scan backend** on **main** with
  **auth-only** (the default). It assumes the OIDC role and verifies the caller
  account with AWS STS. It does not need or modify any backend resources.
- When the staging stack exists, run **validate**. It checks the AWS account,
  staging resources, and rendered definition without updating anything.
- Then explicitly choose **deploy**, or advance **deploy/staging** to a reviewed
  commit already on **main**. The latter is the path for an authorized deployer
  who can update GitHub refs but cannot run a dispatch. Merge to **main** alone
  never deploys. Create the staging branch only after the validate-only run and
  when you intend to deploy; its first push is a deploy trigger. Verify that
  GitHub created a run for the commit before reporting success.
- The deploy updates Lambda, waits for it, updates Step Functions, then runs
  two staging scans on the same host. It checks legacy field types, original
  URL echo, and hostname cache reuse. It does not exercise API Gateway or an
  installed App Store binary. Stage those separately before production.
- A red run after the first update can mean a partial staging rollout. Do not
  treat it as an automatic rollback. To restore, update the state machine back
  first, then restore the last known good Lambda package and wait for it.
  Save the existing definition and Lambda code through your normal release
  process before the first rollout. Production IAM and automation are out of
  scope for this workflow.

Local checks: **python3 -m unittest discover -s tests -v**. The tests mock AWS
and there is no need to sign in or deploy anything to run them.
