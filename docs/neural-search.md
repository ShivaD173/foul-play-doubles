# Neural scoring in Foul Play doubles

This optional integration targets Gen 9 Champions VGC 2026 Reg M-C with open team sheets. Foul Play runs the battle, chooses the team at preview, samples the opponent's reserves and spreads, and combines the four sampled policies. The model supplies two predictions during turn search.

- Each side's probability for a legal command pair is P(A) × P(B given A), including targets, switches and conditional Mega choices. This orders the options for progressive widening.
- The player's predicted value at a nonterminal leaf gives a reward of `clamp((value + 1) / 2, 0, 1)`. Foul Play supplies terminal results and backs up complementary scores.

## Build

Use Python 3.13, Rust with Cargo (tested with 1.99), Git and Make. From the Foul Play root, run the following once if the sibling repositories are already present.

```sh
make setup
source .venv/bin/activate
```

For a fresh checkout, get these sibling repositories **before** running `make setup`. For existing checkouts, verify the revisions first.

```sh
git clone https://github.com/ShivaD173/poke-engine-doubles.git ../poke-engine-doubles
git -C ../poke-engine-doubles checkout --detach bd4d27c97dc41f32f0a83444cd7eb6907b366781
git clone https://github.com/ShivaD173/openVGCengine.git ../openVGCengine
git -C ../openVGCengine checkout --detach a9e49278984edfa49e796c4dac292ff9c6e25f6d
```

`make setup` creates or reuses `.venv`, installs the `neural` dependency group from [pyproject.toml](../pyproject.toml) with pip 25.1 or newer, and builds the Mega version of `poke_engine`, `vgc_engine` and `fp_neural`. It uses the standard PyTorch package on macOS and the CPU wheel on Linux. It registers the sibling trainer via `foul_play_trainer.pth` in the virtual environment and verifies imports. Keep both checkouts in place. Rerun setup after moving the repositories or changing native sources.

For Python dependencies alone, run `python -m pip install --group neural` in the activated environment. Installing `requirements.txt` afterwards can replace the Mega extension with the PyPI Tera build.

If macOS reports `mis-aligned LINKEDIT string pool` while importing a compiled extension, activate this checkout's virtual environment and rerun `make neural`. On macOS the target disables [Rust's affected symbol stripping step](https://github.com/rust-lang/rust/issues/157750) while keeping release optimizations. It checks that Python can load all three extensions. To rebuild just `fp_neural` manually, run this from the repository root.

```sh
source .venv/bin/activate
(cd neural && CARGO_PROFILE_RELEASE_STRIP=none CARGO_PROFILE_RELEASE_BUILD_OVERRIDE_STRIP=none maturin develop --release --locked)
python -c "import poke_engine, fp_neural, vgc_engine"
```

Download the [openVGCengine release models](https://github.com/HibikiDev/openVGCengine/releases) into the sibling checkout. Only `../openVGCengine/models/ckpt_75000.pt` is needed. The tested file has SHA-256 `e7bea4a0ab1affea2b4f6ea2fb1961fbfc1f9ec4a1a1981184e9f9b2538d8af1`. The model and weights stay external to this repository.

## Run offline

From this repository, activate the environment in each new shell. Setup already added the trainer to Python's search path.

```sh
source .venv/bin/activate
python -m fp.search.neural neural/opening.state \
  --neural-checkpoint ../openVGCengine/models/ckpt_75000.pt \
  --neural-precision bf16 --neural-threads 4 --search-time-ms 5000
```

The fixture is a synthetic four-on-four opening. The command accepts a trusted post-preview state from the pinned Mega engine's `State.to_string()`. Use `--turn` for later turns. The JSON reports the Foul Play command pair, completed simulations, depth histogram indexed by completed turns, and timing. To replay a fixed traversal, pass `--search-time-ms 0 --iterations 512 --seed 0 --neural-batch-size 32`. The final choice uses Foul Play's usual sampling among moves within 75% of the leading visit share.

## Apple Silicon and batch sizing

Use a native arm64 Python environment on macOS. With the shell environment above, try this on an M1 Pro.

```sh
python -m fp.search.neural neural/opening.state \
  --neural-checkpoint ../openVGCengine/models/ckpt_75000.pt \
  --neural-device mps --neural-precision fp16 --neural-batch-size auto \
  --search-time-ms 5000
```

Use the same flags with `run.py` for live battles. Foul Play groups uncached observations from the in-flight simulations into one tensor batch on Apple Metal. The transformer, FP32 value head and FP32 move scoring run on the GPU. Cached features stay on the GPU for revisits. Only the final batch of values and move probabilities comes back to Rust. Foul Play handles battle simulation, legal actions, widening and tree search on the CPU. FP16 can change predictions. Use `--neural-precision fp32` to compare.

- `--neural-device cpu` is the default. `mps` requires an available MPS backend and fails early if it is missing. `auto` selects MPS when available and falls back to CPU if unavailable. Device selection checks compatibility. To compare actual speed, repeat the command with `--neural-device cpu --neural-precision fp32` and compare completed simulations and depth.
- `--neural-batch-size auto` is the MPS default. Before connecting, the client warms up and times two 400 ms searches per candidate on the bundled opening. It tries 4, 8, 16, 32 and 64 in-flight simulations. Offline search also tries 1. The tuner chooses the smallest batch within 3% of the best measured simulations per second. Startup takes several extra seconds outside the turn budget. The result is reused for the process. Live positions and four-team sampling can have different throughput.
- To skip tuning, set a fixed size such as `--neural-batch-size 16`. CPU defaults to 32. The allowed range is 1–64 offline and 4–64 live, where four teams each need an initial simulation. A batch limits in-flight walks. The actual number of neural inputs varies with cache hits and which sides need rankings. Larger batches delay tree updates and can change the search.

The offline JSON includes `device`, `precision`, `batch_size` and, after tuning, `simulations_per_second_by_batch`. The client logs these settings at startup. Check `encoder_batches`, `mean_encoder_batch` and `max_encoder_batch` to see how many states actually ran together after cache lookups. The client logs these statistics each turn. For a reproducible comparison across precisions, pin the same batch size and iteration count.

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

The model adapter projects Foul Play observations into the checkpoint's input format. It never calls the other simulator to choose legal actions, advance turns or run search. At a new leaf it caches the value and the inputs to the policy heads. It generates and scores legal pairs for both sides only when selection needs them on a revisit. Each ranking uses the current legal pairs, including their order and Mega flags. The per-decision cache clears after 4,096 observations. At width 512 its FP32 policy tensors take about 44 KiB per observation, or 176 MiB for 4,096 entries, plus observation keys and bookkeeping.

All transformer layers attend to the full history. After the final attention step, the feed-forward layer runs only on the field and Pokémon tokens used by the value and policy heads.

The serialized state lacks a complete event log. History starts empty and captures switches, last-move changes and faints during search. Repeated identical moves and exact targets can be missing. Unknown or unsupported model IDs can prevent encoding. The [existing mechanics limitations](known-issues.md) apply.

```sh
python -m pip install pytest==8.3.3
python -m pytest -q tests
cargo test --release --locked --manifest-path neural/Cargo.toml
```

The Rust parity test feeds the upstream heuristic scores through the adapter one iteration at a time and checks both sides' complete root results against the unmodified engine. Python tests exercise the client path, sampled teams and optional release checkpoint. Set `SHOWDOWN_SIM` to a locally built Showdown `dist/sim` directory to check the selected command pair against an offline Champions battle. The tests do not require a Showdown login.

## Timing check

We compared commit `a5fc4fe` with deferred ranking and the shortened final feed-forward pass on an AMD EPYC 9V74. Both builds used the same checkpoint, BF16 encoder, FP32 heads, PyTorch 2.14 CPU, four threads and a batch limit of 32. We warmed each build for 64 iterations, then alternated the order of the builds across three five-second searches. Timings exclude model loading and team sampling.

| Position | Build | Iterations for seeds 0, 1, 2 | Median iterations | Median of mean depths | Maximum depth |
|---|---|---|---:|---:|---:|
| Synthetic opening | Previous | 2050, 2251, 2066 | 2066 | 1.29 | 4 |
| Synthetic opening | Optimized | 2329, 2435, 2421 | 2421 | 1.32 | 4 |
| Four team samples | Previous | 3136, 3175, 3179 | 3175 | 1.14 | 3 |
| Four team samples | Optimized | 3514, 3510, 3637 | 3514 | 1.16 | 3 |

The second position uses the open-team-sheet fixture in `tests/test_open_team_sheets.py` with four opponent samples prepared once with Python seed 62. Its counts are totals over four independent trees sharing one time budget. The two positions have different legal moves and cache hit rates. Compare builds within each position. Most simulations still reach only one completed turn. Additional simulations alone do not establish a win-rate gain.

With a fixed budget of 1,024 iterations per position and seed 42, both builds returned identical root scores and visit counts on both sides. All leaf values matched. Across 26,294 joint probabilities the largest absolute difference was 6.11 × 10⁻⁷. All 595 rankings were unchanged. These checks cover the two fixtures above.
