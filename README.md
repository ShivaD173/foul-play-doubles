# Foul Play ![umbreon](https://play.pokemonshowdown.com/sprites/xyani/umbreon.gif)

This is a fork of github.com/pmariglia/foul-play for playing doubles.

## Champions status

For Champions VGC 2026 Reg M-D, use `--pokemon-format gen9championsvgc2026regmdbo3`. Follow the [engine update and rebuild steps](docs/neural-search.md#regulation-m-d) after pulling. See
[known issues and engine installation](docs/known-issues.md). The document links
the complete remaining-mechanics inventory in the engine fork and explains how
to use its Mega Evolution build instead of the pinned PyPI package.

See [search performance](docs/performance.md) for worker reuse, benchmarks,
and the engine rebuild command for the MCTS optimizations.

To compare neural and standard MCTS in full games, run the
[local Showdown battle benchmark](docs/neural-search.md#head-to-head-battles).

## Coach mode

### Join a battle already in progress

Keep playing in your browser and log the coach into the same Showdown account.
From the Foul Play directory, run

```sh
source .venv/bin/activate
python run.py --attach --ps-username "Your Showdown name" --search-time-ms 5000
```

The terminal prompts for your password. Add your usual `--neural-checkpoint`,
device and batch flags to use neural search. Without a checkpoint this uses
standard MCTS. No team file or battle link is needed.

`--attach` includes coach mode and skips matchmaking, team upload and avatar
changes. It waits for a Champions VGC M-C or M-D battle in the account's
active games and joins it. Open team sheets are required. Keep choosing in
the browser, including ready checks between games. When Showdown lists a
best-of-three set, the coach follows subsequent games until the set ends.
Press Ctrl+C to disconnect the coach.

Use `--pokemon-format` to filter by format. If several battles match,
add `--battle-room BATTLE_ID` to select a single game. The coach rebuilds
the current position from room history and your private request. It skips
advice for a choice already submitted. Your current stats come from Showdown.
If two stat point allocations produce the same lowered stat after nature
rounding, the coach uses the smaller allocation for future Mega calculations.

### Start a match with coaching

Append `--coach` (alias `--advice`) to your usual `python run.py` command.
Sign into Showdown on the same account and use the printed room name to
join the battle. Matchmaking and team upload still use your selected bot
mode. You choose your team, moves, switches and best-of-three ready checks
in Showdown. Coach mode leaves the timer alone and never submits a default
choice after a rejection.

The terminal shows the five most likely distinct preview lineups and every
eligible turn choice, highest probability first. At preview, MCTS searches
each combination of two leads and two reserves once per side, using roster
order within each pair. An unrestricted team has 90 choices. For example,

```text
Coach | Turn 1 | Bot selection probability
   81.76%  Raichu (Mega) → Zap Cannon → Gholdengo (foe 2)  |  Arcanine → Protect
   18.24%  Raichu → switch to Dragonite  |  Arcanine → Protect
```

Percentages describe how often the bot would select each pair after its
85% visit cutoff and softmax.
These percentages do not estimate your chance of winning. The coach uses the
four Pokémon you actually bring. It works with standard and neural search.
Use `--log-level INFO` to include search diagnostics and raw visit shares.

## Neural move ranking and leaf values

For the optional Champions M-D and M-C build, follow the [sibling checkout and
checkpoint instructions](docs/neural-search.md#build), then run `make setup`.
This installs the neural dependencies from [pyproject.toml](pyproject.toml)
and builds the three Rust extensions in `.venv`. Use `source .venv/bin/activate`
in each new shell.

Live neural search shares one decision tree across four opponent configurations
by default. Neural probabilities guide progressive widening from the root. See
[team sampling](docs/neural-search.md#one-tree-for-a-fixed-pool-of-teams),
[search settings](docs/neural-search.md#search-settings) and [batch sizing on Apple Silicon](docs/neural-search.md#apple-silicon-and-batch-sizing).
Without `--neural-checkpoint`, the bot keeps its existing search.
