import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import run
from config import _FoulPlayConfig
from fp.websocket_client import PSWebsocketClient


def arguments(mode, *flags):
    return [
        "run.py",
        "--websocket-uri",
        "ws://localhost",
        "--ps-username",
        "Bot",
        "--ps-password",
        "",
        "--bot-mode",
        mode,
        "--pokemon-format",
        "gen9championsvgc2026regmcbo3",
        "--run-count",
        "2",
        *flags,
    ]


@pytest.mark.parametrize(
    "mode,flags,preference",
    [
        ("search_ladder", [], []),
        ("search_ladder", ["--block-bots"], ["|/blockbots"]),
        ("search_ladder", ["--allow-bots"], ["|/allowbots"]),
        ("search_ladder", ["--coach", "--block-bots"], ["|/blockbots"]),
        ("challenge_user", ["--user-to-challenge", "Other", "--block-bots"], []),
    ],
)
def test_ladder_preference_sent_once_before_search(
    monkeypatch, mode, flags, preference
):
    monkeypatch.setattr(sys, "argv", arguments(mode, *flags))
    monkeypatch.setattr(run, "FoulPlayConfig", _FoulPlayConfig())
    for name in ("init_logging", "apply_mods", "warmup_preview_workers"):
        monkeypatch.setattr(run, name, Mock())
    monkeypatch.setattr(run, "load_team", Mock(return_value=("team", [], "test")))
    monkeypatch.setattr(
        run, "pokemon_battle", AsyncMock(return_value=("Bot", True, SimpleNamespace()))
    )

    client = PSWebsocketClient()
    client.websocket = AsyncMock()
    client.websocket.recv.side_effect = [
        ">game-bestof3-test\n|init|battle",
        ">game-bestof3-test\n|deinit",
    ] * 2
    client.login = AsyncMock()
    monkeypatch.setattr(PSWebsocketClient, "create", AsyncMock(return_value=client))
    asyncio.run(run.run_foul_play())

    commands = [
        call.args[0].split()[0] for call in client.websocket.send.await_args_list
    ]
    matchmaking = {"|/allowbots", "|/blockbots", "|/search", "|/challenge"}
    queue = "|/search" if mode == "search_ladder" else "|/challenge"
    assert [cmd for cmd in commands if cmd in matchmaking] == preference + [
        queue,
        queue,
    ]


def test_ladder_preferences_conflict(monkeypatch, capsys):
    monkeypatch.setattr(
        sys, "argv", arguments("search_ladder", "--block-bots", "--allow-bots")
    )
    with pytest.raises(SystemExit):
        _FoulPlayConfig().configure()
    assert "not allowed with argument --block-bots" in capsys.readouterr().err
