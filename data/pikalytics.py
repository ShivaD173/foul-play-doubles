"""In-game Champions doubles usage, published separately for SP and nature."""

from concurrent.futures import ThreadPoolExecutor
import json
import logging
from pathlib import Path
import re
from time import time

import requests

from data import pokedex
from data.usage import fetch_usage
from fp.helpers import natures, normalize_name

logger = logging.getLogger(__name__)
FORMAT = "gen9championsvgc2026regmd"
MD_FORMATS = (FORMAT, FORMAT + "bo3")
STATS = ("hp", "atk", "def", "spa", "spd", "spe")
SHARE = r'\s*<div class="pokedex-inline-right">(\d+(?:\.\d+)?)%</div>'


def parse_usage(html, name):
    # The site can redirect unsupported forms to another species or format.
    title = re.search(r"<title>(.*?) Build: [^<]*Reg M-D", html)
    if not title or normalize_name(title[1]) != name:
        return {}, {}

    spreads = {}
    for line, percent in re.findall(
        r'<div class="pokedex-sp-line">((?:(?!</div>).)*)</div>' + SHARE, html, re.S
    ):
        # Uninvested stats are omitted, and Champions uses points directly.
        pairs = re.findall(r'pokedex-sp-([a-z]+)"><b>(\d{1,2})</b>', line)
        points = {key: int(number) for key, number in pairs}
        if (
            len(points) != line.count("pokedex-sp-stat")
            or not points.keys() <= set(STATS)
            or not 0 < sum(points.values()) <= 66
            or max(points.values()) > 32
            or not 0 < float(percent) <= 100
        ):
            continue
        key = ",".join(str(points.get(stat, 0)) for stat in STATS)
        spreads[key] = float(percent) / 100

    nature_section = html.partition('id="dex_natures_wrapper"')[2].partition("<h2")[0]
    distribution = {
        nature.lower(): float(percent) / 100
        for nature, percent in re.findall(
            r'<div class="pokedex-inline-text-offset">([A-Za-z]+)</div>' + SHARE,
            nature_section,
        )
        if nature.lower() in natures and 0 < float(percent) <= 100
    }
    return spreads, distribution


def _usage(name, cache_dir, deadline):
    cache = Path(cache_dir) / f"pikalytics-{FORMAT}-{name}.json"
    try:
        if time() - cache.stat().st_mtime < 86400:
            return json.loads(cache.read_text())
    except (OSError, ValueError):
        pass

    slug = pokedex[name]["name"].title()
    url = f"https://www.pikalytics.com/pokedex/{FORMAT}/{slug}"
    try:
        response = fetch_usage(url, timeout=3, deadline=deadline)
        if response.status_code != 200:
            return {}, {}
        usage = parse_usage(response.content.decode("utf-8", errors="replace"), name)
    except requests.RequestException as exc:
        logger.debug("Pikalytics request failed for %s: %s", name, exc)
        return {}, {}
    if usage[0]:
        try:
            cache.write_text(json.dumps(usage))
        except OSError as exc:
            logger.debug("Could not cache Pikalytics data: %s", exc)
    return usage


def get_md_spreads(opponents, cache_dir, *, deadline=None):
    """Fetch just the missing opponents once at team preview or attachment."""

    def load(pokemon):
        name = normalize_name(pokemon.name)
        spreads, distribution = _usage(name, cache_dir, deadline)
        # A sheet reveals the nature. Otherwise approximate the joint weights
        # by independence because the ladder publishes only the marginals.
        if pokemon.known_nature:
            distribution = {pokemon.known_nature: 1.0}
        return name, [
            (nature, points, weight * share)
            for nature, share in distribution.items()
            for points, weight in spreads.items()
        ]

    with ThreadPoolExecutor(max_workers=4) as pool:
        return {name: rows for name, rows in pool.map(load, opponents) if rows}
