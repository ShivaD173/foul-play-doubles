import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import AsyncMock, Mock

import pytest

import run
from config import BotModes, FoulPlayConfig, _FoulPlayConfig
from fp import attach, coach
from fp.websocket_client import PSWebsocketClient
from tests.test_open_team_sheets import sheet
from tests.test_own_team_knowledge import request

FORMAT = "gen9championsvgc2026regmd"
ROOM = f"battle-{FORMAT}-123-privateroompw"
OTHER = f"battle-{FORMAT}-456"


def games(*rooms):
    return "|updatesearch|" + json.dumps(
        {"games": dict.fromkeys(rooms, "Game") or None}
    )


def own_sheet(preview):
    return "]".join(
        f"{p['details'].split(',')[0]}|||LightningRod|Protect|Timid|||||50|"
        for p in preview["side"]["pokemon"]
    )


def frame(text):
    return f">{ROOM}\n{text}"


def client(*messages):
    result = PSWebsocketClient()
    result.websocket = AsyncMock()
    result.websocket.recv.side_effect = messages
    result.login = AsyncMock()
    return result


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(FoulPlayConfig, "pokemon_format", FORMAT)
    monkeypatch.setattr(FoulPlayConfig, "battle_room", None)
    monkeypatch.setattr(attach, "apply_mods", Mock())
    monkeypatch.setattr(attach.SmogonSets, "initialize", Mock())
    monkeypatch.setattr(attach.SmogonSets, "get_pokemon_from_sets", lambda _: None)


@pytest.mark.parametrize("flags", [[], ["--allow-spectators"]])
def test_attach_only_logs_in_and_joins_account_battle(monkeypatch, flags):
    config = _FoulPlayConfig()
    monkeypatch.setattr(run, "FoulPlayConfig", config)
    monkeypatch.setattr(attach, "FoulPlayConfig", config)
    monkeypatch.setattr(
        sys, "argv", ["run.py", "--attach", "--ps-username", "Bot", *flags]
    )
    monkeypatch.setattr(run, "getpass", lambda _: "test")
    monkeypatch.setattr(run, "init_logging", Mock())
    monkeypatch.setattr(run, "load_team", Mock(side_effect=AssertionError))
    ws = client(
        games(),
        games(
            "game-bestof3-gen9championsvgc2026regmdbo3-111", "battle-gen9ou-100", ROOM
        ),
        frame("|init|battle\n|title|Bot vs. Other"),
        frame("|win|Bot"),
    )
    monkeypatch.setattr(run.PSWebsocketClient, "create", AsyncMock(return_value=ws))
    asyncio.run(run.run_foul_play())
    assert config.bot_mode == BotModes.attach and config.coach
    assert config.pokemon_format == FORMAT
    ws.login.assert_awaited_once()
    ws.websocket.send.assert_awaited_once_with("|/join " + ROOM)
    ws.websocket.close.assert_awaited_once()


def test_multiple_battles_require_selection():
    ws = client(games(ROOM, OTHER))
    with pytest.raises(ValueError, match="--battle-room"):
        asyncio.run(attach.attach(ws))
    ws.websocket.send.assert_not_awaited()
    assert attach._select_room([ROOM, OTHER], "", OTHER) == OTHER
    assert attach._select_room([ROOM], "", OTHER) is None


def test_preview_sent_choice_wait_then_first_action(monkeypatch):
    preview = request()
    # Include the player's actual six Pokémon in the public sheet.
    own = own_sheet(preview)
    first = preview["side"]["pokemon"][:4]
    req = {
        "rqid": 3,
        "side": {"id": "p1", "pokemon": first},
        "active": [{"moves": [{"id": "protect"}]}] * 2,
    }
    current = frame("|request|" + json.dumps(req))
    ws = client(
        games(ROOM),
        frame(f"|init|battle\n|showteam|p1|{own}\n|showteam|p2|{sheet()}"),
        frame("|request|" + json.dumps(preview) + "\n|sentchoice|team 1234"),
        f">{OTHER}\n|win|Someone",
        frame(
            "|start\n|switch|p1a: Sparky|Raichu, L50|135/135\n"
            "|switch|p1b: Gholdengo|Gholdengo, L50|100/100\n"
            "|switch|p2a: Pawmot|Pawmot, L50|100/100\n"
            "|switch|p2b: Gholdengo|Gholdengo, L50|100/100\n|turn|1"
        ),
        frame('|request|{"rqid":2,"wait":true}'),
        current,
        current,
        frame("|win|Bot"),
    )
    advice = AsyncMock()
    monkeypatch.setattr(attach, "advise", advice)
    asyncio.run(attach.attach(ws))
    advice.assert_awaited_once()
    battle = advice.await_args.args[0]
    assert battle.turn == 1 and battle.rqid == 3 and not battle.team_preview
    assert battle.user.slot_a.active.name == "raichu"
    ws.websocket.send.assert_awaited_once_with("|/join " + ROOM)


@pytest.mark.skipif(
    not os.environ.get("SHOWDOWN_SIM"), reason="Optional Showdown reference"
)
def test_rejoin_after_switch_mega_and_nasty_plot(monkeypatch):
    data = json.loads(
        subprocess.check_output(
            [
                "node",
                Path(__file__).with_name("ots_reference.cjs"),
                os.environ["SHOWDOWN_SIM"],
                "rejoin",
            ]
        )
    )
    ws = client()
    messages = asyncio.Queue()
    for msg in (
        games(ROOM),
        frame("|init|battle\n" + "\n".join(data["history"])),
        frame("|request|" + json.dumps(data["request"])),
    ):
        messages.put_nowait(msg)
    ws.websocket.recv.side_effect = messages.get
    monkeypatch.setattr(
        coach,
        "print",
        lambda *a, **kw: messages.put_nowait(frame("|win|Opponent")),
        raising=False,
    )
    from fp.search import main
    from tests.test_coach import results

    search = Mock(return_value=results((("protect", "protect"), 100)))
    monkeypatch.setattr(main, "search_turn", search)
    asyncio.run(asyncio.wait_for(attach.attach(ws), 4))
    search.assert_called_once()
    b = search.call_args.args[0]
    assert b.turn == 3 and b.user.name == "p2"
    dragon = b.user.slot_a.active
    assert dragon.name == "garchompmega" and dragon.is_mega
    assert dragon.evs == (2, 0, 0, 32, 0, 32)
    assert (
        dragon.get_move("dragonclaw").current_pp
        == data["request"]["active"][0]["moves"][1]["pp"]
    )
    assert b.user.slot_b.active.boosts["special-attack"] == 2
    assert b.opponent.slot_a.active.name == "pawmot"
    assert b.opponent.find_pokemon_in_reserves("gholdengo").revealed
    assert {p.name for p in b.user.reserve} == {"raichu", "pawmot"}
    ws.websocket.send.assert_awaited_once_with("|/join " + ROOM)


def test_bo3_follows_new_room_and_stops_at_end_of_series(monkeypatch):
    monkeypatch.setattr(FoulPlayConfig, "pokemon_format", "")
    parent = f"game-bestof3-{FORMAT}bo3-1"
    first = f"battle-{FORMAT}bo3-2"
    second = f"battle-{FORMAT}bo3-3"
    ws = client(
        games(parent, first),
        f">{first}\n|win|Bot",
        games(parent),
        games(parent, second),
        f">{second}\n|win|Bot",
        games(OTHER),
    )
    asyncio.run(attach.attach(ws))
    assert [call.args[0] for call in ws.websocket.send.await_args_list] == [
        "|/join " + first,
        "|/join " + second,
    ]


@pytest.mark.parametrize("order", ["update_first", "error_first", "auto_join"])
def test_bo3_private_room_handoff_keeps_preview_and_follows_game_three(
    monkeypatch, order
):
    monkeypatch.setattr(FoulPlayConfig, "pokemon_format", FORMAT + "bo3")
    parent = f"game-bestof3-{FORMAT}bo3-1"
    first = f"battle-{FORMAT}bo3-2-firstpw"
    bare = f"battle-{FORMAT}bo3-3"
    private = bare + "-secondpw"
    third = f"battle-{FORMAT}bo3-4-thirdpw"
    error = f">{bare}\n|noinit|nonexistent|Room does not exist."
    update = games(parent, private)
    init = f">{private}\n|init|battle\n|showteam|p1|{own_sheet(request())}\n|showteam|p2|{sheet()}"
    frames = {
        "update_first": [update, init, error],
        "error_first": [error, games(parent, OTHER), update, init],
        "auto_join": [init, error, update],
    }
    ws = client(
        games(parent, first),
        f">{first}\n|win|Bot",
        games(parent, bare),
        *frames[order],
        f">{private}\n|request|" + json.dumps(request()),
        f">{private}\n|win|Opponent",
        games(parent, private),
        games(parent + "-seriespw", third),
        f">{third}\n|win|Bot",
        games(),
    )
    advice = AsyncMock()
    monkeypatch.setattr(attach, "advise", advice)
    asyncio.run(attach.attach(ws))
    advice.assert_awaited_once()
    assert advice.await_args.args[0].battle_tag == private
    expected = (
        [first, bare, third] if order == "auto_join" else [first, bare, private, third]
    )
    assert [call.args[0] for call in ws.websocket.send.await_args_list] == [
        "|/join " + room for room in expected
    ]


def test_rename_keeps_pending_preview_and_does_not_rejoin(monkeypatch):
    bare = ROOM.rsplit("-", 1)[0]
    monkeypatch.setattr(FoulPlayConfig, "battle_room", bare)
    ws = client(
        games(bare, OTHER),
        f">{bare}\n|init|battle\n|request|" + json.dumps(request()),
        f">{bare}\n|noinit|rename|{ROOM}|Bot vs. Other",
        frame(f"|showteam|p1|{own_sheet(request())}\n|showteam|p2|{sheet()}"),
        frame("|win|Bot"),
    )
    advice = AsyncMock()
    monkeypatch.setattr(attach, "advise", advice)
    asyncio.run(attach.attach(ws))
    advice.assert_awaited_once()
    assert advice.await_args.args[0].battle_tag == ROOM
    ws.websocket.send.assert_awaited_once_with("|/join " + bare)


@pytest.mark.parametrize("failure", ["joinfailed|Invite only", f"rename|{OTHER}|Other"])
def test_join_failure_or_unrelated_rename_is_reported(failure):
    ws = client(games(ROOM), frame("|noinit|" + failure))
    with pytest.raises(RuntimeError, match="could not join") as error:
        asyncio.run(attach.attach(ws))
    assert failure.partition("|")[2] in str(error.value)
    ws.websocket.send.assert_awaited_once_with("|/join " + ROOM)


def test_missing_room_has_bounded_wait(monkeypatch):
    monkeypatch.setattr(attach, "ROOM_UPDATE_TIMEOUT", 0)
    ws = client(games(ROOM), frame("|noinit|nonexistent|Room does not exist."))
    with pytest.raises(RuntimeError, match="No updated room ID"):
        asyncio.run(attach.attach(ws))


def test_preview_arriving_before_sheets_is_coached_once(monkeypatch):
    req = request()
    own = own_sheet(req)
    ws = client(
        games(ROOM),
        frame("|init|battle"),
        frame("|request|" + json.dumps(req)),
        frame("|showteam|p1|" + own),
        frame("|showteam|p2|" + sheet()),
        frame("|tie"),
    )
    advice = AsyncMock()
    monkeypatch.setattr(attach, "advise", advice)
    asyncio.run(attach.attach(ws))
    advice.assert_awaited_once()
    battle = advice.await_args.args[0]
    assert battle.team_preview and len(battle.user.reserve) == 6
    assert battle.user.reserve[0].name == "raichu"
    ws.websocket.send.assert_awaited_once_with("|/join " + ROOM)


@pytest.mark.parametrize("one_frame", [True, False])
def test_attach_interrupts_preview_and_catches_up_to_latest_request(
    monkeypatch, capsys, one_frame
):
    preview = request()
    own = own_sheet(preview)
    ws = client()
    messages = asyncio.Queue()
    ws.websocket.recv.side_effect = messages.get
    for message in (
        games(ROOM),
        frame(f"|init|battle\n|showteam|p1|{own}\n|showteam|p2|{sheet()}"),
        frame("|request|" + json.dumps(preview)),
    ):
        messages.put_nowait(message)

    async def play():
        loop = asyncio.get_running_loop()
        stopped = asyncio.Event()
        started = asyncio.Event()

        def search(snapshot, *, stop):
            assert snapshot.rqid == 1
            loop.call_soon_threadsafe(started.set)
            if stop.poll(2):
                loop.call_soon_threadsafe(stopped.set)
            return "stale"

        monkeypatch.setattr(coach.main, "search_team_preview", search)
        task = asyncio.create_task(attach.attach(ws))
        await started.wait()
        messages.put_nowait(frame("|sentchoice|team 1234"))
        # No public turn event yet. The choice alone must stop the worker.
        await stopped.wait()
        messages.put_nowait(
            frame(
                "|start\n|switch|p1a: Sparky|Raichu, L50|135/135\n"
                "|switch|p1b: Gholdengo|Gholdengo, L50|100/100\n"
                "|switch|p2a: Pawmot|Pawmot, L50|100/100\n"
                "|switch|p2b: Gholdengo|Gholdengo, L50|100/100\n|turn|1"
            )
        )
        turn = dict(
            rqid=2,
            side=dict(id="p1", pokemon=preview["side"]["pokemon"][:4]),
            active=[{"moves": [{"id": "protect"}]}] * 2,
        )
        updates = [
            "|request|" + json.dumps(turn),
            "|turn|2",
            "|request|" + json.dumps(dict(turn, rqid=3)),
        ]
        for body in ["\n".join(updates)] if one_frame else updates:
            messages.put_nowait(frame(body))

        from tests.test_coach import results

        def current(snapshot, *, stop):
            assert snapshot.turn == 2 and snapshot.rqid == 3
            return results((("protect", "protect"), 100))

        def show(*args, **kwargs):
            print(*args, **kwargs)
            messages.put_nowait(frame("|win|Bot"))

        monkeypatch.setattr(coach.main, "search_turn", current)
        monkeypatch.setattr(coach, "print", show, raising=False)
        await task

    asyncio.run(asyncio.wait_for(play(), 4))
    output = capsys.readouterr().out
    assert output.count("Coach |") == 1
    assert "Coach | Turn 2" in output
    ws.websocket.send.assert_awaited_once_with("|/join " + ROOM)
