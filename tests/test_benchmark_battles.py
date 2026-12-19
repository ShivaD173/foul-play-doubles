import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from scripts import benchmark_battles as bench


def test_hibiki_team_pool():
    files = bench.team_files(bench.DEFAULT_TEAM_DIR)
    assert len(files) == 30
    exports = {path.read_text() for path in files}
    assert len(exports) == 30
    for export in exports:
        assert export.count("Ability:") == 6
        assert export.count("\n- ") == 24


def test_folder_draws_are_independent_and_replayable(tmp_path):
    for name in ("a.team", "b.txt", "README.md", ".ignored.team"):
        (tmp_path / name).touch()
    pool = bench.team_files(tmp_path)
    assert pool == [tmp_path / "a.team", tmp_path / "b.txt"]
    args = SimpleNamespace(team_dir=tmp_path, teams=pool, seed=15, pairs=40)
    draws = list(bench.matchups(args))
    assert len(draws) == 40
    assert set(draws) == {(a, b) for a in pool for b in pool}
    args.seed += 7
    args.pairs = 1
    assert list(bench.matchups(args)) == [draws[7]]


def test_pairs_swap_engines_and_keep_same_matchup(monkeypatch, tmp_path, capsys):
    args = SimpleNamespace(
        team_dir=None,
        teams=[Path("a"), Path("b"), Path("c")],
        seed=22,
        pairs=3,
        output=tmp_path / "games.jsonl",
    )
    calls = []
    results = iter(["neural", "standard", "draw", "neural", "standard", "standard"])

    def play(args, players, teams, seed, side, preview):
        calls.append((teams, seed, side, list(preview)))
        preview[:] = ["team 1234", "team 6543"]
        return dict(winner=next(results), turns=5, seconds=7, neural_side=f"p{side+1}")

    monkeypatch.setattr(bench, "play", play)
    bench.run(args, {})
    assert len(calls) == 6
    assert len({call[0] for call in calls}) == 3
    for first, second in zip(calls[::2], calls[1::2]):
        assert first[:2] == second[:2]
        assert {first[2], second[2]} == {0, 1}
        assert first[3] == [None, None]
        assert second[3] == ["team 1234", "team 6543"]
    assert len(args.output.read_text().splitlines()) == 6
    out = capsys.readouterr().out
    assert "Neural W-L-D 2-3-1" in out
    assert "1 won, 1 lost, 1 tied" in out


@pytest.mark.skipif(
    not (os.environ.get("SHOWDOWN_SIM") and os.environ.get("NEURAL_CHECKPOINT")),
    reason="Set SHOWDOWN_SIM and NEURAL_CHECKPOINT to play a real pair",
)
def test_local_showdown_pair(tmp_path):
    out = tmp_path / "results.jsonl"
    subprocess.run(
        [
            sys.executable,
            str(bench.ROOT / "scripts/benchmark_battles.py"),
            "--seed",
            "5",
            "--output",
            str(out),
            "--neural-device",
            "cpu",
            "--neural-checkpoint",
            os.environ["NEURAL_CHECKPOINT"],
            "--neural-threads",
            "2",
            "--neural-batch-size",
            "16",
            "--search-time-ms",
            "300",
        ],
        check=True,
        timeout=180,
    )
    first, second = map(json.loads, out.read_text().splitlines())
    assert first["teams"] == second["teams"]
    assert all(Path(p).parent == bench.DEFAULT_TEAM_DIR for p in first["teams"])
    assert first["preview"] == second["preview"]
    assert first["seed"] == second["seed"]
    assert first["neural_side"] == "p1" and second["neural_side"] == "p2"
    for game in (first, second):
        assert game["turns"] > 0
        assert game["decisions"][0]["choices"] == game["preview"]
        assert any(line.startswith("|move|") for line in game["log"])
        if game["winner"] == "draw":
            assert "|tie" in game["log"]
        else:
            player = game["neural_side"]
            assert ("|win|" + player in game["log"]) == (game["winner"] == "neural")
