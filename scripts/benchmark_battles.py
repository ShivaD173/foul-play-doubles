"""Play paired neural vs standard Foul Play games in local Pokémon Showdown."""

import argparse
import asyncio
from concurrent.futures import ProcessPoolExecutor
from itertools import combinations, cycle, islice
import json
import logging
from multiprocessing import get_context
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
from time import monotonic, perf_counter

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import constants  # noqa: E402
from config import FoulPlayConfig as cfg, NeuralSearchOptions, add_neural_options  # noqa: E402
from data.mods.apply_mods import apply_mods  # noqa: E402
from data.pkmn_sets import SmogonSets, get_default_sets  # noqa: E402
from fp.battle import Battle  # noqa: E402
from fp.battle_modifier import update_battle  # noqa: E402
from fp.run_battle import async_pick_move, async_pick_move_teampreview  # noqa: E402
from fp.search.executor import warmup_preview_workers  # noqa: E402
from fp.search.neural import warmup_live_search  # noqa: E402
from fp.search.poke_engine_helpers import check_md_engine  # noqa: E402

FORMAT = "gen9championsvgc2026regmd"
DEFAULT_SIM = ROOT.parent / "openVGCengine/vendor/pokemon-showdown/dist/sim"
if not (DEFAULT_SIM / "index.js").is_file():
    DEFAULT_SIM = ROOT.parent / "pokemon-showdown/dist/sim"
DEFAULT_TEAM_DIR = ROOT / "scripts/benchmark_teams/hibiki-md"


def configure(args, neural):
    # Each player owns a separate process for the client config and spread filters.
    logging.basicConfig(level=logging.WARNING if args.verbose else logging.ERROR)
    cfg.pokemon_format = FORMAT
    cfg.parallelism = args.search_parallelism
    cfg.search_time_ms = args.search_time_ms
    apply_mods(FORMAT)
    check_md_engine()
    warmup_preview_workers(cfg.parallelism)
    if neural:
        cfg.neural_checkpoint = args.neural_checkpoint
        cfg.neural_search_options = NeuralSearchOptions.from_args(args)
        for key in (
            "device",
            "threads",
            "precision",
            "batch_size",
            "samples",
            "samples_per_bring",
        ):
            setattr(cfg, "neural_" + key, getattr(args, "neural_" + key))
        warmup_live_search()


def new_battle(view, usage):
    req = view["request"]
    battle = Battle("battle-" + FORMAT + "-local")
    battle.preview_started_at = monotonic()
    battle.generation = "gen9"
    battle.battle_type = constants.STANDARD_BATTLE
    battle.user.initialize_first_turn_user_from_json(req)
    battle.user.apply_own_team_data(view["team"])
    battle.opponent.name = constants.ID_LOOKUP[battle.user.name]
    sheet = next(
        line
        for line in view["events"]
        if line.startswith(f"|showteam|{battle.opponent.name}|")
    )
    battle.opponent.from_packed_string(sheet.split("|", 3)[3])
    if usage:
        SmogonSets.initialize(FORMAT, battle)
    else:
        SmogonSets.pkmn_mode = FORMAT
        SmogonSets.pkmn_speed_ranges.clear()
        SmogonSets.pkmn_sets = {
            p.name: get_default_sets(champions=True) for p in battle.opponent.reserve
        }
    for slot in (battle.user.slot_a, battle.user.slot_b):
        if slot.active is not None:
            battle.user.reserve.append(slot.active)
            slot.active = None
    battle.user.reserve.sort(key=lambda p: p.index)
    return battle


async def preview(battle, lineup):
    # Preview uses the same standard MCTS in both bots. Reuse its four picks
    # for the rematch so a different lead cannot decide the comparison.
    if lineup is None:
        battle.team_preview = True
        leads, omitted = await async_pick_move_teampreview(battle)
        battle.team_preview = False
        lineup = "team " + "".join(
            str(p.index)
            for lead in (True, False)
            for p in battle.user.reserve
            if p.name not in omitted and (p.name in leads) == lead
        )
    return lineup


def _decide(view, seed, lineup, usage):
    global battle
    random.seed(seed)
    req = view["request"]
    if req.get("teamPreview"):
        battle = new_battle(view, usage)
        return asyncio.run(preview(battle, lineup))
    battle.msg_list.extend(view["events"])
    if not update_battle(battle, "|request|" + json.dumps(req)):
        return None
    return ",".join(asyncio.run(async_pick_move(battle)))


def decide(view, seed, lineup, usage):
    before = perf_counter()
    choice = _decide(view, seed, lineup, usage)
    return choice, round(1000 * (perf_counter() - before), 1) if choice else None


def play(args, players, teams, seed, neural_side, preview_choices):
    rng = random.Random(seed)
    message = dict(
        format=FORMAT,
        seed=[rng.randrange(65536) for _ in range(4)],
        exports=[path.read_text() for path in teams],
    )
    log = []
    decisions = []
    started = perf_counter()
    cmd = ["node", str(ROOT / "scripts/battle_referee.cjs"), str(args.showdown_sim)]
    with subprocess.Popen(
        cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    ) as ref:
        while True:
            print(json.dumps(message), file=ref.stdin, flush=True)
            line = ref.stdout.readline()
            if not line:
                raise RuntimeError(
                    "Showdown stopped before a result. See the referee error above."
                )
            frame = json.loads(line)
            log.extend(frame["log"])
            if frame["ended"]:
                break
            message = []
            times = []
            # Each preview uses half a pool. Overlap them, but keep full
            # turn searches sequential so the engines don't compete for CPU.
            tasks = (
                players["neural" if i == neural_side else "standard"].submit(
                    decide, view, rng.getrandbits(64), preview_choices[i], args.usage
                )
                for i, view in enumerate(frame["views"])
            )
            is_preview = all(v["request"].get("teamPreview") for v in frame["views"])
            if is_preview:
                tasks = list(tasks)
            for i, task in enumerate(tasks):
                choice, elapsed = task.result()
                if is_preview:
                    preview_choices[i] = choice
                times.append(elapsed)
                message.append(choice)
            decisions.append(
                dict(turn=frame["turn"], choices=message, elapsed_ms=times)
            )
            if args.verbose:
                print(f"Turn {frame['turn']}  {message}", flush=True)
    winner = frame.get("winner")
    result = "draw"
    if winner:
        result = "neural" if winner == f"p{neural_side + 1}" else "standard"
    return dict(
        seed=seed,
        teams=list(map(str, teams)),
        neural_side=f"p{neural_side + 1}",
        preview=list(preview_choices),
        winner=result,
        turns=frame["turn"],
        seconds=round(perf_counter() - started, 2),
        decisions=decisions,
        log=log,
    )


def team_files(folder):
    return sorted(
        p
        for p in folder.iterdir()
        if p.is_file()
        and not p.name.startswith(".")
        and p.suffix.lower() in {".team", ".txt"}
    )


def matchups(args):
    if args.team_dir is None:
        yield from islice(cycle(combinations(args.teams, 2)), args.pairs)
        return
    for pair in range(args.pairs):
        # Separate RNG from Showdown so a logged pair seed reproduces the draw.
        rng = random.Random(f"teams:{args.seed + pair}")
        yield rng.choice(args.teams), rng.choice(args.teams)


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "teams",
        type=Path,
        nargs="*",
        help="Cycle through matchups between these explicit Showdown team files",
    )
    parser.add_argument(
        "--team-dir",
        type=Path,
        help="Draw each side independently from .team and .txt files (default: Hibiki's 30 M-D teams)",
    )
    parser.add_argument(
        "--showdown-sim", type=Path, default=os.environ.get("SHOWDOWN_SIM", DEFAULT_SIM)
    )
    parser.add_argument(
        "--pairs",
        type=int,
        default=1,
        help="Number of two-game pairs, swapping teams for each rematch",
    )
    parser.add_argument(
        "--seed", type=int, help="First pair seed (random for directory draws)"
    )
    parser.add_argument("--search-time-ms", type=int, default=1000)
    parser.add_argument("--search-parallelism", type=int, default=4)
    parser.add_argument(
        "--usage", action="store_true", help="Enable normal online spread lookups"
    )
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument(
        "--output", type=Path, help="Append each result and public battle log as JSONL"
    )
    add_neural_options(parser, live=True)
    parser.set_defaults(
        neural_device="auto",
        neural_opp_widening=0.30,
        neural_checkpoint=str(ROOT.parent / "openVGCengine/models/ckpt_87000.pt"),
    )
    args = parser.parse_args()
    if args.pairs < 1 or args.search_time_ms < 1 or args.neural_threads < 1:
        parser.error("pairs, time and thread count must be positive")
    if args.search_parallelism < 4:
        parser.error(
            "Standard MCTS needs at least four workers to run its four samples in one time budget"
        )
    if not args.teams:
        args.team_dir = args.team_dir or DEFAULT_TEAM_DIR
        if not args.team_dir.is_dir():
            parser.error(f"Team directory not found: {args.team_dir}")
        args.teams = team_files(args.team_dir)
        if not args.teams:
            parser.error(f"No .team or .txt files in {args.team_dir}")
    elif args.team_dir is not None:
        parser.error("Choose either --team-dir or explicit team files")
    elif len(args.teams) < 2 or not all(p.is_file() for p in args.teams):
        parser.error("Provide at least two existing Showdown team files")
    if args.seed is None:
        args.seed = random.SystemRandom().getrandbits(32) if args.team_dir else 0
    if not Path(args.neural_checkpoint).is_file():
        parser.error("Set --neural-checkpoint to the path to ckpt_87000.pt")
    if not shutil.which("node"):
        parser.error("Install Node.js 22.18+ to run the local Showdown referee")
    if not (args.showdown_sim / "index.js").is_file():
        parser.error(
            "Set --showdown-sim to a built M-D Pokémon Showdown dist/sim directory. See docs/neural-search.md#head-to-head-battles"
        )
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
    return args


def run(args, players):
    scores = dict(neural=0, standard=0, draw=0)
    pair_scores = [0, 0, 0]
    for pair, teams in enumerate(matchups(args)):
        preview_choices = [None, None]
        margin = 0
        print(
            f"Pair {pair + 1}/{args.pairs}  seed={args.seed + pair}  {teams[0].name} vs {teams[1].name}",
            flush=True,
        )
        for side in (pair % 2, 1 - pair % 2):
            game = play(args, players, teams, args.seed + pair, side, preview_choices)
            if args.output:
                with args.output.open("a") as out:
                    print(
                        json.dumps(dict(game, settings=vars(args)), default=str),
                        file=out,
                    )
            scores[game["winner"]] += 1
            margin += {"neural": 1, "standard": -1, "draw": 0}[game["winner"]]
            total = sum(scores.values())
            print(
                f"Game {total}  neural={game['neural_side']}  winner={game['winner']}  "
                f"{game['turns']} turns  {game['seconds']:.1f}s  "
                f"Neural W-L-D {scores['neural']}-{scores['standard']}-{scores['draw']}  "
                f"win rate {scores['neural'] / total:.1%}",
                flush=True,
            )
        pair_scores[0 if margin > 0 else 1 if margin < 0 else 2] += 1
    print(
        f"Neural across pairs: {pair_scores[0]} won, {pair_scores[1]} lost, {pair_scores[2]} tied"
    )


def main():
    args = parse_args()
    print(
        f"M-D | {args.pairs * 2} games | {args.search_time_ms} ms per decision | "
        f"{len(args.teams)} teams ({'random' if args.team_dir else 'cycle'}) | "
        f"spreads={'usage' if args.usage else 'offline defaults'}",
        flush=True,
    )

    def player():
        return ProcessPoolExecutor(1, mp_context=get_context("spawn"))

    with player() as neural, player() as standard:
        for ready in (
            neural.submit(configure, args, True),
            standard.submit(configure, args, False),
        ):
            ready.result()
        run(args, dict(neural=neural, standard=standard))


if __name__ == "__main__":
    main()
