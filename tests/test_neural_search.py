"""Optional integration tests with the Mega extension and real Foul Play states."""

import argparse
import asyncio
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from copy import deepcopy
import os
from pathlib import Path
import subprocess

import pytest

from config import FoulPlayConfig, NeuralSearchOptions, add_neural_options
from fp.search import main
from fp.search.executor import get_neural_executor, shutdown_search_executor
from fp.search.helpers import format_decision
from fp.search.poke_engine_helpers import battle_to_poke_engine_state
from tests.test_open_team_sheets import loaded_battle, PokemonSpread, EVS, SmogonSets


ROOT = Path(__file__).resolve().parents[1]
OPENING = (ROOT / "neural/opening.state").read_text().strip()


@pytest.fixture
def native():
    return pytest.importorskip("fp_neural")


def test_neural_extensions_reject_stale_ability_ids(native, monkeypatch):
    ve = pytest.importorskip("vgc_engine")
    from fp.search.neural import check_neural_extensions

    monkeypatch.setattr(native, "OBS_VERSION", ve.OBS_VERSION)
    monkeypatch.setattr(native, "ABILITY_VOCAB", 319, raising=False)
    for size in (319, 320):
        monkeypatch.setattr(ve, "ABILITY_VOCAB", size)
        with pytest.raises(RuntimeError, match="make neural"):
            check_neural_extensions()


def test_reject_checkpoint_without_special_order(tmp_path, monkeypatch):
    ve = pytest.importorskip("vgc_engine")
    pytest.importorskip("vgc_trainer")
    torch = pytest.importorskip("torch")
    from fp.search.neural_model import Evaluator

    monkeypatch.setattr(ve, "ABILITY_VOCAB", 320)
    path = tmp_path / "legacy.pt"
    torch.save(
        {
            "meta": {"obs_version": ve.OBS_VERSION},
            "model": {"ability.weight": torch.zeros(319, 1)},
        },
        path,
    )
    with pytest.raises(ValueError, match="ckpt_87000"):
        Evaluator(path, threads=torch.get_num_threads())


def test_neural_options_for_live_and_offline_search():
    for live in (False, True):
        parser = argparse.ArgumentParser()
        add_neural_options(parser, live=live)
        args = [
            "--neural-checkpoint",
            "weights.pt",
            "--neural-device",
            "mps",
            "--neural-precision",
            "fp16",
            "--neural-batch-size",
        ]
        assert parser.parse_args([*args, "auto"]).neural_batch_size == "auto"
        assert parser.parse_args([*args, "64"]).neural_batch_size == 64
        assert parser.parse_args([*args, "512"]).neural_batch_size == 512
        assert parser.parse_args([*args, "1"]).neural_batch_size == 1
        for invalid in ("0", "513", "bad"):
            with pytest.raises(SystemExit):
                parser.parse_args([*args, invalid])
        base = [*args, "256"]
        assert NeuralSearchOptions.from_args(
            parser.parse_args(base)
        ) == NeuralSearchOptions(0.30, 0.25, 16, 1, 16384)
        ranking = NeuralSearchOptions.from_args(
            parser.parse_args(
                [
                    *base,
                    "--neural-root-opp-human-weight",
                    "0.1",
                    "--neural-human-checkpoint",
                    "human.pt",
                    "--neural-root-opp-mix",
                ]
            )
        )
        assert ranking.root_opp_human_weight == 0.1
        assert ranking.human_checkpoint == "human.pt"
        assert ranking.root_opp_mix == (0.15, 0.05, 0.1)
        custom = [
            *base,
            "--neural-our-widening",
            "0.40",
            "--neural-opp-widening",
            "0.35",
            "--neural-max-actions",
            "8",
            "--neural-virtual-loss",
            "0.2",
            "--neural-cache-size",
            "2048",
        ]
        assert NeuralSearchOptions.from_args(
            parser.parse_args(custom)
        ) == NeuralSearchOptions(0.40, 0.35, 8, 0.2, 2048)
        root = [
            *custom,
            "--neural-root-our-widening",
            "0",
            "--neural-root-opp-widening",
            "0.5",
            "--neural-root-max-actions",
            "64",
        ]
        assert NeuralSearchOptions.from_args(
            parser.parse_args(root)
        ) == NeuralSearchOptions(0.40, 0.35, 8, 0.2, 2048, 0.0, 0.5, 64)
        assert (
            NeuralSearchOptions.from_args(parser.parse_args(root)).root_opp_exploration
            == 0.0
        )
        mix = [*root, "--neural-root-opp-mix"]
        assert NeuralSearchOptions.from_args(parser.parse_args(mix)).root_opp_mix == (
            0.15,
            0.05,
            0.10,
        )
        custom_mix = parser.parse_args([*mix, "0.25,0.05,0.08"])
        assert NeuralSearchOptions.from_args(custom_mix).root_opp_mix == (
            0.25,
            0.05,
            0.08,
        )
        with pytest.raises(SystemExit):
            parser.parse_args([*mix, "--neural-root-opp-exploration", "0.1"])
        assert (
            NeuralSearchOptions.from_args(
                parser.parse_args([*root, "--neural-root-opp-exploration", "0.1"])
            ).root_opp_exploration
            == 0.1
        )
        floors = NeuralSearchOptions.from_args(
            parser.parse_args(
                [*root, "--neural-min-actions", "3", "--neural-root-min-actions", "1"]
            )
        )
        assert (floors.min_actions, floors.root_min_actions) == (3, 1)
        assert (floors.min_visits, floors.visit_divisor, floors.crit_delay) == (
            0,
            32,
            None,
        )
        for delay in (0, 8):
            flags = [
                *root,
                "--neural-min-visits",
                "16",
                "--neural-visit-divisor",
                "24",
                "--neural-crit-delay",
                str(delay),
            ]
            settings = NeuralSearchOptions.from_args(parser.parse_args(flags))
            assert (
                settings.min_visits,
                settings.visit_divisor,
                settings.crit_delay,
            ) == (16, 24, delay)
        for option, bad in [
            ("min-visits", "-1"),
            ("min-visits", "1.5"),
            ("visit-divisor", "0"),
            ("visit-divisor", str(2**32)),
            ("crit-delay", "-1"),
            ("crit-delay", "1.5"),
            ("our-widening", "nan"),
            ("opp-widening", "1.1"),
            ("our-widening", "-0.1"),
            ("max-actions", "0"),
            ("max-actions", "65"),
            ("min-actions", "0"),
            ("min-actions", "65"),
            ("root-min-actions", "0"),
            ("root-min-actions", "65"),
            ("root-our-widening", "nan"),
            ("root-opp-widening", "1.1"),
            ("root-opp-human-weight", "-0.1"),
            ("root-opp-human-weight", "1.1"),
            ("root-opp-human-weight", "nan"),
            ("root-opp-exploration", "-0.1"),
            ("root-opp-exploration", "1.1"),
            ("root-opp-exploration", "nan"),
            ("root-opp-mix", "0.1,0.2"),
            ("root-opp-mix", "0.1,-0.1,0.2"),
            ("root-opp-mix", "0.8,0.3,0.2"),
            ("root-opp-mix", "nan,0,0.1"),
            ("root-opp-mix", "0.2,0,0"),
            ("root-opp-mix", "0.2,0,inf"),
            ("root-max-actions", "0"),
            ("root-max-actions", "65"),
            ("virtual-loss", "-0.01"),
            ("virtual-loss", "255.01"),
            ("virtual-loss", "nan"),
            ("virtual-loss", "inf"),
            ("cache-size", "0"),
        ]:
            with pytest.raises(SystemExit):
                parser.parse_args([*base, "--neural-" + option, bad])
        sweep = ["--vl-sweep", "0", "0.01", "0.2"]
        if not live:
            assert parser.parse_args([*base, *sweep]).vl_sweep == [0, 0.01, 0.2]
            with pytest.raises(SystemExit):
                parser.parse_args([*custom, *sweep])
            with pytest.raises(SystemExit):
                parser.parse_args([*base, "--vl-sweep", "nan"])
        if live:
            with pytest.raises(SystemExit):
                parser.parse_args([*base, *sweep])
            assert parser.parse_args([]).neural_samples == 4
            assert parser.parse_args([]).neural_samples_per_bring is None
            with pytest.raises(SystemExit):
                parser.parse_args(["--neural-samples", "0"])
            with pytest.raises(SystemExit):
                parser.parse_args(
                    ["--neural-samples", "4", "--neural-samples-per-bring", "2"]
                )
            with pytest.raises(SystemExit):
                parser.parse_args(["--neural-samples-per-bring", "0"])


def test_human_ranking_only_blends_opponent_root_rows(monkeypatch):
    pytest.importorskip("vgc_engine")
    pytest.importorskip("vgc_trainer")
    pytest.importorskip("torch")
    import numpy as np
    from fp.search import neural_model

    # One public row, then two teams with different numbers of legal replies.
    obs = [np.arange(6) for _ in range(4)]
    actions = np.zeros((7, 5), dtype=np.int32)
    actions[:, 0] = [0, 0, 1, 1, 2, 2, 2]
    players = np.array([0, 1, 1], dtype=np.uint8)
    scores = np.array([0.5, -0.2, 0.7, 0.4, 0.6, 0.5, 0.5, 0.6, 0.3, 0.1])
    calls = []

    def human(*args):
        calls.append(args)
        return np.array([-1, 1, 0.1, 0.9, 0, 0, 1])

    def make_cache(model, capacity):
        assert model is human and capacity == 2
        return human

    monkeypatch.setattr(neural_model, "InferenceCache", make_cache)
    predict = neural_model.with_human_ranking(lambda *_: scores.copy(), human, 0.1)
    result = predict(*obs, actions.ravel(), players)
    np.testing.assert_array_equal(result[:5], scores[:5])
    np.testing.assert_allclose(result[5:], [0.46, 0.54, 0.54, 0.27, 0.19])
    np.testing.assert_array_equal(predict(*obs, actions.ravel(), players), scores)
    assert len(calls) == 1
    for x in calls[0][:4]:
        np.testing.assert_array_equal(x, [2, 3, 4, 5])
    np.testing.assert_array_equal(calls[0][-1], [1, 1])
    np.testing.assert_array_equal(calls[0][-2].reshape(-1, 5)[:, 0], [0, 0, 1, 1, 1])
    # A forced opponent reply leaves just the public row in the root batch.
    predict = neural_model.with_human_ranking(lambda *_: scores.copy(), human, 1.0)
    predict(*obs, actions[:2].ravel(), players[:1])
    predict(*obs, actions.ravel(), players)
    assert len(calls) == 1


def test_zero_human_weight_skips_loading_and_inference(native, monkeypatch):
    pytest.importorskip("vgc_engine")
    pytest.importorskip("vgc_trainer")
    pytest.importorskip("torch")
    import numpy as np
    from fp.search import neural, neural_model

    def init(self, checkpoint, *args, options):
        assert checkpoint == "main.pt"
        self.search_options = options
        self.device = "cpu"

    def unexpected(*args):
        pytest.fail("disabled human ranking must bypass the reply model")

    def predict(self, *args):
        return np.zeros(len(args[-1]) + len(args[-2]) // 5, dtype=np.float32)

    monkeypatch.setattr(neural_model.Evaluator, "__init__", init)
    monkeypatch.setattr(neural_model.Evaluator, "load_human_model", unexpected)
    monkeypatch.setattr(neural_model, "with_human_ranking", unexpected)
    monkeypatch.setattr(neural_model.InferenceCache, "__call__", predict)
    try:
        model = neural.load_model(
            "main.pt",
            "fp32",
            1,
            options=NeuralSearchOptions(human_checkpoint="missing.pt"),
        )
        result = neural.search([OPENING], model, milliseconds=0, iterations=4)
        assert result["root_opp_human_weight"] == 0
        assert result["simulations"] == 4
    finally:
        neural.load_model.cache_clear()


def test_tuning_prefers_smaller_batches_when_throughput_is_close(monkeypatch):
    from fp.search import neural

    def measure(states, model, *, batch_size, milliseconds, **kwargs):
        if not milliseconds:
            return None  # Untimed warmup.
        visits = {1: 101, 8: 99, 16: 100}.get(batch_size, 50)
        return {"simulations": visits, "elapsed_ms": 400}

    monkeypatch.setattr(neural, "search", measure)
    assert neural.tune_batch_size(None, live=False)[0] == 1
    size, rates = neural.tune_batch_size(None, live=True)
    assert size == 8
    assert min(rates) == 4 and rates[16] == 250
    _, rates = neural.tune_batch_size(argparse.Namespace(device="mps"), live=True)
    assert {128, 256, 512}.issubset(rates)


def test_mps_selection(monkeypatch):
    torch = pytest.importorskip("torch")
    pytest.importorskip("vgc_trainer")
    pytest.importorskip("vgc_engine")
    from fp.search.neural_model import resolve_device

    monkeypatch.setattr(torch.backends.mps, "is_available", lambda: False)
    assert resolve_device("auto", "fp32") == "cpu"
    with pytest.raises(RuntimeError, match="MPS is unavailable"):
        resolve_device("mps", "fp16")
    monkeypatch.setattr(torch.backends.mps, "is_available", lambda: True)
    assert resolve_device("auto", "fp16") == "mps"
    assert resolve_device("cpu", "fp32") == "cpu"


def test_original_mcts_stays_available(monkeypatch):
    monkeypatch.setattr(FoulPlayConfig, "neural_checkpoint", None)
    state = main.PokeEngineState.from_string(OPENING)
    result = main.get_result_from_mcts(state.to_string(), 5, 0)
    assert result.total_visits > 0


def test_value_credit_and_policy_only_resumption(native):
    import numpy as np

    perspectives = set()

    def evaluate(field, ids, features, history, actions, players):
        perspectives.update(players.tolist())
        # Opponent rows are only for ranking. A leaf prediction of +0.5
        # backs up 0.75 for side one and 0.25 for side two.
        return np.r_[
            np.where(players == 0, 0.5, -1.0), np.ones(len(actions) // 5)
        ].astype(np.float32)

    report = native.search(
        [OPENING, OPENING], evaluate, milliseconds=0, iterations=512, seed=42
    )
    assert perspectives == {0, 1}
    assert sum(report["depth_counts"]) == report["simulations"] == 512
    assert report["max_depth"] >= 2
    assert report["sample_visits"] == [256, 256]
    assert len(report["worlds"]) == 1
    for n, ours, theirs in report["worlds"]:
        assert n == 512
        for arms in (ours, theirs):
            assert sum(v for _, _, v in arms) == n
            assert all(0 <= score <= v for _, score, v in arms)
    single = native.search([OPENING], evaluate, milliseconds=0, iterations=1)
    _, ours, theirs = single["worlds"][0]
    assert sum(score for _, score, _ in ours) == 0.75
    assert sum(score for _, score, _ in theirs) == 0.25


def test_neural_root_order_and_widening(native):
    import numpy as np

    def run(reverse, iterations, teams=1):
        calls = []

        def predict(field, ids, features, history, actions, players):
            calls.append(players.tolist())
            scores = np.arange(1, len(actions) // 5 + 1, dtype=np.float32)
            if reverse:
                scores = scores[::-1]
            # A root value would incorrectly back up a full win.
            values = np.full(len(players), float(len(calls) == 1), dtype=np.float32)
            return np.concatenate([values, scores])

        result = native.search(
            [OPENING] * teams,
            predict,
            milliseconds=0,
            iterations=iterations,
            batch_size=8,
            seed=1,
        )
        assert calls[0] == [0] + [1] * teams
        assert result["simulations"] == iterations
        _, ours, theirs = result["worlds"][0]
        assert sum(score for _, score, _ in ours) == iterations * 0.5
        return ours, theirs

    ascending = run(False, 1)
    descending = run(True, 1)
    for first, second in zip(ascending, descending):
        assert first[0][0] == second[-1][0]
        assert first[-1][0] == second[0][0]
        assert first[0][2] == second[0][2] == 1
    for side in run(False, 64):
        assert sum(n > 0 for _, _, n in side) > 1
        assert len(side) > 8
        assert all(n == 0 for _, _, n in side[8:])
    shared, _ = run(False, 4, teams=4)
    assert shared[0][0] == ascending[0][0][0]
    assert all(n == 0 for _, _, n in shared[2:])


def test_configurable_widening_and_virtual_loss(native):
    import numpy as np

    def predict(*args):
        return np.zeros(len(args[-1]) + len(args[-2]) // 5, dtype=np.float32)

    def run(**options):
        result = native.search(
            [OPENING],
            predict,
            milliseconds=0,
            iterations=512,
            batch_size=128,
            seed=42,
            **options,
        )
        visits, ours, theirs = result["worlds"][0]
        for side in (ours, theirs):
            assert sum(n for _, _, n in side) == visits == 512
        counts = (sum(n > 0 for _, _, n in ours), sum(n > 0 for _, _, n in theirs))
        assert result["root_actions_visited"] == [counts[0]]
        cap = options.get("root_max_actions", options.get("max_actions", 16))
        assert len(result["root_finishes"]) == min(cap, len(ours))
        return counts, (result["worlds"], result["depth_counts"])

    counts, default = run()
    assert default == run(min_visits=0, crit_delay=None)[1]
    assert default == run(crit_delay=512)[1]
    assert default == run(root_opp_exploration=0)[1]
    assert default == run(root_opp_mix=(0, 0, 0.1))[1]
    mix = (0.15, 0.05, 0.10)
    mixed = run(root_opp_mix=mix)[1]
    assert mixed != default
    assert mixed == run(root_opp_mix=mix)[1]
    # With no choice at the root, the mix must leave deeper walks and RNG alone.
    assert run(root_max_actions=1, root_opp_mix=mix) == run(root_max_actions=1)
    assert run(root_max_actions=1, root_opp_exploration=1) == run(root_max_actions=1)
    assert 1 < counts[0] <= 7 and 1 < counts[1] <= 5
    assert (
        default
        == run(our_widening=0.30, opp_widening=0.25, max_actions=16, virtual_loss=1)[1]
    )
    assert run(our_widening=1, opp_widening=0, max_actions=6, virtual_loss=2)[0] == (
        6,
        1,
    )
    assert run(our_widening=0, opp_widening=1, max_actions=4, virtual_loss=3)[0] == (
        1,
        4,
    )
    assert run(max_actions=1, virtual_loss=0)[0] == (1, 1)
    assert (
        default
        == run(root_our_widening=0.30, root_opp_widening=0.25, root_max_actions=16)[1]
    )
    assert run(max_actions=1, root_max_actions=6, root_opp_widening=0)[0] == (6, 1)
    assert run(root_max_actions=3, root_our_widening=0)[0] == (1, 3)
    assert run(min_actions=1, root_min_actions=1)[1] == default
    fixed = dict(our_widening=0, opp_widening=0, min_actions=3)
    assert run(**fixed)[0] == (3, 3)
    assert run(**fixed, root_max_actions=2)[0] == (2, 2)
    assert run(**fixed, root_min_actions=4)[0] == (4, 4)
    wider_children = run(**fixed, root_min_actions=1)
    assert wider_children[0] == (1, 1)
    assert wider_children[1][1] != run(our_widening=0, opp_widening=0)[1][1]
    # A fixed root must still allow deeper nodes to use their own settings.
    narrow = run(root_max_actions=1, max_actions=1)
    wide = run(root_max_actions=1, max_actions=16)
    assert narrow[0] == wide[0] == (1, 1)
    assert narrow[1][1] != wide[1][1]
    fractional = run(virtual_loss=0.2)[1]
    assert fractional != run(virtual_loss=0)[1]
    assert fractional != default
    assert fractional == run(virtual_loss=0.2)[1]
    assert run(max_actions=1, virtual_loss=255)[0] == (1, 1)
    for invalid in (
        dict(visit_divisor=0),
        dict(our_widening=float("nan")),
        dict(opp_widening=1.1),
        dict(max_actions=0),
        dict(min_actions=0),
        dict(min_actions=65),
        dict(root_min_actions=0),
        dict(root_min_actions=65),
        dict(root_our_widening=float("nan")),
        dict(root_opp_widening=-0.1),
        dict(root_opp_exploration=-0.1),
        dict(root_opp_exploration=1.01),
        dict(root_opp_exploration=float("nan")),
        dict(root_opp_mix=mix, root_opp_exploration=0.1),
        dict(root_opp_mix=(-0.1, 0.2, 0.1)),
        dict(root_opp_mix=(0.2, 0.9, 0.1)),
        dict(root_opp_mix=(0.2, float("nan"), 0.1)),
        dict(root_opp_mix=(0.2, 0, float("inf"))),
        dict(root_opp_mix=(0.2, 0, 0)),
        dict(root_max_actions=0),
        dict(root_max_actions=65),
        dict(virtual_loss=-0.01),
        dict(virtual_loss=255.000001),
        dict(virtual_loss=float("nan")),
        dict(virtual_loss=float("inf")),
    ):
        with pytest.raises(ValueError):
            run(**invalid)


@pytest.mark.parametrize(
    ("fraction", "expected"),
    [(0, [400]), (0.1, [9, 9, 11, 371]), (1, [100] * 4)],
)
def test_root_opponent_quota_counts_inflight_visits_per_sample(
    native, fraction, expected
):
    import numpy as np

    def predict(*args):
        return np.zeros(len(args[-1]) + len(args[-2]) // 5, dtype=np.float32)

    # With no virtual loss and a single batch, all UCB ties favor rank 1.
    # At 10%, the teams split 30 and 10 quota visits over four replies.
    # Their second replies get 8 + 3, whereas a global quota would give 10.
    result = native.search(
        [OPENING, OPENING],
        predict,
        schedule=[0, 0, 0, 1],
        iterations=400,
        milliseconds=0,
        batch_size=512,
        virtual_loss=0,
        root_min_actions=4,
        root_max_actions=4,
        root_opp_exploration=fraction,
    )
    visits, ours, theirs = result["worlds"][0]
    assert visits == 400
    assert result["sample_visits"] == [300, 100]
    assert sum(a[2] > 0 for a in ours) == 1
    assert sorted(a[2] for a in theirs if a[2]) == expected


def test_root_opponent_mix_respects_widening_and_pending_floor(native):
    import numpy as np

    def predict(*args):
        return np.zeros(len(args[-1]) + len(args[-2]) // 5, dtype=np.float32)

    # In one batch without virtual loss our UCB ties always favor rank 1.
    # Uniform opponent sampling must still fill the floor on every eligible arm.
    result = native.search(
        [OPENING],
        predict,
        iterations=512,
        milliseconds=0,
        batch_size=512,
        virtual_loss=0,
        root_min_actions=4,
        root_max_actions=4,
        min_visits=128,
        visit_divisor=1,
        root_opp_mix=(0, 1, 0.10),
    )
    _, ours, theirs = result["worlds"][0]
    # The target reaches 127 on walk 509, leaving four final selections.
    assert sorted(n for _, _, n in ours if n) == [127, 127, 127, 131]
    assert sum(n > 0 for _, _, n in theirs) == 4
    assert min(n for _, _, n in theirs if n) >= 127


def test_adaptive_floor_counts_pending_selections_on_both_sides(native):
    import numpy as np

    def predict(*args):
        return np.zeros(len(args[-1]) + len(args[-2]) // 5, dtype=np.float32)

    # One batch, no virtual loss. UCB alone always selects the first arm.
    def run(divisor):
        r = native.search(
            [OPENING],
            predict,
            iterations=400,
            milliseconds=0,
            batch_size=512,
            virtual_loss=0,
            root_min_actions=4,
            root_max_actions=4,
            min_visits=16,
            visit_divisor=divisor,
        )
        return [sorted(n for _, _, n in side if n) for side in r["worlds"][0][1:]]

    assert run(32) == [[3, 3, 3, 391]] * 2
    assert run(1) == [[16, 16, 16, 352]] * 2


def test_crit_delay_counts_joint_selections_per_team(native):
    import numpy as np

    def predict(*args):
        return np.zeros(len(args[-1]) + len(args[-2]) // 5, dtype=np.float32)

    def run(iterations, delay):
        return native.search(
            [OPENING, OPENING],
            predict,
            iterations=iterations,
            milliseconds=0,
            batch_size=512,
            root_max_actions=1,
            crit_delay=delay,
        )

    assert run(16, 8)["crit_rebuilds"] == 0
    assert run(17, 8)["crit_rebuilds"] == 1
    assert run(18, 8)["crit_rebuilds"] == 2
    for delay in (0, None):
        assert run(18, delay)["crit_rebuilds"] == 0


def test_diagnostics_match_exact_leaf_inputs_and_leave_search_unchanged(native):
    import numpy as np

    leaves = set()
    requests = duplicates = 0

    def predict(field, ids, features, history, actions, players):
        nonlocal requests, duplicates
        n = len(players)
        arrays = [a.reshape(n, -1) for a in (field, ids, features, history)]
        rank = set(actions.reshape(-1, 5)[:, 0])
        batch = set()
        for i, player in enumerate(players):
            if i in rank:
                continue
            requests += 1
            key = (player, *(a[i].tobytes() for a in arrays))
            duplicates += key in batch
            batch.add(key)
        leaves.update(batch)
        return np.zeros(n + len(actions) // 5, dtype=np.float32)

    options = dict(milliseconds=0, iterations=512, batch_size=128, virtual_loss=0.01)
    r = native.search([OPENING], predict, diagnostics=True, **options)
    assert r["leaf_requests"] == requests > 0
    assert r["unique_leaves"] == len(leaves)
    assert r["same_batch_duplicates"] == duplicates > 0
    assert r["same_batch_duplicate_pct"] == pytest.approx(100 * duplicates / requests)
    assert r["unique_leaf_pct"] == pytest.approx(100 * len(leaves) / requests)
    counts = r["unique_leaves_by_depth"]
    assert len(counts) == 7 and sum(counts) >= len(leaves)
    assert all(u <= n for u, n in zip(counts, r["depth_counts"]))
    assert (
        requests + sum(wins + losses for wins, losses, _ in r["root_finishes"]) == 512
    )

    baseline = native.search([OPENING], predict, **options)
    assert "unique_leaves" not in baseline
    for key in ("worlds", "depth_counts", "root_finishes", "rows", "batches"):
        assert r[key] == baseline[key]


def test_root_uses_private_opponent_rankings(native):
    import numpy as np

    def predict(field, ids, features, history, actions, players):
        rows = actions.reshape(-1, 5)[:, 0]
        scores = np.zeros(len(players) + len(rows), dtype=np.float32)
        if len(rows):
            assert players.tolist() == [0, 1, 1]
            # The two samples have identical legal moves but opposite preferences.
            for row, index in ((0, 0), (1, 0), (2, -1)):
                scores[len(players) + np.flatnonzero(rows == row)[index]] = 1
        return scores

    result = native.search(
        [OPENING] * 2, predict, milliseconds=0, iterations=2, diagnostics=True
    )
    assert result["root_pairs_visited"] == 2
    assert result["root_entropy_bits"] == 0
    assert result["opponent_root_entropy_bits"] == 1
    visits, ours, theirs = result["worlds"][0]
    assert visits == ours[0][2] == 2
    assert [n for _, _, n in theirs if n] == [1, 1]


def test_shared_schedule_and_large_batches(native):
    import numpy as np

    def predict(*args):
        return np.ones(len(args[-1]) + len(args[-2]) // 5, dtype=np.float32)

    states = [OPENING] * 2

    def run(**opts):
        return native.search(states, predict, milliseconds=0, seed=7, **opts)

    for batch in (1, 512):
        result = run(batch_size=batch, iterations=1536, schedule=[0, 0, 1])
        assert result["sample_visits"] == [1024, 512]
        assert result["worlds"][0][0] == 1536
        assert result["transition_hits"] > 0
        assert result["shared_decision_reuses"] > 0
        assert sum(row[2] for row in result["worlds"][0][1]) == 1536
        assert (
            result["worlds"]
            == run(batch_size=batch, iterations=1536, schedule=[0, 0, 1])["worlds"]
        )
    default = run(iterations=100)
    assert default["sample_visits"] == [50, 50]
    assert [w[0] for w in default["worlds"]] == [100]
    for schedule in ([], [0, 2]):
        with pytest.raises(ValueError):
            run(iterations=3, schedule=schedule)


def _threaded_state_roundtrip():
    """Warm up on the main thread, then use both extensions on one fresh thread."""
    import fp_neural
    import numpy as np

    def predict(*args):
        return np.ones(len(args[-1]) + len(args[-2]) // 5, dtype=np.float32)

    def search(states):
        return fp_neural.search(
            states, predict, milliseconds=0, iterations=16, batch_size=256
        )["simulations"]

    def turn():
        states = [
            main.PokeEngineState.from_string(OPENING).to_string() for _ in range(4)
        ]
        return search(states)

    search([OPENING])
    with ThreadPoolExecutor(1) as worker:
        return [worker.submit(turn).result() for _ in range(3)]


def test_native_allocators_on_same_thread(native):
    # Run in a child so a macOS allocator regression fails just this test.
    try:
        result = (
            get_neural_executor().submit(_threaded_state_roundtrip).result(timeout=30)
        )
        assert result == [16, 16, 16]
    finally:
        shutdown_search_executor()


def test_invalid_predictions_and_budgets(native):
    import numpy as np

    with pytest.raises(ValueError, match="budget"):
        native.search([OPENING], None, milliseconds=0)
    with pytest.raises(ValueError, match="finite"):
        native.search(
            [OPENING], lambda *args: np.array([np.nan], dtype=np.float32), iterations=1
        )


@pytest.fixture
def turn_battle(monkeypatch):
    monkeypatch.setattr(FoulPlayConfig, "pokemon_format", "gen9championsvgc2026regmc")
    monkeypatch.setattr(
        SmogonSets, "get_random_spread", lambda _: PokemonSpread("bold", EVS, 1)
    )
    battle, _ = main.get_battles_for_team_preview(loaded_battle(), 1)[0]
    battle.team_preview = False
    battle.turn = 1
    for i, p in enumerate(battle.user.reserve):
        p.index = i + 3
        if i >= 2:
            p.name = "none"
            p.hp = 0
    return battle


def _turn_request(team, **options):
    return {
        **options,
        "side": {
            "pokemon": [
                {
                    "ident": f"p1: {p.name}",
                    "details": f"{p.name}, L50",
                    "active": i < 2,
                    "condition": f"{p.hp}/{p.max_hp}" if p.hp else "0 fnt",
                    "moves": [m.name for m in p.moves],
                    "ability": p.ability,
                    "item": p.item,
                    "stats": {},
                }
                for i, p in enumerate(team)
            ]
        },
    }


@pytest.mark.parametrize("index", [0, 1])
def test_hyper_beam_recharge_in_live_search(native, turn_battle, monkeypatch, index):
    import numpy as np
    from fp import run_battle
    from fp.battle import LastUsedMove, Pokemon
    from fp.search import neural

    battle = turn_battle
    battle.turn = 4
    user = battle.user
    slots = (user.slot_a, user.slot_b)
    slot = slots[index]
    slot.active = sylveon = Pokemon("sylveon", 50)
    sylveon.ability = "pixilate"
    sylveon.item = "throatspray"
    for name in ("hypervoice", "hyperbeam", "detect", "quickattack"):
        sylveon.add_move(name)
    sylveon.get_move("hyperbeam").current_pp = 4
    slot.last_used_move = LastUsedMove("sylveon", "hyperbeam", 3)
    team = [user.slot_a.active, user.slot_b.active, *user.reserve[:2]]
    menus = [
        {"moves": [{"id": m.name, "pp": m.current_pp} for m in p.moves]}
        for p in team[:2]
    ]
    normal = menus[index]
    menus[index] = {"moves": [{"move": "Recharge", "id": "recharge"}], "trapped": True}
    battle.request_json = _turn_request(team, active=menus)

    def search(copy):
        active = (copy.user.slot_a, copy.user.slot_b)[index].active
        assert active.volatile_statuses.count("mustrecharge") == 1
        assert [{"id": m.name, "pp": m.current_pp} for m in active.moves] == normal[
            "moves"
        ]
        states, masks, schedule = neural.sample_pool(copy)

        def predict(*args):
            return np.ones(len(args[-1]) + len(args[-2]) // 5, dtype=np.float32)

        result = native.search(
            states,
            predict,
            seen=masks,
            schedule=schedule,
            turn=4,
            milliseconds=0,
            iterations=32,
        )
        choices = [pair for pair, _, visits in result["worlds"][0][1] if visits]
        assert choices and all(pair[index] == "No Move" for pair in choices)
        return choices[0]

    monkeypatch.setattr(run_battle, "select_move_from_mcts_results", lambda pair: pair)
    monkeypatch.setattr(run_battle, "search_turn", search)
    commands = asyncio.run(run_battle.async_pick_move(battle))
    assert commands[index] == "move recharge 1"
    assert commands[1 - index].startswith(("move ", "switch "))
    assert slot.last_selected_move.move == "recharge"
    assert "mustrecharge" not in sylveon.volatile_statuses

    user.update_from_request_json(battle.request_json)
    menus[index] = normal
    user.update_from_request_json(battle.request_json)
    assert "mustrecharge" not in sylveon.volatile_statuses


@pytest.mark.parametrize("checkpoint", [None, "unused.pt"])
@pytest.mark.parametrize("index", [0, 1])
def test_only_replacement_skips_sampling_and_search(
    monkeypatch, turn_battle, checkpoint, index, capsys
):
    from fp import coach, run_battle
    from fp.search import neural

    battle = turn_battle
    monkeypatch.setattr(FoulPlayConfig, "neural_checkpoint", checkpoint)

    def unexpected(*args, **kwargs):
        pytest.fail("Forced turns must not sample teams or start a search")

    monkeypatch.setattr(main, "sample_unrevealed_pkmn", unexpected)
    monkeypatch.setattr(neural, "search_samples", unexpected)
    user = battle.user
    team = [user.slot_a.active, user.slot_b.active, *user.reserve[:2]]
    team[index].hp = team[2].hp = 0
    battle.force_switch = (index == 0, index == 1)
    battle.request_json = _turn_request(team, forceSwitch=list(battle.force_switch))
    commands = asyncio.run(run_battle.async_pick_move(battle))
    assert commands[index] == "switch 4"
    assert commands[1 - index] == "pass"
    asyncio.run(coach.advise(battle))
    report = capsys.readouterr().out
    assert "100.00%" in report and "switch to Rillaboom" in report


def test_only_move_respects_target_switch_and_mega_choices(turn_battle):
    from fp.search.helpers import only_turn_action

    battle = turn_battle
    user = battle.user
    user.slot_b.active.hp = 0
    menu = {"moves": [{"id": "shadowball"}, {"id": "protect", "disabled": True}]}
    battle.request_json = {"active": [menu, {}]}
    assert only_turn_action(battle) is None  # switches available
    menu["trapped"] = True
    assert only_turn_action(battle) is None  # two foe targets
    battle.opponent.slot_a.active.hp = 0
    assert only_turn_action(battle) == ("shadowball,2,b", "No Move")
    user.slot_a.active.can_mega_evo = True
    assert only_turn_action(battle) is None
    user.slot_a.active.can_mega_evo = False
    menu["moves"][1]["disabled"] = False
    assert only_turn_action(battle) is None
    battle.force_switch = (True, False)
    assert only_turn_action(battle) is None  # two reserves
    battle.force_switch = (True, True)
    assert only_turn_action(battle) is None


def test_recharge_and_single_spread_move_skip_but_partner_can_still_choose(turn_battle):
    from fp import run_battle
    from fp.search.helpers import only_turn_action

    battle = turn_battle
    user = battle.user
    team = [user.slot_a.active, user.slot_b.active, *user.reserve[:2]]
    team[2].hp = team[3].hp = 0
    menus = [{"moves": [{"id": "makeitrain"}]}, {"moves": [{"id": "recharge"}]}]
    battle.request_json = _turn_request(team, active=menus)
    assert asyncio.run(run_battle.async_pick_move(battle)) == (
        "move makeitrain",
        "move recharge 1",
    )
    menus[0]["moves"].append({"id": "protect"})
    user.update_from_request_json(battle.request_json)
    assert only_turn_action(battle) is None


def test_forced_replacement_keeps_fainted_team_members(native, turn_battle):
    from fp.search import neural

    battle = turn_battle
    battle.turn = 5
    battle.force_switch = (False, True)
    user = battle.user
    team = [user.slot_a.active, user.slot_b.active, *user.reserve[:2]]
    # The second active just fainted. One earlier KO is already on the bench.
    for i in (1, 2):
        team[i].hp = 0
    maxima = [p.max_hp for p in team]
    request = _turn_request(team, forceSwitch=list(battle.force_switch))
    user.update_from_request_json(request)
    states, masks, schedule = neural.sample_pool(battle)

    def predict(*args):
        pytest.fail("Forced root called the neural model")

    result = native.search(
        states,
        predict,
        seen=masks,
        schedule=schedule,
        turn=5,
        iterations=16,
        milliseconds=0,
        diagnostics=True,
    )
    assert result["leaf_requests"] == result["root_pairs_visited"] == 0
    assert result["unique_leaf_pct"] == result["same_batch_duplicate_pct"] == 0
    assert result["root_entropy_bits"] == result["opponent_root_entropy_bits"] == 0
    assert [p.max_hp for p in team] == maxima
    assert team[1].hp == team[2].hp == 0
    assert result["simulations"] == result["rows"] == result["batches"] == 0
    assert sum(result["depth_counts"]) == sum(result["sample_visits"]) == 0
    assert result["worlds"][0][1] == [(("No Move", "switch rillaboom"), 0.0, 0)]


def test_pool_preserves_draw_weights_and_known_reserves(turn_battle):
    from fp.search import neural

    for n, expected in enumerate((6, 3, 1)):
        observed = deepcopy(turn_battle)
        if n >= 1:
            observed.opponent.reserve[0].revealed = True
        if n == 2:
            observed.opponent.reserve[1].hp = 0
        states, masks, schedule = neural.sample_pool(observed)
        assert len(schedule) == 4
        assert len(states) == len(masks) == min(4, expected)
        assert max(Counter(schedule).values()) - min(Counter(schedule).values()) <= 1
        states, masks, schedule = neural.sample_pool(observed, 3)
        assert len(states) == len(masks) == expected
        assert Counter(schedule) == {i: 3 for i in range(expected)}
    observed.opponent.reserve[2].revealed = True
    with pytest.raises(ValueError, match="no compatible"):
        neural.sample_pool(observed, 3)


def test_neural_worker_death_propagates_without_standard_mcts(monkeypatch, turn_battle):
    monkeypatch.setattr(FoulPlayConfig, "neural_checkpoint", "unreachable.pt")
    monkeypatch.setattr(FoulPlayConfig, "neural_device", "mps")
    monkeypatch.setattr(FoulPlayConfig, "search_time_ms", 50, raising=False)
    monkeypatch.setattr(
        main, "get_search_executor", lambda _: pytest.fail("Unexpected standard MCTS")
    )
    try:
        # Simulate a native process exit without causing an actual memory fault.
        with pytest.raises(BrokenProcessPool):
            get_neural_executor().submit(os._exit, 11).result(timeout=20)
        with pytest.raises(BrokenProcessPool):
            main.find_best_move(turn_battle)
        assert FoulPlayConfig.neural_checkpoint == "unreachable.pt"
    finally:
        shutdown_search_executor()


@pytest.mark.parametrize("device", ["cpu", "auto"])
def test_shared_pool_uses_foul_play_selection_and_legal_moves(
    native, monkeypatch, turn_battle, device
):
    pytest.importorskip("vgc_engine")
    pytest.importorskip("vgc_trainer")
    torch = pytest.importorskip("torch")
    from fp.search import neural

    path = ROOT.parent / "openVGCengine/models/ckpt_87000.pt"
    if not path.exists():
        pytest.skip("release checkpoint not installed")
    monkeypatch.setattr(FoulPlayConfig, "neural_checkpoint", str(path))
    monkeypatch.setattr(FoulPlayConfig, "neural_device", device)
    monkeypatch.setattr(FoulPlayConfig, "neural_threads", 2)
    monkeypatch.setattr(FoulPlayConfig, "neural_batch_size", 8)
    settings = NeuralSearchOptions(
        0.35,
        0.30,
        8,
        2,
        256,
        root_opp_exploration=0.10 if device == "cpu" else 0.0,
        root_opp_mix=(0.15, 0.05, 0.10) if device == "auto" else None,
    )
    monkeypatch.setattr(FoulPlayConfig, "neural_search_options", settings)
    monkeypatch.setattr(FoulPlayConfig, "parallelism", 2, raising=False)
    monkeypatch.setattr(FoulPlayConfig, "search_time_ms", 250, raising=False)
    battle = turn_battle
    before = battle_to_poke_engine_state(battle).to_string()
    select = main.select_move_from_mcts_results
    captured = []

    def record(results):
        captured.extend(results)
        return select(results)

    monkeypatch.setattr(main, "select_move_from_mcts_results", record)
    original_threads = torch.get_num_threads()
    try:
        neural.load_model.cache_clear()
        neural.warmup_live_search()
        if device == "cpu":
            choice = main.find_best_move(battle)
            assert neural.configured_model() is neural.configured_model()
            assert neural.configured_model().batch_size == 8
            assert neural.configured_model().search_options == settings
        else:
            # Exercise the same dispatch as run.py, including result pickling.
            with ThreadPoolExecutor(1) as dispatch:
                choice = dispatch.submit(main.find_best_move, battle).result(timeout=30)
            assert neural.load_model.cache_info().currsize == 0
            assert FoulPlayConfig.neural_checkpoint == str(path)
    finally:
        shutdown_search_executor()
        neural.load_model.cache_clear()
        torch.set_num_threads(original_threads)
    assert len(captured) == 1
    assert captured[0][1] == 1.0
    assert before == battle_to_poke_engine_state(battle).to_string()
    for result, _, _ in captured:
        assert result.total_visits > 0
        assert choice in {arm.move_choice for arm in result.side_one}
        for side in (result.side_one, result.side_two):
            assert sum(arm.visits for arm in side) == result.total_visits
    commands = [
        format_decision(battle, slot, action)
        for slot, action in zip((battle.user.slot_a, battle.user.slot_b), choice)
    ]
    assert all(cmd.startswith(("move ", "switch ", "pass")) for cmd in commands)
    if sim := os.environ.get("SHOWDOWN_SIM"):
        subprocess.run(
            [
                "node",
                Path(__file__).with_name("ots_reference.cjs"),
                sim,
                ", ".join(commands),
            ],
            check=True,
            timeout=20,
        )


@pytest.mark.parametrize("precision", ["fp32", "bf16", "fp16"])
def test_search_encoder_matches_full_history(precision):
    pytest.importorskip("vgc_trainer")
    ve = pytest.importorskip("vgc_engine")
    torch = pytest.importorskip("torch")
    from fp.search.neural_model import SearchEncoder

    layer = torch.nn.TransformerEncoderLayer(
        32, 4, 128, dropout=0, batch_first=True, norm_first=True
    )
    full = torch.nn.TransformerEncoder(layer, 2, enable_nested_tensor=False).eval()
    fast = SearchEncoder(full, precision).eval()
    x = torch.randn(3, 1 + ve.MON_TOKENS + ve.HISTORY_LEN, 32)
    with torch.inference_mode():
        expected = full(x.to(fast.dtype))[:, : 1 + ve.MON_TOKENS].float()
        torch.testing.assert_close(fast(x), expected)


@pytest.mark.parametrize("device,precision", [("cpu", "fp32"), ("mps", "fp16")])
def test_cached_leaf_rescores_legal_pairs_on_revisit(native, device, precision):
    pytest.importorskip("vgc_trainer")
    pytest.importorskip("vgc_engine")
    torch = pytest.importorskip("torch")
    import numpy as np
    from fp.search.neural_model import Evaluator, InferenceCache, bare

    if device == "mps" and not torch.backends.mps.is_available():
        pytest.skip("Apple MPS unavailable")

    path = ROOT.parent / "openVGCengine/models/ckpt_87000.pt"
    if not path.exists():
        pytest.skip("release checkpoint not installed")
    batches = []

    def record(*args):
        batches.append(args)
        return np.zeros(len(args[-1]) + len(args[-2]) // 5, dtype=np.float32)

    native.search([OPENING, OPENING], record, milliseconds=0, iterations=2)
    root, leaf = batches
    assert root[-1].tolist() == [0, 1, 1]
    field, ids, features, history, empty, players = leaf
    assert len(players) == 2 and not len(empty)
    original_threads = torch.get_num_threads()
    try:
        model = Evaluator(path, precision, threads=2, device=device)
        net = bare(model.policy)
        assert next(net.encoder.parameters()).device.type == device
        assert next(net.value.parameters()).dtype == torch.float32
        assert next(net.move_out.parameters()).device.type == device
        assert next(net.value.parameters()).device.type == device
        cache = InferenceCache(model)
        values = cache(*leaf)
        # Only row 1 needs a policy. Include a conditional Mega decision
        # and a switch, then revisit with a different order and mask.
        pairs = np.array(
            [[1, 0, 0, 1, 0], [1, 0, 1, 1, 0], [1, 0, 0, 18, 0], [1, 4, 0, 1, 0]],
            dtype=np.int32,
        )

        def rank(options):
            result = cache(field, ids, features, history, options, players)
            np.testing.assert_array_equal(result[:2], values)
            assert result[2:].sum() == pytest.approx(1.0)
            return result[2:]

        probs = rank(pairs)
        np.testing.assert_allclose(rank(pairs[::-1]), probs[::-1])
        np.testing.assert_array_equal(rank(pairs[:1]), [1.0])
        assert cache.hits >= 6
        # If the cache is smaller than one policy batch, chunk at row
        # boundaries and restore the original value and action order.
        tiny = InferenceCache(model, capacity=1)
        full = InferenceCache(model, capacity=16)
        np.testing.assert_allclose(
            tiny(*root), full(*root), atol=0.002 if device == "mps" else 1e-5
        )
        assert tiny.max_encoder_batch == 1
        assert tiny.evictions >= 1
        # Insert A, B, refresh A, then insert C. Only B should be evicted.
        small = InferenceCache(model, capacity=2)
        row = [a.reshape(2, -1)[0].copy() for a in leaf[:4]]

        def query(delta):
            changed = row[0].copy()
            changed[0] += delta
            return small(changed, *row[1:], empty, players[:1])

        a = query(0)
        b = query(1)
        np.testing.assert_array_equal(query(0), a)
        query(2)
        assert small.evictions == 1
        assert len(small.entries) == 2
        np.testing.assert_array_equal(query(0), a)
        assert small.encoded_states == 3
        np.testing.assert_array_equal(query(1), b)
        assert small.encoded_states == 4
        # Measure the tensors actually reaching the encoder and policy head,
        # independently of the number of in-flight Rust walks.
        batches_seen = []
        moves_seen = []
        net.encoder.register_forward_pre_hook(
            lambda _, args: batches_seen.append((args[0].device.type, len(args[0])))
        )
        net.move_out.register_forward_pre_hook(
            lambda _, args: moves_seen.append(args[0].device.type)
        )
        from fp.search.neural import search

        model.batch_size = 16
        report = search(
            [OPENING],
            model,
            milliseconds=0,
            iterations=64,
            root_max_actions=32,
            min_actions=3,
            root_min_actions=1,
            root_our_widening=0,
            root_opp_exploration=0.10,
            min_visits=16,
            visit_divisor=32,
            crit_delay=8,
            opp_widening=0.4,
        )
        assert report["simulations"] == 64
        assert report["cache_size"] == 16384
        assert report["max_actions"] == 16
        assert report["root_max_actions"] == 32
        assert report["min_actions"] == 3
        assert report["root_min_actions"] == 1
        assert report["root_our_widening"] == 0
        assert report["root_opp_widening"] == 0.4
        assert report["root_opp_exploration"] == 0.10
        assert report["min_visits"] == 16
        assert report["visit_divisor"] == 32
        assert report["crit_delay"] == 8
        assert report["crit_rebuilds"] > 0
        assert report["root_actions_visited"] == [1]
        assert set(moves_seen) == {device}
        assert {d for d, _ in batches_seen} == {device}
        assert report["encoder_batches"] == len(batches_seen)
        assert report["max_encoder_batch"] == max(n for _, n in batches_seen) > 1
        assert report["mean_encoder_batch"] > 1
    finally:
        torch.set_num_threads(original_threads)


def _interruptible_worker(stop, started):
    import fp_neural
    import numpy as np

    def evaluate(*args):
        return np.ones(len(args[-1]) + len(args[-2]) // 5, dtype=np.float32)

    def cancelled():
        if not started.closed:
            started.send(os.getpid())
            started.close()
        return stop.poll()

    result = fp_neural.search(
        [OPENING], evaluate, milliseconds=10000, cancelled=cancelled
    )
    return result["elapsed_ms"]


def test_manual_choice_frees_dedicated_worker_for_next_turn(native):
    from multiprocessing import Pipe

    reader, writer = Pipe(duplex=False)
    ready, started = Pipe(duplex=False)
    try:
        with reader, writer, ready, started:
            worker = get_neural_executor()
            future = worker.submit(_interruptible_worker, reader, started)
            assert ready.poll(10)
            pid = ready.recv()
            writer.close()
            assert future.result(timeout=3) < 3000
            assert worker.submit(os.getpid).result(timeout=3) == pid
    finally:
        shutdown_search_executor()


def test_shared_root_counts_actual_wins_separately_from_perfect_predictions(native):
    import numpy as np
    from poke_engine import State, Side, Pokemon, Move

    def perfect(*args):
        return np.ones(len(args[-1]) + len(args[-2]) // 5, dtype=np.float32)

    predicted = native.search([OPENING], perfect, iterations=1, milliseconds=0)
    assert sum(row[1] for row in predicted["worlds"][0][1]) == 1
    assert not any(
        wins or losses or turns for wins, losses, turns in predicted["root_finishes"]
    )

    opening = State.from_string(OPENING)
    # Give Arcanine attacks that can end the battle immediately, plus Protect
    # which requires another turn. Both worlds use the same root order.
    ours = opening.side_one.pokemon
    for i in (0, 2, 3):
        ours[i].hp = 0
    ours[1].moves = [
        Move(id=m) for m in ("flareblitz", "extremespeed", "protect", "snarl")
    ]
    states = []
    for hp in (1, 2):
        foe = Pokemon(id="rillaboom", hp=hp, moves=[Move(id="grassyglide")])
        states.append(
            State(
                side_one=Side(
                    pokemon=ours,
                    slot_a=opening.side_one.slot_a,
                    slot_b=opening.side_one.slot_b,
                ),
                side_two=Side(
                    pokemon=[foe] + [Pokemon(hp=0)] * 5,
                    slot_a=opening.side_two.slot_a,
                    slot_b=opening.side_two.slot_b,
                ),
            ).to_string()
        )
    r = native.search(states, perfect, milliseconds=0, iterations=4096, seed=5)
    _, arms, _ = r["worlds"][0]
    assert r["sample_visits"] == [2048, 2048]
    assert sum(v for _, _, v in arms) == 4096
    stats = {
        pair[1]: (v, *counts) for (pair, _, v), counts in zip(arms, r["root_finishes"])
    }
    visits, wins, losses, turns = stats["flareblitz,2,a"]
    assert visits == wins == turns and visits > 128 and losses == 0
    visits, wins, losses, turns = stats["protect"]
    assert 0 < wins <= visits and turns >= 2 * wins and losses == 0
