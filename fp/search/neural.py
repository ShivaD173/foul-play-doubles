"""Optional post-preview search with Foul Play's native shared-tree policy."""

import argparse
from copy import deepcopy
from functools import lru_cache
import json
import logging
import random
from pathlib import Path
import secrets
from time import perf_counter

from poke_engine import MctsResult, MctsSideResult

from config import FoulPlayConfig, add_neural_options
from fp.search.poke_engine_helpers import battle_to_poke_engine_state

logger = logging.getLogger(__name__)
OPENING = Path(__file__).resolve().parents[2] / "neural/opening.state"


def tune_batch_size(model, *, live):
    """Measure full searches on a fixed opening before the first timed decision."""
    states = [OPENING.read_text().strip()]
    # Live search reserves at least one in-flight walk per sampled team.
    sizes = (4, 8, 16, 32, 64) if live else (1, 4, 8, 16, 32, 64)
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


@lru_cache(maxsize=1)
def load_model(
    checkpoint, precision, threads, device="cpu", batch_size=None, *, live=False
):
    import fp_neural
    from fp.search.neural_model import Evaluator, ve

    if fp_neural.OBS_VERSION != ve.OBS_VERSION:
        raise ValueError(
            "rebuild fp-neural with the matching model observation encoder"
        )
    model = Evaluator(checkpoint, precision, threads, device)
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
    from fp.search.neural_model import Evaluator, InferenceCache

    # Plain prediction callbacks do not expose the model's intermediate tensors.
    cache = InferenceCache(model) if isinstance(model, Evaluator) else None
    if cache is not None:
        budget.setdefault("batch_size", model.batch_size)
    result = fp_neural.search(states, cache or model, **budget)
    result["inference_hits"] = cache.hits if cache is not None else 0
    if cache is not None:
        result.update(
            encoder_batches=cache.encoder_batches,
            mean_encoder_batch=cache.encoded_states / max(1, cache.encoder_batches),
            max_encoder_batch=cache.max_encoder_batch,
        )
    result["worlds"] = [
        MctsResult(
            [MctsSideResult(*row) for row in ours],
            [MctsSideResult(*row) for row in theirs],
            visits,
        )
        for visits, ours, theirs in result["worlds"]
    ]
    return result


def configured_model():
    return load_model(
        FoulPlayConfig.neural_checkpoint,
        FoulPlayConfig.neural_precision,
        FoulPlayConfig.neural_threads,
        FoulPlayConfig.neural_device,
        FoulPlayConfig.neural_batch_size,
        live=True,
    )


def sample_state(sample, battle):
    # The live client can leave zero-HP 'none' placeholders for unpicked sets.
    # Normalize only the independent sample. Keep fainted team members.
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


def search_samples(battle, battles):
    model = configured_model()
    start = perf_counter()
    states, masks = zip(*(sample_state(b, battle) for b, _ in battles))
    ms = max(1, FoulPlayConfig.search_time_ms - int((perf_counter() - start) * 1000))
    result = search(
        list(states),
        model,
        seen=list(masks),
        turn=max(1, int(battle.turn)),
        seed=secrets.randbits(64),
        milliseconds=ms,
    )
    logger.info(
        "Neural MCTS: %s iterations, depth counts %s, %.1f ms, %s inference hits, "
        "%s encoder batches on %s (mean %.1f states, max %s)",
        result["simulations"],
        result["depth_counts"],
        result["elapsed_ms"],
        result["inference_hits"],
        result["encoder_batches"],
        model.device,
        result["mean_encoder_batch"],
        result["max_encoder_batch"],
    )
    return [
        (world, chance, i)
        for i, (world, (_, chance)) in enumerate(zip(result["worlds"], battles))
    ]


def main():
    from fp.search.main import select_move_from_mcts_results

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("state", type=Path)
    add_neural_options(parser, live=False)
    parser.add_argument("--search-time-ms", type=int, default=5000)
    parser.add_argument("--iterations", type=int, default=0)
    parser.add_argument("--turn", type=int, default=1)
    parser.add_argument("--seed", type=int, default=0)
    args = parser.parse_args()
    model = load_model(
        args.neural_checkpoint,
        args.neural_precision,
        args.neural_threads,
        args.neural_device,
        args.neural_batch_size,
    )
    result = search(
        [args.state.read_text()],
        model,
        milliseconds=args.search_time_ms,
        iterations=args.iterations,
        turn=args.turn,
        seed=args.seed,
    )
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
