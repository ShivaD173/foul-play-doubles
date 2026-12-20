import asyncio
import json
import logging
import traceback
from getpass import getpass
from copy import deepcopy
from config import FoulPlayConfig, init_logging, BotModes

from teams import load_team, TeamListIterator
from fp.run_battle import pokemon_battle
from fp.search.executor import shutdown_search_executor, warmup_preview_workers
from fp.websocket_client import PSWebsocketClient

from data import all_move_json
from data import pokedex
from data.mods.apply_mods import apply_mods


logger = logging.getLogger(__name__)


def check_dictionaries_are_unmodified(original_pokedex, original_move_json):
    # The bot should not modify the data dictionaries
    # This is a "just-in-case" check to make sure and will stop the bot if it mutates either of them
    if original_move_json != all_move_json:
        logger.critical(
            "Move JSON changed!\nDumping modified version to `modified_moves.json`"
        )
        with open("modified_moves.json", "w") as f:
            json.dump(all_move_json, f, indent=4)
        exit(1)
    else:
        logger.debug("Move JSON unmodified!")

    if original_pokedex != pokedex:
        logger.critical(
            "Pokedex JSON changed!\nDumping modified version to `modified_pokedex.json`"
        )
        with open("modified_pokedex.json", "w") as f:
            json.dump(pokedex, f, indent=4)
        exit(1)
    else:
        logger.debug("Pokedex JSON unmodified!")


async def run_foul_play():
    FoulPlayConfig.configure()
    init_logging(
        FoulPlayConfig.log_level,
        FoulPlayConfig.log_to_file,
        FoulPlayConfig.file_log_level,
    )
    if FoulPlayConfig.coach:
        print(
            "Coach mode on. Submit your team, moves, switches and ready checks "
            "in Showdown on the same account.",
            flush=True,
        )
    if FoulPlayConfig.bot_mode == BotModes.attach:
        if FoulPlayConfig.password is None:
            FoulPlayConfig.password = getpass("Showdown password: ")
    else:
        apply_mods(FoulPlayConfig.pokemon_format)
        if (
            FoulPlayConfig.pokemon_format.removesuffix("bo3")
            == "gen9championsvgc2026regmd"
        ):
            from fp.search.poke_engine_helpers import check_md_engine

            check_md_engine()
    if FoulPlayConfig.neural_checkpoint:
        # Validate the optional dependencies and load once before connecting.
        from fp.search.neural import warmup_live_search

        warmup_live_search()

    warmup_preview_workers(FoulPlayConfig.parallelism)
    ps_websocket_client = await PSWebsocketClient.create(
        FoulPlayConfig.username, FoulPlayConfig.password, FoulPlayConfig.websocket_uri
    )
    ps_websocket_client.random_delay = FoulPlayConfig.random_delay
    if FoulPlayConfig.bot_mode == BotModes.attach:
        from fp.attach import attach

        try:
            await ps_websocket_client.login()
            await attach(ps_websocket_client)
        finally:
            await ps_websocket_client.close()
        return

    await ps_websocket_client.login()

    ps_websocket_client.allow_spectators = FoulPlayConfig.allow_spectators

    original_pokedex = deepcopy(pokedex)
    original_move_json = deepcopy(all_move_json)

    if FoulPlayConfig.avatar is not None:
        await ps_websocket_client.avatar(FoulPlayConfig.avatar)

    # Showdown stores this on the logged-in user and reads it when queuing.
    if (
        FoulPlayConfig.bot_mode == BotModes.search_ladder
        and FoulPlayConfig.allow_ladder_bots is not None
    ):
        command = "/allowbots" if FoulPlayConfig.allow_ladder_bots else "/blockbots"
        await ps_websocket_client.send_message("", [command])
        logger.info("Requested Showdown ladder preference %s", command)

    team_iterator = (
        None
        if FoulPlayConfig.team_list is None
        else TeamListIterator(FoulPlayConfig.team_list)
    )
    battles_run = 0
    wins = 0
    losses = 0
    while True:
        team_name = (
            team_iterator.get_next_team()
            if team_iterator is not None
            else FoulPlayConfig.team_name
        )
        team_export, team_dict, file_name = load_team(team_name)
        if FoulPlayConfig.bot_mode == BotModes.challenge_user:
            await ps_websocket_client.challenge_user(
                FoulPlayConfig.user_to_challenge,
                FoulPlayConfig.pokemon_format,
                team_export,
            )
        elif FoulPlayConfig.bot_mode == BotModes.accept_challenge:
            await ps_websocket_client.accept_challenge(
                FoulPlayConfig.pokemon_format, team_export, FoulPlayConfig.room_name
            )
        elif FoulPlayConfig.bot_mode == BotModes.search_ladder:
            await ps_websocket_client.search_for_match(
                FoulPlayConfig.pokemon_format, team_export
            )
        else:
            raise ValueError("Invalid Bot Mode: {}".format(FoulPlayConfig.bot_mode))

        best_of_3_wins = 0
        best_of_3_loss = 0
        best_of_3_room_name = await _get_best_of_3_room_name(ps_websocket_client)
        logger.info("Bo3 room name: {}".format(best_of_3_room_name))
        first_battle = True
        all_battle_data = []
        while best_of_3_wins < 2 and best_of_3_loss < 2:
            winner, bo3_done, battle_data = await pokemon_battle(
                ps_websocket_client,
                FoulPlayConfig.pokemon_format,
                best_of_3_room_name,
                first_battle,
                all_battle_data,
                team_dict=team_dict,
            )
            first_battle = False
            if winner == FoulPlayConfig.username:
                battle_data.win = True
                best_of_3_wins += 1
                logger.info("Won with team: {}".format(file_name))
            else:
                battle_data.win = False
                best_of_3_loss += 1
                logger.info("Lost with team: {}".format(file_name))

            all_battle_data.append(battle_data)
            logger.info("This Set W: {}\tL: {}".format(best_of_3_wins, best_of_3_loss))
            check_dictionaries_are_unmodified(original_pokedex, original_move_json)

            if bo3_done:
                break

            if best_of_3_wins == 2 or best_of_3_loss == 2:
                break
            if FoulPlayConfig.coach:
                print(f"Ready up in Showdown | /join {best_of_3_room_name}", flush=True)
            else:
                await ps_websocket_client.send_message(
                    best_of_3_room_name,
                    [f"/msgroom {best_of_3_room_name},/confirmready"],
                )

        logger.info("Set complete W: {}\tL: {}".format(best_of_3_wins, best_of_3_loss))
        await ps_websocket_client.leave_battle(best_of_3_room_name)

        if best_of_3_wins > best_of_3_loss:
            wins += 1
        else:
            losses += 1
        logger.info("Total Wins: {}".format(wins))
        logger.info("Total Losses: {}".format(losses))

        battles_run += 1
        if battles_run >= FoulPlayConfig.run_count:
            break
    await ps_websocket_client.close()


async def _get_best_of_3_room_name(ps_websocket_client: PSWebsocketClient):
    s = ">game-bestof3-"
    while True:
        msg = await ps_websocket_client.receive_message()
        if msg.startswith(s):
            return msg.split("\n")[0][1:].strip()


if __name__ == "__main__":
    try:
        asyncio.run(run_foul_play())
    except Exception:
        logger.error(traceback.format_exc())
        raise
    finally:
        shutdown_search_executor()
