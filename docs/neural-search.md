# Neural scoring in Foul Play doubles

This optional integration targets Gen 9 Champions VGC 2026 Reg M-C with open team sheets. Foul Play runs the battle, chooses the team at preview, samples the opponent's reserves and spreads, and combines the four sampled policies. The model supplies two predictions during turn search.

- Each side's probability for a legal command pair is P(A) × P(B given A), including targets, switches and conditional Mega choices. This orders the options for progressive widening.
- The player's predicted value at a nonterminal leaf gives a reward of `clamp((value + 1) / 2, 0, 1)`. Foul Play supplies terminal results and backs up complementary scores.

## Build

Use Python 3.13, Rust with Cargo (tested with 1.99), Git and Make. Start in the root of this checkout. The commands below assume fresh sibling directories. For existing checkouts, verify the revisions first.

```sh
git clone https://github.com/ShivaD173/poke-engine-doubles.git ../poke-engine-doubles
git -C ../poke-engine-doubles checkout --detach bd4d27c97dc41f32f0a83444cd7eb6907b366781
git clone https://github.com/ShivaD173/openVGCengine.git ../openVGCengine
git -C ../openVGCengine checkout --detach a9e49278984edfa49e796c4dac292ff9c6e25f6d

python3.13 -m venv .venv
source .venv/bin/activate
python -m pip install requests==2.32.4 websockets==14.1 python-dateutil==2.8.0 numpy==2.5.2 maturin==1.15.0
python -m pip install torch==2.14.0 --index-url https://download.pytorch.org/whl/cpu
make neural
```

Use the appropriate PyTorch wheel for your OS. The build installs the Mega version of `poke_engine`, the `vgc_engine` observation/model dependency and `fp_neural`. Installing the default requirements afterwards can replace the Mega extension with the PyPI Tera build. Keep both sibling checkouts in place. Rebuild after changing native sources.

Download the [openVGCengine release models](https://github.com/HibikiDev/openVGCengine/releases) into the sibling checkout. Only `../openVGCengine/models/ckpt_75000.pt` is needed. The tested file has SHA-256 `e7bea4a0ab1affea2b4f6ea2fb1961fbfc1f9ec4a1a1981184e9f9b2538d8af1`. The model and weights stay external to this repository.

## Run offline

From this repository, activate the environment and add the model's Python package to the module search path in each new shell.

```sh
source .venv/bin/activate
export PYTHONPATH="$PWD/../openVGCengine/trainer${PYTHONPATH:+:$PYTHONPATH}"
python -m fp.search.neural neural/opening.state \
  --neural-checkpoint ../openVGCengine/models/ckpt_75000.pt \
  --neural-precision bf16 --neural-threads 4 --search-time-ms 5000
```

The fixture is a synthetic four-on-four opening. The command accepts a trusted post-preview state from the pinned Mega engine's `State.to_string()`. Use `--turn` for later turns. The JSON reports the Foul Play command pair, completed simulations, depth histogram indexed by completed turns, and timing. To replay a fixed traversal, pass `--search-time-ms 0 --iterations 512 --seed 0`. The final choice uses Foul Play's usual sampling among moves within 75% of the leading visit share.

## Use with the client

Keep the environment above and append these flags to the usual `python run.py` command for `--pokemon-format gen9championsvgc2026regmc` or its best-of-three variant.

```sh
--neural-checkpoint ../openVGCengine/models/ckpt_75000.pt \
--neural-precision bf16 --neural-threads 4 --search-time-ms 5000
```

The checkpoint is loaded once before connecting. Omitting `--neural-checkpoint` preserves the existing client and its dependency set. FP32 is the default neural precision. BF16 casts the transformer below the root while retaining FP32 policy and value heads. Use FP32 on CPUs where BF16 is slow or unavailable.

For neural turn decisions the four sampled trees share one soft time budget and model batch. A running inference cannot be interrupted. The engine completes one initial rollout per sample, so very short budgets can overrun. Team preview continues to use Foul Play's usual worker pool and `--search-parallelism`.

## Implementation and checks

[The adapter](../neural/src/shared.rs) compiles the pinned engine's [shared-tree module](https://github.com/ShivaD173/poke-engine-doubles/blob/bd4d27c97dc41f32f0a83444cd7eb6907b366781/src/mcts_threaded.rs) to call its internal search functions. It suspends in-flight paths for batched predictions. The engine still selects with its first-play urgency and UCB, samples weighted branches, expands with its own reversible battle instructions and backpropagates. All root options are eligible. There is no neural root ranking or root evaluation. Below the root, the engine opens `min(legal_count, 64, ceil(sqrt(max(1, visits))))` pairs per side. Its depth cap is six completed turns. Ranking requests and cancelled paths earn no visits.

The model adapter projects Foul Play observations into the checkpoint's input format. It never calls the other simulator to choose legal actions, advance turns or run search. It caches predictions within one decision and defers opponent ranking until selection needs it. The serialized state lacks a complete event log. History starts empty and captures switches, last-move changes and faints during search. Repeated identical moves and exact targets can be missing. Unknown or unsupported model IDs can prevent encoding. The [existing mechanics limitations](known-issues.md) apply.

```sh
python -m pip install pytest==8.3.3
python -m pytest -q tests
cargo test --release --locked --manifest-path neural/Cargo.toml
```

The Rust parity test feeds the upstream heuristic scores through the adapter one iteration at a time and checks both sides' complete root results against the unmodified engine. Python tests exercise the client path, sampled teams and optional release checkpoint. The tests do not require a Showdown login.

## Timing check

On an AMD EPYC 9V74 with four CPU threads, PyTorch 2.14 CPU, a batch limit of 32 and one synthetic opening state, three warmed five-second runs gave the following results. Each mode had a 40-iteration warmup. This measures the search on one state, excluding model loading. Live turns divide the same budget across all four samples.

| Transformer | Iterations for seeds 0, 1, 2 | Median iterations | Median of mean depths | Maximum depth |
|---|---|---:|---:|---:|
| BF16 | 2015, 1926, 1911 | 1926 | 1.27 | 4 |
| FP32 | 1168, 1150, 1140 | 1150 | 1.18 | 4 |

Only four BF16 paths reached depth four across the three searches. The throughput difference does not establish a win-rate advantage.
