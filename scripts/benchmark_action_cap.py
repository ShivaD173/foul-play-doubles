"""Audit the neural ranks that matter to root selection on frozen M-D positions."""

import argparse
import csv
import gzip
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from config import NeuralSearchOptions, add_neural_options  # noqa: E402
from fp.search.neural import load_model, search  # noqa: E402

FIXTURE = ROOT / "docs/benchmarks/md-action-cap.jsonl.gz"
CUTS = (8, 16, 24, 32)
THRESHOLDS = (75, 80, 85)


def candidate_ranks(visits, percent=75):
    """Return neural ranks meeting the inclusive percentage of the leader's visits."""
    best = max(visits, default=0)
    if best == 0:
        return []
    return [i for i, n in enumerate(visits, 1) if 100 * n >= percent * best]


def summarize(position, arms, opponents):
    """Input order is the neural order before widening, with rank 1 first."""
    visits = [n for _, n in arms]
    leader = max(range(len(arms)), key=visits.__getitem__)
    ranks = candidate_ranks(visits)
    opp = [candidate_ranks(v) for v in opponents if sum(v)]
    row = dict(
        position=position["id"],
        team=position["ours"],
        foe=position["opp"],
        turn=position["turn"],
        legal=len(arms),
        simulations=sum(visits),
        leader_rank=leader + 1 if ranks else None,
        leader_visits=visits[leader],
        leader_action=" | ".join(arms[leader][0]) if ranks else None,
        min_visits_75=(3 * visits[leader] + 3) // 4 if ranks else None,
        candidate_count=len(ranks),
        candidate_ranks=" ".join(map(str, ranks)),
        opponent_samples=len(opp) if opponents else None,
    )
    for k in CUTS:
        row[f"candidates_past_{k}"] = sum(i > k for i in ranks)
        row[f"best_visits_past_{k}"] = max(visits[k:], default=0)
        row[f"opp_samples_past_{k}"] = (
            sum(r[-1] > k for r in opp) if opponents else None
        )
    row["visits_by_rank"] = " ".join(map(str, visits[:64])) if ranks else ""
    return row


def run(position, args, model):
    seed = (
        args.seed
        + position["game"] * 100
        + int(position["side"][-1]) * 10
        + position["turn"]
    )
    result = search(
        position["states"],
        model,
        turn=position["turn"],
        seen=position["seen"],
        schedule=position["schedule"],
        milliseconds=args.search_time_ms,
        iterations=args.iterations,
        seed=seed,
        benchmark_open_root=not args.natural,
    )
    (world,) = result["worlds"]
    arms = [(a.move_choice, a.visits) for a in world.side_one]
    row = summarize(position, arms, result.get("opponent_rank_visits", []))
    row.update(
        root_our_widening=result["root_our_widening"] if args.natural else None,
        root_opp_widening=result["root_opp_widening"] if args.natural else None,
        min_actions=result["min_actions"],
        root_min_actions=result["root_min_actions"] if args.natural else None,
        root_max_actions=result["root_max_actions"],
        mean_depth=result["mean_depth"],
        d3plus=sum(result["depth_counts"][3:]),
        d4plus=sum(result["depth_counts"][4:]),
        elapsed_ms=result["elapsed_ms"],
        tried=result["root_actions_visited"][0],
    )
    return row


def report(rows, max_actions):
    searched = [r for r in rows if r["simulations"]]
    visits = [list(map(int, r["visits_by_rank"].split())) for r in searched]
    for percent in THRESHOLDS:
        ranks = [candidate_ranks(v, percent) for v in visits]
        print(
            f"\n{len(searched)} searches, {sum(map(len, ranks))} actions "
            f"at >={percent}% of the most visits per position"
        )
        print(
            " Cut   Legal beyond   Tried beyond   Any beyond   All beyond   Actions beyond   Leader beyond"
        )
        for k in CUTS:
            if k >= max_actions:
                continue  # A capped search cannot test ranks above its own cap.
            print(
                f"{k:4d} {sum(r['legal'] > k for r in searched):14d}"
                f" {sum(any(v[k:]) for v in visits):14d}"
                f" {sum(r[-1] > k for r in ranks):12d}"
                f" {sum(r[0] > k for r in ranks):12d}"
                f" {sum(i > k for r in ranks for i in r):16d}"
                f" {sum(r['leader_rank'] > k for r in searched):15d}"
            )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_neural_options(parser, live=False)
    parser.set_defaults(
        neural_max_actions=32,
        neural_opp_widening=0.30,
        neural_virtual_loss=0.05,
        neural_batch_size=64,
    )
    parser.add_argument("--positions", type=Path, default=FIXTURE)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--only", nargs="+", help="Restrict to position IDs in the fixture"
    )
    parser.add_argument(
        "--seed", type=int, default=42, help="Base for per-position seeds"
    )
    budget = parser.add_mutually_exclusive_group()
    budget.add_argument("--iterations", type=int, default=0)
    budget.add_argument("--search-time-ms", type=int, default=0)
    parser.add_argument(
        "--natural",
        action="store_true",
        help="Use normal progressive widening at the root as well as below it",
    )
    args = parser.parse_args()
    if not args.natural and (
        args.neural_root_our_widening is not None
        or args.neural_root_opp_widening is not None
        or args.neural_root_min_actions is not None
    ):
        print(
            "Opening the entire root prefix. Use --natural to apply root exponents and minimum.",
            file=sys.stderr,
        )
    if args.vl_sweep:
        parser.error("Use one --neural-virtual-loss per audit")
    if args.iterations < 0 or args.search_time_ms < 0:
        parser.error("Budgets must be nonnegative")
    if not (args.iterations or args.search_time_ms):
        args.iterations = 512
    with gzip.open(args.positions, "rt") as f:
        positions = [
            p for p in map(json.loads, f) if not args.only or p["id"] in args.only
        ]
    if not positions or set(args.only or []) - {p["id"] for p in positions}:
        parser.error("Missing requested position or empty input")
    import fp_neural

    if getattr(fp_neural, "SEARCH_API_VERSION", 0) < 9:
        parser.error("Run make neural to rebuild the action cap benchmark")
    model = load_model(
        args.neural_checkpoint,
        args.neural_precision,
        args.neural_threads,
        args.neural_device,
        args.neural_batch_size,
        options=NeuralSearchOptions.from_args(args),
    )
    rows = []
    with args.output.open("w", newline="") as f:
        for position in positions:
            row = run(position, args, model)
            if not rows:
                writer = csv.DictWriter(f, fieldnames=list(row), lineterminator="\n")
                writer.writeheader()
            writer.writerow(row)
            f.flush()
            rows.append(row)
            print(
                f"{len(rows)}/{len(positions)} {row['position']} leader rank {row['leader_rank']}",
                flush=True,
            )
    report(rows, args.neural_root_max_actions or args.neural_max_actions)


if __name__ == "__main__":
    main()
