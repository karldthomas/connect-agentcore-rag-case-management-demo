# Horizon Residential

Horizon Residential is a synthetic Amazon Connect reference implementation for
a property-management contact center. It demonstrates how a resident can ask
for information, get an evidence-grounded answer, clarify an ambiguous request,
or explicitly create and follow up on a maintenance Case. Its knowledge path
has a default bounded mode and an AppConfig-controlled, tool-using AgentCore
mode so the two approaches can be evaluated side by side.

All residents, properties, leases, conversations, work orders, and knowledge
documents are synthetic. This repository is a reference architecture and demo,
not a production property-management system.

## What Horizon Residential is

The application combines five bounded responsibilities:

```mermaid
flowchart LR
    resident[Resident] --> connect[Amazon Connect<br/>routing and contact history]
    connect --> lex[Lex<br/>neutral transport intent]
    lex --> app[Application<br/>authorization and transactions]
    app --> mode[AppConfig<br/>knowledge-agent flag]
    mode --> bounded[Bounded<br/>knowledge harness]
    mode --> trueAgent[True AgentCore<br/>knowledge agent]
    app --> maintenance[AgentCore<br/>maintenance harness]
    bounded --> kb[Bedrock Knowledge Base]
    trueAgent --> knowledgeTools[Read-only Gateway<br/>search_knowledge_base]
    knowledgeTools --> kb
    maintenance --> gateway[AgentCore Gateway]
    gateway --> property[Property-management API]
    app --> cases[Amazon Connect<br/>Cases and related items]

    classDef source fill:#eef2ff,stroke:#4f46e5,color:#111827;
    classDef boundary fill:#ecfdf5,stroke:#059669,color:#111827;
    classDef durable fill:#fff7ed,stroke:#ea580c,color:#111827;
    class resident source;
    class app,mode,bounded,trueAgent,knowledgeTools,maintenance,gateway boundary;
    class kb,property,cases durable;
```

### Two knowledge implementations, one application boundary

Horizon has two separate implementations of the knowledge workflow. They share
the same resident session state, evidence validation, clarification behavior,
Case-confirmation boundary, and application-owned Case writer. They differ in
who orchestrates retrieval.

```mermaid
flowchart LR
    request[Resident message] --> lambda[Voice-agent Lambda]
    lambda --> flag{AppConfig<br/>horizon_knowledge_true_agent}

    flag -->|false, missing, or invalid| bIntake
    subgraph bounded["Bounded implementation"]
        bIntake[Intake LLM]
        bIntake --> bRetrieve[Application-managed Retrieve]
        bRetrieve --> bKB[Bedrock Knowledge Base]
        bKB --> bSynthesis[Synthesis LLM]
    end

    flag -->|true| aLoop
    subgraph agent["True-agent implementation"]
        aLoop[AgentCore model loop]
        aLoop -->|0..3 read-only searches| aTool[Gateway search_knowledge_base]
        aTool --> aKB[Bedrock Knowledge Base]
        aKB --> aLoop
    end

    bSynthesis --> contract[Shared validated decision contract]
    aLoop --> contract
    contract --> confirm[Shared Case confirmation boundary]
    confirm --> cases[Application-owned Connect Case write]
```

| Concern | Bounded implementation | True-agent implementation |
| --- | --- | --- |
| Orchestration | Application calls an intake LLM, creates up to three queries, retrieves evidence, then calls a synthesis LLM | AgentCore owns the model loop and chooses whether to call the read-only Gateway search tool |
| Retrieval | Application-managed Bedrock Knowledge Base `Retrieve` calls with merged, deduplicated evidence | `search_knowledge_base` through the isolated `horizonknowledgetools` Gateway target, with tool results parsed and evidence IDs validated by the adapter |
| Default behavior | Default and fail-closed implementation; predictable bounded sequence | Explicit opt-in implementation with a six-iteration harness, short-lived isolated memory, and a bounded tool-call budget |
| Writes and authorization | Neither knowledge implementation writes a Case or grants authorization | Same: the agent has no Case, property, browser, shell, or write tool; application code owns authorization, confirmation, and writes |

AppConfig selects the implementation at request time; it does not replace
authorization or decide whether a Case may be written. The Lambda AppConfig
extension caches the hosted configuration locally. When
`horizon_knowledge_true_agent.enabled` is `true`, the Lambda uses the
AgentCore true-agent harness. When it is `false`, missing, malformed, or
unavailable, the resolver uses the bounded implementation. This makes the
true-agent path reversible without changing Lex, Connect, session storage, or
Case schemas.

The ownership boundaries are intentional:

| System                  | Owns                                                                                                                                                   |
| ----------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Amazon Connect          | Contact routing, contact history, Customer Profiles, Cases, Tasks, and Agent Workspace state                                                           |
| Connect Cases           | The durable maintenance record, including work-order status, scheduled service time, technician/dispatch ownership, issue details, and correlation IDs |
| Property-management API | Synthetic resident, property, unit, lease, and account context; it is not a second durable Case or work-order store                                    |
| Bedrock Knowledge Base  | Indexed synthetic guidance used for evidence retrieval                                                                                                 |
| AgentCore               | Bounded model assistance, tool orchestration, and short-lived/verified interaction context                                                             |
| Application code        | Authorization, schema validation, Case-write policy, idempotency, contact correlation, and channel responses                                           |

AgentCore can recommend or orchestrate an action, but prompts do not grant
authorization. Protected routes and service boundaries enforce who may read or
write data. The true-agent mode is a traditional agent loop because the model
can choose bounded read-only tool calls and continue until it produces a final
decision. It is still request-scoped rather than a background autonomous
operator: it has no Case or property write tool, a fixed iteration budget, and
the application owns confirmation and writes.

## AgentCore and the AgentCore services

Horizon uses Amazon Bedrock AgentCore as a bounded assistance and orchestration
layer. The maintenance workflow and the knowledge workflow are separate. The
knowledge workflow has two selectable harnesses so read-only knowledge
decisions cannot directly create or modify a Case.

| AgentCore service                 | How Horizon uses it                                                                                                                                                                                                                                                                                         |
| --------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Gateway                           | Exposes synthetic property tools through MCP and provides the separate `horizonknowledgetools` target with only `search_knowledge_base` for the true knowledge agent                                                                                                                                    |
| Policy Engine                     | Enforces the Gateway’s Cedar policy in `ENFORCE` mode. IAM and server-side authorization context remain part of the decision; model-visible arguments cannot assert resident identity or authorization                                                                                                      |
| Maintenance Harness               | Uses the in-region Bedrock model to review maintenance scope, category, severity, and intent, and can work with authorized property tools when that workflow needs them                                                                                                                                     |
| Bounded Knowledge Harness         | Runs the read-only intake and synthesis decisions around application-managed retrieval. It has no property, Gateway, Case, browser, shell, or write tool and is the default mode                                                                                                                          |
| True Knowledge Agent              | Uses a separate six-iteration harness and isolated short-lived memory. The model can call only the read-only Knowledge Gateway search tool, including up to three searches for a multipart question                                                                                                     |
| Memory                            | Stores bounded maintenance context and isolated short-lived knowledge-agent context. Memory is not the durable Case record                                                                                                                                    |
| AppConfig                         | Stores the `horizon_knowledge_true_agent` feature flag. The Lambda AppConfig extension caches the last known good value; missing, malformed, or unavailable dynamic configuration fails closed to bounded mode                                                            |
| Managed Bedrock prompts and model | Versioned prompts define structured intake, maintenance triage, evidence synthesis, and true-agent contracts; the deployed reference model is `amazon.nova-lite-v1:0` unless configured otherwise                                                                                                     |

The final Case transaction is deliberately outside both knowledge harnesses.
After an explicit resident confirmation, the application performs the
authorized Connect Cases operation and records the result. This keeps
AgentCore useful for reasoning while keeping writes deterministic, auditable,
and idempotent.

## How the RAG system works

The knowledge path has one evidence contract and two execution modes around a
Bedrock Knowledge Base. The bounded mode is the default; the true-agent mode
is selected by AppConfig without changing the session or Case boundaries.

```mermaid
flowchart TD
    question[Complete resident message] --> intake[Intake LLM]
    intake --> route{Route}
    route -->|CLARIFY| clarify[Ask one concise clarification]
    clarify --> question
    route -->|EMERGENCY| safety[Safety escalation]
    route -->|CASE| caseOffer[Maintenance path]
    route -->|FAQ or OVERLAP| expand[Create up to three standalone queries]
    expand --> retrieve[Retrieve each query from Bedrock KB]
    retrieve --> merge[Merge and deduplicate evidence]
    merge --> synth[Synthesis LLM]
    synth --> decision{Decision}
    decision -->|ANSWER| answer[Grounded answer]
    decision -->|ANSWER_WITH_CASE_OFFER| offer[Grounded answer plus one Case offer]
    decision -->|CLARIFY| clarify2[Bounded clarification or escalation]
    decision -->|ESCALATE| specialist[Specialist escalation]
```

```mermaid
flowchart LR
    flag[AppConfig flag] -->|false| bounded2[Bounded path]
    flag -->|true| agent2[True AgentCore path]
    bounded2 --> intake2[Intake LLM]
    intake2 --> retrieve2[Application-managed KB Retrieve]
    retrieve2 --> synth2[Synthesis LLM]
    agent2 --> loop[AgentCore model loop]
    loop -->|0..3 read-only searches| tool[search_knowledge_base]
    tool --> kb3[Bedrock Knowledge Base]
    kb3 --> loop
    synth2 --> contract[Shared validated decision contract]
    loop --> contract
    contract --> caseBoundary[Shared Case confirmation boundary]
```

1. Canonical synthetic guidance is rendered into versioned documents, stored in
   S3, embedded by Bedrock Knowledge Bases, and indexed in the configured S3
   Vectors index.
2. In bounded mode, the intake LLM reads the complete resident message before
   retrieval. It classifies the turn as `FAQ`, `CASE`, `OVERLAP`, `EMERGENCY`,
   or `CLARIFY` and, for knowledge requests, creates one to three standalone
   retrieval queries.
3. In true-agent mode, the AgentCore harness owns the loop. It decides whether
   to call the read-only `search_knowledge_base` Gateway tool, can make up to
   three standalone searches for a multipart question, and receives each
   result as untrusted evidence before producing the same structured decision.
4. Each bounded query or true-agent tool call reaches Bedrock Knowledge Bases
   with `Retrieve`. The application-managed path merges duplicate evidence;
   the true-agent adapter collects and validates evidence IDs returned by the
   tool before accepting the model's answer.
5. Both modes must answer every grounded information need, use only validated
   evidence IDs, and choose `ANSWER`, `ANSWER_WITH_CASE_OFFER`, `CLARIFY`, or
   `ESCALATE`. Application code applies the emergency boundary, limits output,
   persists short-lived conversation state, and appends a Case confirmation
   only when the model identified a separate maintenance request.

The AppConfig flag is `horizon_knowledge_true_agent`. The initial deployment
sets it to `false`. `01-state.yaml` owns the AppConfig application,
environment, hosted feature-flag profile, and deployment; the DynamoDB
`HorizonKnowledgeSessionTable` stores only short-lived clarification and Case
offer state. The Lambda AppConfig extension serves a cached configuration on
localhost. If it is absent or returns malformed data, the application uses the
bounded path.

The model owns the meaning of the request. A symptom, the word “maintenance,”
or a document mentioning a possible review does not automatically create a Case
offer. Conversely, a conditional or conversational request for repair,
inspection, or service is not ignored just because it is embedded in an
otherwise informational question.

### Clarification

Short, generic input such as “maintenance,” “AC,” or “repair” is not specific
enough to retrieve useful evidence. The system asks one concise question, such
as:

> Are you looking for information, or do you need to report a repair?

No Knowledge Base lookup occurs until the topic and requested action are clear.
The next turn is evaluated together with the original request. On the first
turn, the intake engine may make one LLM-only reconsideration pass so that a
clear multipart question is not incorrectly treated as ambiguous. If the
request remains unclear after the bounded clarification, the interaction is
escalated to a specialist.

Immediate hazards such as smoke, fire, gas odor, exposed wiring, flooding, or
sparking take the emergency path before normal retrieval or Case creation.

## How multipart questions expand

Multipart expansion is LLM-driven, not a collection of conjunction or keyword
rules. In bounded mode, the intake prompt identifies each distinct information
need and expresses it as a standalone retrieval query. In true-agent mode,
the harness performs the same decomposition while choosing calls to the
read-only search tool. Both modes allow at most three knowledge searches.

For example:

> My air conditioner is not cooling. What can I safely check, is repair covered,
> how long does service take, and can someone inspect it if it still fails?

The intake decision is `OVERLAP` in bounded mode. A true agent may reach the
same plan through three tool calls. A suitable retrieval plan is:

1. What safe checks can a resident perform when an air conditioner is not cooling?
2. Is air-conditioner repair covered under the maintenance policy?
3. What is the typical timing for air-conditioner service?

The inspection clause is also preserved in the complete customer question. The
synthesis LLM answers all three grounded information needs and recognizes the
separate conditional inspection request. The application then appends exactly
one confirmation question:

> Would you like me to create a maintenance request for this issue?

This lets one resident turn produce a complete answer while still requiring
explicit consent before a Case write.

```mermaid
flowchart LR
    message[Multipart message] --> decompose[Intake LLM decomposes needs]
    decompose --> q1[Safe checks]
    decompose --> q2[Coverage]
    decompose --> q3[Service timing]
    decompose --> action[Conditional inspection request]
    q1 --> kb2[Bedrock KB]
    q2 --> kb2
    q3 --> kb2
    kb2 --> grounded[Synthesis covers all grounded needs]
    action --> grounded
    grounded --> offer2[Single explicit Case offer]
```

## How Case Management works

Cases are the durable source of truth for maintenance work orders. The
knowledge workflow never writes a Case directly.

### Knowledge answer followed by a Case offer

When synthesis returns `ANSWER_WITH_CASE_OFFER`:

1. The application returns the grounded answer and one exact Case offer.
2. `yes`, `no`, and equivalent unambiguous responses are parsed at the
   confirmation boundary. An unclear response receives the short response
   `Please say yes or no.`
3. `yes` hands the approved request to the existing maintenance fulfillment
   path. `no` closes the offer without a write.

### Maintenance fulfillment

The server-side fulfillment path then:

1. Resolves synthetic resident and property context and checks the current
   maintenance Cases for an active work order.
2. Uses the maintenance AgentCore review to validate property-maintenance
   scope, intent, category, severity, and a short summary before any write.
3. For a new request, creates one Connect Case with the work-order fields and
   attaches the current Connect contact as a related item.
4. For a returning resident with an active Case, keeps the same Case ID and
   appends the new issue as a Case comment instead of creating a duplicate.
5. Uses stable request markers and idempotency keys so retries do not create
   duplicate work orders or comments.

```mermaid
sequenceDiagram
    participant R as Resident
    participant K as Knowledge path
    participant A as Application
    participant C as Connect Cases
    participant P as Property API

    R->>K: Ask question or request service
    K-->>R: Grounded answer and, when needed, Case offer
    R->>A: Explicit yes/no confirmation
    alt Yes
        A->>P: Resolve resident and property context
        A->>C: Find active Case
        alt Existing active Case
            A->>C: Add Case comment and related contact
        else No active Case
            A->>C: Create Case with work-order fields
            A->>C: Add related contact
        end
        C-->>A: Stable Case ID
        A-->>R: Confirmation and callback details
    else No
        A-->>R: Close without a Case write
    end
```

The Case carries the work-order status, scheduled service time, technician or
dispatch ownership, issue description, category, severity, resident/property
correlation, and related contact history. Tasks and follow-up actions link back
to that owning Case.

The callback choice is also explicit. The caller can use the inbound number or
provide another number; an unknown alternate number starts a separate Case
history rather than silently appending to an existing one.

## Repository layout

- `contracts/` — shared data models and serialization.
- `property_system/` — synthetic resident, property, lease, and domain API.
- `integrations/` — Connect, Cases, authorization, AgentCore, and knowledge
  adapters.
- `apps/api/` and `apps/web/` — application API and Case Explorer UI.
- `agentcore/` — AgentCore Gateway target and authorization-aware tool catalog.
- `infrastructure/cloudformation/` — ordered deployment stacks and manifests.
- `tests/unit/` and `tests/deployment/` — local and deployment-contract tests.
- `PLAN.md` — implementation decisions and verification evidence.

## Local development

```bash
python3 -m pytest -q
(cd apps/web && npm test && npm run build)
python3 -m ruff check .
git diff --check
```

The local application uses an in-memory property store and local AgentCore-
compatible tool loop. AWS adapters remain behind explicit interfaces, so the
unit suite does not require AWS credentials.

To inspect the generated synthetic Knowledge Base documents locally:

```bash
python3 scripts/generate_synthetic_knowledge.py \
  --output /private/tmp/horizon-kb-rendered
```

The preferred deployed integration tests call the Lex V2 alias directly. They
are opt-in and require live AWS settings:

```bash
env -u AWS_ACCESS_KEY_ID -u AWS_SECRET_ACCESS_KEY -u AWS_SESSION_TOKEN \
HORIZON_RUN_LIVE_LEX_TESTS=1 \
HORIZON_LIVE_LEX_BOT_ID="<VoiceAgentBotId>" \
HORIZON_LIVE_LEX_ALIAS_ID="<LIVE-alias-id>" \
HORIZON_LIVE_AWS_PROFILE="<profile>" \
HORIZON_LIVE_AWS_REGION="<region>" \
AWS_PROFILE="<profile>" \
AWS_DEFAULT_REGION="<region>" \
python3 -m pytest -q tests/deployment/test_live_text_chat.py
```

This validates Lex fulfillment, knowledge retrieval, Case confirmation, and
Case creation without waiting on a Connect WebSocket. Run a separate bounded
Connect text smoke only when contact-flow transport needs verification.

## Deployment

`deploy-all.sh` is the deployment entry point. Pass the AWS profile, region,
Connect identifiers, and release ID explicitly; do not embed account-specific
values or credentials in source.

```bash
export AWS_PROFILE="<profile>"
export AWS_REGION="<region>"
export CONNECT_INSTANCE_ID="<ConnectInstanceId>"
export CONNECT_PHONE_NUMBER_ID="<ConnectPhoneNumberId>"
export CONNECT_PHONE_NUMBER="<E.164 phone number>"
export CONNECT_MEDIA_BUCKET_ARN="arn:aws:s3:::<connect-media-bucket>"

./deploy-all.sh --plan \
  --environment dev \
  --release-id YYYYMMDD-horizon \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION" \
  --connect-media-bucket-arn "$CONNECT_MEDIA_BUCKET_ARN" \
  --resolve-s3
```

After reviewing the plan, run the same command without `--plan` to deploy. See
[`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) for stack order, Connect
configuration, retries, teardown, and Cognito setup.

The deployment creates the AppConfig feature flag disabled. To evaluate the
true knowledge agent, publish a new AppConfig hosted configuration version
with `horizon_knowledge_true_agent.enabled` set to `true` and deploy it to the
environment. No DynamoDB migration is needed. The flag is request-scoped and
the Lambda extension refreshes it; a configuration failure returns to bounded
mode. Disable the flag by deploying a version with `enabled: false`.

## Further reading

- [`CASE_STUDY.md`](CASE_STUDY.md) — business requirements and scenarios.
- [`PLAN.md`](PLAN.md) — implementation, deployment, and verification plan.
- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) — authority boundaries.
- [`docs/FIVE_MINUTE_WALKTHROUGH.md`](docs/FIVE_MINUTE_WALKTHROUGH.md) — demo script.
