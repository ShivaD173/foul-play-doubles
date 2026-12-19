import logging
import math
import random
from copy import deepcopy

from poke_engine import TeamPreviewFilters
from fp.search.team_preview import TeamPreviewFilterSide, team_preview_options
from fp.search.executor import get_search_executor

import constants
from data.pkmn_sets import SmogonSets
from fp.battle import Battle, Pokemon, BattleData
from config import FoulPlayConfig

from poke_engine import (
    State as PokeEngineState,
    monte_carlo_tree_search,
    MctsResult,
    monte_carlo_tree_search_team_preview,
)

from fp.search.poke_engine_helpers import battle_to_poke_engine_state

logger = logging.getLogger(__name__)

NUM_RESERVES = 2
MIN_RELATIVE_VISITS = 0.85
MOVE_TEMPERATURE = 0.10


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
    logger.info("Battle {}".format(index))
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
            logger.info(
                "\tPredicted Set: {} {} for {}".format(
                    pkmn_spread.nature.ljust(7), str(pkmn.evs).ljust(25), pkmn.name
                )
            )


def selection_probabilities(mcts_results: list[tuple[MctsResult, float, int]]):
    """Return eligible joint actions in descending order of selection probability."""
    final_policy = {}
    for mcts_result, sample_chance, index in mcts_results:
        this_policy = max(mcts_result.side_one, key=lambda x: x.visits)
        logger.info(
            "Policy {}: {} visited {}% avg_score={} sample_chance_multiplier={}".format(
                index,
                this_policy.move_choice,
                round(100 * this_policy.visits / mcts_result.total_visits, 2),
                round(this_policy.total_score / this_policy.visits, 3),
                round(sample_chance, 3),
            )
        )
        for s1_option in mcts_result.side_one:
            final_policy[s1_option.move_choice] = final_policy.get(
                s1_option.move_choice, 0
            ) + (sample_chance * (s1_option.visits / mcts_result.total_visits))

    final_policy = sorted(final_policy.items(), key=lambda x: x[1], reverse=True)

    logger.info("Top 5 moves from MCTS results:")
    for i, policy in enumerate(final_policy[:5]):
        logger.info(f"\t{round(policy[1] * 100, 3)}%: {policy[0]}")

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

    total = sum(weights)
    return [(action, weight / total) for action, weight in zip(candidates, weights)]


def select_move_from_mcts_results(mcts_results):
    policy = selection_probabilities(mcts_results)
    logger.info("Final selection probabilities:")
    for action, probability in policy:
        logger.info("\t%.2f%%: %s", 100 * probability, action)
    candidates, weights = zip(*policy)
    choice = random.choices(candidates, weights=weights)[0]
    logger.info("Selected action: %s", choice)
    return choice


def get_result_from_mcts(state: str, search_time_ms: int, index: int) -> MctsResult:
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

    result = result[-parallelism:]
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
    state: str, search_time_ms: int, index: int, team_preview_filter: TeamPreviewFilters
) -> MctsResult:
    poke_engine_state = PokeEngineState.from_string(state)
    return monte_carlo_tree_search_team_preview(
        poke_engine_state,
        team_preview_filter,
        search_time_ms,
    )


def collect_mcts_results(futures):
    # Spawned workers do not inherit the bot's logging handlers. Log in the
    # parent so output continues to follow the current battle's log file.
    results = []
    for future, chance, index in futures:
        result = future.result()
        logger.info("Iterations %s: %s", index, result.total_visits)
        results.append((result, chance, index))
    return results


def find_best_move(battle):
    return select_move_from_mcts_results(search_turn(battle))


def search_turn(battle):
    if FoulPlayConfig.neural_checkpoint:
        from fp.search.neural import search_samples

        return search_samples(battle)

    num_teams = 4
    parallelism = FoulPlayConfig.parallelism
    search_time_per_battle = FoulPlayConfig.search_time_ms
    battles = sample_unrevealed_pkmn(battle, num_teams)

    num_battles = len(battles)

    logger.info("Searching for a move using MCTS...")
    logger.info(
        "Sampling {} battles at {}ms each".format(num_battles, search_time_per_battle)
    )

    executor = get_search_executor(parallelism)
    futures = []
    for index, (b, chance) in enumerate(battles):
        state = battle_to_poke_engine_state(b).to_string()
        logger.debug("Calling with %s state: %s", index, state)
        fut = executor.submit(
            get_result_from_mcts, state, search_time_per_battle, index
        )
        futures.append((fut, chance, index))

    return collect_mcts_results(futures)


def find_best_move_teampreview(battle):
    return select_move_from_mcts_results(search_team_preview(battle))


def search_team_preview(battle):
    parallelism = max(1, FoulPlayConfig.parallelism // 2)
    search_time_per_battle = min(40_000, FoulPlayConfig.search_time_ms * 2)

    battles = get_battles_for_team_preview(battle, parallelism)

    our_side_filter = TeamPreviewFilterSide(
        valid_pokemon=[p.name for p in battle.user.reserve], leads=None
    )
    team_preview_filters = get_teampreview_filters(battle, our_side_filter, parallelism)

    num_battles = len(battles)
    logger.info("Searching for a move using MCTS...")
    logger.info(
        "Sampling {} battles at {}ms each".format(num_battles, search_time_per_battle)
    )

    # Preview submits fewer jobs; it can share the battle workers without
    # creating a second pool that remains idle during the rest of the game.
    executor = get_search_executor(FoulPlayConfig.parallelism)
    futures = []
    for index, ((b, chance), tp_filter) in enumerate(
        zip(battles, team_preview_filters)
    ):
        logger.info(
            "Preview options (%s): side one=%s, side two=%s",
            index,
            len(tp_filter.side_one),
            len(tp_filter.side_two),
        )
        state = battle_to_poke_engine_state(b).to_string()
        logger.debug("Calling with %s state: %s", index, state)
        fut = executor.submit(
            get_result_from_teampreview_mcts,
            state,
            search_time_per_battle,
            index,
            tp_filter,
        )
        futures.append((fut, chance, index))

    return collect_mcts_results(futures)
