import asyncio
import logging
import sys
from unittest.mock import AsyncMock

import pytest
from poke_engine import MctsResult, MctsSideResult

import config
from fp import battle_modifier
from fp.battle import Battle
from fp.search import main
from fp.websocket_client import PSWebsocketClient


@pytest.fixture
def configure(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    cfg = config._FoulPlayConfig()
    monkeypatch.setattr(config, "FoulPlayConfig", cfg)
    root = logging.getLogger()
    levels = {
        log: log.level
        for log in (root, logging.getLogger("websockets"), logging.getLogger("urllib3"))
    }

    def start(*args):
        monkeypatch.setattr(
            sys, "argv", ["run.py", "--attach", "--ps-username", "Test", *args]
        )
        cfg.configure()
        config.init_logging(cfg.log_level, cfg.log_to_file, cfg.file_log_level)
        return cfg

    disabled = root.manager.disable
    logging.disable(logging.NOTSET)
    yield start
    logging.disable(disabled)
    for attr in ("stdout_log_handler", "file_log_handler"):
        handler = getattr(cfg, attr, None)
        if handler:
            root.removeHandler(handler)
            handler.close()
    for log, level in levels.items():
        log.setLevel(level)


def emit_battle_messages():
    client = PSWebsocketClient()
    client.websocket = AsyncMock()
    client.websocket.recv.return_value = "|turn|7"
    asyncio.run(client.receive_message())
    asyncio.run(client.send_message("", ["/trn Test,0,secret-assertion"]))
    client.websocket.send.assert_awaited_with("|/trn Test,0,secret-assertion")

    battle = Battle("test")
    battle_modifier.turn(battle, ["", "turn", "7"])
    battle_modifier.weather(battle, ["", "-weather", "Snowscape"])
    result = MctsResult(
        [
            MctsSideResult(("thunderbolt", "blizzard"), 3.0, 4),
            MctsSideResult(("thunderbolt", "auroraveil"), 0.0, 0),
        ],
        [MctsSideResult(("ragepowder", "scald"), 1.0, 4)],
        4,
    )
    main.log_root_actions(result, 0, neural=True)
    main.select_move_from_mcts_results([(result, 1.0, 0)])


@pytest.mark.parametrize("level", ["INFO", "VERBOSE", "DEBUG", "TRACE"])
def test_battle_log_levels(configure, capsys, level):
    cfg = configure("--log-level", level.lower())
    assert cfg.log_level == level
    assert cfg.file_log_level == "DEBUG"
    emit_battle_messages()
    output = capsys.readouterr().out
    assert "Turn: 7" in output and "Selected action:" in output
    assert ("Weather snowscape" in output) == (level != "INFO")
    assert ("neural_rank=1" in output) == (level in ("TRACE", "DEBUG"))
    assert ("Received message from websocket" in output) == (level == "TRACE")
    assert "secret-assertion" not in output


def test_independent_file_level_after_rollover(configure, capsys, tmp_path):
    cfg = configure("--log-level", "INFO", "--log-to-file", "--file-log-level", "TRACE")
    cfg.file_log_handler.do_rollover("test.log")
    emit_battle_messages()
    console = capsys.readouterr().out
    assert "Weather snowscape" not in console and "root policy" not in console
    log = (tmp_path / "logs/test.log").read_text()
    assert "TRACE" in log and "Received message from websocket: |turn|7" in log
    assert "secret-assertion" not in log
    assert "VERBOSE" in log and "Weather snowscape" in log
    assert "neural_rank=1" in log and "avg_score=0.7500" in log
    assert "neural_rank=2" in log and "avg_score=n/a" in log
    assert "Opponent root policy" in log and "avg_score=0.2500" in log
    assert "Selected action:" in log


def test_trace_console_with_quiet_file(configure, capsys, tmp_path):
    configure("--log-level", "TRACE", "--log-to-file", "--file-log-level", "WARNING")
    emit_battle_messages()
    main.logger.warning("test warning")
    assert "Received message from websocket" in capsys.readouterr().out
    assert (tmp_path / "logs/init.log").read_text().strip() == "WARNING  test warning"
