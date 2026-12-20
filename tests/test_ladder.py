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
        ("accept_challenge", [], []),
        ("challenge_user", ["--user-to-challenge", "Other", "--block-bots"], []),
    ],
)
@pytest.mark.parametrize("public", [False, True])
def test_matchmaking_preferences(monkeypatch, mode, flags, preference, public):
    if public:
        flags = [*flags, "--allow-spectators"]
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
    client.username = "Bot"
    incoming = []
    if mode == "accept_challenge":
        incoming.append("|pm| Other| Bot|/challenge|gen9championsvgc2026regmcbo3|||")
    client.websocket.recv.side_effect = (
        incoming
        + [
            ">game-bestof3-test\n|init|battle",
            ">game-bestof3-test\n|deinit",
        ]
    ) * 2
    client.login = AsyncMock()
    monkeypatch.setattr(PSWebsocketClient, "create", AsyncMock(return_value=client))
    asyncio.run(run.run_foul_play())

    queue = {
        "search_ladder": "|/search gen9championsvgc2026regmcbo3",
        "challenge_user": "|/challenge Other,gen9championsvgc2026regmcbo3",
        "accept_challenge": "|/accept Other",
    }[mode]
    visibility = "|/hidenext off" if public else "|/hidenext"
    commands = [call.args[0] for call in client.websocket.send.await_args_list]
    assert [cmd for cmd in commands if not cmd.startswith(("|/utm ", "|/leave "))] == (
        preference + [visibility, queue] * 2
    )


def test_ladder_preferences_conflict(monkeypatch, capsys):
    monkeypatch.setattr(
        sys, "argv", arguments("search_ladder", "--block-bots", "--allow-bots")
    )
    with pytest.raises(SystemExit):
        _FoulPlayConfig().configure()
    assert "not allowed with argument --block-bots" in capsys.readouterr().err
