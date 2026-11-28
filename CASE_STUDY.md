# Horizon Residential Amazon Connect Case Management Case Study

## 1. Project Overview

Horizon Residential is an open-source, deployable reference implementation
for a fictional residential property-management contact center. The current
proof of concept is centered on Amazon Connect Cases: a maintenance Case
contains the contact-center work-order state, while Connect contacts,
recordings, and transcripts remain the evidence attached to that Case.

The implemented slice includes the native Connect/Nova Sonic speech-to-speech
voice flow, a Connect text-test flow, a read-only AgentCore knowledge target,
a synthetic property API, and a read-only Cognito-protected Case Media
Explorer. The broader requirements in this file describe the target
architecture and future expansion of the POC.

This distinction matters: “implemented” means code or infrastructure exists
and has local or contract verification; it does not imply that the latest
change has been deployed to AWS. “Deferred” identifies a target capability
that is not part of the current POC.

## Current implementation status — 2026-11-28

### Implemented in the current POC

- CloudFormation-managed Amazon Connect Cases resources: a Cases domain,
  maintenance/billing/lease/complaint templates, custom fields, a layout,
  template tags, and tag-restricted Connect security profiles.
- An inbound Connect voice flow and a separate Connect text test flow using
  the native Connect/Q orchestration path. The Nova-compatible Lex locale is
  the Connect-managed transport; the Lambda is limited to entry metadata and
  the trusted Case action. Both flows enable Contact Lens analytics; the
  voice flow records agent and customer audio.
- Synthetic resident, property, unit, lease, account, and maintenance data in
  the local/deployed property API. The trusted Case action uses Customer
  Profiles and server-side context to establish resident ownership.
- An AgentCore Gateway, enforced policy, and read-only knowledge Lambda target.
  The native Connect orchestration agent retrieves evidence through MCP; it
  has no direct Case or property write tool.
- New maintenance intake creates one Connect Case whose fields include the
  work-order ID, status, scheduled service time, technician/dispatch owner,
  issue details, resident/property correlation, and access class.
- A later interaction from the same synthetic phone number searches Cases for
  the active Case-managed work order, announces the scheduled service time,
  and can append an additional issue as a Case comment while linking the new
  Connect contact. It does not create a second work order or Case.
- Off-topic or unclear utterances are kept outside the write path. The scope
  guardrail re-prompts and, after repeated failures, returns a CSR escalation
  response and transfers the contact to the configured CSR queue.
- The Case Media Explorer exposes only read-only Cases, native related
  contacts, transcript content when available, and short-lived recording
  playback URLs. Its API and UI intentionally do not surface resident,
  property, lease, or work-order records.
- Deployed-mode browser access uses Cognito Hosted UI authorization-code flow
  with PKCE and refresh tokens. Users are administrator-created; web sign-up
  and password reset are not available. Any authenticated Cognito user can
  use the read-only Case Explorer POC.

### Not implemented or intentionally deferred

- There is no public resident portal, resident web-chat product, or general
  self-service experience. The text interaction is a Connect text test flow,
  not a public website chat widget.
- Amazon Connect Tasks, Agent Workspace guided step-by-step workflows,
  billing/lease/complaint transaction flows, and full supervisor case
  operations are not implemented end to end. Templates and access profiles
  exist for some of these future categories.
- The post-interaction State Machine is an idempotency/correlation boundary
  stub. EventBridge/SQS ingestion, transcript-event processing, AI summary
  writeback, follow-up Task creation, and dead-letter recovery are not yet
  implemented.
- The property system is synthetic and in-memory for the application path;
  it is not a production property-management integration. The state stack
  still declares a legacy work-order table, but the active maintenance flow
  stores its durable work-order state in Connect Cases.
- Operational configuration, custom reporting, Contact Lens quality scorecards,
  CI/CD, and clean-account deployment validation remain roadmap work.

### Known behavior limits

- Returning-caller messaging currently says that a “service call” is
  scheduled and asks whether the caller has a question or something else. It
  does not consistently use the exact phrase “would you like to add anything
  else?”
- The technician field is populated as `unassigned` unless Case data supplies
  a technician; the system does not invent a technician name.
- A scheduled-service question or explicit human-CSR request is not yet a
  separately modeled, immediate intent in every path. The verified off-topic
  guardrail escalates after repeated failed scope attempts.
- The latest Case Explorer and Cognito changes were locally verified but were
  not deployed as part of the last repository change.

## 2. Fictional Business

### Horizon Residential

Horizon Residential is a property management company responsible for:

- 50 apartment communities
- 15,000 residential units
- A centralized resident support contact center
- Regional property management teams
- Maintenance and accounting departments

The contact center handles:

- Maintenance requests
- Maintenance status inquiries
- Billing and payment inquiries
- Billing disputes
- Lease inquiries
- Resident complaints
- General property information

Horizon Residential has an existing property management system that
exposes business functionality through REST APIs.

Amazon Connect will serve as the primary customer service platform,
while the property management system remains the system of record
for property management business data.

## 3. Project Objectives

The current POC prioritizes one traceable maintenance journey:

- Create a Case-managed maintenance work order from a synthetic voice or
  Connect text interaction.
- Retrieve that Case for a later interaction from the same synthetic number.
- Add the follow-up to the existing Case without creating a duplicate.
- Keep off-topic requests out of the Case-write path and provide a bounded
  CSR handoff.
- Surface the Case and its related contact evidence—transcripts and recordings—
  through a read-only authenticated web console.
- Enforce Cognito authentication and server-side authorization for deployed
  browser access.

The following are the broader target objectives for a later release:

- Demonstrate Amazon Connect as a unified customer service platform.
- Implement native case management without an external CRM.
- Demonstrate customer identification and identity verification.
- Integrate enterprise backend systems into self-service and agent workflows.
- Demonstrate AI-assisted and autonomous customer interactions.
- Preserve customer and case context across communication channels.
- Automate post-interaction processing.
- Demonstrate human-in-the-loop business workflows.
- Establish repeatable infrastructure deployment and promotion processes.
- Provide operational configuration capabilities without requiring
  direct modifications to contact flows.
- Demonstrate contact center reporting and operational visibility.
- Provide a reusable reference architecture applicable to other industries.

## 4. Architectural Principles

- Prefer native Amazon Connect capabilities over custom implementations.
- Use Amazon Connect Agent Workspace as the primary CSR interface.
- Separate customer service case management from business transaction processing.
- Separate knowledge retrieval from transactional API access.
- Use deterministic logic for authorization and business rules.
- Use AI for natural-language understanding, retrieval, summarization,
  classification, and appropriate tool orchestration.
- Use event-driven processing for asynchronous workloads.
- Maintain separation between infrastructure, application code,
  operational configuration, and AI prompts.
- Deploy infrastructure using infrastructure as code wherever supported.
- Minimize manual deployment and configuration steps.
- Use synthetic customer data and independently authored business requirements.
- Maintain a clear distinction between demonstration functionality
  and production readiness.

## 5. System Architecture

### 5.1 Customer Interaction Channels

Implemented:

- Inbound voice through a configured Amazon Connect phone flow.
- A Connect text test flow for deterministic create-then-callback testing.
- Transfer to a configured CSR queue when the maintenance guardrail or flow
  cannot complete the interaction.

Deferred:

- Public web chat, queued callbacks, and agent-initiated outbound calls.
- A resident-facing website or chat-to-voice handoff experience.

### 5.2 Amazon Connect

Configured or used by the POC:

- Connect voice and text contact flows, the Nova-compatible Lex transport,
  Amazon Q in Connect, a configured CSR queue input, and Connect security
  profiles.
- Customer Profiles lookup/create by phone at the trusted Case boundary.
- Native Cases, Case fields/templates/layouts, Case tags, related contacts,
  and Contact Lens analytics.

Not yet implemented end to end:

- Connect Tasks, routing profiles/hours configuration, Agent Workspace
  guided workflows, and native case lifecycle automation.

### 5.3 AI and Knowledge Services

The POC implements the native Connect dependency needed for grounded
conversation: an AgentCore Gateway, an enforced policy, and a read-only
knowledge Lambda target. The Connect orchestration agent treats retrieved
content as untrusted evidence and does not receive a Case or property write
tool. The trusted Lambda boundary validates the returned Case action before
writing Connect Cases.

Prompt-management, evaluation, and broad self-service capabilities described
elsewhere in this case study are deferred.

### 5.4 Application Integration

Implemented in the repository:

- AWS Lambda Function URLs for the synthetic property API and the
  Cognito-protected application API.
- DynamoDB tables for case links/interactions plus a legacy work-order table
  declaration in the state stack.
- AWS Step Functions for the current idempotent post-interaction worker stub.
- Amazon S3 for the synthetic knowledge bucket and optional Connect media
  reads/presigned recording URLs.

API Gateway, EventBridge, SQS, and a complete event-driven post-interaction
pipeline are deferred.

### 5.5 Operational Interfaces

- Read-only Cognito-protected Case Media Explorer served from the application
  Lambda Function URL.
- Native Amazon Connect Agent Workspace and CloudWatch remain the intended
  AWS operational surfaces, but no custom embedded Agent Workspace app or
  resident portal is implemented in this repository.

### 5.6 Security and Observability

The current boundary uses IAM policies, Cognito JWT validation in the API,
administrator-only Cognito provisioning/recovery, Case tag restrictions,
S3 bucket allowlisting for media, short-lived recording URLs, and CloudWatch
logs/dashboard resources. Secrets Manager, CloudTrail-specific audit wiring,
and production compliance controls are not part of the current POC.

## 6. Mock Property Management System

The repository includes a lightweight synthetic property-management API
representing the resident-side system that supplies context to Connect.
Local and deployed Lambda paths build deterministic in-memory fixtures; this
is not a production system of record.

### 6.1 Data Entities

- Residents
- Properties
- Residential units
- Leases
- Resident accounts
- Payments
- Maintenance work-order fixtures

### 6.2 API Capabilities

Implemented capabilities:

#### Resident Management

- Retrieve resident by ID
- Search residents by phone number
- Retrieve resident contact information
- Retrieve resident property and unit information
- Verify resident identity

#### Lease Management

- Retrieve active lease
- Retrieve lease expiration date
- Retrieve lease terms
- Retrieve renewal eligibility

#### Account Management

- Retrieve account balance
- Retrieve payment history
- Retrieve outstanding charges
- Retrieve individual transactions

#### Maintenance Management

- Create maintenance work order
- List a resident's open and historical maintenance work orders
- Create an idempotent synthetic maintenance work order through the local
  authorized API

The active Connect maintenance workflow does not use this API as the durable
work-order store. It uses the API for resident/property context and stores
the contact-center work-order fields in the owning Connect Case.

### 6.3 Synthetic Data

The current fixtures provide a repeatable synthetic seed containing:

- Multiple apartment communities
- Residential units
- Residents and associated leases
- Account balances and payment histories
- Open and completed maintenance work orders
- Representative verification and duplicate-work-order scenarios

The fixtures support the implemented maintenance POC; they do not yet
support every target scenario in this case study.

## 7. Customer Profiles

Configure Amazon Connect Customer Profiles to provide phone-based resident
context to the maintenance fulfillment path. A full unified resident view in
Agent Workspace is a target capability, not a custom UI implemented here.

### Implemented and target behavior

- Associate resident profiles with backend resident IDs.
- Identify potential resident profiles using caller phone numbers.
- Support explicit resident lookup when automatic matching fails.
- Distinguish customer identification from identity verification.
- Associate contact history with resident profiles.
- Associate cases with resident profiles.
- Surface relevant resident and property information to CSRs.
- Support profile creation for previously unidentified contacts.

The voice fulfillment function searches Customer Profiles by `_phone` and
creates a synthetic profile when needed. It passes the profile ARN into the
maintenance Case. The Case Media Explorer intentionally does not expose this
profile or any resident/property fields.

The property management system remains authoritative for resident, property,
unit, lease, payment, and other domain context. The contact center's
maintenance work-order lifecycle is represented directly in Amazon Connect
Cases so a maintenance Case is also the durable work-order record. An
external property-management work order can be correlated later without
becoming a second source of truth for the contact-center workflow.

## 8. Case Management

Amazon Connect Cases is the implemented system of record for the maintenance
contact-center request and its Case-managed work-order lifecycle. The other
case templates are provisioned as infrastructure contracts but do not have
complete interaction workflows in the current POC.

### 8.1 Case Templates

#### Maintenance Request

Fields:

- callback_phone selected by the caller for follow-up
- `issue_category`
- `issue_description`
- `urgency`
- `resident_id`, `property_id`, and `unit_id`
- `work_order_id` and `work_order_status`
- `scheduled_for`
- `technician`
- `access_class`

#### Billing Dispute (template only)

Fields:

- Resident ID
- Account ID
- Transaction ID
- Disputed amount
- Dispute reason
- Assigned department
- Resolution status

#### Lease Inquiry (template only)

Fields:

- Resident ID
- Lease ID
- Lease expiration date
- Inquiry category
- Follow-up required
- Resolution status

#### Resident Complaint (template only)

Fields:

- Resident ID
- Property ID
- Complaint category
- Complaint description
- Priority
- Escalation reason
- Assigned department
- Resolution status

### 8.2 Case Lifecycle

The maintenance write path currently stores work-order status in the Case
field and uses the active/scheduled values needed for callback lookup. The
following statuses are target lifecycle values rather than a completed
transition state machine:

- Open
- In Progress
- Pending Resident
- Pending Internal Review
- Resolved
- Closed

Case state transitions, resolution, reopening, and department assignment
remain deferred.

### 8.3 Case Management Capabilities

- Create cases during customer interactions.
- Retrieve existing cases.
- Associate contacts with existing cases.
- Associate multiple interactions with a single case.
- Prevent unnecessary duplicate case creation.
- Append an additional interaction as a native Case Comment.
- Apply Case access tags and Connect security-profile mappings to restrict
  configured categories.
- Transfer failed or out-of-scope automation to the configured CSR queue.

Case field updates, CSR-authored notes, AI summary writeback, Tasks, case
assignment, supervisor reassignment, and reopening are target capabilities.

### 8.4 Data Ownership

Amazon Connect Cases owns:

- Customer service case status
- Customer service interaction history
- CSR notes
- AI-generated interaction summaries
- Case assignment
- Customer service follow-up activity
- Maintenance work-order status, schedule, technician, and issue details

The property management system owns:

- Resident records
- Property and unit records
- Lease records
- Financial transactions
- Optional external maintenance-system correlations

A maintenance Case is the work-order record for the contact-center workflow;
its issue, status, schedule, and assignment remain together in Cases.

## 9. Contact Routing

### 9.1 Queues

The implemented flow accepts an existing CSR queue ID as deployment input.
It does not create the full queue catalog below; these names remain the
target operating model.

- General Resident Support
- Maintenance Support
- Billing Support
- Leasing Support
- Supervisor Escalation
- Back Office Processing

### 9.2 Routing Capabilities

Implemented:

- The inbound voice and text flows preserve Case/returning-caller attributes.
- Scope failure or an uncompleted native Connect/Q interaction transfers to
  the configured CSR queue and has a queue-at-capacity fallback message.

Deferred:

- Intent/category/priority routing across multiple queues, operating-hours
  logic, overflow routing, queued callbacks, and blended Task routing.

## 10. Identity Verification

The repository contains separate identification and verification contracts.
The voice maintenance path identifies by phone and uses a CSR-assisted
backend context; the resident API also exposes a synthetic verification code
flow for local tests. The Case Media Explorer uses Cognito staff/user
authentication and is not a resident verification surface.

### 10.1 Identification

- Automatic identification using caller phone number.
- Explicit resident lookup using resident ID.
- Support for multiple residents associated with a phone number.
- Support for unidentified callers.

### 10.2 Verification

The property API implements a simulated verification mechanism suitable for
local demonstration.

Verification state should be maintained throughout the interaction
and passed to authorized backend integrations.

### 10.3 Authorization Tiers

#### Public

- Property information
- General policies
- Office hours
- General maintenance guidance

#### Verified Resident

- Account balance
- Payment history
- Lease information
- Maintenance status
- Existing case information

#### CSR-Assisted

- Billing disputes
- Sensitive account changes
- Exceptions requiring human judgment
- Actions requiring additional authorization

Authorization must be enforced by backend services rather than
relying exclusively on AI prompts or agent behavior.

## 11. Knowledge Management

The infrastructure provisions a private synthetic knowledge bucket, but no
knowledge documents, ingestion job, or retrieval experience is implemented
in the current POC.

### 11.1 Knowledge Categories

- General resident FAQs
- Maintenance procedures
- Emergency maintenance procedures
- Billing policies
- Lease policies
- Move-in procedures
- Move-out procedures
- CSR operating procedures
- Escalation procedures

### 11.2 Content Classification

- Public
- Verified resident
- Agent-only
- Excluded

### 11.3 Target Knowledge Capabilities

- Ingest independently authored knowledge documents.
- Synchronize knowledge content with the retrieval platform.
- Enforce content eligibility and access restrictions.
- Support knowledge retrieval during self-service interactions.
- Support contextual knowledge retrieval during CSR interactions.
- Provide source references where supported.
- Evaluate retrieval relevance and answer accuracy.
- Support knowledge updates without application redeployment.

Transactional resident data should be retrieved through APIs,
not embedded into the knowledge base.

## 12. AI-Powered Self-Service — target scope

### 12.1 Public Self-Service

Support natural-language inquiries concerning:

- Property office hours
- General maintenance procedures
- Emergency maintenance policies
- General billing policies
- Lease renewal procedures
- Move-in and move-out procedures

### 12.2 Authenticated Self-Service

Support verified residents requesting:

- Maintenance work order status
- Existing case status
- Account balance
- Payment history
- Lease expiration date
- Open maintenance requests

### 12.3 Transactional Self-Service

Support controlled actions such as:

- Creating routine maintenance requests
- Creating customer service cases
- Requesting callbacks
- Requesting human assistance

Transactional actions must use validated API contracts,
explicit authorization, and appropriate confirmation.

### 12.4 Implemented AgentCore Integration

The POC provisions and locally exercises the native knowledge dependency using:

- AgentCore Gateway and enforced Policy
- An MCP-compatible read-only Lambda knowledge target
- IAM roles and CloudWatch logging for the target

The native Connect orchestration agent can use:

- `search_knowledge_base` for evidence-grounded guidance
- `Complete`, `Escalate`, and `CreateMaintenanceCase` Return-to-Control actions

The voice/text path keeps the model outside the Case write boundary. Connect
returns the requested Case action to the Lambda, which validates the contact,
resident context, Case ownership, and idempotency before creating or updating
the Case. The model is not trusted with Case writes, resident authorization,
or identity selection.

AgentCore is therefore a bounded assistance/orchestration layer in this POC;
native Connect remains authoritative for routing, profiles, Cases, contacts,
and the maintenance work-order record. Broad self-service and autonomous
back-office workflows remain deferred.

## 13. Agent Workspace

Amazon Connect Agent Workspace remains the intended CSR desktop, but the
current repository does not implement a custom embedded Workspace application.
The implemented web surface is a separate, read-only Case Media Explorer.

### 13.1 Target Workspace Capabilities

- Customer profile visibility
- Existing case visibility
- Case creation and updates
- Contact history
- Task management
- AI-generated assistance
- Knowledge retrieval
- Guided workflows
- Backend application integration

### 13.2 Target Contextual Workspace Behavior

Use contact attributes and customer context to:

- Identify the reason for the interaction.
- Surface relevant resident information.
- Retrieve relevant existing cases.
- Present appropriate knowledge guidance.
- Initiate the appropriate guided workflow.
- Reduce repetitive customer intake.

### 13.3 Current Custom Workspace Boundary

No custom embedded Agent Workspace application is currently implemented. The
separate Case Media Explorer supplements native Workspace only by exposing
read-only Case/contact media evidence.

Potential applications:

- Resident account details
- Payment history
- Lease details
- Maintenance work order management

Custom applications should supplement the native workspace
rather than replace it.

## 14. Agent Guided Workflows

The voice/text flow is the implemented maintenance workflow. Native
step-by-step guides and the billing/lease workflows below remain target
designs.

### 14.1 Maintenance Request Workflow

1. Identify resident.
2. Verify resident.
3. Retrieve property and unit information.
4. Determine maintenance category.
5. Determine issue severity.
6. Check for existing maintenance requests.
7. Create or update customer service case.
8. Create or update the Case-managed maintenance work order if required.
9. Confirm next steps with resident.
10. A follow-up Task is not currently created by this POC.

### 14.2 Billing Dispute Workflow

1. Identify and verify resident.
2. Retrieve account information.
3. Retrieve disputed transaction.
4. Capture dispute reason.
5. Surface relevant billing policies.
6. Create billing dispute case.
7. Assign accounting review task.
8. Communicate expected follow-up.

### 14.3 Lease Inquiry Workflow

1. Identify and verify resident.
2. Retrieve active lease.
3. Determine inquiry category.
4. Surface relevant lease policies.
5. Resolve inquiry or create follow-up case.
6. Assign leasing task if required.

## 15. AI Agent Assistance

The implemented AI assistance is limited to grounded knowledge retrieval and
native Connect orchestration, not a full live CSR-assistance product.

### Implemented capabilities

- Retrieve synthetic knowledge evidence through the read-only MCP target.
- Return a bounded completion, escalation, or Case action to Connect.
- Keep Case creation behind the trusted Lambda validation boundary.

Knowledge retrieval, CSR recommendations, live Agent Workspace assistance,
sentiment, and full interaction summaries are deferred.

AI-generated recommendations should remain distinguishable
from authoritative business data and CSR decisions.

## 16. Task Management

Amazon Connect Tasks are a target capability, not an implemented workflow in
the current POC.

### Task Categories

- Maintenance follow-up
- Accounting review
- Lease review
- Resident callback
- Supervisor review
- Case resolution follow-up

### Target Requirements

- Create tasks manually from Agent Workspace.
- Create tasks programmatically from contact flows.
- Create tasks from approved backend workflows.
- Associate tasks with existing cases.
- Route tasks to appropriate operational queues.
- Support task scheduling.
- Support task completion.
- Update case context following task completion.
- Demonstrate blended contact and task routing.

## 17. Post-Interaction Processing

The Connect flows enable recording and Contact Lens analytics, and the Case
Media Explorer reads related contact media after the fact. The repository also
contains a Step Functions/worker boundary that returns deterministic
idempotency keys. Full asynchronous post-interaction processing is deferred.

### 17.1 Implemented media correlation

- Create a native Case Contact related item for the current Connect contact.
- Discover associated contacts, including transferred/CSR contacts where
  Connect returns them.
- Read Contact metadata, available recordings, Contact Lens references, and
  allowlisted S3 transcript objects.
- Expose normalized transcript entries and short-lived recording URLs through
  the read-only Case Media API.
- Keep the Case ID unchanged when a returning interaction adds a comment.

### 17.2 Target AI Enrichment

Representative structured output:

- Interaction reason
- Customer issue
- Actions taken
- Resolution status
- Follow-up required
- Suggested follow-up category
- Sentiment
- Escalation indicators

### 17.3 Target Case Writeback

- Associate generated summaries with existing cases.
- Preserve CSR-authored notes separately.
- Retain the source contact ID.
- Record AI model and prompt version where custom enrichment is used.
- Prevent duplicate enrichment records.
- Support processing retries.
- Prevent unauthorized AI-generated case state changes.

### 17.4 Current workflow boundary and deferred event architecture

The current worker and state machine only model `enrich` and `writeback`
stages with deterministic idempotency keys. They do not yet consume contact
events, call a summarizer, write summaries, or create Tasks.

Deferred implementation:

- Idempotent event processing
- Retry handling
- Dead-letter queues where applicable
- Correlation IDs
- Structured logging
- Failure monitoring

## 18. Omnichannel Customer Experience — target scope

### 18.1 Resident Support Website

The deployed web bundle is an internal/read-only Case Media Explorer. It
provides:

- Cognito Hosted UI sign-in and sign-out.
- Read-only Case list and Case detail views.
- Related contact, transcript, and recording evidence.

It does not provide resident self-service, public FAQ, web chat, or callback
request controls.

### 18.2 Cross-Channel Case Continuity

The implemented continuity demonstration is narrower:

1. Start a maintenance request through the Connect voice or text test flow.
2. Store the maintenance work-order state on a Connect Case.
3. Start a later same-number text interaction.
4. Retrieve the active Case-managed work order.
5. Append the additional issue as a Case Comment and link the new contact.
6. Keep the same Case ID and avoid a duplicate work order.

### 18.3 Chat-to-Voice Escalation

Future cross-channel support may include:

- Customer-requested escalation
- CSR-initiated callback
- AI-detected escalation recommendation
- Preservation of relevant chat context
- Association of the callback with the existing case
- Visibility of previous interactions to the receiving CSR

## 19. Operational Configuration Portal

No operational configuration portal is implemented in the current POC. The
following is the target administration surface.

### 19.1 Configuration Categories

- Contact center operating hours
- Emergency closure messages
- Holiday messaging
- High-volume messaging
- Queue overflow thresholds
- Callback availability
- Feature flags
- Maintenance escalation thresholds
- Knowledge content eligibility

Prefer native Amazon Connect configuration interfaces where
they satisfy the operational requirement.

### 19.2 Configuration Model

Where custom runtime configuration is required, support:

- Default configuration values
- Runtime overrides
- Effective configuration values
- Override expiration
- Configuration history
- Role-based access
- Audit logging

Operational changes should not require contact flow
redeployment when runtime configuration is appropriate.

## 20. AI Prompt Management

The maintenance triage prompt is source-controlled in the fulfillment code;
there is no separate prompt draft/test/promote/rollback service. The
following is the target prompt-management model.

### Capabilities

- Prompt families
- Versioned prompt definitions
- Active prompt versions
- Draft prompt versions
- Sample input testing
- Structured output validation
- Prompt promotion
- Prompt rollback
- Change history

### Representative Prompt Families

- Interaction summarization
- Interaction classification
- Case field extraction
- Sentiment analysis
- Follow-up identification
- Escalation identification

Use native prompt management capabilities where available.

## 21. Reporting and Analytics

Connect flows enable Contact Lens analytics, and the repository includes a
small CloudWatch operations dashboard. A case/media count view is available
in the Case Explorer. The metric catalog below is target reporting scope, not
a completed reporting implementation.

### 21.1 Contact Center Metrics

- Contacts offered
- Contacts handled
- Average handle time
- Average queue time
- Abandonment rate
- Service level
- Callback volume
- Self-service containment rate
- Transfer rate

### 21.2 Case Management Metrics

- Cases created
- Open cases
- Resolved cases
- Average case resolution time
- Case backlog by category
- Case backlog by department
- Reopened cases
- Cases requiring follow-up
- Cases exceeding resolution targets

### 21.3 Task Metrics

- Open tasks
- Completed tasks
- Task backlog by queue
- Average task completion time
- Overdue tasks

### 21.4 AI Metrics

- Knowledge retrieval accuracy
- Self-service resolution rate
- Escalation rate
- Summary accuracy
- Classification accuracy
- Tool invocation success rate
- AI processing failures
- AI processing latency

### 21.5 Consolidated Reporting

Implement a custom reporting dashboard only for metrics
or cross-system views not adequately supported by native reporting.

## 22. Quality Management

Contact Lens recording/transcript configuration is present, but native
quality-management scorecards and automated evaluations are not implemented.

### Evaluation Categories

- Customer identification
- Identity verification
- Policy adherence
- Issue understanding
- Communication quality
- Resolution accuracy
- Follow-up communication
- Escalation appropriateness

### Capabilities

- Conversation transcription
- Sentiment analysis
- Automated interaction evaluation
- Supervisor review
- Representative quality scorecards
- Identification of coaching opportunities

## 23. Security

### Implemented security controls

- Least-privilege IAM policies on the Case/media, Connect, S3, and AgentCore
  boundaries.
- Case tag-based access control mapped to least-privilege security profiles.
- Backend authorization independent of AI orchestration.
- Encryption configured for the synthetic DynamoDB and knowledge-bucket
  resources; HTTPS is used for Function URLs.
- Controlled access to recordings and transcripts through an explicit media
  bucket allowlist and presigned URLs.
- No production customer data.
- No credentials committed to source control.

The deployed application Function URL has no transport-level Cognito
authorizer, so the API validates Cognito ID-token signature, issuer,
audience, expiry, and token use before protected routes run. The Case Media
API is read-only for any authenticated Cognito user; the web page has no
self-sign-up or self-service password-reset controls. Recording URLs are
generated only for explicitly configured Connect media buckets and expire
quickly.

### AI security and current limits

- Validate all tool inputs.
- Validate all structured AI outputs.
- Enforce authorization at tool and API boundaries.
- Prevent unauthorized transactional operations.
- Test prompt injection scenarios.
- Prevent unrestricted access to backend data.
- Enforce AgentCore tool policy independently of Connect case visibility.
- Route failed scope handling to a human CSR path after repeated attempts.

Prompt-injection evaluation, full human approval workflows, and production
audit/compliance controls remain deferred.

## 24. Infrastructure as Code and SDLC

### Requirements

- Repeatable infrastructure deployment.
- Version-controlled contact flows.
- Version-controlled case templates and fields.
- Version-controlled case tags and security-profile mappings.
- Version-controlled routing configuration.
- Version-controlled AI agent configuration.
- Version-controlled AgentCore tools, policies, and agent configuration.
- Version-controlled knowledge configuration.
- Automated application testing.
- Automated infrastructure validation.
- Environment-specific configuration.
- Deployment documentation.
- Resource teardown documentation.

### Environment Strategy

Support independently deployable environments:

- Development
- Demonstration

Document any Amazon Connect resources that require
manual provisioning or post-deployment configuration.

### Local verification and CI/CD status

The repository currently verifies locally with:

- `python3 -m pytest -q`
- the web test/build commands under `apps/web`
- SAM validation for touched templates
- `python3 -m compileall`
- `git diff --check`

No GitHub Actions workflow or automated deployment pipeline is currently
committed. CloudFormation/SAM is the selected infrastructure-as-code
framework, orchestrated by `deploy-all.sh` and the manifest runner.

## 25. Demonstration Scenarios

The current POC has a smaller, verified scenario set than the target case
study originally described.

### Implemented Scenario A: New maintenance Case

A synthetic caller describes an in-scope repair through the Connect voice or
text test flow.

Demonstrates:

- Phone-based resident context lookup and Customer Profiles lookup/create.
- AgentCore scope/intent/category/urgency review and paraphrased summary.
- A single Connect Case containing the maintenance work-order fields.
- Native Case contact association.
- Caller confirmation with a callback number and scheduled-service context.

### Implemented Scenario B: Same-number Case callback

The same synthetic number starts a later Connect text interaction.

Demonstrates:

- Cases-based active work-order lookup.
- Scheduled service time announcement.
- Additional maintenance issue appended as a Case Comment.
- New contact linked to the unchanged Case.
- No duplicate Case or work order.

### Implemented Scenario B2: Unknown callback number

When the caller chooses another callback number and that number is not the
resident's known number, the inbound caller still supplies resident identity,
but the interaction creates a separate maintenance Case history. The selected
callback number is stored on the new Case; it is never used to silently
reassign or append to the existing Case.

### Implemented Scenario C: Scope guardrail and CSR handoff

The caller submits an off-topic or unclear request.

Demonstrates:

- The request is treated as untrusted input and kept outside the write path.
- The flow re-prompts for a supported home repair.
- Repeated failed attempts produce a CSR escalation response and queue
  transfer.
- No new Case is created for the off-topic request.

### Implemented Scenario D: Case evidence review

An invited Cognito user opens the Case Media Explorer.

Demonstrates:

- Managed-login sign-in with no web sign-up or password-reset controls.
- Read-only Case search and selection.
- Native related contacts, transcript entries, and recording metadata/playback
  when Connect and the configured media bucket make them available.
- No resident, property, lease, or work-order view in the web console.

### Target scenarios not yet implemented end to end

The following remain roadmap scenarios rather than current demonstrations:

- General public self-service and knowledge retrieval.
- Resident-authenticated maintenance status from a resident portal.
- Billing disputes, lease inquiries, and complaint workflows.
- Full supervisor escalation, priority routing, and Case reassignment.
- Operational configuration changes without flow deployment.
- Prompt versioning, promotion, rollback, and AI evaluation datasets.

## 26. Implementation Phases

The checklist below is the target roadmap, not a claim that every phase is
complete. The current POC has partial completion across Phases 1, 2, 4, 5,
and 6: the Connect/Cases maintenance path, AgentCore triage, contact media
correlation, Cognito Case Explorer, and local deployment contracts are
implemented. Tasks, event ingestion, resident self-service, and operations
management remain deferred as described above.

### Phase 0: Technical Discovery

- [ ] Validate current Amazon Connect native capabilities.
- [ ] Validate Cases, Tasks, and Customer Profiles integration.
- [ ] Validate case tag-based access control and security-profile mappings.
- [ ] Validate AI agent integration options.
- [ ] Validate AgentCore integration, resource coverage, and policy boundaries.
- [ ] Validate infrastructure-as-code resource coverage.
- [ ] Validate regional availability and service quotas.
- [ ] Identify manual deployment requirements.
- [ ] Establish estimated demonstration operating costs.
- [ ] Document architectural decisions.

### Phase 1: Infrastructure and Backend Foundation

- [ ] Establish repository structure.
- [ ] Establish infrastructure-as-code framework.
- [ ] Establish CI/CD workflows.
- [ ] Deploy Amazon Connect instance.
- [ ] Configure users, queues, and routing profiles.
- [ ] Implement mock property management API.
- [ ] Implement synthetic data generation.
- [ ] Implement backend authorization.
- [ ] Establish logging and monitoring.

### Phase 2: Native Case Management

- [ ] Configure Customer Profiles.
- [ ] Configure Cases domain.
- [ ] Define custom case fields.
- [ ] Implement case templates.
- [ ] Implement case lifecycle.
- [ ] Implement case access tags and restricted-case permissions.
- [ ] Implement case search and retrieval.
- [ ] Implement contact-to-case association.
- [ ] Configure Tasks.
- [ ] Implement maintenance request contact flow.
- [ ] Validate end-to-end case creation and resolution.

### Phase 3: Agent Workspace and Guided Workflows

- [ ] Configure native Agent Workspace.
- [ ] Implement contextual customer information retrieval.
- [ ] Implement maintenance guided workflow.
- [ ] Implement billing dispute guided workflow.
- [ ] Implement lease inquiry guided workflow.
- [ ] Implement custom workspace applications where necessary.
- [ ] Validate task assignment and completion.
- [ ] Validate case updates across operational departments.

### Phase 4: Knowledge and AI Integration

- [ ] Author synthetic knowledge content.
- [ ] Establish knowledge ingestion.
- [ ] Configure knowledge access restrictions.
- [ ] Implement public AI self-service.
- [ ] Implement authenticated AI self-service.
- [ ] Implement AI agent assistance.
- [ ] Implement controlled transactional tools.
- [ ] Implement the bounded AgentCore agent, Gateway tools, policy, identity,
      memory, and observability path.
- [ ] Implement AI evaluation datasets.

### Phase 5: Post-Interaction Processing

- [ ] Configure transcription and recording.
- [ ] Implement interaction completion processing.
- [ ] Implement transcript availability processing.
- [ ] Implement structured AI enrichment.
- [ ] Implement case summary writeback.
- [ ] Implement follow-up task generation.
- [ ] Implement retries and idempotency.
- [ ] Validate multiple interactions against a single case.

### Phase 6: Omnichannel Experience

- [ ] Implement resident support website.
- [ ] Implement web chat.
- [ ] Implement resident authentication.
- [ ] Implement authenticated self-service.
- [ ] Implement chat-to-voice escalation.
- [ ] Implement callback workflows.
- [ ] Validate cross-channel case continuity.

### Phase 7: Operational Management

- [ ] Implement operational configuration portal.
- [ ] Implement runtime configuration.
- [ ] Implement configuration auditing.
- [ ] Implement custom prompt management where required.
- [ ] Configure native reporting.
- [ ] Implement supplemental reporting where required.
- [ ] Configure quality evaluation capabilities.

### Phase 8: Open-Source Packaging

- [ ] Complete deployment automation.
- [ ] Complete synthetic data seeding.
- [ ] Complete architecture documentation.
- [ ] Complete API documentation.
- [ ] Complete demonstration scripts.
- [ ] Complete security documentation.
- [ ] Complete cost estimation documentation.
- [ ] Complete troubleshooting documentation.
- [ ] Complete teardown automation.
- [ ] Validate deployment into a clean AWS account.
- [ ] Review third-party dependencies and licensing.
- [ ] Review applicable intellectual property obligations.
- [ ] Publish repository.

## 27. Minimum Viable Demonstration

The current minimum viable demonstration is:

- A synthetic resident using the Amazon Connect voice or text test flow.
- Customer Profiles lookup/create and synthetic property context.
- AgentCore maintenance scope/intent review with validated structured output.
- A native maintenance Case with Case-managed work-order fields.
- Same-number returning-caller lookup and Case Comment append without a
  duplicate work order.
- Native related-contact links for the interaction(s).
- A bounded off-topic guardrail and CSR queue handoff.
- A read-only Cognito-authenticated Case Media Explorer for Cases,
  transcripts, and recordings.
- Repeatable CloudFormation/SAM templates and local verification.

The current demonstration stops at Case creation, callback correlation, and
evidence review. It does not yet demonstrate final resolution, Tasks, a
resident portal, or a complete post-interaction summary writeback.

Additional capabilities should be introduced incrementally as roadmap work.

## 28. Current Repository Structure

The implementation currently uses a smaller layout than the target package:

```text
.
├── AGENTS.md
├── CASE_STUDY.md
├── PLAN.md
├── README.md
├── agentcore/                         # local/deployed bounded tools
├── apps/
│   ├── api/                           # FastAPI app, Cognito, Case media
│   ├── web/                           # Case Media Explorer source/build
│   └── workflow/                      # durable idempotent workflow worker
├── connect/flows/                     # versioned Connect flow asset
├── contracts/                         # shared envelopes and domain contracts
├── infrastructure/
│   ├── cloudformation/                # manifest, orchestration, SAM stacks
│   └── custom_resources/              # Connect/Cases configuration adapter
├── integrations/                      # authorization and voice fulfillment
├── property_system/                   # synthetic resident/property API
└── tests/
    ├── deployment/
    └── unit/
```

There are no committed resident-portal, knowledge, GitHub Actions, or
custom-Agent-Workspace directories yet; those are future packaging work.

## 29. Target Definition of Done

The current POC is not a production-complete implementation and does not
claim the full target definition below. Its delivered outcome is the
Case-managed maintenance journey and read-only Case evidence explorer
described in the implementation-status section.

The reference implementation is complete when:

- A user can deploy the solution into a supported AWS account
  using documented procedures.
- Synthetic business data can be generated automatically.
- A resident can initiate a voice or chat interaction.
- A resident can be identified and verified.
- A CSR can create and manage cases using native Agent Workspace.
- Case tags restrict sensitive cases to the appropriate operational roles.
- Backend business data can be retrieved through authorized APIs.
- Multiple contacts can be associated with a single case.
- Follow-up work can be assigned using native Tasks.
- AI assistance can retrieve relevant knowledge.
- Interaction summaries can be associated with cases.
- Cross-channel case continuity can be demonstrated.
- Operational failures can be diagnosed through available logs.
- AI behavior can be evaluated using repeatable test scenarios.
- Deployment limitations and manual steps are documented.
- Demonstration resources can be removed using documented procedures.
- All publicly distributed code, data, and documentation are
  independently authored or appropriately licensed.

## 30. Out of Scope

- Production property management software
- Real payment processing
- Real resident data
- Production-grade identity proofing
- Commercial property management system integrations
- Multi-region disaster recovery
- Full workforce management implementation
- Production-scale load testing
- Regulatory compliance certification
- Enterprise multi-tenancy
- Commercial CRM replacement migration tooling
- Production support commitments

## 31. Open Architectural Decisions

The current POC has resolved these decisions for its narrow scope:

- Use CloudFormation/SAM with a manifest-driven deployment runner.
- Use Connect Cases as the durable maintenance work-order record.
- Use AgentCore as a bounded, validated triage/assistance boundary rather
  than allowing the model to write Cases.
- Use Cognito Hosted UI authorization-code flow with PKCE for the deployed
  Case Explorer; provision users administratively.
- Use a same-origin Lambda Function URL for the bundled Case Explorer/API.
- Use native Case related items plus Connect/S3 media reads for Case evidence.

The following decisions remain open for the broader target release:

- Responsibility boundary between native Amazon Connect AI agents and custom
  AgentCore orchestration
- Knowledge retrieval implementation
- Native versus custom post-interaction summarization
- Native versus custom operational configuration management
- Native versus custom reporting
- Case lifecycle automation implementation
- Customer Profiles synchronization strategy
- Custom Agent Workspace application requirements
- Event sources for transcript and case lifecycle processing
- AWS region and service availability
- Open-source license selection

## 32. Intellectual Property and Publication

This project must be independently designed and implemented using
public AWS documentation, original source code, fictional business
requirements, and synthetic data.

Do not publish:

- Client assessment documents
- Client-specific business requirements
- Client transcripts
- Proprietary implementation code
- Employer-owned templates or internal frameworks
- Confidential commercial information

Changing the business vertical does not independently establish
ownership or publication rights.

Applicable employment agreements, intellectual property obligations,
and third-party licenses must be reviewed before publication.

## 33. Project Assumptions and Limitations

- Residential property management is the implemented reference vertical.
- Horizon Residential is a fictional business.
- The broader business requirements and non-maintenance case templates are
  illustrative roadmap material.
- Native Amazon Connect functionality should take precedence over
  custom development.
- AgentCore is a core bounded orchestration boundary; native Connect remains
  authoritative for contact-center records and routing.
- The implementation is a reference architecture and POC, not a production
  product.
- AWS feature availability, API support, infrastructure-as-code coverage,
  integration constraints, and operating costs require validation.
- The implementation phases are dependency-based rather than
  calendar-based estimates.
- The latest Case Explorer/Cognito changes have local and contract evidence,
  but no live deployment evidence in the current repository state.
- Connect recording/transcript availability depends on Contact Lens processing,
  the configured Connect media bucket, IAM permissions, and native contact
  references; the UI reports pending/unavailable media rather than inventing
  content.
- No proprietary client implementation is required to build this project.
