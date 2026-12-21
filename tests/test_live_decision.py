import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from config import FoulPlayConfig, SaveReplay
from fp import coach, run_battle, websocket_client
from fp.live_decision import BattleInbox, supersedes
from tests.test_own_team_knowledge import live_battle, request


@pytest.mark.parametrize(
    "data",
    [
        "|sentchoice|move psychic 2, pass",
        "|switch|p1a: Farigiraf|Farigiraf|100/100",
        "|move|p2b: Milotic|Scald|p1a: Farigiraf",
        "|turn|14",
        "|win|Opponent",
        "|request|null",
        '|request|{"rqid":14,"forceSwitch":[true,false]}',
        '|request|{"rqid":13,"update":true}',
        '|request|{"rqid":13,"wait":true}',
    ],
)
def test_showdown_supersedes_current_decision(data):
    assert supersedes(">battle-test\n" + data, "battle-test", 13)


@pytest.mark.parametrize(
    "message",
    [
        ">battle-other\n|turn|14",
        ">battle-test\n|c|Someone|hello |turn|14",
        ">battle-test\n|inactive|Time left: 30 sec",
        '>battle-test\n|request|{"rqid":13}',
        ">battle-test\n|sentchoice|",
    ],
)
def test_unrelated_frames_keep_search_open(message):
    assert not supersedes(message, "battle-test", 13)


@pytest.mark.parametrize("coaching", [False, True])
def test_manual_psychic_during_search_then_resume(monkeypatch, coaching):
    preview = request()
    team = preview["side"]["pokemon"][:4]
    team[0].update(
        ident="p1: Farigiraf",
        details="Farigiraf, L50",
        moves=["psychic", "helpinghand", "protect", "trickroom"],
    )
    battle = live_battle(preview)
    battle.user.name, battle.opponent.name = "p1", "p2"
    battle.turn, battle.rqid = 13, 12
    battle.team_preview = False
    monkeypatch.setattr(run_battle, "start_battle", AsyncMock(return_value=battle))
    monkeypatch.setattr(run_battle.SmogonSets, "save_speed_ranges", lambda _: None)
    monkeypatch.setattr(FoulPlayConfig, "coach", coaching)
    monkeypatch.setattr(FoulPlayConfig, "save_replay", SaveReplay.never, raising=False)
    monkeypatch.setattr(FoulPlayConfig, "username", "Bot", raising=False)

    def prompt(n):
        active = [{"moves": [{"id": move} for move in p["moves"]]} for p in team[:2]]
        req = dict(rqid=n, side=dict(id="p1", pokemon=team), active=active)
        return ">battle-test\n|request|" + json.dumps(req)

    async def play():
        loop = asyncio.get_running_loop()
        messages = asyncio.Queue()
        messages.put_nowait(prompt(13))

        def search(snapshot, *, stop):
            if snapshot.rqid == 13:
                loop.call_soon_threadsafe(
                    messages.put_nowait,
                    ">battle-test\n|move|p1a: Farigiraf|Psychic|p2b: Gholdengo\n|turn|14",
                )
                loop.call_soon_threadsafe(messages.put_nowait, prompt(14))
                assert stop.poll(2)
                return "stale"
            assert snapshot.turn == snapshot.rqid == 14
            assert snapshot.user.slot_a.last_used_move.move == "psychic"
            assert snapshot.user.slot_a.last_selected_move.turn != 13
            return "current"

        async def send(room, commands):
            messages.put_nowait(">battle-test\n|win|Bot")

        select = Mock(return_value=("protect", "protect"))
        probabilities = Mock(return_value=[(("protect", "protect"), 1.0)])
        report = Mock(
            side_effect=lambda *a, **kw: messages.put_nowait(">battle-test\n|win|Bot")
        )
        monkeypatch.setattr(coach, "print", report, raising=False)
        monkeypatch.setattr(coach.main, "selection_probabilities", probabilities)
        monkeypatch.setattr(coach.main, "search_turn", search)
        monkeypatch.setattr(run_battle, "search_turn", search)
        monkeypatch.setattr(run_battle, "select_move_from_mcts_results", select)
        client = SimpleNamespace(
            receive_message=messages.get,
            send_message=AsyncMock(side_effect=send),
            leave_battle=AsyncMock(),
            random_delay=coaching,
            wait_before_command=AsyncMock(),
        )
        await asyncio.wait_for(
            run_battle.pokemon_battle(
                client, "gen9championsvgc2026regmd", "game-bestof3-test", False, []
            ),
            4,
        )
        if coaching:
            client.send_message.assert_not_awaited()
            client.wait_before_command.assert_not_awaited()
            select.assert_not_called()
            probabilities.assert_called_once_with("current")
            report.assert_called_once()
            assert "Turn 14" in report.call_args.args[0]
            return
        select.assert_called_once_with("current")
        client.send_message.assert_awaited_once_with(
            "battle-test", ["/choose move protect,move protect", "14"]
        )

    asyncio.run(play())


def test_preview_already_sent_is_not_submitted_again(monkeypatch):
    battle = live_battle()
    battle.rqid = 1
    client = SimpleNamespace(
        receive_message=AsyncMock(return_value=">battle-test\n|sentchoice|team 1245"),
        send_message=AsyncMock(),
    )
    monkeypatch.setattr(FoulPlayConfig, "coach", False)
    monkeypatch.setattr(run_battle, "search_team_preview", lambda b, stop: stop.poll(1))
    asyncio.run(run_battle.handle_team_preview(battle, client, BattleInbox(client)))
    client.send_message.assert_not_awaited()


@pytest.mark.parametrize("manual", [False, True])
def test_preview_command_delay_keeps_watching_for_manual_choice(monkeypatch, manual):
    battle = live_battle()
    battle.rqid = 1
    for slot in (battle.user.slot_a, battle.user.slot_b):
        battle.user.reserve.insert(0, slot.active)
        slot.active = None
    client = websocket_client.PSWebsocketClient()
    client.random_delay = True
    client.websocket = AsyncMock()
    messages = asyncio.Queue()
    client.websocket.recv.side_effect = messages.get
    inbox = BattleInbox(client)
    sent = ">battle-test\n|sentchoice|team 1245"

    async def wait(seconds):
        assert 0.5 <= seconds <= 2.0
        client.websocket.send.assert_not_awaited()
        if manual:
            messages.put_nowait(sent)
            await asyncio.Event().wait()  # Cancelled by the watcher.

    sleep = AsyncMock(side_effect=wait)
    monkeypatch.setattr(websocket_client, "asyncio", SimpleNamespace(sleep=sleep))
    monkeypatch.setattr(FoulPlayConfig, "coach", False)
    monkeypatch.setattr(
        run_battle,
        "search_team_preview",
        lambda b, stop: ("arcanine,raichu", "garchomp,dragonite"),
    )
    monkeypatch.setattr(run_battle, "select_move_from_mcts_results", lambda pair: pair)
    asyncio.run(
        asyncio.wait_for(run_battle.handle_team_preview(battle, client, inbox), 2)
    )
    sleep.assert_awaited_once()
    if manual:
        client.websocket.send.assert_not_awaited()
        assert list(inbox.pending) == [sent]
    else:
        client.websocket.send.assert_awaited_once_with("battle-test|/team 3426|1")
