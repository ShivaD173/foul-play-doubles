"""Keep Showdown's request authoritative while a live search is running."""

import asyncio
from collections import deque
import json
import logging
from multiprocessing import Pipe

logger = logging.getLogger(__name__)


def choice_sent(message):
    return any(
        line.startswith("|sentchoice|") and line.removeprefix("|sentchoice|").strip()
        for line in message.splitlines()
    )


def supersedes(message, room, rqid):
    header, _, body = message.partition("\n")
    if header != ">" + room:
        return False
    return superseding_events(body.splitlines(), rqid)


def superseding_events(lines, rqid):
    """Also check events following a request in the same room frame."""
    for line in lines:
        event, _, data = line.removeprefix("|").partition("|")
        if event == "sentchoice" and data.strip():
            return True
        if event == "request":
            req = json.loads(data) if data else None
            if (
                not req
                or req.get("rqid") != rqid
                or req.get("wait")
                or req.get("update")
            ):
                return True
        elif event in {
            "start",
            "move",
            "cant",
            "switch",
            "drag",
            "faint",
            "upkeep",
            "turn",
            "win",
            "tie",
            "deinit",
        }:
            return True
    return False


class BattleInbox:
    """One websocket reader. Replay frames in order through the usual battle parser."""

    def __init__(self, client, *, read_only=False):
        self.receive = client.receive_message
        self.pending = deque()
        self.before_choice = None
        # Advice never submits a command or waits for a command delay.
        self.send_choice = None if read_only else client.send_message
        if not read_only and getattr(client, "random_delay", False):
            self.before_choice = client.wait_before_command
            self.send_choice = client.send_now

    async def next_message(self):
        if self.pending:
            return self.pending.popleft()
        return await self.receive()

    async def _watch(self, room, rqid):
        while True:
            message = await self.receive()
            self.pending.append(message)
            if supersedes(message, room, rqid):
                return

    async def search(self, battle, search):
        # Closing the writer wakes poll() even in the dedicated MPS process.
        # The search thread retains the reader until the worker has returned.
        reader, writer = Pipe(duplex=False)

        async def compute():
            if watch.done():
                # The next frame was already buffered when we started.
                return None
            result = await asyncio.to_thread(search, battle, stop=reader)
            # Keep watching for manual choices until the command is ready to send.
            if self.before_choice:
                await self.before_choice()
            return result

        watch = asyncio.create_task(self._watch(battle.battle_tag, battle.rqid))
        work = asyncio.create_task(compute())
        try:
            await asyncio.wait((watch, work), return_when=asyncio.FIRST_COMPLETED)
            if watch.done():
                watch.result()  # propagate connection failures
                logger.info(
                    "Showdown already advanced or received a choice for request %s. "
                    "Discarding the stale search.",
                    battle.rqid,
                )
                return None
            return work.result()
        finally:
            writer.close()
            # websockets.recv is cancellation-safe. Never leave a second reader
            # competing with the battle loop, including on search failures.
            watch.cancel()
            work.cancel()
            await asyncio.gather(watch, work, return_exceptions=True)
