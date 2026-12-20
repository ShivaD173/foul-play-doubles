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
from fp import attach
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
    own = "]".join(
        f"{p['details'].split(',')[0]}|||LightningRod|Protect|Timid|||||50|"
        for p in preview["side"]["pokemon"]
    )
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
    ws = client(
        games(ROOM),
        frame("|init|battle\n" + "\n".join(data["history"])),
        frame("|request|" + json.dumps(data["request"])),
        frame("|win|Opponent"),
    )
    from fp.search import main
    from tests.test_coach import results

    search = Mock(return_value=results((("protect", "protect"), 100)))
    monkeypatch.setattr(main, "search_turn", search)
    asyncio.run(attach.attach(ws))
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


def test_preview_arriving_before_sheets_is_coached_once(monkeypatch):
    req = request()
    own = "]".join(
        f"{p['details'].split(',')[0]}|||LightningRod|Protect|Timid|||||50|"
        for p in req["side"]["pokemon"]
    )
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
