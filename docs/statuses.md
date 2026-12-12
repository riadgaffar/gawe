# Run and step statuses

What each status on the run page means, whether anything is still happening, and who acts next.
The legal moves between them are defined in one place,
[`statemachine.py`](../src/gawe/core/statemachine.py); this page explains them.

## Reading the run page

Each step is one row of the steps table:

| Column | What it shows |
|---|---|
| **Status** | Where the step is now: one of the [step statuses](#step-statuses) below, with who decided an approval and the verification evidence once there is some |
| **Policy** | What the policy engine decided **before the step ran**, with the rule that decided it: **allowed**, **denied**, or an approval. It shows **needs approval** (yellow) only while the step waits for it, and **needed approval** once that wait is over, whatever the outcome |
| **Role** | The role the decision asked for: the approver's role, or for a hand-off the role that carries it out. `-` when nobody was needed |

So a step showing **succeeded** under Status and **needed approval** under Policy was approved
by someone with the role under Role, and then ran. Nothing is waiting. To see whether a step is
waiting, read its **Status**.

## Policy outcomes

Policy checks each step against the app's rules and signs the result. When rules disagree, the
strictest wins: `deny` over `needs_approval` over `allow`, and a step no rule allows is denied.

| Outcome | What happens |
|---|---|
| `allow` | The step runs without anyone deciding it |
| `needs_approval` | The step waits for someone with the role under **Role**. The person who started the run can never approve it. The approval is bound to the exact action shown, by its action hash |
| `deny` | The step never runs, and the run ends `denied` |

## Run statuses

| Status | Meaning | What happens next |
|---|---|---|
| `created` | The run was accepted | It starts planning |
| `planning` | The Reader is reading the document and the Planner is proposing steps. A run also comes back here to replan after a failed step; the new plan goes through the same checks | Steps appear when planning ends |
| `running` | Steps are being checked by policy and carried out | It continues on its own |
| `paused_for_approval` | A step waits for an approval | **A person:** someone with the role under that step's **Role** decides it in Approvals |
| `waiting_for_person` | A step is one GAWE only prepares; a person carries it out | **A person:** someone with the hand-off's role marks it done or not done |
| `waiting_verification` | A write was sent and GAWE is reading the target system back to confirm it. Nothing else starts meanwhile | It continues on its own, for up to five minutes |
| `completed` | Every step succeeded or was marked done | Finished |
| `denied` | Policy denied a step, an approver rejected one, or a person marked a hand-off not done | Finished. Steps not yet run never run |
| `failed` | Reading, planning or a step failed, including a read-back that disagreed with what was sent | Finished. An effect that already happened isn't undone |
| `cancelled` | The starter or an admin cancelled it | Finished |
| `unknown` | Verification didn't settle within its deadline. The action **may have happened** and is not repeated | Finished. Check the target system by hand |

`completed`, `denied`, `failed`, `cancelled` and `unknown` are final: a run never leaves them.

## Step statuses

**Before it runs**

| Status | Meaning |
|---|---|
| `pending` | Planned, waiting for the steps it depends on |
| `ready` | Its inputs are known; it goes to policy next. A step also comes back here when its action changed after approval (a recipient change found before sending, for example) and needs a fresh decision |
| `policy_checked` | Policy has decided; see the **Policy** column |
| `awaiting_approval` | **Waiting on a person** with the role under **Role** |
| `approved` | Approved; it runs next |
| `prepared` | GAWE prepared it but won't carry it out. **Waiting on a person** with the hand-off's role to do it and mark it |

**Running**

| Status | Meaning |
|---|---|
| `executing` | Being sent to the tool or system. Retries happen here |
| `verifying` | Sent; GAWE is checking the result |
| `awaiting_readback` | Sent and accepted; GAWE is waiting until it can read the record back from the target system |

**Finished** (a step never leaves these)

| Status | Meaning |
|---|---|
| `succeeded` | Ran, and verification agreed |
| `done_by_person` | A person carried out a prepared step and marked it done. GAWE records what they said; it can't check they did it |
| `not_done_by_person` | A person marked a prepared step not done. The run ends `denied` |
| `rejected` | An approver rejected it. The run ends `denied` |
| `denied` | Policy denied it. The run ends `denied` |
| `failed` | It failed, an approval expired, or the run ended before it ran |
| `verification_blocked` | The read-back disagreed with what was sent. The effect **already happened** (an email went out, a record holds other values); blocking it doesn't undo it. The run fails |
| `verification_unknown` | The read-back didn't settle in time. The effect **may have happened** and isn't repeated. The run ends `unknown` |

## Who acts next

| You see | Who acts |
|---|---|
| Run `paused_for_approval`, step `awaiting_approval` | Someone with the step's **Role**, other than the person who started the run, in **Approvals** |
| Run `waiting_for_person`, step `prepared` | Someone with the hand-off's role, other than the person who started the run, marks it done or not done |
| Run `unknown`, step `verification_unknown` | Someone checks the target system to see whether the action happened |
| Anything else that isn't finished | Nobody: GAWE continues on its own |

See [architecture.md](architecture.md#state-machines) for the main paths and
[api.md](api.md#independent-write-verification) for how read-back works.
