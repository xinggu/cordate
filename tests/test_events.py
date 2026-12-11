import asyncio
import unittest

from cordate.events import EventBus
from cordate.util import canonical_json


class EventPreviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_dense_unicode_output_keeps_a_byte_bounded_recent_suffix(self):
        bus = EventBus()
        output = "🙂" * 16000
        for number in range(256):
            await bus.emit("execution_output", {"text":output, "item":str(number), "delta":True,
                                               "execution_id":"run", "instance_id":"instance"})
        page = bus.since(0)
        self.assertLessEqual(len(canonical_json(page).encode()), 1024 * 1024 + 1024)
        self.assertTrue(page["truncated"])
        self.assertEqual(256, page["cursor"])
        self.assertEqual(256, page["items"][-1]["sequence"])
        self.assertEqual(list(range(257 - len(page["items"]), 257)), [e["sequence"] for e in page["items"]])
        for event in page["items"]:
            data = event["data"]
            self.assertEqual("run", data["execution_id"])
            self.assertEqual("instance", data["instance_id"])
            self.assertTrue(data["truncated"])
            self.assertTrue(output.startswith(data["text"]))
            self.assertTrue(data["text"])
            self.assertLessEqual(len(canonical_json(event).encode()), 32 * 1024)
        recent = bus.since(255)
        self.assertEqual(page["items"][-1:], recent["items"])
        self.assertFalse(recent["truncated"])

    async def test_nested_data_preserves_json_and_is_limited_before_retention(self):
        bus = EventBus()
        small = {"error":{"code":"denied", "details":[{"slot":1}, None, True]}, "execution_id":"run"}
        event = await bus.emit("worker_error", small)
        self.assertEqual(small, event["data"])
        small["error"]["details"].append("changed after publishing")
        self.assertEqual([{"slot":1}, None, True], bus.since(0)["items"][0]["data"]["error"]["details"])

        text = '\0"\\证🙂' * 200_000
        event = await bus.emit("worker_error", {"error":{"message":text}, "execution_id":"run"})
        self.assertLessEqual(len(canonical_json(event).encode()), 32 * 1024)
        self.assertEqual("run", event["data"]["execution_id"])
        self.assertTrue(event["data"]["truncated"])
        self.assertTrue(text.startswith(event["data"]["error"]["message"]))

    async def test_count_bound_reset_and_waiting_consumer_preserve_cursor_semantics(self):
        bus = EventBus(capacity=2)
        await bus.emit("first", {})
        await bus.emit("second", {})
        await bus.emit("third", {})
        self.assertEqual([2,3], [row["sequence"] for row in bus.since(0)["items"]])
        self.assertTrue(bus.since(0)["truncated"])
        self.assertFalse(bus.since(1)["truncated"])
        reset = await asyncio.wait_for(bus.wait(30), 0.2)
        self.assertTrue(reset["truncated"])
        self.assertEqual(bus.since(0), reset)
        waiting = asyncio.create_task(bus.wait(3))
        await asyncio.sleep(0)
        event = await bus.emit("fourth", {})
        self.assertEqual({"items":[event], "cursor":4, "truncated":False}, await asyncio.wait_for(waiting, 0.2))
