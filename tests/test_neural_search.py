"""Optional integration tests with the Mega extension and real Foul Play states."""

import os
from pathlib import Path
import subprocess

import pytest

from config import FoulPlayConfig
from fp.search import main
from fp.search.helpers import format_decision
from fp.search.poke_engine_helpers import battle_to_poke_engine_state
from tests.test_open_team_sheets import loaded_battle, PokemonSpread, EVS, SmogonSets


ROOT = Path(__file__).resolve().parents[1]
OPENING = (ROOT / "neural/opening.state").read_text().strip()


@pytest.fixture
def native():
    return pytest.importorskip("fp_neural")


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
    assert sum(w[0] for w in report["worlds"]) == 512
    for n, ours, theirs in report["worlds"]:
        assert n == 256
        for arms in (ours, theirs):
            assert sum(v for _, _, v in arms) == n
            assert all(0 <= score <= v for _, score, v in arms)
    single = native.search([OPENING], evaluate, milliseconds=0, iterations=1)
    _, ours, theirs = single["worlds"][0]
    assert sum(score for _, score, _ in ours) == 0.75
    assert sum(score for _, score, _ in theirs) == 0.25


def test_invalid_predictions_and_budgets(native):
    import numpy as np

    with pytest.raises(ValueError, match="budget"):
        native.search([OPENING], None, milliseconds=0)
    with pytest.raises(ValueError, match="finite"):
        native.search(
            [OPENING], lambda *args: np.array([np.nan], dtype=np.float32), iterations=1
        )


def test_four_samples_use_foul_play_selection_and_legal_moves(native, monkeypatch):
    pytest.importorskip("vgc_engine")
    pytest.importorskip("vgc_trainer")
    torch = pytest.importorskip("torch")
    from fp.search import neural

    path = ROOT.parent / "openVGCengine/models/ckpt_75000.pt"
    if not path.exists():
        pytest.skip("release checkpoint not installed")
    monkeypatch.setattr(FoulPlayConfig, "neural_checkpoint", str(path))
    monkeypatch.setattr(FoulPlayConfig, "neural_threads", 2)
    monkeypatch.setattr(FoulPlayConfig, "pokemon_format", "gen9championsvgc2026regmc")
    monkeypatch.setattr(FoulPlayConfig, "parallelism", 2, raising=False)
    monkeypatch.setattr(FoulPlayConfig, "search_time_ms", 250, raising=False)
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
    before = battle_to_poke_engine_state(battle).to_string()
    select = main.select_move_from_mcts_results
    captured = []

    def record(results):
        captured.extend(results)
        return select(results)

    monkeypatch.setattr(main, "select_move_from_mcts_results", record)
    original_threads = torch.get_num_threads()
    try:
        choice = main.find_best_move(battle)
        assert neural.configured_model() is neural.configured_model()
    finally:
        neural.load_model.cache_clear()
        torch.set_num_threads(original_threads)
    assert len(captured) == 4
    assert [w for _, w, _ in captured] == [0.25] * 4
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


@pytest.mark.parametrize("precision", ["fp32", "bf16"])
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


def test_cached_leaf_rescores_legal_pairs_on_revisit(native):
    pytest.importorskip("vgc_trainer")
    pytest.importorskip("vgc_engine")
    torch = pytest.importorskip("torch")
    import numpy as np
    from fp.search.neural_model import Evaluator, InferenceCache

    path = ROOT.parent / "openVGCengine/models/ckpt_75000.pt"
    if not path.exists():
        pytest.skip("release checkpoint not installed")
    batches = []

    def record(*args):
        batches.append(args)
        return np.zeros(len(args[-1]) + len(args[-2]) // 5, dtype=np.float32)

    native.search([OPENING, OPENING], record, milliseconds=0, iterations=2)
    field, ids, features, history, empty, players = batches[0]
    assert len(players) == 2 and not len(empty)
    original_threads = torch.get_num_threads()
    try:
        model = Evaluator(path, threads=2)
        cache = InferenceCache(model)
        values = cache(*batches[0])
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
    finally:
        torch.set_num_threads(original_threads)
