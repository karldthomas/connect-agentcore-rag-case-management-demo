# Horizon Residential call scenarios

These scenarios use synthetic data. Call the deployed Horizon inbound number
from the fixture resident number `+1 919-555-0111`. Use a fresh call for each
scenario unless noted otherwise.

## 1. Generic clarification

Say:

> Maintenance.

Expected:

- The agent asks: “Are you looking for information, or do you need to report a repair?”
- It does not retrieve a long knowledge answer or create a Case.

## 2. Broad equipment clarification regression

After the generic clarification, say:

> Give me maintenance for five types of equipment.

Expected:

- The agent asks: “Which equipment or issue would you like help with?”
- It does not list five equipment types, retrieve broad evidence, or create a Case.

## 3. Compound maintenance question and Case offer

Say:

> My air conditioner is not cooling. What can I safely check, is repair covered, how long does service take, and can someone inspect it if it still fails?

When asked whether to create a maintenance request, say:

> Yes.

Expected:

- The response covers safe checks, coverage, and service timing.
- The agent asks: “Would you like me to create a maintenance request for this issue?”
- One maintenance Case is created after confirmation.

## 4. Simple maintenance request

Say:

> Please send someone to repair my refrigerator.

When asked whether to create a maintenance request, say:

> Yes.

Expected: one maintenance Case is created.

## 5. Preventive guidance without a Case

Say:

> How do I maintain my air conditioner in the winter?

Expected:

- The agent provides grounded guidance without a Case offer.
- It asks: “Do you have anything else I can help you with?”
- Say “No” to close, or “Yes” and then provide another question.

## 6. Invalid Case confirmation

Say:

> Please send someone to repair my refrigerator.

When asked whether to create a maintenance request, say:

> Maybe.

Expected: “Please say yes or no.” No Case is created.

## Case correlation follow-up

After creating a Case in scenario 3 or 4, make a later call from the same
fixture number and say:

> I’m calling back about the maintenance issue I reported.

Expected: the active Case ID is reused and the follow-up is appended as a Case
comment or linked Task; a duplicate work order is not created.

If the flow asks for a callback number, choose the number used to call for the
same-Case path. Choosing an unknown alternate callback number should create a
separate Case history.

New inbound calls are configured for customer/agent recording and post-contact
automated-interaction Contact Lens analytics. Analytics output is PII-redacted.
