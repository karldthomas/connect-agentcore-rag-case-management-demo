# Deployment

deploy-all.sh runs the manifest-ordered SAM/CloudFormation deployment.
Provide the AWS profile, region, Connect instance, release ID, and any
Connect/media inputs explicitly. The property API is deployed with an
AWS_IAM-protected Function URL; the application and voice Lambdas sign their
server-to-server requests.

Run the local contract checks and a plan first:

~~~
python3 -m pytest -q
(cd apps/web && npm test && npm run build)
./deploy-all.sh --plan \
  --environment dev \
  --release-id YYYYMMDD-horizon \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION" \
  --connect-instance-id "$CONNECT_INSTANCE_ID"
~~~

The `06-connect-config` CloudFormation stack owns the inbound contact flow and
configures both pieces of the `connect_nova_sonic` path: the Nova-compatible
`Set voice` action and the Lex `en_US` locale's native
`UnifiedSpeechSettings`. The stack defaults to the active
`amazon.nova-2-sonic-v1:0` Bedrock foundation model, so no manual Connect
Customer bot edit is required after deployment.

Use --stack or --from only for a targeted retry after checking the saved
deployment context and dependency outputs. Do not deploy, claim phone numbers,
or remove resources without an explicit request and the required AWS inputs.
No live deployment is performed by local verification.

SAM artifact-bucket resolution is enabled by default. Use
`--no-resolve-s3` only when an explicit artifact bucket or preconfigured SAM
deployment path is required.

After `03-knowledge`, the runner renders the checked-in corpus, synchronizes
only changed objects under `knowledge/v1/`, removes stale managed objects, and
waits for Bedrock ingestion only when the corpus changed or the latest
ingestion is not complete. After `08-application`, it reads
`ApplicationApiUrl` and updates the Cognito client so that the final Function
URL, with a trailing slash, is registered for both callback and logout. Both
steps are retry-safe and no-op when their desired state is already present.

After an authorized live deployment, verify CloudFormation completion, the
application health path, Cognito configuration, and the text create-then-
callback scenario. The scenario must keep the same Case for a same-number
callback, while an unknown alternate callback number must create a separate
Case history.
