---
name: start-ticket
description: Start a configured tracker work item and plan its specification artifacts.
---

# Start ticket

Before using a tracker operation, call `workflow_tracking_status`. If tracking is
paused, report that this skill is unavailable until `/resume-tracker` restores the
configured provider.

Fetch the work item through the configured tracker adapter and confirm that the
current branch matches the configured ticket convention or the selected
ticket-flow association. Reuse a branch already registered by ticket-flow.

Call `tracker_activate_work_item` without `expectedPlan` to preview activation of
the ticket and its eligible ancestors. After the project authorizes the start
and the plan, call the same operation with the returned `planId` as
`expectedPlan`. Proceed only after an `activated` result. If the operation is
incomplete, inspect the returned failure, preview the remaining work and
reconcile against current tracker state. Do not report a partial activation as
a successful start.

Activation does not issue a Start approval or grant permission to implement an
ancestor. Apply the project's own implementation gates to the selected ticket
and return the verified tracker state and specification artifact plan.

If required specifications are missing, invoke write-spec and publish resulting artifacts through the integration gateway before implementation writes.
