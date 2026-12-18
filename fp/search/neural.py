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

from config import FoulPlayConfig
from fp.search.poke_engine_helpers import battle_to_poke_engine_state

logger = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def load_model(checkpoint, precision, threads):
    import fp_neural
    from fp.search.neural_model import Evaluator, ve

    if fp_neural.OBS_VERSION != ve.OBS_VERSION:
        raise ValueError(
            "rebuild fp-neural with the matching model observation encoder"
        )
    return Evaluator(checkpoint, precision, threads)


def search(states, model, **budget):
    import fp_neural
    from fp.search.neural_model import Evaluator, InferenceCache

    # Plain prediction callbacks do not expose the model's intermediate tensors.
    cache = InferenceCache(model) if isinstance(model, Evaluator) else None
    result = fp_neural.search(states, cache or model, **budget)
    result["inference_hits"] = cache.hits if cache is not None else 0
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
        "Neural MCTS: %s iterations, depth counts %s, %.1f ms, %s inference hits",
        result["simulations"],
        result["depth_counts"],
        result["elapsed_ms"],
        result["inference_hits"],
    )
    return [
        (world, chance, i)
        for i, (world, (_, chance)) in enumerate(zip(result["worlds"], battles))
    ]


def main():
    from fp.search.main import select_move_from_mcts_results

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("state", type=Path)
    parser.add_argument("--neural-checkpoint", required=True)
    parser.add_argument("--neural-precision", choices=("bf16", "fp32"), default="fp32")
    parser.add_argument("--neural-threads", type=int, default=4)
    parser.add_argument("--search-time-ms", type=int, default=5000)
    parser.add_argument("--iterations", type=int, default=0)
    parser.add_argument("--turn", type=int, default=1)
    parser.add_argument("--seed", type=int, default=0)
    args = parser.parse_args()
    model = load_model(
        args.neural_checkpoint, args.neural_precision, args.neural_threads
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
    random.seed(args.seed)
    result["choice"] = select_move_from_mcts_results([(world, 1.0, 0)])
    print(json.dumps(result))


if __name__ == "__main__":
    main()
