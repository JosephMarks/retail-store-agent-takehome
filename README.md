# Retail Store Agent

An AI agent that runs a small retail store: it rings up sales, handles returns,
restocks from suppliers, manages promotions, and answers questions about the
business — in plain English, over the store's real data.

The original assignment is in [ASSIGNMENT.md](ASSIGNMENT.md); the data rules it
implements are in [DATA_DICTIONARY.md](DATA_DICTIONARY.md).

## Run it

```bash
export ANTHROPIC_API_KEY=sk-ant-...   # any key with access to Claude models
./run.sh
```

That's the whole setup: `run.sh` creates a virtualenv on first use, installs the
single dependency (`anthropic`), and drops you into the interactive session.
Requires Python 3.9+ and network access to the Anthropic API.

Then just talk to it:

```
> Ring up two Classic Tees, Blue Medium, and one Canvas Tote for a walk-in paying cash.
  * find_products {"query": "classic tee", "color": "Blue", "size": "M"}
  * ring_up_sale {"items": [{"sku": "TEE-BLU-M", "quantity": 2}, {"sku": "TOTE", ...
Rung up O-1016: 2x Classic Tee (Blue, M) at $25.00 and 1 Canvas Tote at $18.00 —
total $68.00, cash, walk-in, dated 2026-06-19.

> now refund one of those tees, it came back damaged
  ...
```

It remembers earlier turns within a session, so follow-ups like "now refund
that" work.

<details>
<summary>Alternative invocations</summary>

```bash
# without run.sh
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m store_agent

# one-shot / scripted (each -p is a turn in the same session)
./run.sh -p "What's about to stock out?" -p "Reorder it from the best supplier."

# piped stdin also works: one instruction per line
./run.sh < prompts.txt

# persist store state across sessions (default: fresh seed data per session)
./run.sh --db store.db

# options
./run.sh --model claude-opus-4-8 --today 2026-06-19 --quiet
```

</details>

## What's here

| Deliverable | Where |
|---|---|
| Domain model (schema + description) | [docs/DOMAIN_MODEL.md](docs/DOMAIN_MODEL.md), [store_agent/schema.sql](store_agent/schema.sql) |
| Tool/action layer reference | [docs/TOOLS.md](docs/TOOLS.md), [store_agent/tools.py](store_agent/tools.py) |
| Runnable interactive agent | `./run.sh` → [store_agent/](store_agent/) |
| Writeup of the approach | [docs/WRITEUP.md](docs/WRITEUP.md) |

## Design in one paragraph

The store is a real SQLite database (schema in `schema.sql`, seeded from
`data/*.csv`, all money in integer cents). Every business rule from the data
dictionary — discount proration, refund-what-was-paid, supplier selection,
promotion windows, margin and stock-out math — is implemented **in
deterministic code** (`services.py`) and exposed to the model as 17 typed tools
(`tools.py`). The LLM (Claude Opus 4.8) plans, disambiguates, and narrates; it
never does arithmetic and physically cannot corrupt the books: overselling,
over-refunding, over-receiving, and ineligible suppliers are rejected by the
tool layer, and rejected actions roll back cleanly. Today is fixed to
**2026-06-19** per the assignment.

## Tests

Every frozen business rule — including the exact expected outcomes of all 10
published prompts (the $54.00 discounted-hoodie refund, the Northwind-not-
Pioneer tote supplier, the $68.00 receipt, May margins to the cent, the
12-days-of-cover tote) — is verified offline, no API key needed:

```bash
.venv/bin/python -m unittest discover tests -v   # 43 tests
```
