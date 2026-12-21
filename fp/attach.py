"""Join a player's existing Showdown battle and coach from the private feed."""

import json
import re
from time import monotonic

import constants
from config import FoulPlayConfig
from data.mods.apply_mods import apply_mods
from data.pkmn_sets import SmogonSets
from fp.battle import Battle
from fp.battle_modifier import process_battle_updates, update_battle
from fp.coach import advise
from fp.live_decision import BattleInbox, choice_sent, superseding_events
from fp.helpers import calculate_stats
from fp.search.poke_engine_helpers import check_md_engine
from teams.team_converter import packed_to_dict


ROOM = re.compile(r"battle-(gen9championsvgc2026regm[cd](?:bo3)?)-[a-z0-9-]+")
STATS = ("hp", "atk", "def", "spa", "spd", "spe")


def _select_room(games, format_id, wanted):
    rooms = [
        room
        for room in games
        if (match := ROOM.fullmatch(room))
        and (not format_id or match[1] == format_id)
        and (not wanted or room == wanted)
    ]
    if len(rooms) > 1:
        raise ValueError(
            "Multiple active battles. Use --battle-room with one of " + ", ".join(rooms)
        )
    return rooms[0] if rooms else None


def _stat_points(mon):
    # OTS reveals nature but omits stat points. Use the exact private stats to
    # recover investment for simulated Mega Evolutions. Rounding can leave two
    # possible values for the lowered stat, so prefer the smaller one.
    values = [
        calculate_stats(mon.base_stats, mon.level, evs=(i,) * 6, nature=mon.nature)
        for i in range(33)
    ]
    stats = {**mon.stats, constants.HITPOINTS: mon.max_hp}
    keys = [constants.STAT_ABBREVIATION_LOOKUPS.get(k, k) for k in STATS]
    return tuple(
        next((i for i, row in enumerate(values) if row[key] == stats[key]), old)
        for key, old in zip(keys, mon.evs)
    )


def _restore(room, history, req):
    """Replay public events in turn order, then overlay the current private team."""
    side = req["side"]
    player = side["id"]
    foe = constants.ID_LOOKUP[player]
    sheets = {}
    names = {}
    for line in history:
        if line.startswith("|showteam|"):
            _, _, slot, packed = line.split("|", 3)
            sheets[slot] = packed
        elif line.startswith("|player|"):
            _, _, slot, name, *_ = line.split("|")
            names[slot] = name
    if player not in sheets or foe not in sheets:
        raise ValueError("Coach attachment requires open team sheets for both players.")

    battle = Battle(room)
    battle.generation = "gen9"
    battle.battle_type = constants.STANDARD_BATTLE
    battle.user.name, battle.opponent.name = player, foe
    battle.opponent.account_name = names.get(foe)
    battle.opponent.from_packed_string(sheets[foe])
    if req.get("teamPreview"):
        battle.preview_started_at = monotonic()
        battle.user.initialize_first_turn_user_from_json(req)
        battle.user.apply_own_team_data(packed_to_dict(sheets[player]))
        for slot in (battle.user.slot_a, battle.user.slot_b):
            if slot.active is not None:
                battle.user.reserve.append(slot.active)
                slot.active = None
        battle.user.reserve.sort(key=lambda p: p.index)
    else:
        battle.user.from_packed_string(sheets[player])

    SmogonSets.initialize(FoulPlayConfig.pokemon_format, battle)
    if not req.get("teamPreview"):
        start = next(
            (i for i, line in enumerate(history) if line.rstrip("|") == "|start"), None
        )
        if start is None:
            raise ValueError("Showdown did not supply the start of this battle.")
        for line in history[start + 1 :]:
            battle.msg_list.append(line)
            if line.startswith("|turn|"):
                process_battle_updates(battle)
        process_battle_updates(battle)
        # Keep the real moves even when the current menu is just Recharge.
        battle.user.update_from_request_json({"side": side})
    for mon in [
        battle.user.slot_a.active,
        battle.user.slot_b.active,
        *battle.user.reserve,
    ]:
        if mon and mon.known_nature:
            mon.evs = _stat_points(mon)
    return battle


async def _watch(client, room):
    inbox = BattleInbox(client, read_only=True)
    battle = None
    pending = []
    waiting_preview = None
    print(f"Attaching to {room}", flush=True)
    await client.join_room(room)
    while True:
        message = await inbox.next_message()
        header, _, body = message.partition("\n")
        if header != ">" + room:
            continue
        lines = body.splitlines()
        if any(line.startswith("|noinit|") for line in lines):
            raise RuntimeError(f"Showdown could not join {room}.")
        if any(
            line.startswith(("|win|", "|tie|", "|deinit")) or line == "|tie"
            for line in lines
        ):
            print(f"Battle ended | {room}", flush=True)
            return
        sent = choice_sent(message)
        if waiting_preview and sent:
            waiting_preview = waiting_preview[0], True
        # In a new game both players can agree to show sheets after the
        # initial preview request. A reconnect normally supplies them first.
        if waiting_preview and any(line.startswith("|showteam|") for line in lines):
            if not any(line.startswith(("|request|", "|start")) for line in lines):
                preview, already_sent = waiting_preview
                lines.append(preview)
                sent |= already_sent
        for index, line in enumerate(lines):
            if not line.startswith("|request|"):
                pending.append(line)
                if line.rstrip("|") == "|start":
                    waiting_preview = None
                continue
            raw = line.removeprefix("|request|")
            if not raw or raw == "null":
                continue
            req = json.loads(raw)
            if battle is None:
                if req.get("teamPreview") and not all(
                    any(event.startswith(f"|showteam|{side}|") for event in pending)
                    for side in ("p1", "p2")
                ):
                    if not waiting_preview:
                        print("Waiting for open team sheets in Showdown.", flush=True)
                    waiting_preview = line, sent
                    continue
                waiting_preview = None
                battle = _restore(room, pending, req)
                pending.clear()
            elif battle.rqid == req["rqid"] and not req.get("update"):
                continue
            elif req.get("teamPreview"):
                battle.preview_started_at = monotonic()
            battle.msg_list.extend(pending)
            pending.clear()
            actionable = update_battle(battle, line)
            battle.team_preview = bool(req.get("teamPreview"))
            if actionable and not sent:
                if not superseding_events(lines[index + 1 :], battle.rqid):
                    await advise(battle, inbox)
            else:
                print("Waiting for your next decision.", flush=True)


async def attach(client):
    """Use the authenticated account's game list. Never submit battle commands."""
    cfg = FoulPlayConfig
    requested_format = cfg.pokemon_format
    finished = set()
    series = None
    if cfg.battle_room and not ROOM.fullmatch(cfg.battle_room):
        raise ValueError("--battle-room needs a Champions M-C or M-D battle ID.")
    print(
        "Waiting for an active Champions M-C or M-D battle on this account.", flush=True
    )
    while True:
        message = await client.receive_message()
        if message.startswith(">"):
            continue
        for line in message.splitlines():
            if line.startswith("|nametaken|"):
                raise RuntimeError("Showdown rejected the account login.")
            if not line.startswith("|updatesearch|"):
                continue
            games = json.loads(line.removeprefix("|updatesearch|")).get("games") or {}
            if series and series not in games:
                return
            room = _select_room(
                games.keys() - finished, requested_format, cfg.battle_room
            )
            if not room:
                continue
            cfg.pokemon_format = ROOM.fullmatch(room)[1]
            parents = [
                g for g in games if g.startswith(f"game-bestof3-{cfg.pokemon_format}-")
            ]
            if not cfg.battle_room and len(parents) == 1:
                series = parents[0]
                requested_format = cfg.pokemon_format
            apply_mods(cfg.pokemon_format)
            if cfg.pokemon_format.removesuffix("bo3") == "gen9championsvgc2026regmd":
                check_md_engine()
            await _watch(client, room)
            finished.add(room)
            if not series:
                return
            print(
                "Waiting for the next game in this set. Ready up in Showdown.",
                flush=True,
            )
