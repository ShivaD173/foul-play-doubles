"""Optional post-preview search with Foul Play's native shared-tree policy."""

import argparse
from dataclasses import asdict
from copy import deepcopy
from functools import lru_cache
from itertools import combinations
import json
import logging
import random
from pathlib import Path
import secrets
from time import perf_counter

from poke_engine import MctsSideResult

from config import FoulPlayConfig, NeuralSearchOptions, TRACE, add_neural_options
from fp.search.executor import get_neural_executor
from fp.search.main import NeuralMctsResult
from fp.search.poke_engine_helpers import battle_to_poke_engine_state

logger = logging.getLogger(__name__)
OPENING = Path(__file__).resolve().parents[2] / "neural/opening.state"


def tune_batch_size(model, *, live):
    """Measure full searches on a fixed opening before the first timed decision."""
    states = [OPENING.read_text().strip()]
    sizes = (4, 8, 16, 32, 64) if live else (1, 4, 8, 16, 32, 64)
    if getattr(model, "device", None) == "mps":
        sizes += (128, 256, 512)
    rates = {size: 0.0 for size in sizes}
    for size in sizes:
        search(
            states, model, batch_size=size, milliseconds=0, iterations=max(16, 2 * size)
        )
    for seed, order in enumerate((sizes, reversed(sizes))):
        for size in order:
            result = search(states, model, batch_size=size, milliseconds=400, seed=seed)
            rates[size] += 0.5 * 1000 * result["simulations"] / result["elapsed_ms"]
    # Prefer fresher tree statistics when measured throughput is nearly tied.
    threshold = max(rates.values()) * 0.97
    return min(size for size in sizes if rates[size] >= threshold), rates


def check_neural_extensions():
    import fp_neural
    import vgc_engine as ve

    # Both the 75k and 87k releases use observation version 6. Only the
    # latter includes Special Order, and the two extensions build separately.
    if (
        getattr(fp_neural, "SEARCH_API_VERSION", 0) < 15
        or getattr(fp_neural, "ABILITY_VOCAB", None) != ve.ABILITY_VOCAB
        or ve.ABILITY_VOCAB < 320
        or fp_neural.OBS_VERSION != ve.OBS_VERSION
    ):
        raise RuntimeError(
            "Use openVGCengine v0.3.6 for Champions M-D and rebuild both "
            "extensions with 'make neural'"
        )


@lru_cache(maxsize=1)
def load_model(
    checkpoint,
    precision,
    threads,
    device="cpu",
    batch_size=None,
    *,
    live=False,
    options=NeuralSearchOptions(),
):
    check_neural_extensions()
    from fp.search.neural_model import Evaluator

    model = Evaluator(checkpoint, precision, threads, device, options=options)
    if options.root_opp_human_weight:
        # Load once in the inference worker before the first timed search.
        model.load_human_model()
    logger.info("Neural search settings %s", options)
    if batch_size is None:
        batch_size = "auto" if model.device == "mps" else 32
    if batch_size == "auto":
        logger.info("Measuring neural search batch sizes on %s", model.device)
        batch_size, model.batch_rates = tune_batch_size(model, live=live)
        logger.info("Simulations per second by batch size: %s", model.batch_rates)
    elif model.device == "mps":
        # Compile Metal kernels before starting the turn clock.
        search(
            [OPENING.read_text().strip()],
            model,
            batch_size=batch_size,
            milliseconds=0,
            iterations=max(16, 2 * batch_size),
        )
    model.batch_size = batch_size
    logger.info(
        "Neural inference on %s, %s transformer, batch size %s",
        model.device,
        precision,
        batch_size,
    )
    return model


def search(states, model, **budget):
    import fp_neural
    from fp.search.neural_model import Evaluator, InferenceCache, with_human_ranking

    # Plain prediction callbacks do not expose the model's intermediate tensors.
    cache = None
    evaluate = model
    if isinstance(model, Evaluator):
        settings = asdict(model.search_options)
        # The checkpoint belongs to the loaded evaluator, not the native search.
        settings.pop("human_checkpoint")
        for key in settings:
            if key in budget:
                settings[key] = budget.pop(key)
        cache = InferenceCache(model, capacity=settings["cache_size"])
        weight = settings.pop("root_opp_human_weight")
        if not 0 <= weight <= 1:
            raise ValueError("root_opp_human_weight must be between 0 and 1")
        evaluate = (
            with_human_ranking(cache, model.load_human_model(), weight)
            if weight
            else cache
        )
        budget.update(
            {k: v for k, v in settings.items() if k != "cache_size" and v is not None}
        )
        budget.setdefault("batch_size", model.batch_size)
    result = fp_neural.search(states, evaluate, **budget)
    result["inference_hits"] = cache.hits if cache is not None else 0
    if cache is not None:
        # Report the effective root settings, including per-search overrides.
        for key in ("our_widening", "opp_widening", "min_actions", "max_actions"):
            if settings["root_" + key] is None:
                settings["root_" + key] = settings[key]
        result.update(
            **settings,
            root_opp_human_weight=weight,
            inference_evictions=cache.evictions,
            encoder_batches=cache.encoder_batches,
            mean_encoder_batch=cache.encoded_states / max(1, cache.encoder_batches),
            max_encoder_batch=cache.max_encoder_batch,
        )
    finishes = result.pop("root_finishes", [])
    result["worlds"] = [
        NeuralMctsResult(
            [MctsSideResult(*row) for row in ours],
            [MctsSideResult(*row) for row in theirs],
            visits,
            finishes,
        )
        for visits, ours, theirs in result["worlds"]
    ]
    return result


def _model_options():
    # Only send model settings to the worker. The client config includes login data.
    return dict(
        checkpoint=FoulPlayConfig.neural_checkpoint,
        precision=FoulPlayConfig.neural_precision,
        threads=FoulPlayConfig.neural_threads,
        device=FoulPlayConfig.neural_device,
        batch_size=FoulPlayConfig.neural_batch_size,
        live=True,
        options=FoulPlayConfig.neural_search_options,
    )


def configured_model():
    return load_model(**_model_options())


def _warm_worker(options):
    model = load_model(**options)
    return model.device, model.batch_size, model.batch_rates


def warmup_live_search():
    if FoulPlayConfig.neural_device == "cpu":
        configured_model()
        return
    options = _model_options()
    logger.info("Neural search settings %s", options["options"])
    logger.info("Warming up dedicated neural worker before connecting")
    device, size, rates = get_neural_executor().submit(_warm_worker, options).result()
    if rates:
        logger.info("Simulations per second by batch size: %s", rates)
    logger.info(
        "Neural inference on %s, %s transformer, batch size %s",
        device,
        options["precision"],
        size,
    )


def _live_search(options, states, deadline, stop=None, **budget):
    if stop is not None:
        if stop.poll():
            return None, None
        budget["cancelled"] = stop.poll
    model = load_model(**options)
    ms = max(1, int((deadline - perf_counter()) * 1000))
    return model.device, search(states, model, milliseconds=ms, **budget)


def sample_state(sample, battle):
    # The live client can leave zero-HP 'none' placeholders for unpicked sets.
    # Normalize only the sampled copy. Keep fainted team members.
    sample.user.reserve = [p for p in sample.user.reserve if p.name != "none"]
    if len(sample.user.reserve) != 2 or len(sample.opponent.reserve) != 2:
        raise ValueError("neural search requires four brought Pokémon on each side")
    seen = [
        sum(1 << (i + 2) for i, p in enumerate(s.reserve) if p.revealed)
        for s in (sample.user, sample.opponent)
    ]
    # The model sees the open team sheet across worlds. Rust strips slots 4/5
    # before asking the simulator for legal moves or generating any outcomes.
    picked = {p.name for p in sample.opponent.reserve}
    for mon in battle.opponent.reserve:
        if mon.name not in picked and mon.name != "none":
            omitted = deepcopy(mon)
            omitted.hp = 0
            sample.opponent.reserve.append(omitted)
    return battle_to_poke_engine_state(sample).to_string(), seen


def sample_pool(battle, samples_per_bring=None, *, samples=4):
    """Return unique concrete teams and a schedule retaining duplicate draws."""
    from fp.search.main import populate_spreads

    reserves = [p for p in battle.opponent.reserve if p.name != "none"]
    required = {i for i, p in enumerate(reserves) if p.revealed or p.hp <= 0}
    pairs = [
        pair
        for pair in combinations(range(len(reserves)), 2)
        if required.issubset(pair)
    ]
    if not pairs:
        raise ValueError("no compatible four-Pokémon opponent team")
    # Cover each compatible bring before repeating one. A repeated bring
    # still gets a fresh spread draw for every living Pokémon.
    if samples_per_bring is not None:
        samples = len(pairs) * samples_per_bring
    pool = {}
    schedule = []
    for i in range(samples):
        index = i % len(pairs)
        if index == 0:
            random.shuffle(pairs)
        sample = deepcopy(battle)
        candidates = [p for p in sample.opponent.reserve if p.name != "none"]
        sample.opponent.reserve = [candidates[j] for j in pairs[index]]
        populate_spreads(sample, i)
        sample.opponent.slot_a.lock_moves()
        sample.opponent.slot_b.lock_moves()
        state, masks = sample_state(sample, battle)
        schedule.append(pool.setdefault((state, tuple(masks)), len(pool)))
    states, masks = zip(*pool)
    return list(states), list(masks), schedule


def search_samples(battle, *, stop=None):
    from fp.search.main import log_root_actions

    deadline = perf_counter() + FoulPlayConfig.search_time_ms / 1000
    states, masks, schedule = sample_pool(
        battle,
        FoulPlayConfig.neural_samples_per_bring,
        samples=FoulPlayConfig.neural_samples,
    )
    budget = dict(
        seen=masks,
        schedule=schedule,
        turn=max(1, int(battle.turn)),
        seed=secrets.randbits(64),
    )
    args = (_model_options(), states, deadline, stop)
    if FoulPlayConfig.neural_device == "cpu":
        device, result = _live_search(*args, **budget)
    else:
        device, result = (
            get_neural_executor().submit(_live_search, *args, **budget).result()
        )
    if stop is not None and stop.poll():
        return None
    logger.info(
        "Neural MCTS: %s teams (%s draws), %s iterations, depth counts %s, %.1f ms on %s",
        len(states),
        len(schedule),
        result["simulations"],
        result["depth_counts"],
        result["elapsed_ms"],
        device,
    )
    logger.debug(
        "Neural MCTS: %s shared decisions reused, %s/%s transition hits, %s coalesced rankings, "
        "%s/%s inference hits (%s evictions), "
        "%s encoder batches on %s (mean %.1f states, max %s)",
        result["shared_decision_reuses"],
        result["transition_hits"],
        result["transition_hits"] + result["transition_misses"],
        result["coalesced_rankings"],
        result["inference_hits"],
        result["rows"],
        result["inference_evictions"],
        result["encoder_batches"],
        device,
        result["mean_encoder_batch"],
        result["max_encoder_batch"],
    )
    (root,) = result["worlds"]
    log_root_actions(root, 0, neural=True)
    if logger.isEnabledFor(TRACE):
        logger.log(
            TRACE,
            "Search seed=%s turn=%s schedule=%s",
            budget["seed"],
            budget["turn"],
            schedule,
        )
        for index, (state, seen) in enumerate(zip(states, masks)):
            logger.log(TRACE, "Neural MCTS state %s seen=%s: %s", index, seen, state)
    return [(root, 1.0, 0)]


def _vl_sweep(state, model, losses, budget):
    print(
        f"{model.device} {model.precision} | batch {model.batch_size} | seed {budget['seed']}"
    )
    rows = []
    for loss in losses:
        r = search([state], model, **budget, virtual_loss=loss, diagnostics=True)
        print(
            f"VL {loss:g}  {r['simulations']} simulations  {r['elapsed_ms']:.0f} ms",
            flush=True,
        )
        r.pop("worlds")
        rows.append(r)

    rows.sort(key=lambda r: r["simulations"], reverse=True)
    print(
        "\n      VL     Sims  AvgD Max     D3+     D4+     D5+     D6+   Hit%  Unique   Uniq%  Dup%  Pairs  H_our  H_opp"
    )
    for r in rows:
        loss = r["virtual_loss"]
        depths = r["depth_counts"]
        deep = "".join(f"{sum(depths[d:]):8d}" for d in range(3, 7))
        hit = 100 * r["inference_hits"] / max(1, r["rows"])
        print(
            f"{loss:8g} {r['simulations']:8d} {r['mean_depth']:5.2f} {r['max_depth']:3d}"
            f"{deep} {hit:6.1f} {r['unique_leaves']:7d} {r['unique_leaf_pct']:7.1f}"
            f" {r['same_batch_duplicate_pct']:5.1f} {r['root_pairs_visited']:6d}"
            f" {r['root_entropy_bits']:6.2f} {r['opponent_root_entropy_bits']:6.2f}"
        )
    print("\nUnique leaf observations at each exact depth, ranked by simulations")
    print(
        "      VL     Sims   Leaves      U0      U1      U2      U3      U4      U5      U6"
    )
    for r in rows:
        print(
            f"{r['virtual_loss']:8g} {r['simulations']:8d} {r['leaf_requests']:8d}"
            + "".join(f"{n:8d}" for n in r["unique_leaves_by_depth"])
        )


def main():
    from fp.search.main import select_move_from_mcts_results

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("state", type=Path)
    add_neural_options(parser, live=False)
    parser.add_argument("--search-time-ms", type=int, default=5000)
    parser.add_argument("--iterations", type=int, default=0)
    parser.add_argument("--turn", type=int, default=1)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument(
        "--diagnostics",
        action="store_true",
        help="Include unique leaf counts, batch duplicates and root coverage in JSON",
    )
    args = parser.parse_args()
    model = load_model(
        args.neural_checkpoint,
        args.neural_precision,
        args.neural_threads,
        args.neural_device,
        args.neural_batch_size,
        options=NeuralSearchOptions.from_args(args),
    )
    state = args.state.read_text()
    budget = dict(
        milliseconds=args.search_time_ms,
        iterations=args.iterations,
        turn=args.turn,
        seed=args.seed,
    )
    if args.vl_sweep:
        return _vl_sweep(state, model, args.vl_sweep, budget)
    if args.diagnostics:
        budget["diagnostics"] = True
    result = search([state], model, **budget)
    (world,) = result.pop("worlds")
    result.update(
        device=model.device, precision=model.precision, batch_size=model.batch_size
    )
    if model.batch_rates:
        result["simulations_per_second_by_batch"] = model.batch_rates
    random.seed(args.seed)
    result["choice"] = select_move_from_mcts_results([(world, 1.0, 0)])
    print(json.dumps(result))


if __name__ == "__main__":
    main()
