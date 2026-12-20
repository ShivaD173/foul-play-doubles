import gzip
import json

import pytest

from scripts.benchmark_action_cap import FIXTURE, candidate_ranks, summarize


def test_frozen_cap_positions():
    with gzip.open(FIXTURE, "rt") as f:
        positions = list(map(json.loads, f))
    assert len({p["id"] for p in positions}) == len(positions) == 120
    assert len({p["ours"] for p in positions}) == 30
    for p in positions:
        assert len(p["schedule"]) == 4
        assert len(p["states"]) == len(p["seen"])
        assert set(p["schedule"]) == set(range(len(p["states"])))


def test_cap_summary_counts_candidates_separately_from_visits():
    pos = dict(id="example", ours="01", opp="02", turn=3)
    arms = [((str(i), "pass"), 0) for i in range(1, 33)]
    arms[7] = (("A", "B"), 100)
    arms[16] = (("C", "D"), 75)
    arms[24] = (("E", "F"), 74)
    row = summarize(pos, arms, [[100] + [0] * 15 + [75]])
    assert row["leader_rank"] == 8
    assert row["candidate_ranks"] == "8 17"
    assert row["candidates_past_16"] == 1
    assert row["best_visits_past_16"] == 75
    assert row["candidates_past_24"] == 0
    assert row["opp_samples_past_16"] == 1
    assert candidate_ranks([101, 75, 76]) == [1, 3]
    assert candidate_ranks([0]) == []


def test_open_root_is_opt_in_and_keeps_neural_order():
    native = pytest.importorskip("fp_neural")
    import numpy as np

    with gzip.open(FIXTURE, "rt") as f:
        pos = json.loads(next(f))

    def predict(*args):
        return np.zeros(len(args[-1]) + len(args[-2]) // 5, dtype=np.float32)

    def run(**opts):
        return native.search(
            pos["states"],
            predict,
            milliseconds=0,
            iterations=512,
            batch_size=64,
            max_actions=32,
            seen=pos["seen"],
            schedule=pos["schedule"],
            our_widening=0.3,
            opp_widening=0.3,
            **opts,
        )

    normal = run()
    opened = run(benchmark_open_root=True)
    assert normal["root_actions_visited"][0] <= 7
    assert "opponent_rank_visits" not in normal
    assert opened["root_actions_visited"] == [32]
    assert [a[0] for a in normal["worlds"][0][1]] == [
        a[0] for a in opened["worlds"][0][1]
    ]
    assert [sum(v) for v in opened["opponent_rank_visits"]] == opened["sample_visits"]
    assert all(not any(v[32:]) for v in opened["opponent_rank_visits"])
