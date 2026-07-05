# Writeup

## Approach

The architecture follows one principle: **put the LLM in charge of language,
and deterministic code in charge of money.**

```
you ──> CLI (REPL, streaming) ──> agent loop (Claude Opus 4.8, tool calling)
                                        │  17 typed tools
                                        ▼
                               services.py  ← every business rule lives here
                                        ▼
                               SQLite (schema.sql, integer cents, seeded from data/*.csv)
```

An instruction like *"Sarah Chen is returning one Navy Large hoodie from order
O-1006"* needs two very different competences: understanding what was said
(which customer, which SKU, which order, good or damaged?) and computing what
it means ($54.00, because that order carried a 10% discount — not $60.00). LLMs
are superb at the first and unreliable at the second, so the boundary between
them is the tool layer: the model never sees a price it has to do math on and
never mutates state except through validated, transactional operations. The 125
test prompts can phrase things however they like; the numbers come out of the
same code paths every time. The interface is intentionally agent-first and
UI-light: the durable product surface is the tool/action layer the model can
operate safely, not a set of screens.

Three consequences of that split:

- **The model can be wrong, but the books can't.** Overselling, over-refunding,
  over-receiving, ineligible suppliers, unknown SKUs — all rejected below the
  tool boundary, with rollback, and the error text is written *for the model*
  so it can recover or relay ("requested 10, only 4 on hand").
- **Determinism.** Fixed "today" (2026-06-19), sequential IDs, no randomness,
  fresh seed state per session: every answer is reproducible, per the
  assignment's "frozen rules" intent.
- **Testability without a model.** All ten published prompts' expected outcomes
  are asserted in a 43-test suite that runs offline (`tests/`).

## Decisions worth calling out

**SQLite over in-memory dicts.** The schema *is* the domain-model deliverable:
foreign keys, CHECK constraints, materialized paid prices on order lines, and
views that expose shared derived facts (`v_line_paid` for rule 2,
`v_product_cost` for rule 1). It also enables the `query` tool — a read-only SQL
escape hatch (enforced by a SQLite authorizer, not string filtering) so the
agent can answer long-tail analytics questions ("which customer spent the most
in May?") that no fixed tool anticipates, without being able to write anything.

**Ambiguity is a feature, not a failure.** "Ring up a hoodie in medium" matches
Gray and Navy. The system prompt's rule: if more than one variant matches, ask;
if exactly one matches, proceed. Missing payment method defaults to cash (with
the assumption stated) rather than interrogating the user about trivia — asking
about the color changes what gets sold; asking about payment usually doesn't.

**The "phantom PO" flow.** Prompt 5 receives against a PO the seed data doesn't
contain. Rather than special-casing, the agent creates the PO the user
described (that's what "is open" means operationally) and receives the partial
delivery against it — leaving correct state: 40 in stock, 10 outstanding,
status `partial`. Receipts are logged with dates in `po_receipts`.

**Two interpretation calls, documented rather than hidden.** The frozen rules
leave two small gaps; I chose the readings that keep the seed numbers exact and
the economics sensible:

1. *Margin with damaged returns.* Rule 6 says restocked units count in neither
   revenue nor cost. For a **damaged** return I subtract its refund from the
   margin's revenue side but keep its cost (the unit stayed consumed) — the
   store loses both the refund and the item, which matches the parenthetical's
   emphasis that only *restocked* units escape cost. On the seed data (only a
   `good` return exists) both readings agree, and every published number
   (P-TEE $420.00 … P-MUG $70.00) reproduces exactly.
2. *Period attribution.* "Revenue kept subtracts refunds issued in that
   period", so margin for a period uses orders *dated in* the period and
   returns *issued in* it — a June return against a May order affects June
   reports, never rewriting May. A restocked return in a later period reverses
   its Northwind cost in that later period, so a return-only period can show a
   negative cost adjustment. Consistent with "promotions never change past
   sales."

**"Below its reorder point" means at-or-below.** The dictionary defines the
trigger as "falls **to or below**", so `on_hand <= reorder_point` everywhere —
including rule 7's stock-out flag (TOTE at 4 ≤ 10 today).

## The agent itself

Claude Opus 4.8, adaptive thinking, manual tool-use loop (parallel tool calls
supported; errors fed back as `is_error` tool results; 25-round safety valve),
streaming output, and a prompt-cached system prompt + tool block so multi-turn
sessions are fast and cheap. Session memory is simply the full message history,
so "now refund that" resolves against the receipt from two turns ago. The CLI
shows a dim trace of each tool call — you can watch it decide — and also
accepts piped stdin or repeated `-p` flags so the whole 125-prompt eval can be
scripted.

## What I'd do next with more time

Idempotency keys for mutations (double-fire protection if the model retries),
`--seed`-able property tests that fuzz baskets against an oracle, a small eval
harness that replays prompt suites through the live model and diffs tool-call
traces, and multi-tender/void flows if the business ever needs them.
