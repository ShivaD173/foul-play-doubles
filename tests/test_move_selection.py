from unittest.mock import patch

import pytest
from poke_engine import MctsResult, MctsSideResult

from fp.search.main import select_move_from_mcts_results


def result(**visits):
    moves = [
        MctsSideResult((move, "hypervoice"), 0.0, count)
        for move, count in visits.items()
    ]
    return MctsResult(moves, [], sum(visits.values()))


def probabilities(samples):
    with patch("fp.search.main.random.choices") as draw:
        draw.side_effect = lambda actions, weights: [actions[-1]]
        choice = select_move_from_mcts_results(samples)
        actions = draw.call_args.args[0]
        weights = draw.call_args.kwargs["weights"]
        assert choice == actions[-1]
        return {action[0]: w / sum(weights) for action, w in zip(actions, weights)}


def test_inclusive_cutoff_and_softmax():
    tree = result(protect=100, nastyplot=85, makeitrain=84)
    assert probabilities([(tree, 1.0, 0)]) == pytest.approx(
        {"protect": 0.81757448, "nastyplot": 0.18242552}
    )


def test_filter_after_aggregating_sample_shares():
    first = result(protect=300, nastyplot=100)
    second = result(protect=1, nastyplot=3)
    assert probabilities([(first, 0.5, 0), (second, 0.5, 1)]) == {
        "protect": 0.5,
        "nastyplot": 0.5,
    }


@pytest.mark.parametrize("scale", [1, 100])
def test_turn_four_selection_at_different_budgets(scale):
    tree = result(
        protect=18055 * scale,
        staraptor=15946 * scale,
        nastyplot=15773 * scale,
        makeitrain=14748 * scale,
    )
    assert probabilities([(tree, 1.0, 0)]) == pytest.approx(
        {"protect": 0.627, "staraptor": 0.195, "nastyplot": 0.177}, abs=0.001
    )
