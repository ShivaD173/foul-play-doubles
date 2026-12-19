"""Display the bot's final policy without choosing or submitting an action."""

import asyncio
from copy import deepcopy

from data import all_move_json, pokedex
from fp.battle import Pokemon
from fp.search import main
from fp.search.helpers import format_decision, requested_choice


def _name(species):
    return pokedex.get(species, {}).get("name", species).title()


def _group_preview(policy):
    """Sum equivalent lineups, displaying the most likely order for each."""
    lineups = {}
    for pair, probability in policy:
        leads, omitted = zip(*(choice.split(",") for choice in pair))
        key = frozenset(leads), frozenset(omitted)
        # The final policy is sorted by probability, so keep its first order.
        first, total = lineups.get(key, (pair, 0.0))
        lineups[key] = first, total + probability
    return sorted(lineups.values(), key=lambda row: row[1], reverse=True)


def _preview(battle, pair):
    # Each preview action encodes one lead and one Pokémon left behind.
    leads, omitted = zip(*(choice.split(",") for choice in pair))
    bench = [p.name for p in battle.user.reserve if p.name not in leads + omitted]
    return f"Lead {' + '.join(map(_name, leads))}  |  Bring {' + '.join(map(_name, bench))} in back"


def _move(battle, slot, action):
    actor = _name(slot.active.name)
    action = requested_choice(battle, slot, action)
    if action.startswith("switch "):
        return f"{actor} → switch to {_name(action.split()[1])}"
    if action == "No Move":
        return f"{actor} → pass"

    # Use the same targeting and transformation rules as the live client.
    _, move, *args = format_decision(battle, slot, action).split()
    name = all_move_json.get(action.split(",")[0], {}).get("name", move)
    if "mega" in args:
        actor += " (Mega)"
    if "terastallize" in args:
        actor += " (Tera)"
    if args and args[0] in {"1", "2", "-1", "-2"} and move != "recharge":
        target = int(args[0])
        side = battle.opponent if target > 0 else battle.user
        other = side.slot_a if abs(target) == 1 else side.slot_b
        label = "foe" if target > 0 else "ally"
        name += f" → {_name(other.active.name)} ({label} {abs(target)})"
    return f"{actor} → {name}"


async def advise(battle):
    if battle.team_preview:
        search = main.search_team_preview
        phase = "Team preview"
    else:
        # Preview recommendations are hypothetical. After the opening switches,
        # Showdown's private request identifies the two actual reserves.
        if len(battle.user.reserve) > 2:
            reserves = [
                Pokemon.from_switch_string(p["details"]).name
                for p in battle.request_json["side"]["pokemon"]
                if not p["active"]
            ]
            battle.user.reserve = [
                p
                for p in battle.user.reserve
                if p.name in reserves or p.base_name in reserves
            ]
        battle = deepcopy(battle)
        battle.user.update_from_request_json(battle.request_json)
        search = main.search_turn
        phase = f"Turn {battle.turn}"
        if any(battle.force_switch):
            phase += " (forced switch)"

    results = await asyncio.to_thread(search, battle)
    lines = [f"Coach | {phase} | Bot selection probability"]
    policy = main.selection_probabilities(results)
    if battle.team_preview:
        policy = _group_preview(policy)
    shown = policy[:5] if battle.team_preview else policy
    for pair, probability in shown:
        if battle.team_preview:
            text = _preview(battle, pair)
        else:
            text = "  |  ".join(
                _move(battle, slot, action)
                for slot, action in zip((battle.user.slot_a, battle.user.slot_b), pair)
            )
        lines.append(f"  {probability:7.2%}  {text}")
    if len(shown) < len(policy):
        remaining = policy[len(shown) :]
        mass = sum(probability for _, probability in remaining)
        lines.append(f"  {mass:7.2%}  Other lineups ({len(remaining)})")
    print("\n".join(lines), flush=True)
