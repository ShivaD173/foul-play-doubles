import logging

import constants
from data import all_move_json

logger = logging.getLogger(__name__)


def requested_choice(battle, slot, choice):
    # The engine uses No Move for both recharge and ordinary passes.
    if (
        choice == "No Move"
        and not any(battle.force_switch)
        and "mustrecharge" in slot.active.volatile_statuses
    ):
        return "recharge"
    return choice


def format_decision(battle, slot, decision):
    # Preserve the MCTS-selected target and transformation in Showdown syntax.

    if decision.startswith(constants.SWITCH_STRING + " "):
        switch_pokemon = decision.split("switch ")[-1]
        for pkmn in battle.user.reserve:
            if pkmn.name == switch_pokemon:
                message = "switch {}".format(pkmn.index)
                break
        else:
            raise ValueError("Tried to switch to: {}".format(switch_pokemon))
    elif decision.lower().startswith("no move"):
        return "pass"
    else:
        decision_split = decision.split(",")
        transformation = None
        if decision_split[-1] in {"tera", "mega"}:
            transformation = decision_split.pop()
        if len(decision_split) not in {1, 3}:
            raise ValueError("Malformed engine move choice: {}".format(decision))
        decision = decision_split[0]
        if len(decision_split) == 3:
            if decision_split[2] == "a":
                target = 1
            elif decision_split[2] == "b":
                target = 2
            else:
                raise ValueError("Invalid slot target: {}".format(decision_split[2]))
            if decision_split[1] == "1":
                target *= -1
            elif decision_split[1] == "2":
                target *= 1
            else:
                raise ValueError("Invalid side target: {}".format(decision_split[1]))

            if (
                all_move_json[decision].get("flags", {}).get("charge")
                and decision in slot.active.volatile_statuses
            ):
                logger.info("Skipping target because {} was charging".format(decision))
                decision = "1"
            elif decision == "terastarstorm" and slot.active.terastallized:
                logger.info(
                    "Skipping target because terastarstorm is being used while terastallized".format()
                )
            elif decision == "outrage" and len(slot.active.moves) != 1:
                logger.info(
                    "Skipping target because outrage is a random target".format()
                )
            else:
                decision = f"{decision} {target}"

        # recharge always needs a target
        if decision == "recharge":
            decision = "recharge 1"

        message = "move {}".format(decision)
        if transformation == "mega":
            if slot.active.can_mega_evo:
                message = "{} {}".format(message, constants.MEGA)
            else:
                logger.warning(
                    "Omitting unavailable Mega Evolution from engine choice %s; "
                    "the current Showdown request does not allow it.",
                    decision_split,
                )
        elif slot.active.can_ultra_burst:
            message = "{} {}".format(message, constants.ULTRA_BURST)

        # only dynamax on last pokemon
        # if slot.active.can_dynamax and all(p.hp == 0 for p in battle.user.reserve):
        #     message = "{} {}".format(message, constants.DYNAMAX)

        if transformation == "tera":
            message = "{} {}".format(message, constants.TERASTALLIZE)

        # if slot.active.get_move(decision).can_z:
        #     message = "{} {}".format(message, constants.ZMOVE)

    return message
