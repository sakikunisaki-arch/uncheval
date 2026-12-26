import asyncio
import json
import unittest

from resolve_ai_studio.events import EventHub

from .helpers import StudioCase


async def read(hub: EventHub, after: int, count: int) -> list[dict]:
    """The next events that a window would get which has seen everything up to `after`."""
    found: list[dict] = []
    stream = hub.stream(after)
    try:
        async with asyncio.timeout(2):
            async for text in stream:
                found += [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: ")]
                if len(found) >= count:
                    break
    finally:
        await stream.aclose()
    return found


class HubTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_window_that_was_away_gets_what_it_missed(self):
        hub = EventHub()
        for n in range(3):
            hub.publish("job", n=n)
        self.assertEqual([e["n"] for e in await read(hub, 1, 2)], [1, 2])

    async def test_new_events_wake_a_waiting_window(self):
        hub = EventHub()
        reading = asyncio.create_task(read(hub, 0, 1))
        await asyncio.sleep(0.01)
        hub.publish("job", n=7)
        self.assertEqual((await reading)[0]["n"], 7)

    async def test_a_gap_is_never_hidden(self):
        hub = EventHub(size=2)
        for n in range(5):
            hub.publish("job", n=n)
        self.assertEqual([e["topic"] for e in await read(hub, 1, 1)], ["resync"], "events 2 and 3 are gone")
        self.assertEqual([e["topic"] for e in await read(hub, 99, 1)], ["resync"], "the window is from an earlier launch")

    async def test_closing_ends_the_stream(self):
        hub = EventHub()
        reading = asyncio.create_task(read(hub, 0, 1))
        await asyncio.sleep(0.01)
        hub.close()
        self.assertEqual(await reading, [])


class NoticeTest(StudioCase):
    def setUp(self) -> None:
        super().setUp()
        self.calls: list[str] = []

    async def test_resolve_is_only_reported_when_something_changed(self):
        self.studio()
        self.api.on_news = lambda: self.calls.append("news")
        for _ in range(3):
            await self.api.refresh()
        self.assertEqual(len(self.calls), 1, "asking again must not redraw the page")
        self.resolve.open.current = None
        await self.api.refresh()
        self.assertEqual(len(self.calls), 2)

    async def test_the_user_is_called_when_work_ends_or_waits(self):
        self.studio()
        self.fake.replies = [{"calls": [("edit_delete_clips", {"item_ids": [self.resolve.open.current.video[0][1].uid]})]}, "消しました。"]
        self.hub.on_attention = lambda: self.calls.append("look")
        view = await self.finished_job("digest", by_hand=True)
        self.assertEqual((view["state"], self.calls), ("ready", ["look"]))
        self.agent.send("2番目を消して")
        async with asyncio.timeout(5):
            while not self.agent._approvals:
                await asyncio.sleep(0.01)
            self.assertEqual(len(self.calls), 2, "waiting for approval")
            self.agent.approve(next(iter(self.agent._approvals)), True)
            await self.agent._task
        self.assertEqual(len(self.calls), 3, "the answer is there")
        self.hub.close()
        self.hub.attention()
        self.assertEqual(len(self.calls), 3, "not while the window is closing")


if __name__ == "__main__":
    unittest.main()
