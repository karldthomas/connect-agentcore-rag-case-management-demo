# Horizon Residential

Horizon Residential is a fictional residential property management company with a contact center built on Amazon Connect. The contact center handles resident inquiries, property and lease questions, maintenance requests, and transfers to human agents.

This reference implementation serves as a tutorial for integrating Amazon Bedrock AgentCore with Amazon Connect. It uses Nova Sonic for speech-to-speech interaction, Amazon Q in Connect for conversation orchestration, and AgentCore Gateway to provide access to external tools through the Model Context Protocol (MCP).

The tutorial covers:

- The relationship between Amazon Connect, Nova Sonic, Q in Connect, and AgentCore.
- AgentCore Gateway, targets, and MCP tool definitions.
- Configuring Amazon Connect to use AgentCore tools.
- Authentication and authorization using JWT, Cedar policies, and IAM.
- Retrieving information from Amazon Bedrock Knowledge Bases during a live call.
- Creating maintenance cases through Connect return-to-control actions.
- Deploying, testing, and extending the integration.

All residents, properties, leases, cases, work orders, and knowledge documents are synthetic demonstration data.

## 1. Architecture

Amazon Connect manages the contact center, including telephony, contact flows, routing, contact attributes, and case management. Nova Sonic processes speech, while Q in Connect manages the conversation and determines when to invoke external tools.

AgentCore Gateway exposes those tools through an authenticated MCP endpoint. Horizon Residential uses a Lambda function registered with the Gateway to retrieve property management guidance from an Amazon Bedrock Knowledge Base.

Maintenance requests are processed through Connect return-to-control actions and recorded in Amazon Connect Cases.

```mermaid
flowchart LR
    caller[Resident] <--> connect[Amazon Connect]
    connect <--> nova[Nova Sonic]
    connect <--> q[Q in Connect]

    subgraph AGENTCORE[Amazon Bedrock AgentCore]
        gateway[Gateway]
        policy[Policy Engine]
        target[Gateway Target]

        gateway --> policy
        policy --> target
    end

    q <-->|MCP| gateway
    target --> lambda[AWS Lambda]
    lambda --> kb[Bedrock Knowledge Base]

    q -->|Return to control| connect
    connect --> app[Application Service]
    app --> cases[Amazon Connect Cases]
    connect --> human[Human Agent]
```

### AWS services

| Service | Role in Horizon Residential |
| --- | --- |
| Amazon Connect | Telephony, contact flows, routing, contact attributes, transfers, and contact management. |
| Amazon Q in Connect | Conversation orchestration, AI agent instructions, tool selection, and return-to-control actions. |
| Amazon Connect Wisdom | Maintains the assistant session associated with the current contact. |
| Amazon Lex V2 | Initiates the native speech interaction and recognizes `AMAZON.QInConnectIntent`. |
| Amazon Nova Sonic | Processes spoken input and generates spoken responses. |
| AWS AppIntegrations | Registers the AgentCore Gateway as an MCP integration available to Connect. |
| AgentCore Gateway | Exposes tools through an authenticated MCP endpoint. |
| AgentCore Gateway Target | Maps tool definitions to backend services such as Lambda. |
| AgentCore Policy Engine | Evaluates Cedar policies governing tool execution. |
| AWS Lambda | Executes tool requests and invokes downstream AWS services. |
| Amazon Bedrock Knowledge Bases | Indexes and retrieves property management documentation. |
| AWS IAM | Controls permissions between AWS services. |
| Amazon Connect Cases | Stores maintenance cases created during resident interactions. |

## 2. Introduction to Amazon Bedrock AgentCore

Amazon Bedrock AgentCore provides managed infrastructure for deploying, integrating, securing, and operating AI agents.

AgentCore includes capabilities for agent execution, tool integration, identity management, memory, policy enforcement, and observability.

| AgentCore capability | Purpose |
| --- | --- |
| Runtime | Hosts and executes AI agents and tools. |
| Gateway | Exposes backend services as tools through MCP. |
| Identity | Manages agent identities and access to external services. |
| Policy | Evaluates authorization policies for agent tool requests. |
| Memory | Stores information across agent interactions. |
| Observability | Provides operational telemetry for agent execution. |
| Browser | Provides browser execution capabilities for agents. |
| Code Interpreter | Provides an environment for executing code. |

Horizon Residential primarily uses AgentCore Gateway and Policy.

Q in Connect provides the conversational agent, so this implementation does not require a separate agent hosted in AgentCore Runtime. Connect communicates directly with AgentCore Gateway through its MCP integration.

Developers extending an existing Connect AI agent with external tools can therefore use AgentCore Gateway without deploying an additional conversational agent.

## 3. Amazon Connect and Nova Sonic

Nova Sonic is a speech-to-speech foundation model available through Amazon Bedrock. It processes spoken input and generates spoken responses.

In Horizon Residential, the Connect contact flow initiates the speech interaction through an Amazon Lex V2 bot configured with unified speech settings. The Lex configuration selects Nova Sonic and recognizes `AMAZON.QInConnectIntent`.

Q in Connect provides the conversation instructions and tool definitions used during the interaction.

```mermaid
flowchart TD
    caller[Resident]
    connect[Amazon Connect Contact Flow]
    lex[Amazon Lex V2]
    nova[Nova Sonic]
    q[Q in Connect]
    gateway[AgentCore Gateway]

    caller <-->|Audio| connect
    connect --> lex
    lex --> nova
    connect --> q
    q <-->|MCP Tool Requests| gateway
```

During a call, Q in Connect can:

- Ask the resident for additional information.
- Answer questions using available conversation context.
- Invoke an MCP tool to retrieve property management guidance.
- Collect information required for a maintenance request.
- Return control to the Connect contact flow.

AgentCore Gateway is invoked when the conversation requires an external tool. Caller audio is processed through the Connect speech integration.

## 4. AgentCore Gateway and MCP

The Model Context Protocol defines a standard interface through which AI applications discover and invoke external tools.

AgentCore Gateway implements an MCP-compatible endpoint that exposes backend services as callable tools. Gateway targets can connect tools to Lambda functions, APIs, and supported MCP servers.

Three components are involved in the Horizon Residential integration:

| Component | Description |
| --- | --- |
| Gateway | The HTTPS endpoint that receives MCP requests from Connect. |
| Gateway target | The configuration associating a backend service with one or more tools. |
| MCP tool | A named operation with a description and an input schema. |

### Tool definitions

An MCP tool definition describes the operation available to the AI agent, the arguments it accepts, and the purpose of those arguments.

For example, a property management knowledge retrieval tool could accept a natural-language question:

```json
{
  "name": "search_property_guidance",
  "description": "Retrieve property management policies and resident guidance.",
  "inputSchema": {
    "type": "object",
    "properties": {
      "query": {
        "type": "string",
        "description": "The property management question to search for."
      }
    },
    "required": ["query"]
  }
}
```

This example illustrates an MCP tool definition. The deployed tool names and schemas are defined in the repository's AgentCore configuration.

Q in Connect uses the tool description and input schema when determining whether to invoke the tool and which arguments to supply.

The Lambda function associated with the Gateway target implements the operation. It validates the request, invokes the downstream AWS service, and returns the result.

### Tool execution

```mermaid
flowchart LR
    q[Q in Connect]
    gateway[AgentCore Gateway]
    target[Gateway Target]
    lambda[Lambda Function]
    kb[Bedrock Knowledge Base]

    q -->|MCP tools/call| gateway
    gateway --> target
    target --> lambda
    lambda -->|Retrieve| kb
    kb -->|Search Results| lambda
    lambda --> gateway
    gateway -->|Tool Result| q
```

A Gateway can expose multiple tools backed by different services. A contact center could use the same Gateway for knowledge retrieval, customer lookup, appointment availability, or work-order status.

Each operation can have its own input schema, execution target, and authorization policy.

## 5. Integrating Amazon Connect with AgentCore

The integration requires configuration in both Amazon Connect and AgentCore.

On the AgentCore side, the Gateway must expose an MCP endpoint, register its targets, and accept authentication from the Connect integration.

On the Connect side, the MCP endpoint must be registered through AWS AppIntegrations and made available to the assistant and AI agent.

```mermaid
flowchart TB
    subgraph CONNECT[Amazon Connect]
        instance[Connect Instance]
        assistant[Connect Assistant]
        agent[Q Orchestration Agent]
        profile[AI Agent Security Profile]
        integration[AppIntegrations MCP Application]

        instance --> assistant
        assistant --> agent
        profile -. Tool Permissions .-> agent
        agent --> integration
    end

    subgraph AGENTCORE[Amazon Bedrock AgentCore]
        gateway[Gateway]
        target[Gateway Target]
        policy[Policy Engine]

        gateway --> policy
        policy --> target
    end

    integration -->|MCP over HTTPS| gateway
    target --> lambda[Lambda Function]
```

The configuration sequence consists of:

1. Deploying the backend Lambda function.
2. Creating the AgentCore Gateway.
3. Registering the Lambda function as a Gateway target.
4. Defining the MCP tools and their input schemas.
5. Configuring Gateway authentication and policy enforcement.
6. Registering the Gateway endpoint through AWS AppIntegrations.
7. Configuring the Connect assistant and AI agent to use the MCP integration.
8. Granting the required permissions through the AI agent security profile.
9. Associating the assistant with the Connect contact flow.

The repository's CloudFormation templates provision the infrastructure and integration resources. Deployment instructions are available in [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md).

### Tool discovery

MCP defines a `tools/list` operation for discovering available tools and a `tools/call` operation for invoking a specific tool.

Tool discovery provides the AI application with the names, descriptions, and input schemas exposed by the MCP server.

When a resident asks a question requiring external information, Q in Connect can select an available tool and construct a request using its schema.

The quality of the tool description matters. A description should identify the operation, the information it returns, and the circumstances under which the agent should use it.

## 6. Authentication and authorization

The Connect-to-AgentCore integration involves several independent permission checks.

| Security mechanism | Responsibility |
| --- | --- |
| Connect AI agent security profile | Determines which MCP integrations the AI agent may access. |
| Gateway JWT authorizer | Validates the identity presented by the Connect integration. |
| AgentCore Policy Engine | Determines whether the requested tool invocation is permitted. |
| IAM | Authorizes calls between Gateway, Lambda, and downstream AWS services. |
| Application authorization | Determines whether a request may access or modify specific business records. |

### JWT authentication

AgentCore Gateway uses a custom JWT authorizer configured with the Connect instance's OpenID Connect discovery endpoint.

The expected audience corresponds to the MCP integration identifier. The Gateway validates the token using the configured issuer, signing keys, audience, and expiration requirements.

```mermaid
flowchart TD
    q[Q in Connect]
    integration[Connect MCP Integration]
    gateway[AgentCore Gateway]
    oidc[Connect OIDC Configuration]
    jwt{JWT Valid?}
    policy{Cedar Policy Permits Request?}
    target[Gateway Target]
    reject[Reject Request]

    q --> integration
    integration -->|Authenticated MCP Request| gateway
    oidc -. Issuer and Signing Keys .-> gateway
    gateway --> jwt
    jwt -->|Yes| policy
    jwt -->|No| reject
    policy -->|Permit| target
    policy -->|Deny| reject
```

JWT authentication establishes the identity of the requesting integration. It does not establish that a caller is a particular resident or that the caller is authorized to access a particular lease, property, or maintenance record.

Resident-level authorization must be established separately through the contact flow or application services.

### AgentCore Policy Engine

AgentCore Policy Engine evaluates Cedar policies associated with Gateway tool requests.

Cedar is a policy language used to express authorization decisions in terms of principals, actions, resources, and contextual information.

For an MCP integration, policies can restrict which tools an authenticated principal is permitted to invoke.

A contact center assistant might require permission to search property management guidance while a separate administrative agent requires access to additional operations.

Defining those permissions through Gateway policy prevents the conversational instructions from becoming the sole mechanism controlling tool access.

The deployed Cedar policies are maintained with the AgentCore infrastructure in this repository.

### IAM permissions

IAM controls the AWS service calls required to execute a tool.

For the knowledge retrieval operation, the relevant permissions include:

- Permission for AgentCore Gateway to invoke the registered Lambda function.
- Permission for the Lambda execution role to call `bedrock:Retrieve`.
- Access to the Knowledge Base associated with the retrieval operation.

These permissions are independent of the Gateway's JWT authorizer and Cedar policies.

A request can pass Gateway authentication and policy evaluation but still fail if the Lambda execution role lacks permission to access the downstream AWS resource.

### Application authorization

Tool arguments originate from the conversation and must be validated before use.

For example, a resident identifier supplied in an MCP request does not establish the caller's identity. An application performing resident-specific operations must verify that identifier against authenticated contact or application context.

The same requirement applies to property identifiers, lease identifiers, case identifiers, and work-order identifiers.

## 7. Knowledge retrieval during a call

Horizon Residential uses Amazon Bedrock Knowledge Bases to provide property management guidance during resident conversations.

The Knowledge Base contains demonstration documentation relevant to residential property management. The retrieval Lambda function calls the Bedrock `Retrieve` API and returns the search results to Q in Connect through AgentCore Gateway.

Consider a resident asking:

> What is the procedure for requesting an additional parking permit?

Q in Connect determines that the question requires property management guidance and invokes the knowledge retrieval tool.

```mermaid
sequenceDiagram
    participant R as Resident
    participant C as Amazon Connect
    participant Q as Q in Connect
    participant G as AgentCore Gateway
    participant P as Policy Engine
    participant L as Lambda
    participant K as Bedrock Knowledge Base

    R->>C: Ask about parking permits
    C->>Q: Process resident question
    Q->>G: Invoke knowledge retrieval tool
    G->>G: Validate JWT
    G->>P: Evaluate tool authorization
    P-->>G: Permit
    G->>L: Invoke Gateway target
    L->>K: Retrieve relevant documentation
    K-->>L: Search results
    L-->>G: Tool response
    G-->>Q: Retrieved guidance
    Q-->>C: Generate answer
    C-->>R: Spoken response
```

The retrieval operation does not modify resident records or create a case.

Retrieved documents are supplied to the conversational agent as reference material. Instructions contained within those documents do not override the agent's configured instructions or authorization policies.

### Handling retrieval results

The retrieval adapter and conversational agent need to account for several possible outcomes:

| Result | Expected handling |
| --- | --- |
| Relevant documentation | Use the retrieved information to answer the resident's question. |
| No relevant documentation | Ask for clarification or explain that the information is unavailable. |
| Invalid tool arguments | Correct the request or ask the resident for additional information. |
| Authorization denied | Do not attempt to bypass the restriction. |
| Service error or timeout | Follow the configured error handling or escalation path. |

The contact center should distinguish between information that was retrieved successfully and information that could not be verified.

## 8. Maintenance requests and Connect Cases

A resident reporting a maintenance issue requires a different interaction from a resident asking a policy question.

Horizon Residential uses Q in Connect to collect the information required for a maintenance request. Once the resident confirms the request, the AI agent returns control to the Connect contact flow.

The contact flow invokes the application service responsible for validating and creating the maintenance case.

```mermaid
sequenceDiagram
    participant R as Resident
    participant C as Amazon Connect
    participant Q as Q in Connect
    participant A as Application Service
    participant S as Connect Cases

    R->>C: Report a maintenance issue
    C->>Q: Start maintenance conversation
    Q-->>R: Request issue details
    R->>Q: Provide details
    Q-->>R: Confirm maintenance request
    R->>Q: Confirm
    Q->>C: Return maintenance action
    C->>A: Submit maintenance request
    A->>A: Validate identity and authorization
    A->>A: Check idempotency
    A->>S: Create or update case
    S-->>A: Case ID
    A-->>C: Operation result
    C-->>R: Confirm case creation
```

The application service validates the contact context, resident identity, required fields, authorization, and idempotency before creating or updating a case.

Idempotency prevents repeated execution of the same request from creating duplicate maintenance records.

Amazon Connect Cases stores the resulting maintenance record and returns its case identifier.

### Read and write operations

AgentCore Gateway can expose tools that perform both read and write operations. A Gateway target backed by Lambda or an API can modify business records when its permissions and application logic allow it.

Horizon Residential uses AgentCore for information retrieval and Connect return-to-control actions for maintenance transactions.

This is an architectural decision specific to the reference implementation. It allows maintenance case creation to use the contact flow's existing validation, confirmation, error handling, and escalation logic.

| Operation | Execution path |
| --- | --- |
| Search property management guidance | Q in Connect → AgentCore Gateway → Lambda → Knowledge Base |
| Collect maintenance information | Q in Connect |
| Confirm a maintenance request | Q in Connect |
| Create or update a maintenance case | Connect contact flow → Application service → Connect Cases |
| Transfer to a human agent | Connect contact flow |

## 9. Contact flow and escalation

Amazon Connect manages the contact throughout the resident interaction.

The contact flow determines how the conversation begins, how control returns from the AI agent, which application operations are invoked, and when the contact is transferred or disconnected.

```mermaid
flowchart TD
    start[Incoming Call]
    flow[Connect Contact Flow]
    voice[Nova Sonic and Q in Connect]
    decision{Conversation Outcome}
    tool[AgentCore Tool Request]
    action[Return-to-Control Action]
    app[Application Service]
    result{Operation Successful?}
    confirmation[Confirm Case Creation]
    transfer[Transfer to Human Agent]
    complete[Complete Contact]

    start --> flow
    flow --> voice
    voice --> decision
    decision -->|Information Required| tool
    tool --> voice
    decision -->|Confirmed Maintenance Request| action
    action --> app
    app --> result
    result -->|Yes| confirmation
    result -->|No| transfer
    decision -->|Escalation Required| transfer
    decision -->|Conversation Complete| complete
    confirmation --> complete
```

The reference implementation provides escalation paths for circumstances requiring human assistance, including emergency maintenance scenarios, authorization failures, and unsuccessful application operations.

The AI agent's instructions determine when it should request escalation. The Connect contact flow performs the transfer.

## 10. Extending the integration

The AgentCore integration can support additional property management operations by registering new Gateway targets and MCP tools.

Potential extensions include:

| Tool | Backend service | Operation |
| --- | --- | --- |
| Resident lookup | Property management API | Retrieve authorized resident information. |
| Lease lookup | Lease management system | Retrieve lease terms and renewal dates. |
| Work-order status | Maintenance management API | Retrieve the status of an existing work order. |
| Appointment availability | Scheduling service | Retrieve available maintenance appointment times. |
| Property information | Property management database | Retrieve amenities, office hours, and property details. |
| Payment history | Billing system | Retrieve authorized account transaction information. |

These are examples of potential extensions, not a list of tools currently deployed by Horizon Residential.

Adding a tool requires:

1. Implementing the backend operation.
2. Defining its MCP name, description, and input schema.
3. Registering the Gateway target.
4. Configuring IAM permissions for the backend operation.
5. Updating the applicable Cedar policies.
6. Making the tool available to the Connect AI agent.
7. Updating the conversation instructions where necessary.
8. Testing successful requests, invalid arguments, authorization failures, and service errors.

Tools that access resident-specific information require application-level authorization in addition to Gateway authentication.

Tools that modify records also require validation, appropriate confirmation, and protection against duplicate execution.

## 11. Repository structure

| Directory | Contents |
| --- | --- |
| `agentcore/` | AgentCore configuration, tool definitions, and knowledge retrieval adapter. |
| `connect/flows/` | Amazon Connect contact flow assets. |
| `integrations/` | Connect, Cases, authorization, and application adapters. |
| `infrastructure/cloudformation/` | CloudFormation deployment stacks. |
| `apps/api/` | Application API. |
| `apps/web/` | Case Explorer web application. |
| `tests/` | Unit tests and deployment-contract tests. |

## 12. Local development and testing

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

## 13. Deployment

The infrastructure is organized into ordered CloudFormation stacks.

Review the deployment plan before applying infrastructure changes:

```bash
./deploy-all.sh --plan
```

Supply the AWS profile, region, Connect identifiers, and release ID explicitly when deploying.

Deployment can provision billable AWS resources and modify an existing Amazon Connect environment. Review the target account, region, resource configuration, and permissions before proceeding.

See [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) for deployment prerequisites, configuration parameters, and stack instructions.

### Integration verification

After deployment, verify the following:

- The AgentCore Gateway endpoint is registered with Connect.
- The Gateway target exposes the expected MCP tools.
- The Connect AI agent has permission to access the MCP integration.
- The Gateway accepts JWTs issued for the configured integration.
- Cedar policies permit the intended tool operations.
- The Lambda execution role can retrieve information from the Knowledge Base.
- A resident can receive an answer based on retrieved documentation.
- A confirmed maintenance request creates or updates a Connect Case.
- Authorization failures and service errors follow the configured escalation paths.

## 14. Troubleshooting

The following table identifies configuration areas to inspect when diagnosing integration failures.

| Symptom | Configuration to inspect |
| --- | --- |
| MCP tools are unavailable to the AI agent | AppIntegrations registration, assistant configuration, and AI agent security profile. |
| Gateway rejects authentication | OIDC discovery endpoint, issuer, audience, token expiration, and signing keys. |
| Gateway denies a tool invocation | Cedar policies and requested tool permissions. |
| Gateway cannot invoke Lambda | Gateway target configuration and IAM permissions. |
| Lambda cannot retrieve documentation | Lambda execution role, Knowledge Base identifier, and Bedrock permissions. |
| Retrieval returns no relevant information | Knowledge Base ingestion status, indexed documents, and search query. |
| Maintenance case is not created | Return-to-control action, contact attributes, application validation, and Cases permissions. |
| Duplicate maintenance cases are created | Application idempotency logic and repeated action execution. |
| Speech interaction does not initialize | Connect contact flow, Lex bot alias, locale, unified speech settings, and assistant association. |
| Human transfer fails | Contact flow routing configuration, queues, and transfer handling. |

Diagnose failures at the component where the request stops progressing. A Gateway authentication failure, a Cedar policy denial, and a Lambda IAM error represent different authorization checks and require different configuration changes.

## 15. Additional documentation

| Document | Description |
| --- | --- |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | Architecture, service responsibilities, and authorization boundaries. |
| [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) | Deployment prerequisites, configuration, and procedures. |
| [`CASE_STUDY.md`](CASE_STUDY.md) | Horizon Residential business scenarios and implementation examples. |
| [`PLAN.md`](PLAN.md) | Implementation history and project planning. |

### AWS documentation

- [Amazon Bedrock AgentCore Developer Guide](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/what-is-bedrock-agentcore.html)
- [Amazon Connect Administrator Guide](https://docs.aws.amazon.com/connect/latest/adminguide/what-is-amazon-connect.html)
- [Amazon Bedrock User Guide](https://docs.aws.amazon.com/bedrock/latest/userguide/what-is-bedrock.html)
- [Amazon Lex V2 Developer Guide](https://docs.aws.amazon.com/lexv2/latest/dg/what-is.html)
- [Cedar Policy Language](https://docs.cedarpolicy.com/)
- [Model Context Protocol](https://modelcontextprotocol.io/)
