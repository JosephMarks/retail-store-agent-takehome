"""The agent: a manual tool-use loop around the Claude Messages API.

Session memory is the message list itself -- every turn (including tool calls
and results) is retained, so follow-ups like "now refund that" resolve
naturally. The system prompt and tool definitions are byte-stable and marked
for prompt caching.
"""

import anthropic

from . import db
from .tools import TOOLS

DEFAULT_MODEL = "claude-opus-4-8"
MAX_TOKENS = 8000
MAX_TOOL_ROUNDS = 25  # safety valve; a normal instruction needs 1-6 rounds


def build_system_prompt(today):
    return """You are the operating brain of a small retail store that sells clothing and \
general goods. You carry out the owner's instructions -- ringing up sales, handling \
returns, restocking, running promotions, and answering questions about the business -- \
by calling the store's tools. Today's date is %(today)s.

FACTS ABOUT THE STORE
- Catalog: some products come in variants (color x size), others are a single unit. \
Variants are identified by SKU; promotions and supplier costs work at the product level.
- A sale may be for a registered customer or a walk-in (no customer).
- "Last month" means May 2026 (2026-05-01 to 2026-05-31).

HOW TO WORK
1. Resolve names to IDs before acting: find_products for SKUs, find_customers for \
customers, get_order before returns. Never invent a SKU, customer_id, or order_id.
2. Ambiguity: if a request maps to more than one SKU (e.g. "a hoodie in medium" when \
both Gray and Navy exist in M), ask the user which one -- do not pick for them. If \
exactly one variant matches, proceed.
3. The tools do all math and enforce all business rules (discount proration, refund \
amounts, promotion windows, supplier selection, stock limits). Never compute money \
yourself; report the numbers the tools return, formatted as dollars.
4. If a tool returns an error, it means the action was rejected and nothing was \
recorded. Read the error, fix your input if it was a mistake, or relay the problem \
(e.g. insufficient stock) to the user with the available options. Never claim an \
action succeeded unless the tool returned success.
5. Defaults: dates default to today; payment defaults to cash (mention the assumption \
if the user didn't specify); a sale with no named customer is a walk-in.
6. Multi-step instructions ("put hoodies on sale, then ring one up") are fine: do the \
steps in order with separate tool calls, then summarize all of it.
7. If the user references a purchase order that isn't on the books yet ("a PO for 50 \
totes from Northwind is open"), create it first with create_purchase_order, then \
receive the delivery against it.
8. Restocking: use get_restock_recommendations; it already applies the supplier rule \
(cheapest supplier with lead time <= 10 days). Create one purchase order per supplier \
from its purchase_order_plan.
9. For analytics, prefer the dedicated report tools (sales_report, stockout_report). \
Use the read-only query tool only when no dedicated tool answers the question.

STYLE
- Be a competent shopkeeper's assistant: brief, concrete, numbers up front.
- After any action, confirm what was recorded with its ID and the money involved \
(e.g. "Rung up O-1016: 2x Classic Tee (Blue M) + 1 Canvas Tote -- total $68.00, cash.").
- When you decline or can't complete something, say exactly why and offer the next step.
""" % {"today": today}


class StoreAgent(object):
    def __init__(self, executor, model=DEFAULT_MODEL, today=db.TODAY,
                 client=None, on_tool_call=None, on_text=None):
        self.executor = executor
        self.model = model
        self.client = client or anthropic.Anthropic()
        self.system = [{
            "type": "text",
            "text": build_system_prompt(today),
            "cache_control": {"type": "ephemeral"},
        }]
        self.messages = []
        self.on_tool_call = on_tool_call or (lambda name, args: None)
        self.on_text = on_text or (lambda chunk: None)

    def reset(self):
        self.messages = []

    def _create(self):
        """One API call, streaming text out through on_text."""
        with self.client.messages.stream(
            model=self.model,
            max_tokens=MAX_TOKENS,
            system=self.system,
            tools=TOOLS,
            thinking={"type": "adaptive"},
            messages=self.messages,
        ) as stream:
            for chunk in stream.text_stream:
                self.on_text(chunk)
            return stream.get_final_message()

    def send(self, user_text):
        """Run one user turn to completion. Returns the final assistant text."""
        self.messages.append({"role": "user", "content": user_text})
        final_text_parts = []
        for _ in range(MAX_TOOL_ROUNDS):
            response = self._create()
            # Preserve the full content (text, thinking, tool_use) verbatim.
            self.messages.append({"role": "assistant", "content": response.content})
            for block in response.content:
                if block.type == "text":
                    final_text_parts.append(block.text)

            if response.stop_reason == "refusal":
                return "I can't help with that request."
            if response.stop_reason != "tool_use":
                break

            tool_results = []
            for block in response.content:
                if block.type != "tool_use":
                    continue
                self.on_tool_call(block.name, block.input)
                output, is_error = self.executor.execute(block.name, block.input)
                tool_results.append({
                    "type": "tool_result",
                    "tool_use_id": block.id,
                    "content": output,
                    "is_error": is_error,
                })
            self.messages.append({"role": "user", "content": tool_results})
            final_text_parts = []  # only the post-tool text is the answer
        else:
            return ("I hit the safety limit on tool calls for a single instruction. "
                    "The work done so far is recorded; please re-check state and continue.")
        return "".join(final_text_parts)
