"""Display the bot's final policy without choosing or submitting an action."""

import asyncio
from copy import deepcopy

from data import all_move_json, pokedex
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


def _other_leads(shares, shown):
    """Rank unseen lead pairs by total visits, retaining their best-supported back pair."""

    def leads(pair):
        return frozenset(choice.split(",")[0] for choice in pair)

    excluded = {leads(pair) for pair, _ in shown}
    openings = {}
    for pair, share in _group_preview(shares):
        key = leads(pair)
        if key in excluded or not share:
            continue
        best, total = openings.get(key, (pair, 0.0))
        openings[key] = best, total + share
    return sorted(openings.values(), key=lambda row: row[1], reverse=True)[:3]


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


async def advise(battle, inbox=None):
    # A cancelled worker can briefly outlive this request while the live
    # parser is already applying the next turn, including at team preview.
    battle = deepcopy(battle)
    if battle.team_preview:
        search = main.search_team_preview
        phase = "Team preview"
    else:
        battle.user.update_from_request_json(battle.request_json)
        search = main.search_turn
        phase = f"Turn {battle.turn}"
        if any(battle.force_switch):
            phase += " (forced switch)"

    if inbox is None:
        results = await asyncio.to_thread(search, battle)
    else:
        results = await inbox.search(battle, search)
        if results is None:
            return
    lines = [f"Coach | {phase} | Bot selection probability"]
    if battle.team_preview:
        shares = main.visit_shares(results)
        policy = _group_preview(main.selection_from_visits(shares))
    else:
        policy = main.selection_probabilities(results)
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
    if battle.team_preview:
        alternatives = _other_leads(shares, shown)
        if alternatives:
            lines.append(
                "Other leads | MCTS visit share across all back pairs | Most visited back pair"
            )
            for pair, share in alternatives:
                lines.append(f"  {share:7.2%}  {_preview(battle, pair)}")
    print("\n".join(lines), flush=True)
