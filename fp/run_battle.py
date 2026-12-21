import json
import asyncio
from copy import deepcopy
import logging
from time import monotonic

import constants
from config import FoulPlayConfig, VERBOSE, SaveReplay
from data.pkmn_sets import SmogonSets
from fp.battle import LastUsedMove, Pokemon, Battle, BattleData
from fp.choice_recovery import ChoiceRecovery
from fp.coach import advise
from fp.live_decision import BattleInbox, choice_sent
from fp.search.helpers import format_decision, requested_choice
from fp.battle_modifier import async_update_battle
from fp.helpers import normalize_name
from fp.search.main import (
    search_turn,
    search_team_preview,
    select_move_from_mcts_results,
)

from fp.websocket_client import PSWebsocketClient

logger = logging.getLogger(__name__)


def battle_is_finished(battle_tag, msg):
    return (
        msg.startswith(">{}".format(battle_tag))
        and (constants.WIN_STRING in msg or constants.TIE_STRING in msg)
        and constants.CHAT_STRING not in msg
    )


def bo3_is_finished(bo3_tag, msg):
    return (
        msg.startswith(">{}".format(bo3_tag))
        and (constants.WIN_STRING in msg or constants.TIE_STRING in msg)
        and constants.CHAT_STRING not in msg
    )


def extract_battle_factory_tier_from_msg(msg):
    start = msg.find("Battle Factory Tier: ") + len("Battle Factory Tier: ")
    end = msg.find("</b>", start)
    tier_name = msg[start:end]

    return normalize_name(tier_name)


async def _choose(battle, search, inbox):
    if inbox is None:
        results = await asyncio.to_thread(search, battle)
    else:
        results = await inbox.search(battle, search)
        if results is None:
            return None
    # Only sample, log and remember a choice for a still-open request.
    return select_move_from_mcts_results(results)


async def async_pick_move_teampreview(battle, inbox=None):
    battle_copy = deepcopy(battle)
    if not battle_copy.team_preview:
        battle_copy.user.update_from_request_json(battle_copy.request_json)

    choice = await _choose(battle_copy, search_team_preview, inbox)
    if choice is None:
        return None
    choice_a, choice_b = choice
    switch_a, faint_1 = choice_a.split(",")
    switch_b, faint_2 = choice_b.split(",")
    logger.info(f"Leads: {switch_a}, {switch_b}")
    logger.info(f"Leaving behind: {faint_1}, {faint_2}")

    return (switch_a, switch_b), (faint_1, faint_2)


async def async_pick_move(battle, inbox=None):
    battle_copy = deepcopy(battle)
    if not battle_copy.team_preview:
        battle_copy.user.update_from_request_json(battle_copy.request_json)

    choice = await _choose(battle_copy, search_turn, inbox)
    if choice is None:
        return None
    choice_a, choice_b = choice

    def prepare_choice(slot, search_slot, choice):
        choice = requested_choice(battle_copy, search_slot, choice)
        slot.last_selected_move = LastUsedMove(
            slot.active.name, choice.split(",")[0], battle.turn
        )
        return format_decision(battle_copy, search_slot, choice)

    return (
        prepare_choice(battle.user.slot_a, battle_copy.user.slot_a, choice_a),
        prepare_choice(battle.user.slot_b, battle_copy.user.slot_b, choice_b),
    )


async def handle_team_preview(battle, ps_websocket_client, inbox=None):
    battle_copy = deepcopy(battle)
    battle_copy.user.slot_a.active = Pokemon.get_dummy()
    battle_copy.user.slot_b.active = Pokemon.get_dummy()
    battle_copy.opponent.slot_a.active = Pokemon.get_dummy()
    battle_copy.opponent.slot_b.active = Pokemon.get_dummy()
    battle_copy.team_preview = True

    if FoulPlayConfig.coach:
        await advise(battle_copy, inbox)
        return

    choice = await async_pick_move_teampreview(battle_copy, inbox)
    if choice is None:
        return
    (switch_a, switch_b), (faint_1, faint_2) = choice

    # Keep all six builds until the opening switches and private request
    # confirm the lineup. The submitted choice can change before play starts.
    lead_indices = []
    take_in_reserve_indices = []
    for pkmn in battle.user.reserve:
        if pkmn.name in [faint_1, faint_2]:
            continue
        if pkmn.name in [switch_a, switch_b]:
            logger.log(VERBOSE, f"Choosing {pkmn.name} (index={pkmn.index}) as lead")
            lead_indices.append(pkmn.index)
        else:
            logger.log(VERBOSE, f"Taking {pkmn.name} (index={pkmn.index}) as reserve")
            take_in_reserve_indices.append(pkmn.index)

    message = [
        "/team {}{}{}{}|{}".format(
            lead_indices[0],
            lead_indices[1],
            take_in_reserve_indices[0],
            take_in_reserve_indices[1],
            battle.rqid,
        )
    ]
    send = inbox.send_choice if inbox else ps_websocket_client.send_message
    await send(battle.battle_tag, message)


async def get_battle_tag_and_opponent(ps_websocket_client: PSWebsocketClient):
    while True:
        msg = await ps_websocket_client.receive_message()
        split_msg = msg.split("|")
        first_msg = split_msg[0]
        if "battle" in first_msg:
            battle_tag = first_msg.replace(">", "").strip()
            user_name = FoulPlayConfig.username
            opponent_name = (
                split_msg[4].replace(user_name, "").replace("vs.", "").strip()
            )
            return battle_tag, opponent_name


async def start_battle_common(
    ps_websocket_client: PSWebsocketClient, pokemon_battle_type
):
    battle_tag, opponent_name = await get_battle_tag_and_opponent(ps_websocket_client)
    if FoulPlayConfig.log_to_file:
        FoulPlayConfig.file_log_handler.do_rollover(
            "{}_{}.log".format(battle_tag, opponent_name)
        )

    battle = Battle(battle_tag)
    battle.opponent.account_name = opponent_name
    battle.generation = pokemon_battle_type[:4]

    # wait until the opponent's identifier is received. This will be `p1` or `p2`.
    #
    # e.g.
    # '>battle-gen9randombattle-44733
    # |player|p1|OpponentName|2|'
    while True:
        msg = await ps_websocket_client.receive_message()
        if "|player|" in msg and battle.opponent.account_name in msg:
            battle.opponent.name = msg.split("|")[2]
            battle.user.name = constants.ID_LOOKUP[battle.opponent.name]
            break

    return battle, msg


async def get_first_request_json(
    ps_websocket_client: PSWebsocketClient, battle: Battle
):
    while True:
        msg = await ps_websocket_client.receive_message()
        msg_split = msg.split("|")
        if msg_split[1].strip() == "request" and msg_split[2].strip():
            user_json = json.loads(msg_split[2].strip("'"))
            battle.request_json = user_json
            battle.user.initialize_first_turn_user_from_json(user_json)
            battle.rqid = user_json[constants.RQID]
            return choice_sent(msg)


async def start_standard_battle(
    ps_websocket_client: PSWebsocketClient,
    pokemon_battle_type,
    first_battle,
    all_battle_data,
    team_dict=None,
    inbox=None,
):
    battle, msg = await start_battle_common(ps_websocket_client, pokemon_battle_type)
    battle.battle_type = constants.STANDARD_BATTLE
    battle.previous_battle_data = all_battle_data

    while constants.START_TEAM_PREVIEW not in msg:
        msg = await ps_websocket_client.receive_message()

    opponent_showteam = [
        line
        for line in msg.split("\n")
        if line.startswith(f"|showteam|{battle.opponent.name}")
    ][0].split("|", 3)[3]
    battle.opponent.from_packed_string(opponent_showteam)

    already_chosen = await get_first_request_json(ps_websocket_client, battle)
    battle.preview_started_at = monotonic()
    battle.user.apply_own_team_data(team_dict)
    # The server's own sheet confirms the nature without replacing live stats.
    own_sheets = [
        line
        for line in msg.split("\n")
        if line.startswith(f"|showteam|{battle.user.name}|")
    ]
    if own_sheets:
        from teams.team_converter import packed_to_dict

        own_sheet = packed_to_dict(own_sheets[-1].split("|", 3)[3])
        battle.user.apply_own_team_data(own_sheet)
    battle.during_team_preview()

    if first_battle:
        SmogonSets.initialize(pokemon_battle_type, battle)

    SmogonSets.load_speed_ranges(battle)
    battle.user.reserve.insert(0, battle.user.slot_a.active)
    battle.user.reserve.insert(0, battle.user.slot_b.active)
    battle.user.slot_a.active = None
    battle.user.slot_b.active = None
    if FoulPlayConfig.coach:
        print(f"Showdown room | /join {battle.battle_tag}", flush=True)
    if not already_chosen:
        await handle_team_preview(battle, ps_websocket_client, inbox)
    return battle


async def start_battle(
    ps_websocket_client,
    pokemon_battle_type,
    first_battle,
    all_battle_data,
    team_dict=None,
    inbox=None,
):
    battle = await start_standard_battle(
        ps_websocket_client,
        pokemon_battle_type,
        first_battle,
        all_battle_data,
        team_dict=team_dict,
        inbox=inbox,
    )

    if not FoulPlayConfig.coach:
        await ps_websocket_client.send_message(battle.battle_tag, ["/timer on"])

    return battle


async def pokemon_battle(
    ps_websocket_client,
    pokemon_battle_type,
    best_of_3_room_name,
    first_battle,
    all_battle_data: list[BattleData],
    team_dict=None,
):
    inbox = BattleInbox(ps_websocket_client, read_only=FoulPlayConfig.coach)
    battle = await start_battle(
        ps_websocket_client,
        pokemon_battle_type,
        first_battle,
        all_battle_data,
        team_dict=team_dict,
        inbox=inbox,
    )
    choice_recovery = ChoiceRecovery()
    while True:
        msg = await inbox.next_message()
        if battle_is_finished(battle.battle_tag, msg):
            if constants.WIN_STRING in msg:
                winner = msg.split(constants.WIN_STRING)[-1].split("\n")[0].strip()
            else:
                winner = None
            logger.info("Winner: {}".format(winner))
            if FoulPlayConfig.save_replay == SaveReplay.always or (
                FoulPlayConfig.save_replay == SaveReplay.on_loss
                and winner != FoulPlayConfig.username
            ):
                await ps_websocket_client.save_replay(battle.battle_tag)
            await ps_websocket_client.leave_battle(battle.battle_tag)
            SmogonSets.save_speed_ranges(battle)
            return winner, False, battle.battle_data
        elif bo3_is_finished(best_of_3_room_name, msg):
            if constants.WIN_STRING in msg:
                winner = msg.split(constants.WIN_STRING)[-1].split("\n")[0].strip()
            else:
                winner = None
            logger.info("Bo3 Winner: {}".format(winner))
            if FoulPlayConfig.save_replay == SaveReplay.always or (
                FoulPlayConfig.save_replay == SaveReplay.on_loss
                and winner != FoulPlayConfig.username
            ):
                await ps_websocket_client.save_replay(battle.battle_tag)
            await ps_websocket_client.leave_battle(battle.battle_tag)
            return winner, True, battle.battle_data
        else:
            if not msg.startswith(f">{battle.battle_tag}\n"):
                continue
            previous_rqid = battle.rqid
            action_required = await async_update_battle(battle, msg)
            if choice_sent(msg) or (
                action_required
                and battle.rqid == previous_rqid
                and not battle.request_json.get("update")
            ):
                continue
            if FoulPlayConfig.coach:
                if action_required and not battle.wait:
                    await advise(battle, inbox)
                continue
            if await choice_recovery.recover(ps_websocket_client, battle, msg):
                continue
            if action_required and not battle.wait:
                choice = await async_pick_move(battle, inbox)
                if choice is None:
                    continue
                best_move_a, best_move_b = choice
                best_move = [f"/choose {best_move_a},{best_move_b}", str(battle.rqid)]
                await inbox.send_choice(battle.battle_tag, best_move)
