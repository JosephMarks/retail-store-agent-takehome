"""Plumbing test for the agent loop using a scripted fake Anthropic client --
verifies tool dispatch, result feedback, multi-round loops, and session memory
without a network call."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from store_agent import db
from store_agent.agent import StoreAgent
from store_agent.tools import make_executor


class Block(object):
    def __init__(self, **kw):
        self.__dict__.update(kw)


class FakeMessage(object):
    def __init__(self, content, stop_reason):
        self.content = content
        self.stop_reason = stop_reason


class FakeStream(object):
    def __init__(self, message):
        self._message = message
        self.text_stream = iter(
            b.text for b in message.content if b.type == "text")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get_final_message(self):
        return self._message


class FakeMessagesAPI(object):
    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def stream(self, **kwargs):
        kwargs["messages"] = list(kwargs["messages"])  # snapshot, not live ref
        self.calls.append(kwargs)
        return FakeStream(self.script.pop(0))


class FakeClient(object):
    def __init__(self, script):
        self.messages = FakeMessagesAPI(script)


class TestAgentLoop(unittest.TestCase):
    def test_tool_round_trip_and_memory(self):
        executor = make_executor(db.build(db.connect()))
        script = [
            # turn 1: model asks for a tool, then answers
            FakeMessage([
                Block(type="tool_use", id="tu_1", name="stockout_report", input={}),
            ], "tool_use"),
            FakeMessage([Block(type="text", text="The Canvas Tote is at risk.")], "end_turn"),
            # turn 2: plain answer, no tools
            FakeMessage([Block(type="text", text="You asked about stock-outs.")], "end_turn"),
        ]
        client = FakeClient(script)
        seen_tools = []
        agent = StoreAgent(executor, client=client,
                           on_tool_call=lambda name, args: seen_tools.append(name))

        answer = agent.send("What's about to stock out?")
        self.assertEqual(answer, "The Canvas Tote is at risk.")
        self.assertEqual(seen_tools, ["stockout_report"])

        # the tool_result must reference the tool_use id and carry real data
        tool_result_msg = agent.messages[2]
        self.assertEqual(tool_result_msg["role"], "user")
        self.assertEqual(tool_result_msg["content"][0]["tool_use_id"], "tu_1")
        self.assertIn("P-TOTE", tool_result_msg["content"][0]["content"])
        self.assertFalse(tool_result_msg["content"][0]["is_error"])

        # turn 2 request must include the full turn-1 history (session memory)
        agent.send("What did I just ask?")
        second_call = client.messages.calls[-1]
        self.assertEqual(len(second_call["messages"]), 5)
        self.assertEqual(second_call["messages"][0]["content"],
                         "What's about to stock out?")

    def test_tool_error_is_fed_back_not_raised(self):
        executor = make_executor(db.build(db.connect()))
        script = [
            FakeMessage([
                Block(type="tool_use", id="tu_1", name="ring_up_sale",
                      input={"items": [{"sku": "TOTE", "quantity": 10}]}),
            ], "tool_use"),
            FakeMessage([Block(type="text", text="Only 4 totes are on hand.")], "end_turn"),
        ]
        agent = StoreAgent(executor, client=FakeClient(script))
        answer = agent.send("Ring up ten Canvas Totes for a walk-in.")
        self.assertEqual(answer, "Only 4 totes are on hand.")
        error_result = agent.messages[2]["content"][0]
        self.assertTrue(error_result["is_error"])
        self.assertIn("only 4 on hand", error_result["content"])


if __name__ == "__main__":
    unittest.main()
