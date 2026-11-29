# Deployment

deploy-all.sh runs the manifest-ordered SAM/CloudFormation deployment.
Provide the AWS profile, region, Connect instance, release ID, and any
Connect/media inputs explicitly. The property API is deployed with an
AWS_IAM-protected Function URL; the application and voice Lambdas sign their
server-to-server requests.

## Repository structure

| Directory | Contents |
| --- | --- |
| `agentcore/` | AgentCore configuration, tool definitions, and knowledge retrieval adapter. |
| `connect/flows/` | Amazon Connect contact flow assets. |
| `integrations/` | Connect, Cases, authorization, and application adapters. |
| `infrastructure/cloudformation/` | CloudFormation deployment stacks. |
| `apps/api/` | Application API. |
| `apps/web/` | Case Explorer web application. |
| `tests/` | Unit tests and deployment-contract tests. |

## Local development and testing

Use Python 3.12 or newer.

The local checks do not require AWS credentials.

### Python tests

```bash
python3 -m pytest -q
```

### Web application tests and build

```bash
cd apps/web
npm test
npm run build
```

### Python linting

```bash
python3 -m ruff check .
```

### Repository checks

```bash
git diff --check
```

### Infrastructure validation

Validate modified SAM templates before deployment:

```bash
sam validate --template-file <template>
```

Local tests validate application behavior and deployment contracts. Testing the live integration requires deployed AWS resources and an operational Amazon Connect instance.

After the local checks pass, create a deployment plan:

~~~
./deploy-all.sh --plan \
  --environment dev \
  --release-id YYYYMMDD-horizon \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION" \
  --connect-instance-id "$CONNECT_INSTANCE_ID"
~~~

The `06-connect-config` CloudFormation stack owns the inbound contact flow and
configures the native speech-to-speech path: the Nova-compatible `Set voice`
action and the Lex `en_US` locale's native
`UnifiedSpeechSettings`. The stack defaults to the active
`amazon.nova-2-sonic-v1:0` Bedrock foundation model, so no manual Connect
Customer bot edit is required after deployment.

## Configuration sequence

The deployment and Connect integration are configured in this order:

1. Deploy the backend Lambda function.
2. Create the AgentCore Gateway.
3. Register the Lambda function as a Gateway target.
4. Define the MCP tools and their input schemas.
5. Configure Gateway authentication and policy enforcement.
6. Register the Gateway endpoint through AWS AppIntegrations.
7. Configure the Connect assistant and AI agent to use the MCP integration.
8. Grant the required permissions through the AI agent security profile.
9. Associate the assistant with the Connect contact flow.

Deployment can provision billable AWS resources and modify an existing Amazon
Connect environment. Review the target account, region, resource configuration,
and permissions before proceeding.

## Deployed integration contract

The current deployment uses the native Connect Customer orchestration agent with
Nova Sonic. These files are the source of truth for the deployed integration:

| Concern | Source of truth | Deployed contract |
| --- | --- | --- |
| AgentCore Gateway and policy | [`infrastructure/cloudformation/stacks/05-agentcore.yaml`](../infrastructure/cloudformation/stacks/05-agentcore.yaml), [`agentcore/`](../agentcore/) | Read-only MCP tool `search_knowledge_base`, backed by a Lambda target that retrieves from the Bedrock Knowledge Base. |
| Connect AI and MCP integration | [`infrastructure/cloudformation/stacks/05-connect-ai.yaml`](../infrastructure/cloudformation/stacks/05-connect-ai.yaml) | Registers the Gateway MCP application and grants the orchestration agent access to `search_knowledge_base`. |
| Contact flow and speech configuration | [`infrastructure/cloudformation/stacks/06-connect-config.yaml`](../infrastructure/cloudformation/stacks/06-connect-config.yaml), [`connect/flows/horizon-inbound.json`](../connect/flows/horizon-inbound.json) | Configures `AMAZON.QInConnectIntent`, Nova Sonic `UnifiedSpeechSettings`, Return-to-Control routing, and Connect Cases. |
| Case fulfillment | [`integrations/voice_agent.py`](../integrations/voice_agent.py) | Validates the trusted Connect action, resolves resident context, and creates or updates the owning Connect Case. |

### IAM permissions

IAM controls the AWS service calls required to execute a tool.

For the knowledge retrieval operation, the relevant permissions include:

- Permission for AgentCore Gateway to invoke the registered Lambda function.
- Permission for the Lambda execution role to call `bedrock:Retrieve`.
- Access to the Knowledge Base associated with the retrieval operation.

These permissions are independent of the Gateway's JWT authorizer and Cedar policies.

A request can pass Gateway authentication and policy evaluation but still fail if the Lambda execution role lacks permission to access the downstream AWS resource.

The deployed Connect Customer agent has three Return-to-Control actions:

- `Complete` ends a resolved conversation without a Case write.
- `Escalate` returns control to the flow for transfer to a human representative.
- `CreateMaintenanceCase` is available only after the resident explicitly confirms
  a concrete maintenance request. The flow passes its validated arguments to the
  application Case writer; it is not a direct MCP write tool.

`search_knowledge_base` is read-only. Its full Connect MCP tool identifier is
`gateway_${AgentCoreGatewayId}__horizonknowledgetools___search_knowledge_base`.
It must not be used as evidence that a resident is authorized to access or
modify a business record.

Amazon Connect Cases are the durable source of truth for maintenance work
orders. The [`property_system/`](../property_system/) package supplies synthetic
resident, property, lease, and domain context; it is not a second durable Case
or work-order store. Shared models and serialization live in
[`contracts/`](../contracts/).

Case creation and callback handling are retry-safe. The application searches for
an active Case for the authorized resident before creating a new one. A matching
active Case keeps the same Case ID, appends an idempotent Case comment, and
attaches the current Connect contact when needed. A new Case uses an idempotency
client token, and comment markers prevent duplicate follow-up comments. An
unknown alternate callback number starts a separate Case history rather than
silently appending to an existing Case.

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

## Post-deployment verification

After an authorized live deployment, verify:

- CloudFormation completes successfully and the application health path responds.
- Cognito contains the final application Function URL for callback and logout.
- The AgentCore Gateway endpoint is registered with Connect.
- The Gateway target exposes `search_knowledge_base`.
- The Connect AI agent can access the MCP integration through its security profile.
- The Gateway accepts JWTs issued for the configured integration.
- Cedar policies permit the intended tool operations.
- The Lambda execution role can retrieve information from the Knowledge Base.
- A resident receives an answer based on retrieved documentation.
- A confirmed maintenance request creates or updates a Connect Case.
- Authorization failures and service errors follow the configured escalation paths.
- The text create-then-callback scenario keeps the same Case for a same-number callback, while an unknown alternate callback number creates a separate Case history.
