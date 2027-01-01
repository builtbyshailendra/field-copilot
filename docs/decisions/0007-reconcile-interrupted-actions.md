# 0007. Reconcile an interrupted action from the provider's receipt, never by blind retry

**Status:** proposed · 1 Jan 2027

## Context
ADR 0003 makes every side effect wait for a person. After they approve, the worker calls another service, then stores the outcome. If the worker dies between those two steps, the approval stays "approved" with no outcome. Nobody can tell whether the refund, rollback or letter went out, and running it again could do it twice.

## Decision
Before the call, the approval is stored as `executing` with an operation ID (`APR-0001-<hash>`). The tool sends that ID to the other service as its idempotency key. A reconciler settles anything left in `executing`:

```
pending ──approve──> approved ──stored before the call──> executing ──outcome stored──> executed | failed
                                                              │
                                                  worker died │ reconcile
                                                              ▼
                              receipt found ............ executed (no second call)
                              nothing visible, key live .. call again with the same ID
                              nothing visible, key gone .. held
                              lookup can't tell ........... held
                              tool has no lookup .......... held
```

- Two reconcilers can't both call: each claims the approval by bumping `attempts` in one conditional UPDATE, and only the winner goes on.
- Provider callbacks settle an operation still `executing`. After an outcome is stored, a repeated or late callback changes nothing, and one that disagrees is kept in `conflicts` beside the outcome for a person to read.
- `held` is final until a person decides. Nothing retries it on its own.

## Consequences
- At most one effect per operation, **only while the provider honours the idempotency key and its lookup is truthful**. This is not exactly-once delivery, and the docs must not say it is.
- An `acts` tool that calls another service needs `receipt_lookup` and `idempotency_window`. Without them an interrupted call is held, which is safe but slow.
- Held operations need an owner. See the runbook section "An action may or may not have run".
- Tested against a simulated provider only (`fake_provider.py`). No real payment, ticketing or cluster API has been checked.
