import pickle
from concurrent.futures import Future
from multiprocessing import Pipe
from time import monotonic
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from poke_engine import Move, Pokemon, Side, SideSlot, State

from fp.battle import BattleData
from fp.search import main
from fp.search.main import get_teampreview_filters, get_result_from_teampreview_mcts
from fp.search.team_preview import TeamPreviewFilterSide, team_preview_options

NAMES = ["pikachu", "eevee", "snorlax", "gengar", "arcanine", "dragonite"]


def preview_battle(history=None):
    return SimpleNamespace(
        user=SimpleNamespace(reserve=[SimpleNamespace(name=n) for n in NAMES]),
        opponent=SimpleNamespace(reserve=[SimpleNamespace(name=n) for n in NAMES]),
        previous_battle_data=history or [],
    )


def test_preview_budget_includes_setup_and_worker_queue(monkeypatch):
    b = preview_battle()
    b.preview_started_at = 10.0
    monkeypatch.setattr(main.FoulPlayConfig, "parallelism", 4, raising=False)
    monkeypatch.setattr(main.FoulPlayConfig, "search_time_ms", 1000, raising=False)
    monkeypatch.setattr(main, "monotonic", lambda: 10.25)
    monkeypatch.setattr(main, "get_battles_for_team_preview", lambda *_: [(b, 0.5)] * 2)
    monkeypatch.setattr(main, "battle_to_poke_engine_state", Mock())
    monkeypatch.setattr(main, "PokeEngineState", Mock())
    native = Mock(return_value=SimpleNamespace(total_visits=1000))
    monkeypatch.setattr(main, "monte_carlo_tree_search_team_preview", native)
    executor = Mock()
    monkeypatch.setattr(main, "get_search_executor", lambda _: executor)
    pending, done = Future(), Future()
    done.set_result(None)

    def submit(worker, sender, state, budget_ms, index, filters, deadline):
        if index == 1:
            sender.send((native.return_value, True))
            return done
        return pending

    executor.submit.side_effect = submit
    waits = Mock(side_effect=lambda readers, timeout: [r for r in readers if r.poll()])
    monkeypatch.setattr(main, "wait", waits)

    assert main.search_team_preview(b) == [(native.return_value, 1.0, 1)]
    assert pending.cancelled()
    assert all(0 < call.kwargs["timeout"] <= 0.75 for call in waits.call_args_list)
    first, second = executor.submit.call_args_list
    assert first.args[-1] == second.args[-1] <= 11.0
    worker, _, *args = first.args
    monkeypatch.setattr(main, "monotonic", lambda: 10.5)
    worker(MagicMock(), *args)
    assert 400 <= native.call_args.args[-1] <= 500
    monkeypatch.setattr(main, "monotonic", lambda: 11.1)
    assert worker(MagicMock(), *args) is None
    native.assert_called_once()


def test_preview_keeps_latest_snapshot_per_sample_during_slow_cleanup(monkeypatch):
    # Both futures are still running at the deadline. One has finished the
    # search and is freeing its tree, the other has only sent a checkpoint.
    monkeypatch.setattr(main.FoulPlayConfig, "parallelism", 4, raising=False)
    monkeypatch.setattr(main, "monotonic", lambda: 10.0)
    monkeypatch.setattr(
        main, "wait", lambda readers, timeout: [r for r in readers if r.poll()]
    )
    executor = Mock()
    monkeypatch.setattr(main, "get_search_executor", lambda _: executor)
    local = Mock(side_effect=AssertionError("must not discard existing searches"))
    monkeypatch.setattr(main, "get_result_from_teampreview_mcts", local)
    running = [Future(), Future()]

    def submit(worker, sender, state, budget_ms, index, filters, deadline):
        running[index].set_running_or_notify_cancel()
        sender.send((SimpleNamespace(total_visits=900_000), False))
        if index == 0:
            sender.send((SimpleNamespace(total_visits=1_000_000), True))
        return running[index]

    executor.submit.side_effect = submit
    jobs = [("state", object(), weight) for weight in (0.6, 0.4)]
    results = main._run_preview_jobs(jobs, 40.0, 30000)
    assert [(r.total_visits, w, i) for r, w, i in results] == [
        (1_000_000, 0.6, 0),
        (900_000, 0.4, 1),
    ]
    for task in running:
        task.set_result(None)


def test_preview_stops_waiting_without_starting_fallback(monkeypatch):
    stop, cancel = Pipe(duplex=False)
    pending = Future()
    executor = Mock()

    def submit(*args):
        cancel.close()  # The player locked in a team while preview was queued.
        return pending

    executor.submit.side_effect = submit
    monkeypatch.setattr(main, "get_search_executor", lambda _: executor)
    monkeypatch.setattr(main.FoulPlayConfig, "parallelism", 1, raising=False)
    local = Mock()
    monkeypatch.setattr(main, "get_result_from_teampreview_mcts", local)
    with stop, cancel:
        jobs = [("state", object(), 1.0)]
        assert main._run_preview_jobs(jobs, monotonic() + 1, 1000, stop) is None
    assert pending.cancelled()
    local.assert_not_called()


def test_cold_preview_uses_one_local_search_without_waiting_forever(monkeypatch):
    monkeypatch.setattr(main.FoulPlayConfig, "parallelism", 1, raising=False)
    monkeypatch.setattr(main, "monotonic", lambda: 10.0)
    monkeypatch.setattr(main, "wait", Mock(return_value=[]))
    pending = Future()
    executor = Mock()
    executor.submit.return_value = pending
    monkeypatch.setattr(main, "get_search_executor", lambda _: executor)
    local = Mock()
    monkeypatch.setattr(main, "get_result_from_teampreview_mcts", local)
    filters = object()
    jobs = [("state", filters, 1.0)]
    assert main._run_preview_jobs(jobs, 10.1, 100) == [(local.return_value, 1.0, 0)]
    local.assert_called_once_with("state", 1, 0, filters)
    assert pending.cancelled()


def test_all_teams_have_unique_actions_and_four_distinct_indices():
    options = team_preview_options(NAMES, TeamPreviewFilterSide(NAMES))
    assert len(options) == 90
    actions = {(frozenset((a, b)), frozenset((c, d))) for a, b, c, d in options}
    assert len(actions) == 90
    assert all(a < b and c < d for a, b, c, d in options)
    assert all(len(set(o)) == 4 and all(0 <= i < 6 for i in o) for o in options)


def test_restricted_picks_and_unordered_historical_leads():
    options = team_preview_options(
        NAMES, TeamPreviewFilterSide(NAMES[:4], leads=[("eevee", "pikachu")])
    )
    assert options == [(0, 1, 2, 3)]


def test_indices_follow_serialized_team_order():
    names = list(reversed(NAMES))
    options = team_preview_options(
        names, TeamPreviewFilterSide(NAMES[:4], leads=[("eevee", "pikachu")])
    )
    assert {o[:2] for o in options} == {(4, 5)}
    assert all(set(names[i] for i in o) == set(NAMES[:4]) for o in options)


@pytest.mark.parametrize(
    "constraints",
    [
        TeamPreviewFilterSide(NAMES[:3]),
        TeamPreviewFilterSide(["unknown"]),
        TeamPreviewFilterSide(NAMES, leads=[]),
    ],
)
def test_invalid_constraints_do_not_reach_rust(constraints):
    with pytest.raises(ValueError):
        team_preview_options(NAMES, constraints)


def test_filter_constructor_and_pickle_work_with_compiled_engine():
    filters = get_teampreview_filters(preview_battle(), TeamPreviewFilterSide(NAMES), 2)
    assert len(filters) == 2
    for f in filters:
        restored = pickle.loads(pickle.dumps(f))
        assert len(restored.side_one) == len(restored.side_two) == 90


@pytest.mark.parametrize("workers", [1, 2, 3])
def test_history_leaves_room_for_a_changed_opponent_lead(workers):
    history = [BattleData(set(NAMES[:2]), set(NAMES[2:4]), False)]
    filters = get_teampreview_filters(
        preview_battle(history), TeamPreviewFilterSide(NAMES), workers
    )
    assert len(filters) == workers
    assert all(f.side_two == [[0, 1, 2, 3]] for f in filters[:-1])
    assert len(filters[-1].side_two) == 90
    assert len({tuple(o[:2]) for o in filters[-1].side_two}) == 15


def test_incomplete_history_keeps_known_leads_but_allows_unknown_backups():
    history = [BattleData(set(NAMES[:2]), set(), True)]
    filters = get_teampreview_filters(
        preview_battle(history), TeamPreviewFilterSide(NAMES), 2
    )
    assert len(filters[0].side_two) == 6
    assert all(set(o[:2]) == {0, 1} for o in filters[0].side_two)


@pytest.mark.parametrize("restricted", [False, True])
def test_real_team_preview_mcts_has_one_root_action_per_lineup(restricted):
    constraints = TeamPreviewFilterSide(NAMES)
    history = []
    if restricted:
        constraints = TeamPreviewFilterSide(NAMES[:4], [("eevee", "pikachu")])
        history = [BattleData(set(NAMES[:2]), set(NAMES[2:4]), True)]
    filters = get_teampreview_filters(preview_battle(history), constraints, 2)[0]

    def side():
        return Side(
            pokemon=[
                Pokemon(
                    id=n,
                    moves=[
                        Move(id="tackle"),
                        Move(id="protect"),
                        Move(id="none"),
                        Move(id="none"),
                    ],
                )
                for n in NAMES
            ],
            slot_a=SideSlot(active_index="0"),
            slot_b=SideSlot(active_index="1"),
        )

    state = State(side_one=side(), side_two=side(), team_preview=True)
    reports = []
    result = get_result_from_teampreview_mcts(
        state.to_string(),
        5,
        0,
        filters,
        progress=lambda snapshot, final: reports.append((snapshot, final)),
    )
    assert result.total_visits > 0
    assert reports[-1] == (result, True)
    assert all(
        not final and 0 < snapshot.total_visits <= result.total_visits
        for snapshot, final in reports[:-1]
    )
    for rows in (result.side_one, result.side_two):
        # Inspect the engine's raw actions before selection or coach formatting.
        lineups = set()
        for row in rows:
            leads, omitted = zip(*(choice.split(",") for choice in row.move_choice))
            lineups.add((frozenset(leads), frozenset(omitted)))
        assert len(rows) == len(lineups) == (1 if restricted else 90)
        if restricted:
            assert lineups == {(frozenset(NAMES[:2]), frozenset(NAMES[4:]))}
        assert sum(row.visits for row in rows) == result.total_visits
