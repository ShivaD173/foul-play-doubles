"""Join a player's existing Showdown battle and coach from the private feed."""

import asyncio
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
ROOM_UPDATE_TIMEOUT = 5
STATS = ("hp", "atk", "def", "spa", "spd", "spe")


def _game_id(room):
    # Showdown can make a battle or its Bo3 parent private after creating it.
    return re.sub(r"(?<=\d)-[a-z0-9]+pw\Z", "", room)


def _game_lists(message):
    if message.startswith(">"):
        return
    for line in message.splitlines():
        if line.startswith("|nametaken|"):
            raise RuntimeError("Showdown rejected the account login.")
        if line.startswith("|updatesearch|"):
            yield json.loads(line.removeprefix("|updatesearch|")).get("games") or {}


def _select_room(games, format_id, wanted):
    rooms = [
        room
        for room in games
        if (match := ROOM.fullmatch(room))
        and (not format_id or match[1] == format_id)
        and (not wanted or _game_id(room) == _game_id(wanted))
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


async def _battle_frames(client, inbox, room):
    """Follow the same battle through Showdown's private-room handoff."""
    print(f"Attaching to {room}", flush=True)
    await client.join_room(room)
    game_id = _game_id(room)
    joined = False
    deadline = None
    while True:
        if deadline is None:
            message = await inbox.next_message()
        else:
            try:
                message = await asyncio.wait_for(
                    inbox.next_message(), deadline - monotonic()
                )
            except asyncio.TimeoutError as exc:
                raise RuntimeError(
                    f"Showdown could not join {room}. No updated room ID arrived."
                ) from exc
        if not message.startswith(">"):
            # The account update can precede the rejection of the old /join.
            if not joined:
                for games in _game_lists(message):
                    updated = _select_room(games, None, game_id)
                    if updated and updated != room:
                        room = updated
                        print(f"Attaching to {room}", flush=True)
                        await client.join_room(room)
            continue
        header, _, body = message.partition("\n")
        if header != ">" + room:
            # Players can be connected automatically before the account update.
            updated = header[1:]
            if (
                joined
                or not body.startswith("|init|battle")
                or not ROOM.fullmatch(updated)
                or _game_id(updated) != game_id
            ):
                continue
            room = updated
        lines = body.splitlines()
        failure = next((line for line in lines if line.startswith("|noinit|")), None)
        if failure:
            reason, _, detail = failure.removeprefix("|noinit|").partition("|")
            updated = detail.partition("|")[0]
            if (
                reason == "rename"
                and ROOM.fullmatch(updated)
                and _game_id(updated) == game_id
            ):
                # Showdown moves the connection, including any pending preview.
                room = updated
                deadline = None
                continue
            if reason == "nonexistent" and not joined:
                if deadline is None:
                    deadline = monotonic() + ROOM_UPDATE_TIMEOUT
                continue
            raise RuntimeError(f"Showdown could not join {room}. {detail or reason}")
        joined = True
        deadline = None
        yield room, message, lines


async def _watch(client, room):
    inbox = BattleInbox(client, read_only=True)
    battle = None
    pending = []
    waiting_preview = None
    async for room, message, lines in _battle_frames(client, inbox, room):
        if battle is not None:
            battle.battle_tag = room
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
        for games in _game_lists(message):
            if series and series not in {_game_id(g) for g in games}:
                return
            room = _select_room(
                (g for g in games if _game_id(g) not in finished),
                requested_format,
                cfg.battle_room,
            )
            if not room:
                continue
            cfg.pokemon_format = ROOM.fullmatch(room)[1]
            parents = [
                g for g in games if g.startswith(f"game-bestof3-{cfg.pokemon_format}-")
            ]
            if not cfg.battle_room and len(parents) == 1:
                series = _game_id(parents[0])
                requested_format = cfg.pokemon_format
            apply_mods(cfg.pokemon_format)
            if cfg.pokemon_format.removesuffix("bo3") == "gen9championsvgc2026regmd":
                check_md_engine()
            await _watch(client, room)
            finished.add(_game_id(room))
            if not series:
                return
            print(
                "Waiting for the next game in this set. Ready up in Showdown.",
                flush=True,
            )
