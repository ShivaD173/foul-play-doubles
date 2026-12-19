import logging

import constants
from data import all_move_json

logger = logging.getLogger(__name__)


def only_turn_action(battle):
    """Return a forced command pair from the refreshed private battle state."""
    slots = (battle.user.slot_a, battle.user.slot_b)
    if any(battle.force_switch):
        if all(battle.force_switch):
            # Even with only one reserve, either slot can take the replacement.
            return None
        index = battle.force_switch.index(True)
        revive = slots[index].active.reviving
        if revive and not slots[1 - index].active.is_alive():
            return None  # Revival Blessing can also target a fainted active ally.
        choices = [
            p
            for p in battle.user.reserve
            if p.name != "none" and p.is_alive() != revive
        ]
        if len(choices) != 1:
            return None
        switch = f"switch {choices[0].name}"
        return ("No Move", switch) if index else (switch, "No Move")

    menus = (battle.request_json or {}).get("active")
    if not menus or len(menus) != 2:
        return None
    can_switch = any(p.is_alive() for p in battle.user.reserve)
    pair = []
    for i, slot in enumerate(slots):
        mon = slot.active
        if (
            not mon.is_alive()
            or "commanding" in mon.volatile_statuses
            or "mustrecharge" in mon.volatile_statuses
        ):
            pair.append("No Move")
            continue
        menu = menus[i]
        if can_switch and not menu.get("trapped"):
            return None
        if (
            mon.can_mega_evo
            or mon.can_terastallize
            or mon.can_dynamax
            or mon.can_ultra_burst
            or menu.get("canZMove")
        ):
            return None
        moves = [
            m for m in menu["moves"] if not m.get("disabled") and m.get("pp", 1) > 0
        ]
        if len(moves) != 1:
            return None
        move = moves[0]
        name = move["id"]
        target = move.get("target") or all_move_json.get(name, {}).get("target")
        if target in {"normal", "any", "adjacentFoe"}:
            if target != "adjacentFoe" and slots[1 - i].active.is_alive():
                return None  # The ally can also be targeted.
            foes = [
                label
                for label, foe in (
                    ("a", battle.opponent.slot_a),
                    ("b", battle.opponent.slot_b),
                )
                if foe.active.is_alive()
                and "commanding" not in foe.active.volatile_statuses
            ]
            if len(foes) != 1:
                return None
            name += f",2,{foes[0]}"
        elif target == "adjacentAlly":
            name += ",1,a" if i else ",1,b"
        elif target in {None, "adjacentAllyOrSelf"}:
            return None
        pair.append(name)
    return tuple(pair)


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
                logger.debug("Skipping target because {} was charging".format(decision))
                decision = "1"
            elif decision == "terastarstorm" and slot.active.terastallized:
                logger.debug(
                    "Skipping target because terastarstorm is being used while terastallized".format()
                )
            elif decision == "outrage" and len(slot.active.moves) != 1:
                logger.debug(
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
