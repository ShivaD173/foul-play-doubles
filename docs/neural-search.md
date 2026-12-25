# Neural scoring in Foul Play doubles

This optional integration targets Gen 9 Champions VGC 2026 Reg M-D and M-C with open team sheets. Foul Play runs the battle, chooses the team at preview, samples the opponent's reserves and spreads, and searches one shared decision tree. The model supplies two predictions during turn search.

- Each side's probability for a legal command pair is P(A) × P(B given A), including targets, switches and conditional Mega choices. This orders the options for progressive widening.
- The player's predicted value at a nonterminal leaf gives a reward of `clamp((value + 1) / 2, 0, 1)`. Foul Play supplies terminal results and backs up complementary scores.

## Regulation M-D

Use `--pokemon-format gen9championsvgc2026regmdbo3` for live best-of-three games. The format parser also accepts `gen9championsvgc2026regmd`. The live room loop still expects a best-of-three room.

For each opposing Pokémon, the sampler first looks for Smogon's M-D spreads in the two previous monthly reports. If those reports are missing or lack the species, it checks [Pikalytics M-D](https://www.pikalytics.com/pokedex/gen9championsvgc2026regmd/Primarina), then Smogon M-C in the matching best-of-one or best-of-three format, then generic Champions spreads.

Pikalytics publishes in-game ranked doubles data. Both M-D formats use that same source. The sampler weights the listed stat point spreads by their reported usage and keeps any nature revealed by the team sheet. When the nature is unknown, it treats nature and spread as independent because Pikalytics reports their frequencies separately. The bot fetches only missing opponents at preview or attachment and caches the data for 24 hours in `data/smogon_stats_cache/`. Turn search makes no usage requests.

For an existing installation with [openVGCengine v0.3.6](https://github.com/HibikiDev/openVGCengine/releases/tag/v0.3.6)
and its 87k checkpoint, rebuild once from the Foul Play directory. This
recompiles both neural extensions even if your Python environment already
contains the previous versions.

```sh
git -C ../poke-engine-doubles fetch origin main
source .venv/bin/activate
make neural
python -m fp.search.neural neural/opening.state \
  --neural-checkpoint ../openVGCengine/models/ckpt_87000.pt --iterations 64
```

Use `--neural-checkpoint ../openVGCengine/models/ckpt_87000.pt` in your
existing bot or coach command. Other search options can stay the same.
The battle benchmark defaults to 87k. Live neural search remains opt-in.

The [pinned engine revision](../scripts/prepare-engine.sh) includes the M-D mechanics. The build extracts it from the sibling Git repository into `.build/poke-engine-doubles` and compiles both `poke_engine` and `fp_neural` from that copy. The sibling working tree stays untouched. Run `make prepare-engine` first if building directly with Cargo on a fresh checkout.

The [Showdown M-D reference](https://github.com/smogon/pokemon-showdown/tree/71f3f3178ae50583272f9686a29c6c3a877f3e6f/data/mods/champions) includes Special Order on all three forms of Mega Tatsugiri. It gives the user one Special Attack stage on Mega Evolution and subsequent entries. The simulator handles the boost. For live updates, the client reads Showdown's boost event once. The 87k model receives Special Order as ability ID 319 alongside the Mega species, current stats and actual boost stages.

To compare roster and item IDs, Mega abilities and stats with the reference, set `SHOWDOWN_MD_SIM` to that revision's built `dist/sim` directory and run `python -m pytest -q tests/test_regulation_md.py`. The comparison checks representation and transformations. It cannot establish the accuracy of every move and item interaction or the checkpoint's strength in M-D.

### Speed ties

When moves have equal priority and effective Speed, the simulator gives each
tied Pokémon an equal chance to act next, including under Trick Room. It
rechecks Speed after each action. The search caches the weighted outcomes
and samples them on each visit. The same rule applies to standard and neural
search when built with the pinned engine.

### Damage rolls and HP observations

Foul Play requests all 16 normal or critical rolls for each candidate spread.
Champions rounds public HP down and displays at least 1% for survivors. The
filter compares possible HP losses across both displayed values, uses exact HP
for your own Pokémon, and treats a KO as a lower bound. If no candidate fits,
it keeps the current pool. Debug logs show the rejected spreads and rolls.

When the simulator branches on damage, rolls that equal the target's HP count
as KOs. The search combines outcomes to limit branching and uses the truncated
mean for surviving hits. Ordinary critical hits are disabled by default.
The optional delay below
changes their rate where damage branches are generated. The engine retains
its multi-hit approximations. To check the Grassy Glide, Hyper Voice and
Moonblast fixtures against Showdown, set `SHOWDOWN_MD_SIM` as above and run
`python -m pytest -q tests/test_damage_rolls.py`.

## Build

Use Python 3.13, Rust with Cargo (tested with 1.99), Git and Make. From the Foul Play root, run the following once if the sibling repositories are already present.

```sh
make setup
source .venv/bin/activate
```

For a fresh checkout, get these sibling repositories **before** running `make setup`. For existing checkouts, verify the revisions first.

```sh
git clone https://github.com/ShivaD173/poke-engine-doubles.git ../poke-engine-doubles
git clone --branch v0.3.6 https://github.com/HibikiDev/openVGCengine.git ../openVGCengine
```

`make setup` creates or reuses `.venv`, installs the `neural` dependency group from [pyproject.toml](../pyproject.toml) with pip 25.1 or newer, and builds the Mega version of `poke_engine`, `vgc_engine` and `fp_neural`. It uses the standard PyTorch package on macOS and the CPU wheel on Linux. It registers the sibling trainer via `foul_play_trainer.pth` in the virtual environment and verifies imports. Keep both checkouts in place. Rerun setup after moving the repositories or changing native sources.

For Python dependencies alone, run `python -m pip install --group neural` in the activated environment. Installing `requirements.txt` afterwards can replace the Mega extension with the PyPI Tera build.

On macOS, `fp_neural` uses the system allocator. The separate `poke_engine` extension already embeds mimalloc, which uses fixed thread-local slots on macOS. Loading two copies can corrupt allocations when both extensions process a position on the same thread. If you built before this change, activate the virtual environment and run `make neural` once after pulling. The model and search flags stay the same.

If macOS reports `mis-aligned LINKEDIT string pool` while importing a compiled extension, activate this checkout's virtual environment and rerun `make neural`. On macOS the target disables [Rust's affected symbol stripping step](https://github.com/rust-lang/rust/issues/157750) while keeping release optimizations. It checks that Python can load all three extensions. To rebuild just `fp_neural` manually, run this from the repository root.

```sh
source .venv/bin/activate
(cd neural && CARGO_PROFILE_RELEASE_STRIP=none CARGO_PROFILE_RELEASE_BUILD_OVERRIDE_STRIP=none maturin develop --release --locked)
python -c "import poke_engine, fp_neural, vgc_engine"
```

Extract the [v0.3.6 model archive](https://github.com/HibikiDev/openVGCengine/releases/download/v0.3.6/openVGCengine-0.3.6-models-ckpt_87000.zip) into the sibling checkout. The default search only needs `../openVGCengine/models/ckpt_87000.pt`. The tested file has SHA-256 `83e10e90a3000d18f3fdfbe7a23fb1ec9be8b017139a65c864e202235659e859`. The model and weights stay external to this repository.

The loader rejects older 75k weights because
they lack a trained entry for Special Order. Both releases report observation
version 6, so the build and model loader also check the ability vocabulary.

## Head-to-head battles

Run from the Foul Play directory after the [neural build](#build). The
[benchmark](../scripts/benchmark_battles.py) uses local Pokémon Showdown
to referee complete Regulation M-D games. It requires Node.js 22.18 or newer.
It looks for a built simulator under `../openVGCengine/vendor/pokemon-showdown/dist/sim`
or `../pokemon-showdown/dist/sim`. To use another build, pass
`--showdown-sim /path/to/pokemon-showdown/dist/sim` or set `SHOWDOWN_SIM`.
If neither is installed, build the M-D reference once in a new directory.

```sh
git clone https://github.com/smogon/pokemon-showdown.git ../pokemon-showdown
git -C ../pokemon-showdown checkout 71f3f3178ae50583272f9686a29c6c3a877f3e6f
(cd ../pokemon-showdown && npm ci --omit=dev && node build)
```

For a two-game check using [Hibiki’s 30 M-D teams](../scripts/benchmark_teams/hibiki-md),
run

```sh
source .venv/bin/activate
python scripts/benchmark_battles.py --verbose
```

For 20 games on Apple Silicon using the same pool, run

```sh
python scripts/benchmark_battles.py \
  --pairs 10 --search-time-ms 5000 --search-parallelism 4 \
  --neural-checkpoint ../openVGCengine/models/ckpt_87000.pt \
  --neural-device mps --neural-precision fp32 --neural-batch-size 256 \
  --neural-threads 4 --neural-samples 4 \
  --neural-our-widening 0.30 --neural-opp-widening 0.30 \
  --neural-max-actions 16 --neural-virtual-loss 1 --neural-cache-size 16384 \
  --output results.jsonl
```

- Each pair starts with two independent uniform draws from the 30 saved teams.
  Both players may draw the same team. They swap teams for the rematch.
  `--pairs` sets the total number of pairs. The script prints the pair seed
  and both filenames. Pass `--seed 42` to repeat a sequence of team draws.
- To sample another folder, pass `--team-dir path/to/teams`. Use one legal
  six-Pokémon Showdown export per `.team` or `.txt` file. To cycle through
  fixed matchups instead, supply explicit paths such as `team-a.txt team-b.txt`.
- Both bots use the same Foul Play client, simulator and visit cutoff. Neural search also uses the endgame tiebreaker described below.
  Standard MCTS runs four independent samples in parallel. Neural MCTS uses
  a shared tree. The two bots take turns searching during play to avoid competing for CPU.
  An eight-turn game at five seconds per decision takes roughly 80 seconds
  plus preview, replacements and startup.
- The first game runs both standard MCTS previews concurrently within one
  `--search-time-ms` window. Each uses half the configured workers. The second swaps the
  engines between teams and repeats the preview choices and Showdown RNG seed.
  Each player sees its own private requests and the open sheets. Games are
  independent doubles battles with no best-of-three carryover.
  `--seed` sets the first pair's seed. Timed native searches can vary across runs.
- The benchmark uses generic Champions spread templates offline. Add `--usage`
  to enable normal Smogon and Pikalytics lookups. No Showdown login is needed.
- Game win rate is neural wins divided by all games. A pair goes to the
  engine with more wins across its two games. A split counts as a tied pair.
  Use several matchups before drawing conclusions about strength.
- `--output` appends one JSON record per completed game, including settings,
  public battle log, choices and decision times in p1/p2 order. Worker and
  model warmup happen before timing starts. A rejected choice or search failure stops the run
  without scoring the unfinished game.

## Run offline

From this repository, activate the environment in each new shell. Setup already added the trainer to Python's search path.

```sh
source .venv/bin/activate
python -m fp.search.neural neural/opening.state \
  --neural-checkpoint ../openVGCengine/models/ckpt_87000.pt \
  --neural-precision bf16 --neural-threads 4 --search-time-ms 5000
```

The fixture is a synthetic four-on-four opening. It measures single-state search and batching. The live client builds the opponent sample pool from the full team sheet. The command accepts a trusted post-preview state from the pinned Mega engine's `State.to_string()`. Use `--turn` for later turns. The JSON reports the Foul Play command pair, completed simulations, depth histogram indexed by completed turns, and timing. To replay a fixed traversal, pass `--search-time-ms 0 --iterations 512 --seed 0 --neural-batch-size 32`.

### Virtual loss benchmark

After rebuilding with `make neural`, run a sweep from the Foul Play directory.

```sh
python -m fp.search.neural neural/opening.state \
  --neural-checkpoint ../openVGCengine/models/ckpt_87000.pt \
  --neural-device mps --neural-precision fp32 --neural-threads 4 \
  --neural-batch-size 512 --neural-our-widening 0.30 --neural-opp-widening 0.30 \
  --neural-max-actions 16 --neural-cache-size 16384 \
  --search-time-ms 20000 --seed 0 --vl-sweep 0.01 0.025 0.05 0.1 0.2 1
```

Each weight gets the same seed, fresh tree and empty inference cache. The model
loads once. Both tables sort by completed simulations. For a fixed count, use
`--search-time-ms 0 --iterations 4096`. For a single JSON report, replace
`--vl-sweep ...` with `--neural-virtual-loss 0.01 --diagnostics`.

| Column | Meaning |
|---|---|
| D3+ to D6+ | Completed simulations reaching at least the given depth, including terminal results. |
| Hit% | Inference cache hits across both move rankings and leaf requests. |
| Leaves | Neural leaf value requests, including cache hits. Rankings and terminal outcomes are excluded. |
| Unique, Uniq% | Distinct encoded leaf observations across the whole search and their share of Leaves. The key includes perspective and history, independent of cache eviction. |
| Dup% | Share of Leaves repeating an observation already requested as a leaf in the same inference batch. A repeat in a later batch reduces Uniq% without necessarily increasing Dup%. |
| U0 to U6 | Unique leaf observations at each **exact** depth. An observation seen at two depths counts once in each column and once overall. Depth 0 can include forced replacements. |
| Pairs | Distinct combinations of our joint command and the opponent’s joint reply across completed simulations. Chance outcomes do not add pairs. |
| H_our, H_opp | Shannon entropy in bits of each side’s root visit shares, before final action sampling. Zero means one action received all visits. Two bits corresponds to four equally visited actions. |

Diagnostics run only when requested. They retain one exact observation key per
distinct leaf (about 3.6 KiB each with this model) and add timing overhead.
Compare runs using the same instrumentation. Distinct observations can include
different damage rolls on the same line. Use Pairs and entropy to check how
broadly the search explored the root.

### Final action selection

When Showdown's request leaves only one joint action, the live bot, coach and
battle benchmark skip opponent sampling and search. This includes a forced
replacement with just one eligible reserve. A single available move can still
have multiple targets, a switch alternative or an optional Mega Evolution.
The native neural search also checks the engine's full root options before
progressive widening. A forced choice has 100% selection probability and
records zero simulations and zero inference batches. Rebuild with `make neural`
to update the native search.

After combining visit shares across samples, Foul Play keeps actions with at least 85% of the leader's share. It draws one action using softmax with temperature 0.10 and weights `exp((share / best_share - 1) / 0.10)`. With 100, 90 and 84 visits, the first two actions have selection probabilities of 73.1% and 26.9%. The third is excluded. Leaders that remain tied after filtering get equal weight.

Neural search checks for a quick finish between the visit cutoff and the
softmax. An eligible action needs at least 128 visits, a mean score of 0.999
or higher, at least 99% of visits ending in a simulated win and zero simulated
losses. A neural prediction alone never counts as a win. If any qualifying
action won on every visit, only those fully resolved actions compete. These
are observations from the search, not a proof of a forced win.

Keep actions within 0.05 turns of the shortest mean win time and apply the
usual softmax to those actions. The engine counts completed turns, so forced
replacements do not add a turn. If nothing qualifies, the original visit
policy applies. Coach mode, autoplay and the offline neural command use the
same rule. Team preview, standard MCTS, tree exploration and progressive
widening are unchanged. At `DEBUG`, neural root actions include terminal
wins, terminal losses and mean turns to win.

## Apple Silicon and batch sizing

Use a native arm64 Python environment on macOS. With the shell environment above, try this on an M1 Pro.

```sh
python -m fp.search.neural neural/opening.state \
  --neural-checkpoint ../openVGCengine/models/ckpt_87000.pt \
  --neural-device mps --neural-precision fp32 --neural-batch-size auto \
  --search-time-ms 5000
```

Use the same flags with `run.py` for live battles. Foul Play groups uncached observations from the in-flight simulations into one tensor batch on Apple Metal. The transformer, FP32 value head and FP32 move scoring run on the GPU. Cached features stay on the GPU for revisits. Only the final batch of values and move probabilities comes back to Rust. Foul Play handles battle simulation, legal actions, widening and tree search on the CPU. FP16 can change predictions. Use `--neural-precision fp32` to compare.

For live `mps` and `auto` runs, one dedicated process warms up the model before login and runs each turn's entire neural search on that same main thread. Only the sampled positions, search settings and results cross the process boundary. Simulation and prediction batches stay together in the worker. Explicit `cpu` runs and offline benchmarks still run in-process.

If the neural worker exits unexpectedly during a battle, `run.py` logs the error and exits without choosing a move. It never switches to standard MCTS after a neural failure. The worker enables Python's fault handler. If you share a crash report, omit the launch command and credentials.

- `--neural-device cpu` is the default. `mps` requires an available MPS backend and fails early if it is missing. `auto` selects MPS when available and falls back to CPU if unavailable. Device selection checks compatibility. To compare actual speed, repeat the command with `--neural-device cpu --neural-precision fp32` and compare completed simulations and depth.
- `--neural-batch-size auto` is the MPS default. Before connecting, the client warms up and times two 400 ms searches per candidate on the bundled opening. It tries 4, 8, 16, 32 and 64 in-flight simulations, plus 128, 256 and 512 on MPS. Offline search also tries 1. The tuner chooses the smallest batch within 3% of the best measured simulations per second. Startup takes several extra seconds outside the turn budget. The result is reused for the process. Live positions with multiple possible teams can have different throughput.
- To skip tuning, set a fixed size such as `--neural-batch-size 16`. CPU defaults to 32. The allowed range is 1–512 offline and live. A batch limits in-flight walks. The actual number of neural inputs varies with cache hits and which sides need rankings. Larger batches delay tree updates and can change the search.

The offline JSON includes `device`, `precision`, `batch_size` and, after tuning, `simulations_per_second_by_batch`. The client logs these settings at startup. Check `encoder_batches`, `mean_encoder_batch` and `max_encoder_batch` to see how many states actually ran together after cache lookups. The client logs these statistics each turn. For a reproducible comparison across precisions, pin the same batch size and iteration count.

The search report includes `sample_visits` for each distinct team, `transition_hits` and `transition_misses` for reused and newly generated simulator branches, `shared_decision_reuses` for additional concrete nodes matched to existing decisions below the root, and `coalesced_rankings` for duplicate requests avoided within a batch. `inference_hits` includes duplicate observations within the batch. `inference_evictions` counts replaced cache entries.

## Search settings

These flags apply to both `python -m fp.search.neural` and live `python run.py` searches, including the batch tuner. After updating the Rust extension sources, run `make neural` before benchmarking.

| Flag | Default | Effect |
|---|---:|---|
| `--neural-our-widening` | 0.30 | Exponent for our shared decision |
| `--neural-opp-widening` | 0.25 | Exponent for each opponent configuration |
| `--neural-min-actions` | 1 | Minimum eligible ranked command pairs per side (1–64) |
| `--neural-max-actions` | 16 | Maximum ranked command pairs per side (1–64) |
| `--neural-root-our-widening` | Inherit our exponent | Our exponent at the current decision only (0–1) |
| `--neural-root-opp-widening` | Inherit opponent exponent | Exponent for each opponent configuration at the current decision only (0–1) |
| `--neural-root-opp-human-weight` | 0 (off) | Weight of the human policy in opponent root rankings (0–1) |
| `--neural-human-checkpoint` | `reply_policy.pt` beside the main checkpoint | Optional path to the human reply policy |
| `--neural-root-opp-exploration` | 0 (off) | Fraction of root visits shared evenly across eligible opponent replies in each sampled team (0–1) |
| `--neural-root-opp-mix` | Off | Sample eligible root replies using 80% UCB, 15% softmax and 5% uniform exploration |
| `--neural-root-min-actions` | Inherit action minimum | Minimum ranked command pairs per side at the current decision only (1–64) |
| `--neural-root-max-actions` | Inherit action cap | Maximum ranked command pairs per side at the current decision only (1–64) |
| `--neural-min-visits` | 0 (off) | Upper limit on the adaptive visit target for each eligible action on both sides |
| `--neural-visit-divisor` | 32 | Positive divisor controlling how quickly the target grows |
| `--neural-crit-delay` | Omitted (off) | Number of selections per joint matchup before ordinary crits become eligible (0 for immediate) |
| `--neural-virtual-loss` | 1 | Temporary zero-score visit weight per in-flight walk (0–255, fractions allowed) |
| `--neural-cache-size` | 16384 | Maximum exact neural observations per decision (positive integer) |

At every node, the search starts with the top `min_actions` pairs and widens
to `ceil(max(1, visits) ** exponent)` when that number is larger. The cap
and the number of legal pairs always take precedence. Exponents range from
0 to 1. Zero keeps the width at the minimum. With the defaults, 13,453 shared
visits allow up to 16 of our moves. An opponent configuration with 3,363 visits
allows up to eight replies.

Use `--neural-min-actions 3 --neural-root-min-actions 1` to let both sides
consider three pairs immediately below the root while keeping the root's
original starting width. The search still selects one pair per side per
simulation. Eligibility does not guarantee a visit.

Each root flag overrides just its corresponding setting. For example, to explore
up to 32 actions per side on the current decision and 16 on subsequent decisions,
append these flags to the neural search command.

```sh
--neural-root-our-widening 0.40 --neural-root-opp-widening 0.40 \
--neural-root-max-actions 32 \
--neural-our-widening 0.30 --neural-opp-widening 0.30 --neural-max-actions 16
```

The root is the first decision in a post-preview neural search. All children,
including replacement decisions on the same turn, use the regular settings.
Team preview and standard Foul Play search are unaffected.

At a node with `N` visits and `k` eligible actions, UCB adds
`max(1, N / k)` to each action's visit count when computing its exploration
bonus. This smoothing leaves actual visits and average rewards unchanged.

### Opponent replies at the root

To rank opponent moves with 90% of the main model's probability and 10%
of the human model's probability, add `--neural-root-opp-human-weight 0.10`
to your existing neural command. Extract `reply_policy.pt` from the
[openVGCengine v0.3.7 model archive](https://github.com/HibikiDev/openVGCengine/releases/download/v0.3.7/openVGCengine-0.3.7-models-ckpt_87000.zip)
beside `ckpt_87000.pt` or point `--neural-human-checkpoint` at the file.
The default weight of zero skips loading and running the human model, even
when a path is supplied.

For each legal opponent command pair, the ranking score is
`(1 - weight) * P_main + weight * P_human`. The human model runs once in
a batch across sampled teams with multiple replies. This changes the order
in which progressive widening admits replies at the root. Our own rankings,
deeper rankings, leaf values and selection rules stay the same. The weight
works independently of the following sampling options.

Use `--neural-root-opp-mix` in place of `--neural-root-opp-exploration 0.10`
to sample opponent replies. These flags are mutually exclusive. Omit both
to use ordinary UCB after minimum visits.

With the mix enabled, each sampled team uses its own search statistics.
Progressive widening determines the eligible replies and any minimum visit
targets take priority. For each remaining selection with multiple replies,
the search chooses a method at random.

- 80% UCB, using the configured virtual loss.
- 15% softmax, with weights proportional to `exp(Q / 0.10)`. Q is the
  opponent's average score over completed visits, or 0.5 for an unvisited
  reply. Pending visits do not affect these weights.
- 5% uniform among eligible replies.

These percentages describe how often the search uses each method. All three
can choose the same move. The mix requires no extra neural inference and
leaves our selection rule and all deeper decisions unchanged.

To tune the mix, supply `--neural-root-opp-mix 0.15,0.05,0.10` with the
softmax share, uniform share and positive temperature in that order. UCB
gets the remaining share. For example, `0.25,0.05,0.10` gives UCB 70%.

With `--neural-root-opp-exploration 0.10`, a team with 10,000 root visits and
four eligible replies targets at least 250 visits per reply. Normal UCB visits
count toward this target. The search picks the least visited reply when one
falls short, then resumes UCB once the targets are met. Each in-flight walk
counts once, even with fractional or zero virtual loss. Newly eligible replies
may still be catching up when the search ends. The target applies to each
opponent reply across all our actions, so individual matchups can still be
rare. This uses existing visit counters and requires no extra model pass.

### Adaptive visits and ordinary critical hits

The experimental settings below apply to neural turn search in both coach
and play modes. Use the same options for offline search and battle benchmarks.

```sh
--neural-root-opp-mix \
--neural-min-visits 16 --neural-visit-divisor 32 --neural-crit-delay 8
```

Each side independently targets `min(16, floor(N / (32 * k)))` visits per
eligible action at every decision. For example, four eligible actions at
512 visits target four visits each. If enabled, the root opponent quota runs
first. The search then selects the least visited eligible action below its
target, breaking ties randomly. Once all targets are met it resumes UCB
or the configured root opponent mix. In-flight
walks count once toward both targets. The search budget can expire before
an action catches up. UCB can continue selecting an action beyond 16 visits.

The crit delay counts selections, including pending walks, for the combination
of our command pair and the opponent's command pair at one concrete node in
one sampled team. The first eight selections use the default simulator.
On selection nine the search caches a second branch with the ordinary
1/24 crit rate enabled for both sides. The first branch stays valid for
pending walks and previous scores remain in the averages. This can happen
within a single inference batch. The delay leaves boosted crit rates,
immunities, damage branching limits and outcome pruning unchanged.
The offline JSON field `crit_rebuilds` counts these additional branches.
They also count toward `transition_misses`.

### Virtual loss

With `--neural-virtual-loss 0.2`, five pending simulations through the same action count as one temporary zero-score visit for both the UCB average and exploration bonus. This applies independently to each side. For moves with no completed visits, the first-play estimate tapers to zero as the move's pending weight reaches one. If no sibling has completed a visit, the initial 0.5 estimate also tapers to zero over the first unit of total pending weight.

A pending walk counts once toward widening even when virtual loss is zero. Higher virtual loss discourages other walks in the same batch from following the same action. Reservations are released on completion or cancellation. Only completed visits appear in the results. The offline JSON reports the effective settings and `root_actions_visited`, the count of our distinct root command pairs with completed visits for each returned policy.

The following flags reproduce the previous search settings.

```sh
--neural-our-widening 0.5 --neural-opp-widening 0.5 --neural-max-actions 64 \
--neural-virtual-loss 3 --neural-cache-size 4096
```

## Use with the client

Keep the environment above and append these flags to the usual `python run.py` command for `--pokemon-format gen9championsvgc2026regmdbo3`.

```sh
--neural-checkpoint ../openVGCengine/models/ckpt_87000.pt \
--neural-precision bf16 --neural-threads 4 --search-time-ms 5000
```

The checkpoint is loaded once before connecting. Omitting `--neural-checkpoint` preserves the existing client and its dependency set. FP32 is the default neural precision. BF16 casts the transformer at every depth while retaining FP32 policy and value heads. Use FP32 on CPUs where BF16 is slow or unavailable.

### One tree for a fixed pool of teams

By default, `--neural-samples 4` draws **four total opponent configurations per turn**. With two known leads and six Pokémon on the sheet, Foul Play chooses four of the six possible reserve pairs without replacement. A revealed or fainted reserve must be included. If fewer than four pairs remain, Foul Play covers each pair before repeating one in a new random order. Every draw samples fresh spreads for the living opponents.

Each draw has equal weight. Identical teams share one simulation state and keep their combined weight. Each pass through the shuffled schedule uses every draw once. Each simulation keeps its team through all turns, replacements and ranking requests. To cover every compatible pair a fixed number of times, use `--neural-samples-per-bring` instead of `--neural-samples`. For example, `--neural-samples-per-bring 3` restores the previous 18 opening draws.

Our move statistics, visit counts and widening are shared at the root and after matching observed histories. A child is identified by its parent, our command pair, the player's encoded observation and our legal pairs. The observation is an approximation of the public history, subject to the event limitations below. Each sample retains its opponent actions, scores and weighted simulator transitions. A switch or damage roll from one team cannot be replayed on a different team. The usual Foul Play selector receives one root policy.

Team sampling and search share the turn budget. The engine reduces the in-flight limit near the deadline. An inference already running can finish late, especially with large batches and short budgets.

Team preview uses standard Foul Play MCTS in both modes. At the root, each
side ranks a lineup using its mean score plus two exploration bonuses.

```text
mean_score + sqrt(8 * ln(N) / lineup_visits) + sqrt(8 * ln(N) / lead_visits)
```

`N` counts visits to the preview root. The second bonus pools visits to the
same two leads in either order across all reserve pairs. Exploring another
back pair for a popular lead reduces the bonus for every lineup with that
opening. Deeper nodes and standard turns keep the single coefficient of 2.0.
The final selection cutoff and temperature are unchanged.

When previous games supply opponent lineups, at least one preview worker
still considers all 90 opposing lineups. With a single worker the full set
is always available. These searches share the existing time budget.

Once the request and team sheets are available, setup and all samples share
one `--search-time-ms` budget. Usage downloads have up to a third of that
time. The bot uses cached or default spreads when a source times out.
Each worker reports cumulative
visits and scores at about 90% of its search time and again before freeing
the tree. Preview uses the latest report per sample and never counts a visit
twice. If no worker reports in time, it uses a short local preview search
with the same lineup constraints. Very short budgets can overrun by one native block
of 1,000 simulations. Sending the choice to Showdown is outside this budget.

## Implementation and checks

[The adapter](../neural/src/shared.rs) compiles the pinned engine's [shared-tree module](https://github.com/ShivaD173/poke-engine-doubles/blob/f7c441f5550b2b3709600461a3e262c487ff4d81/src/mcts_threaded.rs) to call its internal search functions. It suspends in-flight paths for batched predictions and applies the engine's first-play urgency and UCB with visit-based smoothing. The engine samples weighted branches and expands with its own reversible battle instructions. The adapter backs up scores using the engine's move statistics and tracks in-flight visits in 32-bit counters.

Before the first simulation, one batch ranks our root actions once and the opponent's actions separately for each distinct team. A side with only one legal command pair skips ranking. The root value is ignored. The [search settings](#search-settings) determine how many ranked pairs are eligible at the root and below it. Its depth cap is six completed turns. Ranking requests and cancelled paths earn no visits.

The model adapter projects Foul Play observations into the checkpoint's input format. It never calls the other simulator to choose legal actions, advance turns or run search. At a new leaf it caches the value and the inputs to the policy heads. It generates and scores legal pairs for both sides only when selection needs them on a revisit. Each ranking uses the current legal pairs, including their order and Mega flags. The evaluator precomputes the frozen move embeddings once. The per-decision cache stores up to 16,384 exact observations by default, including perspective and history. It evicts the least recently used entries individually. A fixed tensor buffer on the inference device avoids keeping old batches alive through individual row views. The encoder handles the whole batch of unique misses unless the cache is smaller than the input batch, in which case it processes groups of rows. The policy heads process groups of up to 64 observation rows to bound temporary memory. At width 512 its FP32 policy tensors take about 44 KiB per observation, or 704 MiB for 16,384 entries, plus observation keys and bookkeeping.

All transformer layers attend to the full history. After the final attention step, the feed-forward layer runs only on the field and Pokémon tokens used by the value and policy heads.

The serialized state lacks a complete event log. History starts empty and captures switches, last-move changes and faints during search. Repeated identical moves and exact targets can be missing. Unknown or unsupported model IDs can prevent encoding. The [existing mechanics limitations](known-issues.md) apply.

```sh
python -m pip install pytest==8.3.3
python -m pytest -q tests
cargo test --release --locked --manifest-path neural/Cargo.toml
cargo test --release --locked --features mega --manifest-path .build/poke-engine-doubles/Cargo.toml
```

The Rust parity test forces the same opening action pair in both engines and checks both sides' backed-up scores and visits using the upstream heuristic. A separate test reverses the root probabilities and checks the order and widening limits on both sides. Python tests exercise the client path, sampled teams and optional release checkpoint. Set `SHOWDOWN_SIM` to a locally built Showdown `dist/sim` directory to check the selected command pair against an offline Champions battle. The tests do not require a Showdown login.
