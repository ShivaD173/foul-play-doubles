from unittest.mock import patch

import pytest
from poke_engine import MctsResult, MctsSideResult

from fp.search.main import (
    NeuralMctsResult,
    select_move_from_mcts_results,
    selection_probabilities,
)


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


def endgame(*rows):
    actions = [
        MctsSideResult(("shadowball,2,a", move), score, visits)
        for move, visits, score, *_ in rows
    ]
    return NeuralMctsResult(
        actions,
        [],
        sum(a.visits for a in actions),
        [(wins, losses, turns) for _, _, _, wins, losses, turns in rows],
    )


def test_fast_finish_beats_switch_but_cannot_bypass_visit_cutoff():
    tree = endgame(
        ("switch sneasler", 1000, 1000, 1000, 0, 2200),
        ("flareblitz,2,a", 960, 960, 960, 0, 960),
        ("darkestlariat,2,a", 849, 849, 849, 0, 849),
    )
    assert selection_probabilities([(tree, 1.0, 0)]) == [
        (("shadowball,2,a", "flareblitz,2,a"), 1.0)
    ]


def test_quick_risky_ko_does_not_displace_safe_longer_win():
    tree = endgame(
        ("flareblitz,2,a", 2000, 1999, 1999, 1, 1999),
        ("switch sneasler", 2000, 2000, 2000, 0, 10000),
    )
    assert selection_probabilities([(tree, 1.0, 0)]) == [
        (("shadowball,2,a", "switch sneasler"), 1.0)
    ]


@pytest.mark.parametrize(
    "visits,score,wins,turns",
    [
        (100, 100, 100, 200),  # too few visits
        (1000, 1000, 0, 0),  # neural estimates only
        (1000, 1000, 980, 1960),  # too many unfinished walks
        (1000, 994, 990, 1980),  # low value on unfinished walks
        (1000, 1000, 1000, 1040),  # essentially the same average duration
    ],
)
def test_finish_filter_preserves_softmax_when_inconclusive(visits, score, wins, turns):
    tree = endgame(
        ("protect", visits, score, wins, 0, turns),
        ("flareblitz,2,a", visits, score, wins, 0, wins),
    )
    assert [p for _, p in selection_probabilities([(tree, 1.0, 0)])] == [0.5, 0.5]


def test_unfinished_branches_do_not_beat_a_completed_win_on_every_visit():
    tree = endgame(
        ("flareblitz,2,a", 1000, 1000, 999, 0, 999),
        ("switch sneasler", 1000, 1000, 1000, 0, 2000),
    )
    assert selection_probabilities([(tree, 1.0, 0)]) == [
        (("shadowball,2,a", "switch sneasler"), 1.0)
    ]


def test_near_certain_wins_use_average_turns_when_no_line_is_fully_resolved():
    tree = endgame(
        ("flareblitz,2,a", 1000, 999.9, 997, 0, 997),
        ("switch sneasler", 1000, 999.9, 999, 0, 2000),
    )
    assert selection_probabilities([(tree, 1.0, 0)]) == [
        (("shadowball,2,a", "flareblitz,2,a"), 1.0)
    ]
