# Horizon architecture

Horizon is a synthetic Amazon Connect reference implementation. The
boundaries below are intentional:

- Amazon Connect owns routing, contact history, Customer Profiles, Cases,
  Tasks, and Agent Workspace state.
- A maintenance Case is the durable work-order record. Its fields hold the
  issue, status, schedule, dispatch owner, callback number, and correlation
  identifiers.
- The property-management API supplies resident, property, unit, lease, and
  account context. It does not maintain a second contact-center work-order
  store.
- The deployed property API Function URL uses AWS IAM authentication. Browser
  or request headers cannot elevate resident or operations access.
- AgentCore performs bounded assistance and orchestration. Authorization and
  write policy are enforced by the invocation boundary and tool catalog.
- The Case Media Explorer is read-only and exposes only Case metadata and
  native related contact media.

The local mode intentionally uses deterministic in-memory fixtures so the
demo and unit tests do not require AWS credentials.
