import logging
import math
import random
from contextlib import ExitStack
from dataclasses import dataclass
from multiprocessing import Pipe
from multiprocessing.connection import wait
from copy import deepcopy
from time import monotonic

from poke_engine import TeamPreviewFilters
from fp.search.team_preview import TeamPreviewFilterSide, team_preview_options
from fp.search.executor import get_search_executor
from fp.search.helpers import only_turn_action

import constants
from data.pkmn_sets import SmogonSets
from fp.battle import Battle, Pokemon, BattleData
from config import FoulPlayConfig, TRACE, VERBOSE

from poke_engine import (
    State as PokeEngineState,
    monte_carlo_tree_search,
    MctsResult,
    MctsSideResult,
    monte_carlo_tree_search_team_preview,
)

from fp.search.poke_engine_helpers import battle_to_poke_engine_state

logger = logging.getLogger(__name__)

NUM_RESERVES = 2
MIN_RELATIVE_VISITS = 0.85
MOVE_TEMPERATURE = 0.10
MIN_FINISH_VISITS = 128
MIN_FINISH_WIN_SHARE = 0.99
MIN_FINISH_SCORE = 0.999
FINISH_TIE_TURNS = 0.05


@dataclass
class NeuralMctsResult(MctsResult):
    # Terminal wins, terminal losses and summed winning turns in side_one order.
    # Only the selectable prefix of the shared root has counters.
    root_finishes: list[tuple[int, int, int]]


def team_preview_shuffle(battle):
    """
    poke-engine needs pkmn in the active slots all the time, even during team preview
    """
    battle.user.slot_a.active = battle.user.reserve.pop(0)
    battle.user.slot_b.active = battle.user.reserve.pop(0)
    battle.opponent.slot_a.active = battle.opponent.reserve.pop(0)
    battle.opponent.slot_b.active = battle.opponent.reserve.pop(0)


def sample_pkmn_to_remove(pkmn_list: list[Pokemon]):
    # sample a non-restricted pokemon to remove if available, otherwise sample any pokemon
    pkmn_to_sample_from = [
        p
        for p in pkmn_list
        if p.name not in constants.RESTRICTED_POKEMON and not p.revealed
    ] or [p for p in pkmn_list if not p.revealed]
    return random.choice(pkmn_to_sample_from)


def sample_unrevealed_pkmn(battle: Battle, num_teams: int) -> list[(Battle, float)]:
    num_reserves = NUM_RESERVES

    battles = []
    for i in range(num_teams):
        battle_copy = deepcopy(battle)
        while len(battle_copy.opponent.reserve) > num_reserves:
            pkmn = sample_pkmn_to_remove(battle_copy.opponent.reserve)
            battle_copy.opponent.reserve.remove(pkmn)

        assert len(battle_copy.opponent.reserve) == 2
        populate_spreads(battle_copy, i)
        battle_copy.opponent.slot_a.lock_moves()
        battle_copy.opponent.slot_b.lock_moves()
        battles.append((battle_copy, 1 / num_teams))

    return battles


def get_battles_for_team_preview(battle: Battle, num_battles: int) -> list[Battle]:
    battles = []
    for i in range(num_battles):
        battle_copy = deepcopy(battle)
        team_preview_shuffle(battle_copy)
        populate_spreads(battle_copy, i)
        battle_copy.opponent.slot_a.lock_moves()
        battle_copy.opponent.slot_b.lock_moves()
        battles.append((battle_copy, 1 / num_battles))
    return battles


def populate_spreads(battle: Battle, index: int):
    logger.log(VERBOSE, "Opponent sample %s", index)
    for pkmn in [
        battle.opponent.slot_a.active,
        battle.opponent.slot_b.active,
    ] + battle.opponent.reserve:
        if pkmn.hp <= 0:
            continue

        pkmn_spread = SmogonSets.get_random_spread(pkmn)
        if pkmn_spread is None:
            logger.warning("\tNo spread found for {}".format(pkmn.name))
        else:
            pkmn.set_spread(pkmn_spread.nature, pkmn_spread.evs)
            logger.log(
                VERBOSE,
                "\tPredicted Set: %-7s %-25s for %s",
                pkmn_spread.nature,
                pkmn.evs,
                pkmn.name,
            )


def log_root_actions(result, index, *, neural=False):
    if not logger.isEnabledFor(logging.DEBUG):
        return
    # The shared root preserves our neural order. Opponent actions are
    # aggregated by command across teams, so they have no single neural rank.
    for side, actions in (("Ours", result.side_one), ("Opponent", result.side_two)):
        ranked = neural and side == "Ours"
        if not ranked:
            actions = sorted(
                (a for a in actions if a.visits), key=lambda a: a.visits, reverse=True
            )
        if not actions:
            continue
        lines = []
        for rank, action in enumerate(actions, 1):
            visits = action.visits
            avg = f"{action.total_score / visits:.4f}" if visits else "n/a"
            share = visits / max(1, result.total_visits)
            prefix = f"neural_rank={rank} " if ranked else ""
            detail = ""
            if (
                ranked
                and isinstance(result, NeuralMctsResult)
                and rank <= len(result.root_finishes)
            ):
                wins, losses, turns = result.root_finishes[rank - 1]
                mean = f"{turns / wins:.3f}" if wins else "n/a"
                detail = f" terminal_wins={wins} terminal_losses={losses} mean_win_turns={mean}"
            lines.append(
                f"  {prefix}{action.move_choice} visits={visits} ({share:.2%}) avg_score={avg}{detail}"
            )
        logger.debug("%s root policy %s:\n%s", side, index, "\n".join(lines))


def _fast_wins(tree: NeuralMctsResult, candidates):
    """Break near-certain wins by time to victory after the visit cutoff."""
    eligible = set(candidates)
    means = {}
    complete = {}
    for arm, (wins, losses, turns) in zip(tree.side_one, tree.root_finishes):
        if (
            arm.move_choice in eligible
            and arm.visits >= MIN_FINISH_VISITS
            and not losses
            and wins >= MIN_FINISH_WIN_SHARE * arm.visits
            and arm.total_score >= MIN_FINISH_SCORE * arm.visits
        ):
            means[arm.move_choice] = turns / wins
            if wins == arm.visits:
                complete[arm.move_choice] = means[arm.move_choice]
    # Prefer an observed win on every visit to a quicker line that still
    # depends on a neural prediction for some of its outcomes.
    means = complete or means
    if not means:
        return None

    fastest = min(means.values())
    keep = {a for a, turns in means.items() if turns <= fastest + FINISH_TIE_TURNS}
    if len(keep) != len(candidates):
        logger.info(
            "Endgame tiebreaker kept %d/%d actions (fastest mean %.2f turns)",
            len(keep),
            len(candidates),
            fastest,
        )
    return keep


def visit_shares(mcts_results: list[tuple[MctsResult, float, int]]):
    """Combine sample-weighted action visits before the selection cutoff."""
    final_policy = {}
    for mcts_result, sample_chance, index in mcts_results:
        if mcts_result.total_visits == 0 and len(mcts_result.side_one) == 1:
            action = mcts_result.side_one[0].move_choice
            final_policy[action] = final_policy.get(action, 0) + sample_chance
            continue
        this_policy = max(mcts_result.side_one, key=lambda x: x.visits)
        logger.log(
            VERBOSE,
            "Policy {}: {} visited {}% avg_score={} sample_chance_multiplier={}".format(
                index,
                this_policy.move_choice,
                round(100 * this_policy.visits / mcts_result.total_visits, 2),
                round(this_policy.total_score / this_policy.visits, 3),
                round(sample_chance, 3),
            ),
        )
        for s1_option in mcts_result.side_one:
            final_policy[s1_option.move_choice] = final_policy.get(
                s1_option.move_choice, 0
            ) + (sample_chance * (s1_option.visits / mcts_result.total_visits))

    final_policy = sorted(final_policy.items(), key=lambda x: x[1], reverse=True)

    logger.info("Top 5 moves from MCTS results:")
    for i, policy in enumerate(final_policy[:5]):
        logger.info(f"\t{round(policy[1] * 100, 3)}%: {policy[0]}")
    return final_policy


def selection_probabilities(mcts_results):
    """Return eligible joint actions in descending order of selection probability."""
    tree = mcts_results[0][0] if len(mcts_results) == 1 else None
    return selection_from_visits(visit_shares(mcts_results), tree)


def selection_from_visits(final_policy, tree=None):
    # Scale by the leader so temperature is independent of the search budget.
    best = final_policy[0][1]
    candidates = []
    weights = []
    for action, share in final_policy:
        relative = share / best
        if relative < MIN_RELATIVE_VISITS and not math.isclose(
            relative, MIN_RELATIVE_VISITS, rel_tol=1e-12
        ):
            break
        candidates.append(action)
        weights.append(math.exp((relative - 1) / MOVE_TEMPERATURE))

    weighted = list(zip(candidates, weights))
    if len(candidates) > 1 and isinstance(tree, NeuralMctsResult):
        keep = _fast_wins(tree, candidates)
        if keep:
            weighted = [(a, w) for a, w in weighted if a in keep]

    total = sum(w for _, w in weighted)
    return [(action, weight / total) for action, weight in weighted]


def select_move_from_mcts_results(mcts_results):
    policy = selection_probabilities(mcts_results)
    logger.info("Final selection probabilities:")
    for action, probability in policy:
        logger.info("\t%.2f%%: %s", 100 * probability, action)
    candidates, weights = zip(*policy)
    choice = random.choices(candidates, weights=weights)[0]
    logger.info("Selected action: %s", choice)
    return choice


def get_result_from_mcts(
    state: str, search_time_ms: int, index: int, stop=None
) -> MctsResult | None:
    if stop is not None and stop.poll():
        return None
    poke_engine_state = PokeEngineState.from_string(state)
    return monte_carlo_tree_search(poke_engine_state, search_time_ms)


def opponent_team_preview_side_filter(
    battle: Battle, previous_battle_data: BattleData
) -> TeamPreviewFilterSide:
    side_filter = TeamPreviewFilterSide(
        leads=[tuple(previous_battle_data.opponent_leads)],
        valid_pokemon=list(previous_battle_data.opponent_picks)
        + list(previous_battle_data.opponent_leads),
    )
    if len(side_filter.valid_pokemon) != 4:
        side_filter.valid_pokemon = [p.name for p in battle.opponent.reserve]

    return side_filter


def get_teampreview_filters(
    battle: Battle, our_side_filters: TeamPreviewFilterSide, parallelism: int
) -> list[TeamPreviewFilters]:
    previous_battle_data = battle.previous_battle_data

    our_options = team_preview_options(
        [pkmn.name for pkmn in battle.user.reserve], our_side_filters
    )
    opponent_names = [pkmn.name for pkmn in battle.opponent.reserve]

    result = []
    for pbd in previous_battle_data:
        side_two_filter = opponent_team_preview_side_filter(battle, pbd)
        result.append(
            TeamPreviewFilters(
                side_one=our_options,
                side_two=team_preview_options(opponent_names, side_two_filter),
            )
        )
        if not pbd.win:
            result.append(
                TeamPreviewFilters(
                    side_one=our_options,
                    side_two=team_preview_options(opponent_names, side_two_filter),
                )
            )

    # Even after a loss, never assume the opponent must repeat their lead.
    # With a single worker search all lineups, including their last one.
    result = result[-(parallelism - 1) :] if parallelism > 1 else []
    while len(result) < parallelism:
        result.append(
            TeamPreviewFilters(
                side_one=our_options,
                side_two=team_preview_options(
                    opponent_names, TeamPreviewFilterSide(valid_pokemon=opponent_names)
                ),
            )
        )

    return result


def get_result_from_teampreview_mcts(
    state: str,
    search_time_ms: int,
    index: int,
    team_preview_filter: TeamPreviewFilters,
    deadline: float | None = None,
    progress=None,
) -> MctsResult | None:
    poke_engine_state = PokeEngineState.from_string(state)
    if deadline is not None:
        # Startup, queueing and deserialization all consume the same budget.
        search_time_ms = min(search_time_ms, int((deadline - monotonic()) * 1000))
        if search_time_ms < 1:
            return None
    return monte_carlo_tree_search_team_preview(
        poke_engine_state,
        team_preview_filter,
        search_time_ms,
        progress=progress,
    )


def collect_mcts_results(futures, stop=None):
    # Spawned workers do not inherit the bot's logging handlers. Log in the
    # parent so output continues to follow the current battle's log file.
    results = []
    for future, chance, index in futures:
        result = future.result()
        if stop is not None and stop.poll():
            return None
        logger.log(VERBOSE, "Iterations %s: %s", index, result.total_visits)
        log_root_actions(result, index)
        results.append((result, chance, index))
    logger.info(
        "Standard MCTS: %s samples, %s iterations",
        len(results),
        sum(r.total_visits for r, _, _ in results),
    )
    return results


def find_best_move(battle):
    return select_move_from_mcts_results(search_turn(battle))


def search_turn(battle, *, stop=None):
    forced = only_turn_action(battle)
    if forced is not None:
        logger.info("Only one action, skipping MCTS: %s", forced)
        return [(MctsResult([MctsSideResult(forced, 0.0, 0)], [], 0), 1.0, 0)]

    if FoulPlayConfig.neural_checkpoint:
        from fp.search.neural import search_samples

        return search_samples(battle, stop=stop)

    num_teams = 4
    parallelism = FoulPlayConfig.parallelism
    search_time_per_battle = FoulPlayConfig.search_time_ms
    battles = sample_unrevealed_pkmn(battle, num_teams)

    num_battles = len(battles)

    logger.log(
        VERBOSE,
        "Sampling {} battles at {}ms each".format(num_battles, search_time_per_battle),
    )

    executor = get_search_executor(parallelism)
    futures = []
    for index, (b, chance) in enumerate(battles):
        state = battle_to_poke_engine_state(b).to_string()
        logger.log(TRACE, "Standard MCTS state %s: %s", index, state)
        fut = executor.submit(
            get_result_from_mcts, state, search_time_per_battle, index, stop
        )
        futures.append((fut, chance, index))

    return collect_mcts_results(futures, stop)


def find_best_move_teampreview(battle):
    return select_move_from_mcts_results(search_team_preview(battle))


def search_team_preview(battle, *, stop=None):
    started = getattr(battle, "preview_started_at", None)
    if started is None:
        started = monotonic()
    budget = FoulPlayConfig.search_time_ms / 1000
    deadline = started + budget
    parallelism = max(1, FoulPlayConfig.parallelism // 2)

    battles = get_battles_for_team_preview(battle, parallelism)

    our_side_filter = TeamPreviewFilterSide(
        valid_pokemon=[p.name for p in battle.user.reserve], leads=None
    )
    team_preview_filters = get_teampreview_filters(battle, our_side_filter, parallelism)

    logger.log(
        VERBOSE,
        "Team preview: %s samples sharing %s ms",
        parallelism,
        FoulPlayConfig.search_time_ms,
    )

    jobs = []
    for index, ((b, chance), tp_filter) in enumerate(
        zip(battles, team_preview_filters)
    ):
        logger.log(
            VERBOSE,
            "Preview options (%s): side one=%s, side two=%s",
            index,
            len(tp_filter.side_one),
            len(tp_filter.side_two),
        )
        state = battle_to_poke_engine_state(b).to_string()
        logger.log(TRACE, "Team preview state %s: %s", index, state)
        jobs.append((state, tp_filter, chance))

    results = _run_preview_jobs(jobs, deadline, FoulPlayConfig.search_time_ms, stop)
    if results is None or (stop is not None and stop.poll()):
        return None
    for result, _, index in results:
        log_root_actions(result, index)
    logger.info(
        "Team preview: %.1f ms, iterations %s",
        (monotonic() - started) * 1000,
        [result.total_visits for result, _, _ in results],
    )
    return results


def _preview_worker(sender, state, budget_ms, index, tp_filter, deadline):
    # ProcessPoolExecutor only delivers a return value after Rust drops the
    # entire tree. Send cumulative results directly while the tree is alive.
    def publish(result, finished):
        sender.send((result, finished))

    with sender:
        try:
            get_result_from_teampreview_mcts(
                state, budget_ms, index, tp_filter, deadline, progress=publish
            )
        except BrokenPipeError:
            # A closed reader interrupts Rust at the next progress callback.
            # The parent cancelled the decision or reached its deadline.
            pass


def _run_preview_jobs(jobs, deadline, budget_ms, stop=None):
    if stop is not None and stop.poll():
        return None
    # Reserve time for the final block of 1,000 visits and result transport.
    worker_deadline = deadline - 0.012 - min(0.050, budget_ms / 1000 * 0.025)
    snapshots = {}
    futures = []
    pending = {}
    with ExitStack() as readers:
        if monotonic() < worker_deadline:
            executor = get_search_executor(FoulPlayConfig.parallelism)
            for index, (state, tp_filter, _) in enumerate(jobs):
                reader, sender = Pipe(duplex=False)
                readers.enter_context(reader)
                pending[reader] = index
                future = executor.submit(
                    _preview_worker,
                    sender,
                    state,
                    budget_ms,
                    index,
                    tp_filter,
                    worker_deadline,
                )
                # The executor pickles the sender asynchronously. Keep our copy
                # open until then, including when a job fails before it starts.
                future.add_done_callback(lambda _, pipe=sender: pipe.close())
                futures.append(future)

        while pending:
            remaining = deadline - monotonic() - (0.002 if snapshots else 0.012)
            watched = pending if stop is None else [*pending, stop]
            ready = wait(watched, timeout=max(0, remaining))
            if not ready or stop in ready:
                break
            for reader in ready:
                index = pending[reader]
                try:
                    result, finished = reader.recv()
                except EOFError:
                    # A queued job can expire or raise before the first report.
                    futures[index].result()
                    del pending[reader]
                    continue
                if result.total_visits:
                    snapshots[index] = result
                if finished:
                    del pending[reader]

        cancelled = stop is not None and stop.poll()
        for index in pending.values():
            futures[index].cancel()
            if not cancelled and index in snapshots:
                logger.info("Using latest preview snapshot for sample %s", index)

    if cancelled:
        return None
    if not snapshots:
        logger.warning("Preview workers missed the deadline, using local preview MCTS")
        state, tp_filter, _ = jobs[0]
        backup = get_result_from_teampreview_mcts(state, 1, 0, tp_filter)
        return [(backup, 1.0, 0)]
    total = sum(jobs[i][2] for i in snapshots)
    return [(snapshots[i], jobs[i][2] / total, i) for i in sorted(snapshots)]
