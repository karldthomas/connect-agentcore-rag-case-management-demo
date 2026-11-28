# Remove legacy non-speech-to-speech implementation

Status: complete — local-only branch change; not deployed

Branch: `remove-legacy-lex-implementation`

Created: 2026-11-28

Deployment status: no deployment is authorized or planned during this change.

## Objective

Make the native Amazon Connect/Nova Sonic speech-to-speech path the only
conversation implementation. Remove the legacy `lex_bounded` and `lex_agent`
conversation routes, their configuration and prompt assets, and their tests
without removing the native Q in Connect orchestration, AgentCore MCP
knowledge target, Connect flow entry/preflight, or trusted Case-write boundary.

## Working assumption

“Non speech to speech implementation” means the legacy Lex-backed application
conversation paths. The Lex V2 bot resource remains where it is required as
the native Nova Sonic transport and `AMAZON.QInConnectIntent` entry point.

## Guardrails

- Do not run `deploy-all.sh` or make any AWS deployment/resource mutation.
- Preserve server-side authorization, Case ownership, idempotency, and contact
  correlation behavior.
- Keep the Connect/Nova Sonic flow, Q in Connect agent, AgentCore MCP gateway
  target, and `CreateMaintenanceCase` return-to-control action.
- Update tests and documentation so removed modes cannot be selected or
  described as supported.
- Keep all changes on this branch; do not commit unless separately requested.

## Work plan

1. Inventory every legacy Lex-bounded/true-agent code path, prompt, harness,
   AppConfig flag, CloudFormation parameter/output, test, and documentation
   reference.
2. Remove the legacy conversation implementation while retaining the Lambda
   entry/preflight and trusted Case writer needed by the native Connect flow.
3. Remove obsolete deployment resources and parameters for legacy knowledge
   orchestration, while preserving the native MCP gateway and Q in Connect
   resources.
4. Update unit/deployment-contract tests and documentation for the single
   speech-to-speech architecture.
5. Run local-only validation: focused tests, full tests, web checks, SAM
   validation for touched templates, and `git diff --check`. Do not deploy.

## Change log

- 2026-11-28: Created this plan on branch
  `remove-legacy-lex-implementation` before implementation edits.
- 2026-11-28: Inventory found the legacy surface in the Lex fulfillment
  handler, runtime/AppConfig and prompt management, the knowledge session
  table, the legacy AgentCore Harness/Memory resources, and the direct Lex
  deployment test. The native path remains the Connect/Nova Sonic flow, the
  Connect-owned Q orchestration agent, the read-only AgentCore MCP knowledge
  target, and the trusted Connect Case writer.
- 2026-11-28: Replaced the voice Lambda's Lex fulfillment and AgentCore
  maintenance-review paths with the Connect-only entry/preflight and trusted
  Case action boundary. Moved the Bedrock retrieval adapter and candidate
  model into `agentcore/knowledge.py` for the native MCP target.
- 2026-11-28: Removed the legacy runtime, prompt-management, and knowledge
  session modules; removed the independent prompt stack and legacy AgentCore
  Harness/Memory deployment resources; retained the native MCP knowledge
  target, Q in Connect flow, Nova Sonic transport, and trusted Case writer.
- 2026-11-28: Updated Connect flow assets, deployment orchestration, tests,
  README, deployment guidance, and case study documentation so removed
  conversation modes are no longer selectable or described as supported.
- 2026-11-28: Simplified `README.md` to the supported architecture, repository
  map, local checks, deployment guardrails, and links to detailed documentation.
- 2026-11-28: Expanded `README.md` into a tutorial for the native Connect and
  Nova Sonic speech-to-speech path, including AgentCore Gateway/MCP wiring,
  Cedar authorization, Q tool configuration, retrieval flow, and the trusted
  Return-to-Control Case action.
- 2026-11-28: Reframed the README as a general AgentCore-with-Connect tutorial
  with conceptual component, sequence, authorization, tool, and
  Return-to-Control Mermaid diagrams; implementation-specific resource detail
  remains in the infrastructure and architecture documentation.
- 2026-11-28: Added an AWS-service-focused explanation covering Connect,
  Connect Customer/Q in Connect, Lex V2, Nova Sonic, AppIntegrations, MCP,
  AgentCore Gateway and targets, Cedar Policy Engine, Lambda, Knowledge Bases,
  IAM, and Connect Cases, with service topology and JWT authorization diagrams.
- 2026-11-28: Converted all README Mermaid sequence diagrams to flowcharts at
  the user's request.

## Verification evidence

All checks were run locally on this branch. No deployment command, stack
mutation, phone-number claim, or teardown was run.

- `python3 -m pytest -q` — 66 passed; one existing Starlette/httpx deprecation
  warning.
- Focused agentcore, voice, CloudFormation, and manifest checks — 29 passed.
- `npm test` in `apps/web/` — passed.
- `npm run build` in `apps/web/` — passed.
- `sam validate` — passed for `01-state.yaml`, `05-agentcore.yaml`,
  `06-connect-config.yaml`, and `08-application.yaml`.
- `git diff --check` — passed.
- `python3 -m ruff check .` — unavailable because Ruff is not installed in
  this environment; no source change was made to work around that missing
  tool.

The branch has not been committed; it is ready for review or a separately
requested commit.
