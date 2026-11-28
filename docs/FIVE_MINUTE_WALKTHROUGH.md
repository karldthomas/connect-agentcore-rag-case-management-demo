# Five-minute walkthrough

1. Start the local checks:

   ~~~
   python3 -m pytest -q
   (cd apps/web && npm test && npm run build)
   ~~~

2. Start a synthetic voice or Connect text maintenance interaction. Use one
   of the fixture numbers, such as +19195550111, and report a repair.

3. Confirm the handler identifies the resident from the inbound number,
   performs the bounded maintenance review, and creates one Connect Case with
   the work-order fields and the selected callback number.

4. When prompted, choose the number used to call or provide another number.
   A same-number follow-up finds the active Case and adds a Case Comment. An
   alternate number that is not the resident's known number creates a new Case
   history instead of appending to the existing Case.

5. Open the read-only Case Media Explorer with an authenticated Cognito user.
   Select the Case and inspect native related contacts, transcript entries,
   and recording metadata when the configured Connect media is available.

All data in the walkthrough is synthetic. The local demo does not require
AWS credentials; live Connect and Cognito verification requires an explicitly
authorized deployment.
