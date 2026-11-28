# Horizon Residential

Horizon Residential is a synthetic Amazon Connect reference implementation for
a property-management contact center. It demonstrates how a resident can ask
for information, get an evidence-grounded answer, clarify an ambiguous request,
or explicitly create and follow up on a maintenance Case. Its conversation
implementation is selected by AppConfig: two Lex-backed modes (bounded and
true-agent) or a Connect-managed native Nova Sonic speech-to-speech path.

All residents, properties, leases, conversations, work orders, and knowledge
documents are synthetic. This repository is a reference architecture and demo,
not a production property-management system.

## What Horizon Residential is

The application combines five bounded responsibilities:

```mermaid
flowchart LR
    resident[Resident] --> connect[Amazon Connect<br/>routing and contact history]
    connect --> router[Connect entry flow<br/>feature router]
    router --> mode{AppConfig<br/>conversation mode}
    mode -->|lex_bounded| bounded[Lex + bounded<br/>knowledge path]
    mode -->|lex_agent| trueAgent[Lex + true<br/>AgentCore path]
    mode -->|connect_nova_sonic| nova[Connect + Nova Sonic<br/>speech-to-speech path]
    bounded --> app[Application<br/>authorization and transactions]
    trueAgent --> app
    nova --> app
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
    class router,mode,app,bounded,trueAgent,nova,maintenance,knowledgeTools,gateway boundary;
    class kb,property,cases durable;
```

### Three implementations, one application boundary

Horizon has two Lex-backed knowledge implementations and one Connect-managed
native speech-to-speech implementation. The three modes share the same authorization
boundary, Case-confirmation policy, idempotent Case writer, and durable Connect
Case model. The transport and conversation orchestrator are the parts selected
by the feature flag.

```mermaid
flowchart LR
    request[Resident contact] --> lambda[Connect entry router]
    lambda --> flag{AppConfig<br/>horizon_conversation_mode}

    flag -->|lex_bounded| bIntake
    subgraph bounded["Bounded implementation"]
        bLex[Lex V2] --> bIntake
        bIntake[Intake LLM]
        bIntake --> bRetrieve[Application-managed Retrieve]
        bRetrieve --> bKB[Bedrock Knowledge Base]
        bKB --> bSynthesis[Synthesis LLM]
    end

    flag -->|lex_agent| aLoop
    subgraph agent["True-agent implementation"]
        aLex[Lex V2] --> aLoop
        aLoop[AgentCore model loop]
        aLoop -->|0..3 read-only searches| aTool[Gateway search_knowledge_base]
        aTool --> aKB[Bedrock Knowledge Base]
        aKB --> aLoop
    end

    flag -->|connect_nova_sonic| novaS2S[Connect + Nova Sonic<br/>native speech-to-speech]
    novaS2S --> contract
    bSynthesis --> contract
    aLoop --> contract
    contract --> confirm[Shared Case confirmation boundary]
    confirm --> cases[Application-owned Connect Case write]
```

| Concern | `lex_bounded` | `lex_agent` | `connect_nova_sonic` |
| --- | --- | --- | --- |
| Transport | Amazon Lex V2 plus the bounded Lambda code hook | Amazon Lex V2 plus the bounded Lambda code hook | Amazon Connect voice flow with a native Nova Sonic Lex locale and `AMAZON.QInConnectIntent`; no conversational Lambda code hook |
| Orchestration | Application intake, retrieval, and synthesis sequence | AgentCore owns the bounded read-only tool loop | Connect owns audio transport and flow routing; Nova Sonic owns speech understanding/generation while Lex and Lambda own intents, knowledge, and Case boundaries |
| Retrieval | Application-managed Bedrock Knowledge Base `Retrieve` calls | Read-only `search_knowledge_base` Gateway tool | The Connect orchestration agent calls the same read-only `search_knowledge_base` Gateway tool through MCP; the model receives no direct Case API or write tool |
| Fallback | Default and fail-closed mode | Falls back to bounded Lex when unavailable | Falls back to bounded Lex when AppConfig is unavailable or invalid |
| Writes and authorization | Application-owned confirmation and Case writer | Same | Same shared server-side authorization, confirmation, and idempotency boundary |

AppConfig selects the implementation at contact entry; it does not replace
authorization or decide whether a Case may be written. The mode flag is
`horizon_conversation_mode` with the values `lex_bounded`, `lex_agent`, and
`connect_nova_sonic`. The entry Lambda resolves it once and returns the mode as
Connect flow data. The managed inbound flow selects either the bounded Lex
alias or the Nova Sonic alias. If an AppConfig path exists but is unavailable
or malformed, the resolver uses `lex_bounded`; when no dynamic path is
configured, the deployment's `connect_nova_sonic` environment default is used.
The legacy `horizon_knowledge_true_agent` boolean remains accepted for
backward-compatible Lex-only configurations.

### Voice-to-voice implementation

The `connect_nova_sonic` mode is native speech-to-speech from the caller's
perspective: Amazon Connect receives phone audio and returns expressive speech
through the same call. The media and routing loop remain managed by Connect;
the Lex `en_US` locale is configured with CloudFormation `UnifiedSpeechSettings`
for the `amazon.nova-2-sonic-v1:0` Bedrock foundation model. At contact entry:

1. The inbound flow invokes `HorizonVoiceAgentFunction` synchronously. The
   Lambda resolves the AppConfig mode and returns it as Connect external data;
   this is entry routing, not the Nova conversation loop.
2. For `connect_nova_sonic`, the flow uses
   `UpdateContactTextToSpeechVoice` to select the generative `Matthew` voice,
   creates a Connect Customer `WisdomSession`, and stores its session ARN on
   the contact.
3. Connect starts the Nova alias through `ConnectParticipantWithLexBot`. Its
   `en_US` locale uses `UnifiedSpeechSettings` with the configured
   `amazon.nova-2-sonic-v1:0` foundation model and the
   `AMAZON.QInConnectIntent`. That intent hands the conversation to the
   Connect Customer orchestration agent, so the caller's audio is handled by
   the native speech-to-speech path rather than a custom ASR/Polly loop.
4. The Connect orchestration agent uses the read-only MCP
   `search_knowledge_base` tool and its Return-to-Control tools (`Complete`,
   `Escalate`, and `CreateMaintenanceCase`). Nova Sonic generates the spoken
   response; the Lambda is not invoked for each conversational turn.
5. `CreateMaintenanceCase` is the trusted write boundary. Connect returns the
   validated tool arguments to the flow, which invokes the Lambda Case writer
   with the contact and caller context. The model never receives a direct Case
   API or identity-selection capability.

The legacy Lex modes retain the Lambda-backed application path in
`integrations/voice_agent.py`; they are useful for comparison and fail-closed
operation, but they are not part of the native Nova speech-to-speech loop.

The implementation is deliberately Connect-managed rather than a custom raw
audio WebSocket. The deployed flow still uses the CloudFormation-managed
`ConnectParticipantWithLexBot` action for Lex orchestration, while the bot
locale supplies the native Nova Sonic speech-to-speech model. The shared
Lambda boundaries remain responsible for knowledge, authorization, and Case
writes. If AppConfig is missing or invalid, the resolver fails closed to
`lex_bounded`.

```mermaid
flowchart LR
    caller[Caller] --> connect[Amazon Connect<br/>phone audio and contact flow]
    connect --> entry[Entry Lambda<br/>AppConfig mode]
    entry --> mode{AppConfig<br/>conversation mode}

    mode -->|connect_nova_sonic| voice[Set voice<br/>Matthew / Generative]
    voice --> qsession[CreateWisdomSession<br/>Connect Customer assistant]
    qsession --> nova[ConnectParticipantWithLexBot<br/>Nova Sonic Lex alias]
    nova --> qintent[AMAZON.QInConnectIntent]
    qintent --> novaAgent[Connect Customer<br/>orchestration agent]
    novaAgent --> mcp[AgentCore MCP<br/>search_knowledge_base]
    novaAgent --> control[Return-to-Control<br/>Complete / Escalate / CreateMaintenanceCase]
    mode -->|lex_bounded| bounded[Lex + bounded<br/>knowledge path]
    mode -->|lex_agent| agent[Lex + true AgentCore<br/>knowledge path]

    control --> app[Application<br/>authorization and transactions]
    bounded --> app
    agent --> app
    app --> knowledge[Knowledge/RAG<br/>Bedrock KB or read-only Gateway]
    app --> cases[Amazon Connect<br/>Cases and related items]

    classDef source fill:#eef2ff,stroke:#4f46e5,color:#111827;
    classDef boundary fill:#ecfdf5,stroke:#059669,color:#111827;
    classDef durable fill:#fff7ed,stroke:#ea580c,color:#111827;
    class caller source;
    class connect,entry,mode,voice,lex,bounded,agent,app boundary;
    class knowledge,cases durable;
```

The current Nova voice branch expands into these CloudFormation-managed Connect
contact-flow actions. The Lambda appears for entry metadata and the trusted
Case write; it is not a conversational code hook for the Nova alias:

```mermaid
flowchart LR
    caller[Caller]

    subgraph inbound["Amazon Connect inbound contact flow"]
        record[UpdateContactRecordingAndAnalyticsBehavior<br/>record voice + Contact Lens]
        record --> preflight[InvokeLambdaFunction<br/>returning caller + AppConfig mode]
        preflight --> mode{Compare<br/>$.External.conversationMode}
        mode -->|connect_nova_sonic| voice[Set voice / UpdateContactTextToSpeechVoice<br/>Generative / Matthew]
        mode -->|connect_nova_sonic| returning{Compare<br/>$.External.hasScheduledService}
        voice --> qsession[CreateWisdomSession<br/>Connect Customer assistant]
        qsession --> qdata[UpdateContactData<br/>store $.Wisdom.SessionArn]
        qdata --> returning

        returning -->|true| scheduled[MessageParticipant<br/>scheduled service message]
        returning -->|false| greeting[MessageParticipant<br/>Horizon greeting]
        scheduled --> nova[ConnectParticipantWithLexBot<br/>Nova Sonic alias / QInConnect<br/>240-second timeout]
        greeting --> nova

        nova --> toolReturn{Compare<br/>$.Lex.SessionAttributes.Tool}
        toolReturn -->|Complete| disconnect[DisconnectParticipant]
        toolReturn -->|Escalate| csrMessage[MessageParticipant<br/>CSR transfer message]
        toolReturn -->|CreateMaintenanceCase| caseCreate[InvokeLambdaFunction<br/>trusted Case writer]
        toolReturn -->|unknown / error| csrMessage

        caseCreate --> caseResult{Compare<br/>$.External.caseCreated}
        caseResult -->|true| caseMessage[MessageParticipant<br/>Case confirmation]
        caseResult -->|false| caseFailure{Compare<br/>$.External.caseNeedsCsr}
        caseFailure -->|true| csrMessage
        caseFailure -->|false / error| fallback
        caseMessage --> disconnect
        fallback --> disconnect
        csrMessage --> queue[UpdateContactTargetQueue<br/>TransferContactToQueue]
        queue --> disconnect
    end

    caller --> record
    nova --> orchestration[Connect Customer<br/>orchestration agent]
    orchestration --> knowledge[AgentCore MCP<br/>search_knowledge_base]
    caseCreate --> cases[Amazon Connect Cases<br/>after confirmation]

    classDef source fill:#eef2ff,stroke:#4f46e5,color:#111827;
    classDef action fill:#ecfdf5,stroke:#059669,color:#111827;
    classDef decision fill:#f0fdf4,stroke:#059669,color:#111827;
    classDef durable fill:#fff7ed,stroke:#ea580c,color:#111827;
    class caller source;
    class record,preflight,voice,qsession,qdata,scheduled,greeting,nova,orchestration,caseCreate,caseMessage,csrMessage,fallback,queue,disconnect action;
    class mode,returning,toolReturn,caseResult,caseFailure decision;
    class knowledge,cases durable;
```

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
| Bounded Knowledge Harness         | Runs the read-only intake and synthesis decisions around application-managed retrieval. It has no property, Gateway, Case, browser, shell, or write tool and is the fail-closed Lex mode                                                                                                             |
| True Knowledge Agent              | Uses a separate six-iteration harness and isolated short-lived memory. The model can call only the read-only Knowledge Gateway search tool, including up to three searches for a multipart question                                                                                                     |
| Memory                            | Stores bounded maintenance context and isolated short-lived knowledge-agent context. Memory is not the durable Case record                                                                                                                                    |
| AppConfig                         | Stores the three-way `horizon_conversation_mode` flag, the legacy Lex knowledge flag, and the active immutable prompt-version pointer. The Connect/Nova-compatible voice branch is the configured default; missing, malformed, or unavailable dynamic configuration fails closed to `lex_bounded` |
| Managed Bedrock prompts and model | `05-prompts.yaml` owns versioned intake, maintenance triage, evidence synthesis, and true-agent prompts. Its AppConfig pointer can change without updating AgentCore or Connect templates; the deployed reference model is `amazon.nova-lite-v1:0` unless configured otherwise |

The final Case transaction is deliberately outside both knowledge harnesses.
After an explicit resident confirmation, the application performs the
authorized Connect Cases operation and records the result. This keeps
AgentCore useful for reasoning while keeping writes deterministic, auditable,
and idempotent.

## How the RAG system works

The knowledge system has one evidence contract and three selectable execution
paths around a Bedrock Knowledge Base. `connect_nova_sonic` is the configured
default and retrieves through the Connect orchestration agent's read-only MCP
tool. `lex_bounded` is the fail-closed application path, while `lex_agent`
uses the parallel AgentCore read-only tool loop through the bounded Lex alias.
None of the paths gives a model direct Case-write access.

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
    flag[AppConfig conversation mode] -->|lex_bounded| bounded2[Bounded Lex path]
    flag -->|lex_agent| agent2[True-agent Lex path]
    flag -->|connect_nova_sonic| nova2[Nova Sonic + QInConnect]
    bounded2 --> intake2[Intake LLM]
    intake2 --> retrieve2[Application-managed KB Retrieve]
    retrieve2 --> synth2[Synthesis LLM]
    agent2 --> loop[AgentCore model loop]
    loop -->|0..3 read-only searches| tool[search_knowledge_base]
    tool --> kb3[Bedrock Knowledge Base]
    kb3 --> loop
    nova2 --> novaLoop[Connect Customer<br/>orchestration agent]
    novaLoop -->|read-only MCP search| tool
    synth2 --> contract[Shared validated decision contract]
    loop --> contract
    novaLoop --> control[Return-to-Control<br/>Complete / Escalate / Case]
    control --> contract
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
4. In Nova mode, the Connect Customer orchestration agent calls the same
   read-only Gateway tool through MCP. The application-managed path merges
   duplicate evidence; the AgentCore and Nova adapters collect and validate
   evidence IDs returned by the tool before accepting the model's answer.
5. Each bounded query or agent tool call reaches Bedrock Knowledge Bases with
   `Retrieve`. The Nova path keeps this retrieval inside the orchestration
   agent; the Lambda is not a per-turn fulfillment hook.
6. All paths must answer every grounded information need and use only
   validated evidence. The bounded and AgentCore paths choose `ANSWER`,
   `ANSWER_WITH_CASE_OFFER`, `CLARIFY`, or `ESCALATE`; the Nova orchestration
   agent expresses the same outcome through its concise response or a
   Return-to-Control action. Application code applies the emergency boundary,
   limits output, persists short-lived conversation state, and writes a Case
   only after explicit confirmation.

The AppConfig mode flag is `horizon_conversation_mode`, initially set to
`connect_nova_sonic`. `01-state.yaml` owns the AppConfig application, environment,
hosted feature-flag profile, and deployment; the DynamoDB
`HorizonKnowledgeSessionTable` stores only short-lived clarification and Case
offer state. The Lambda AppConfig extension serves a cached configuration on
localhost. When the dynamic configuration path is configured but the extension
is absent, times out, or returns malformed data, the application uses the
bounded Lex path. If no dynamic path is configured at all, the explicit
`HORIZON_CONVERSATION_MODE` environment default is used.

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
flowchart LR
    resident[Resident] --> connect[Amazon Connect<br/>Nova Sonic voice flow]
    connect --> agent[Connect Customer<br/>orchestration agent]
    agent --> search[AgentCore MCP<br/>read-only knowledge search]
    search --> agent
    agent --> offer[Grounded answer<br/>and Case offer when needed]
    offer --> confirmation{Resident confirms Case?}
    confirmation -->|No| close[Complete<br/>without a Case write]
    confirmation -->|Yes| tool[CreateMaintenanceCase<br/>Return-to-Control]

    tool --> flow[Connect contact flow<br/>route tool and session attributes]
    flow --> writer[VoiceAgentFunction<br/>trusted Case writer]
    writer --> property[Property API + Customer Profiles<br/>resolve resident context]
    property --> cases[Connect Cases<br/>find active Case]
    cases --> active{Existing active Case?}
    active -->|Yes| comment[Add Case comment<br/>and related contact]
    active -->|No| create[Create Case<br/>with work-order fields]
    create --> related[Add related contact]
    comment --> caseId[Stable Case ID]
    related --> caseId
    caseId --> result[Confirmation<br/>and callback details]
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

Prompt-only changes use the independent prompt stack and its AppConfig active-version
pointer. They do not rebuild AgentCore, Connect, the workflow, or the web bundle:

```bash
./deploy-all.sh --prompts-only \
  --environment dev \
  --release-id YYYYMMDD-horizon-prompts \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION"
```

The first migration after adopting this path updates the Connect Lambda once to
read `HORIZON_PROMPT_APPCONFIG_PATH`; subsequent prompt versions only need the
prompt-only command.

The deployment creates `horizon_conversation_mode` in `connect_nova_sonic` mode. To
select another implementation, update that AppConfig flag (or publish a new
hosted configuration version retaining the `flags`/`values`/`version` envelope
from `01-state.yaml`). Its retrieval-time value is:

```json
{
  "horizon_conversation_mode": {
    "enabled": true,
    "mode": "lex_agent"
  }
}
```

Use `lex_bounded`, `lex_agent`, or `connect_nova_sonic`. The
`connect_nova_sonic` route is implemented in the managed inbound flow: Connect
selects the Nova-compatible Set voice configuration, and the Lex V2 locale is
configured with native Nova Sonic speech-to-speech settings. Lex and the Lambda
code hook still provide the conversation and application boundary. A missing or
invalid configuration fails closed to `lex_bounded`; the legacy
`horizon_knowledge_true_agent.enabled` flag remains supported for Lex-only
deployments.

## Further reading

- [`CASE_STUDY.md`](CASE_STUDY.md) — business requirements and scenarios.
- [`PLAN.md`](PLAN.md) — implementation, deployment, and verification plan.
- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) — authority boundaries.
- [`docs/FIVE_MINUTE_WALKTHROUGH.md`](docs/FIVE_MINUTE_WALKTHROUGH.md) — demo script.
