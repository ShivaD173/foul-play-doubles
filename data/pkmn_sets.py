from __future__ import annotations

import itertools
from pathlib import Path
from time import monotonic
import random
from dataclasses import dataclass

import requests
from dateutil import relativedelta
from datetime import datetime
import os
import json
import logging
from typing import Optional


import constants
from config import FoulPlayConfig, VERBOSE
from data import all_move_json, pokedex, pikalytics
from data.usage import fetch_usage
from fp.battle import Pokemon, Battler, Battle, StatRange
from fp.helpers import calculate_stats, is_champions, natures
from fp.helpers import normalize_name

PWD = os.path.dirname(os.path.abspath(__file__))
SMOGON_CACHE_DIR = os.path.join(PWD, "smogon_stats_cache")
os.makedirs(SMOGON_CACHE_DIR, exist_ok=True)

OTHER_STRING = "other"
MOVES_STRING = "moves"
ITEM_STRING = "items"
SPREADS_STRING = "spreads"
ABILITY_STRING = "abilities"
TERA_TYPE_STRING = "tera_types"
EFFECTIVENESS = "effectiveness"
TEAMMATES = "teammates"
RAW_COUNT = "raw_count"


logger = logging.getLogger(__name__)
PWD = os.path.dirname(os.path.abspath(__file__))


def spreads_are_alike(s1, s2, threshold=48):
    if s1[0] != s2[0]:
        return False

    s1 = [int(v) for v in s1[1].split(",")]
    s2 = [int(v) for v in s2[1].split(",")]

    diff = [abs(i - j) for i, j in zip(s1, s2)]

    return all(v <= threshold for v in diff)


def get_default_sets(*, champions=False):
    natures = [
        "adamant",
        "jolly",
        "modest",
        "timid",
        "bold",
        "impish",
        "calm",
        "careful",
    ]
    evs = [
        # bulky
        (252, 0, 0, 0, 4, 252),
        (252, 0, 252, 0, 4, 0),
        (252, 0, 200, 0, 56, 0),
        (252, 0, 4, 0, 252, 0),
        (252, 0, 56, 0, 200, 0),
        (200, 0, 0, 0, 56, 252),
        (200, 0, 56, 0, 0, 252),
        (200, 0, 252, 0, 56, 0),
        (200, 0, 56, 0, 252, 0),
        # physically offensive
        (0, 252, 0, 0, 4, 252),
        (52, 252, 0, 0, 4, 200),
        (104, 252, 0, 0, 4, 200),
        (52, 200, 0, 0, 4, 252),
        (104, 200, 0, 0, 4, 200),
        (156, 200, 0, 0, 4, 200),
        # specially offensive
        (0, 0, 0, 252, 4, 252),
        (52, 0, 0, 252, 4, 200),
        (104, 0, 0, 252, 4, 148),
        (52, 0, 0, 200, 4, 252),
        (104, 0, 0, 200, 4, 200),
        (156, 0, 0, 200, 4, 148),
    ]

    if champions:
        # Only these legacy templates are in EVs. Usage data already contains
        # Champions points. Convert the level-50 stat gains and skip overspends.
        evs = [tuple((v + 4) // 8 for v in spread) for spread in evs]
        evs = [spread for spread in evs if sum(spread) <= 66]

    ret = []
    for nature, ev in itertools.product(natures, evs):
        ret.append(
            PokemonSpread(
                nature=nature,
                evs=tuple(ev),
                count=1,
            )
        )
    return ret


@dataclass
class PokemonSpread:
    nature: str
    evs: tuple[int, ...] | list[int]
    count: float

    def spread_makes_sense(self, pkmn: Pokemon):
        if pkmn.known_nature and self.nature != pkmn.known_nature:
            return False
        investment_threshold = 6 if is_champions() else 50
        if (
            self.evs[3] > investment_threshold
            or natures[self.nature]["plus"] == constants.SPECIAL_ATTACK
        ):
            has_special_move = any(
                all_move_json.get(mv.name, {}).get(constants.CATEGORY, "")
                == constants.SPECIAL
                for mv in pkmn.moves
            )
            if not has_special_move:
                return False

        if (
            self.evs[1] > investment_threshold
            or natures[self.nature]["plus"] == constants.ATTACK
        ):
            has_physical_move = any(
                all_move_json.get(mv.name, {}).get(constants.CATEGORY, "")
                == constants.PHYSICAL
                for mv in pkmn.moves
            )
            if not has_physical_move:
                return False

        stats = calculate_stats(
            pkmn.base_stats,
            pkmn.level,
            evs=self.evs,
            nature=self.nature,
        )
        return pkmn.speed_range.min <= stats[constants.SPEED] <= pkmn.speed_range.max


def find_pkmn(pkmn_name: str, pkmn_list: list[Pokemon]):
    for pkmn in pkmn_list:
        if pkmn.name == pkmn_name or normalize_name(pkmn.name) == normalize_name(
            pkmn_name
        ):
            return pkmn

    for pkmn in pkmn_list:
        if normalize_name(pokedex[pkmn.name].get("baseSpecies", "")) == normalize_name(
            pkmn_name
        ):
            return pkmn
        if normalize_name(pokedex[pkmn.name].get("battleOnly", "")) == normalize_name(
            pkmn_name
        ):
            return pkmn
        if pkmn_name in [
            normalize_name(n) for n in pokedex[pkmn.name].get("otherFormes", "")
        ]:
            return pkmn


class _SmogonSets:
    def __init__(self):
        self.current_pkmn_sets_url = ""
        self.raw_pkmn_sets = {}
        self.all_pkmn_counts = {}
        self.pkmn_sets = {}
        self.pkmn_speed_ranges = {}
        self.pkmn_mode = "uninitialized"
        self._missing_reports = {}
        self._usage_deadline = None

    @staticmethod
    def _lookup_names_for_pokemon(pkmn: Pokemon):
        name = normalize_name(pkmn.name)
        info = pokedex[name]
        base = normalize_name(info.get("baseSpecies", name))
        names = {name, base}
        # A known regional/alternate forme cannot choose another forme's Mega.
        for forme in pokedex[base].get("otherFormes", []):
            forme = normalize_name(forme)
            data = pokedex.get(forme, {})
            if normalize_name(data.get("battleOnly", base)) != name:
                continue
            if not any(
                part.startswith("Mega") for part in data.get("forme", "").split("-")
            ):
                continue
            required_item = normalize_name(data.get("requiredItem", ""))
            required_move = normalize_name(data.get("requiredMove", ""))
            matching_item = bool(required_item) and required_item == pkmn.item
            matching_move = (
                bool(required_move) and pkmn.get_move(required_move) is not None
            )
            if pkmn.item == constants.UNKNOWN_ITEM or matching_item or matching_move:
                names.add(forme)
        return names

    def _get_smogon_stats_json(self, smogon_stats_url):
        mode = smogon_stats_url.split("/")[-1].removesuffix("-0.json")
        md = self.pkmn_mode in pikalytics.MD_FORMATS
        for url in (
            smogon_stats_url,
            self._get_smogon_stats_file_name(mode, month_delta=2),
        ):
            # Keep the report month and format separate, including fallback data.
            _, month, _, filename = url.rsplit("/", 3)
            cache = Path(SMOGON_CACHE_DIR) / f"{month}-{filename}"
            try:
                return json.loads(cache.read_text())
            except (OSError, ValueError):
                pass
            if md and self._missing_reports.get(url, 0) > monotonic():
                continue
            try:
                response = fetch_usage(
                    url, timeout=3 if md else None, deadline=self._usage_deadline
                )
                if response.status_code == 404:
                    if md:
                        self._missing_reports[url] = monotonic() + 3600
                        continue
                    if url == smogon_stats_url:
                        continue
                response.raise_for_status()
                infos = response.json()["data"]
            except (requests.RequestException, KeyError, ValueError) as exc:
                if not md and not (
                    self._usage_deadline is not None
                    and isinstance(exc, requests.Timeout)
                ):
                    raise
                logger.warning("Could not read %s: %s", url, exc)
                return {}
            try:
                cache.write_text(json.dumps(infos))
            except OSError as exc:
                logger.debug("Could not cache Smogon data: %s", exc)
            return infos
        return {}

    def _get_pokemon_information(
        self, smogon_stats_url, pkmn_names, *, fallback=False
    ) -> dict:
        infos = self._get_smogon_stats_json(smogon_stats_url)
        if not fallback:
            self.all_pkmn_counts.clear()

        # Champions investments use a smaller scale than standard EVs.
        spread_threshold = 6 if "champions" in self.pkmn_mode else 48
        final_infos = {}
        final_effectiveness = {}
        for pkmn_name, pkmn_information in infos.items():
            normalized_name = normalize_name(pkmn_name)
            if fallback and normalized_name not in pkmn_names:
                continue
            self.all_pkmn_counts[normalized_name] = {}
            self.all_pkmn_counts[normalized_name][RAW_COUNT] = pkmn_information[
                "Raw count"
            ]
            self.all_pkmn_counts[normalized_name][TEAMMATES] = {}
            for teammate_name, teammate_count in pkmn_information["Teammates"].items():
                self.all_pkmn_counts[normalized_name][TEAMMATES][
                    normalize_name(teammate_name)
                ] = teammate_count

            # if `pkmn_names` is provided, only find data on pkmn in that list
            if pkmn_names and normalized_name not in pkmn_names:
                continue
            else:
                logger.debug(
                    "Caching usage spreads for {} (lookup only; not a selected battle forme)".format(
                        normalized_name
                    )
                )

            spreads = []
            total_count = pkmn_information["Raw count"]
            final_infos[normalized_name] = {}

            for counter_name, counter_information in pkmn_information[
                "Checks and Counters"
            ].items():
                counter_name = normalize_name(counter_name)
                if counter_name in pkmn_names:
                    if counter_name not in final_effectiveness:
                        final_effectiveness[counter_name] = {}
                    final_effectiveness[counter_name][normalize_name(pkmn_name)] = (
                        round(counter_information["p"], 2)
                    )

            for spread, count in sorted(
                pkmn_information["Spreads"].items(), key=lambda x: x[1], reverse=True
            ):
                percentage = count / total_count
                if percentage > 0:
                    nature, evs = [normalize_name(i) for i in spread.split(":")]
                    evs = evs.replace("/", ",")
                    for sp in spreads:
                        if spreads_are_alike(
                            sp, (nature, evs), threshold=spread_threshold
                        ):
                            sp[2] += percentage
                            break
                    else:
                        spreads.append([nature, evs, percentage])

            final_infos[normalized_name][SPREADS_STRING] = sorted(
                spreads, key=lambda x: x[2], reverse=True
            )[:100]

        for k, v in final_infos.items():
            v[EFFECTIVENESS] = final_effectiveness.get(k, {})

        for k in list(final_infos.keys()):
            v = final_infos[k]
            for other_forme in pokedex[k].get("otherFormes", []):
                if normalize_name(other_forme) not in final_infos and (
                    not pkmn_names or normalize_name(other_forme) in pkmn_names
                ):
                    final_infos[normalize_name(other_forme)] = v
            for other_forme in pokedex[k].get("cosmeticFormes", []):
                if normalize_name(other_forme) not in final_infos and (
                    not pkmn_names or normalize_name(other_forme) in pkmn_names
                ):
                    final_infos[normalize_name(other_forme)] = v

        return final_infos

    def _get_smogon_stats_file_name(self, game_mode, month_delta=1):
        """
        Gets the smogon stats url based on the game mode
        Uses the previous-month's statistics
        """

        if game_mode.endswith("blitz"):
            game_mode = game_mode[:-5]

        # always use the `-0` file - the higher ladder is for noobs
        smogon_url = "https://www.smogon.com/stats/{}-{}/chaos/{}-0.json"

        previous_month = datetime.now() - relativedelta.relativedelta(
            months=month_delta
        )
        year = previous_month.year
        month = "{:02d}".format(previous_month.month)

        return smogon_url.format(year, month, game_mode)

    def _pokemon_set_makes_sense(self, pkmn: Pokemon, pkmn_set: PokemonSpread):
        # without a large amount in an offensive stat life orb and expert belt don't make sense
        minimum = 25 if "champions" in self.pkmn_mode else 200
        if pkmn.item in ["lifeorb", "expertbelt"] and (
            pkmn_set.evs[1] < minimum and pkmn_set.evs[3] < minimum
        ):
            return False

        return True

    def _md_fallback(self, opponent):
        missing = {
            normalize_name(p.name): p
            for p in opponent.reserve
            if not self.raw_pkmn_sets.get(normalize_name(p.name), {}).get(
                SPREADS_STRING
            )
        }
        if not missing:
            return self.raw_pkmn_sets

        # Keep sheet-dependent weights local to this battle.
        combined = self.raw_pkmn_sets.copy()
        ranked = pikalytics.get_md_spreads(
            missing.values(), SMOGON_CACHE_DIR, deadline=self._usage_deadline
        )
        if ranked:
            logger.log(
                VERBOSE, "Using Pikalytics M-D ranked spreads for %s", ", ".join(ranked)
            )
            for name, rows in ranked.items():
                combined[name] = {SPREADS_STRING: rows}
        remaining = missing.keys() - ranked.keys()
        if remaining:
            mode = self.pkmn_mode.replace("regmd", "regmc")
            older = self._get_pokemon_information(
                self._get_smogon_stats_file_name(mode), remaining, fallback=True
            )
            if older:
                logger.log(VERBOSE, "Using Smogon M-C spreads for %s", ", ".join(older))
                combined.update(older)
        return combined

    def _initialize(self, raw_pkmn_sets: dict, opponent: Battler):
        self.pkmn_sets.clear()
        self.pkmn_speed_ranges.clear()
        for pkmn in opponent.reserve:
            pkmn_name = normalize_name(pkmn.name)
            if pkmn_name not in raw_pkmn_sets:
                logger.warning("No usage spreads found for %s", pkmn_name)
                continue
            sets = raw_pkmn_sets[pkmn_name]
            pkmn = find_pkmn(pkmn_name, opponent.reserve)
            self.pkmn_sets[pkmn_name] = []
            for spread in sets[SPREADS_STRING]:
                pkmn_set = PokemonSpread(
                    nature=spread[0],
                    evs=tuple(int(i) for i in spread[1].split(",")),
                    count=spread[2],
                )
                if self._pokemon_set_makes_sense(pkmn, pkmn_set):
                    self.pkmn_sets[pkmn_name].append(pkmn_set)
            self.pkmn_sets[pkmn_name] = self._respect_known_nature(
                pkmn, self.pkmn_sets[pkmn_name]
            )
            self.pkmn_sets[pkmn_name].sort(key=lambda x: x.count, reverse=True)
            self.pkmn_speed_ranges[pkmn_name] = StatRange(min=0, max=float("inf"))

    def save_speed_ranges(self, battle: Battle):
        for pkmn in battle.opponent.reserve + [
            battle.opponent.slot_a.active,
            battle.opponent.slot_b.active,
        ]:
            if pkmn is None:
                continue
            pkmn_name = normalize_name(pkmn.name)
            if pkmn_name not in self.pkmn_speed_ranges:
                continue
            speed_range = self.pkmn_speed_ranges[pkmn_name]
            if pkmn.speed_range.min > speed_range.min:
                logger.log(
                    VERBOSE,
                    "Remembering min speed for {}: {}".format(
                        pkmn_name, pkmn.speed_range.min
                    ),
                )
                speed_range.min = pkmn.speed_range.min
            if pkmn.speed_range.max < speed_range.max:
                logger.log(
                    VERBOSE,
                    "Remembering max speed for {}: {}".format(
                        pkmn_name, pkmn.speed_range.max
                    ),
                )
                speed_range.max = pkmn.speed_range.max

    def load_speed_ranges(self, battle: Battle):
        for pkmn in battle.opponent.reserve + [
            battle.opponent.slot_a.active,
            battle.opponent.slot_b.active,
        ]:
            if pkmn is None:
                continue
            pkmn_name = normalize_name(pkmn.name)
            if pkmn_name not in self.pkmn_speed_ranges:
                continue
            speed_range = self.pkmn_speed_ranges[pkmn_name]
            pkmn.speed_range.min = speed_range.min
            pkmn.speed_range.max = speed_range.max
            logger.log(
                VERBOSE,
                "Remembered speed range for {}: {}-{}".format(
                    pkmn_name, pkmn.speed_range.min, pkmn.speed_range.max
                ),
            )

    def initialize(self, pkmn_mode: str, battle: Battle):
        # All sources and retries share at most a third of preview time.
        self._usage_deadline = None
        if getattr(battle, "preview_started_at", None) is not None:
            self._usage_deadline = (
                battle.preview_started_at + FoulPlayConfig.search_time_ms / 3000
            )
        opponent = battle.opponent
        pkmn_names = set()
        for p in (
            battle.opponent.reserve
            + battle.user.reserve
            + [battle.user.slot_a.active, battle.user.slot_b.active]
        ):
            if p is not None:
                pkmn_names.update(self._lookup_names_for_pokemon(p))
        self.pkmn_mode = pkmn_mode
        smogon_stats_url = self._get_smogon_stats_file_name(pkmn_mode)
        if (
            self.current_pkmn_sets_url != smogon_stats_url
            or getattr(self, "lookup_names", None) != pkmn_names
        ):
            self.raw_pkmn_sets = self._get_pokemon_information(
                smogon_stats_url, pkmn_names
            )
            self.current_pkmn_sets_url = smogon_stats_url
        else:
            new_pkmn_names = [p for p in pkmn_names if p not in self.raw_pkmn_sets]
            if new_pkmn_names:
                self.raw_pkmn_sets = self._get_pokemon_information(
                    smogon_stats_url, pkmn_names
                )

        self.lookup_names = pkmn_names
        raw = self.raw_pkmn_sets
        if pkmn_mode in pikalytics.MD_FORMATS:
            raw = self._md_fallback(opponent)
        self._initialize(raw, opponent)

    @staticmethod
    def _respect_known_nature(pkmn: Pokemon, spreads: list[PokemonSpread]):
        if not pkmn.known_nature:
            return spreads
        matching = [spread for spread in spreads if spread.nature == pkmn.known_nature]
        if matching:
            return matching
        # Missing/old usage data must not override a revealed nature. Reuse its
        # EV hypotheses with the known nature; this does not reveal EVs or IVs.
        return [
            PokemonSpread(pkmn.known_nature, spread.evs, spread.count)
            for spread in spreads
        ]

    def get_random_spread(self, pkmn: Pokemon) -> Optional[PokemonSpread]:
        if not self.pkmn_sets:
            logger.warning("Called `predict_set` when pkmn_sets was empty")

        spreads = self.get_pokemon_from_sets(pkmn.name)
        if not spreads:
            return None
        spreads = self._respect_known_nature(pkmn, spreads)

        tries = 0
        while tries < 20:
            pkmn_spread = random.choices(
                spreads, weights=[s.count for s in spreads], k=1
            )[0]
            if pkmn_spread.spread_makes_sense(pkmn):
                return pkmn_spread
            tries += 1

        return random.choices(spreads, weights=[s.count for s in spreads], k=1)[0]

    def get_pokemon_from_sets(self, pkmn_name: str):
        pkmn_sets = self.pkmn_sets.get(pkmn_name)
        if pkmn_sets:
            return pkmn_sets

        battle_only = normalize_name(pokedex[pkmn_name].get("battleOnly", ""))
        pkmn_sets = self.pkmn_sets.get(battle_only)
        if pkmn_sets:
            return pkmn_sets

        base_species = normalize_name(pokedex[pkmn_name].get("baseSpecies", ""))
        pkmn_sets = self.pkmn_sets.get(base_species)
        if pkmn_sets:
            return pkmn_sets

        logger.warning("No sets found for {}, setting default sets".format(pkmn_name))
        self.pkmn_sets[pkmn_name] = get_default_sets(
            champions="champions" in self.pkmn_mode
        )
        return self.pkmn_sets[pkmn_name]


SmogonSets = _SmogonSets()
