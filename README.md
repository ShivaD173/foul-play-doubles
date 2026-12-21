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

## Ladder opponents

With `--bot-mode search_ladder`, add `--block-bots` to request Showdown's
bot filter or `--allow-bots` to opt in to bot opponents. Omit both to leave
the current Showdown setting unchanged. Foul Play sends the preference once
before the first search, including when using `--coach`. It skips this step
for challenges and `--attach`.

Showdown applies the filter to accounts it recognizes as bots. Two accounts
marked as bots can still be paired with each other.

## Spectators

Add `--allow-spectators` to request a public listing for each new ladder
battle or challenge, including in coach mode. Foul Play sends `/hidenext off`.
Your opponent can still hide the battle or restrict access.

By default, Foul Play sends `/hidenext` to hide the battle from public lists.
People with the link can still spectate unless access is restricted.
`--attach` leaves the existing battle’s visibility unchanged.

## Command timing

Add `--random-delay` to wait 0.5–2 seconds before each outgoing Showdown
command, including login, matchmaking, team preview and moves. Each command
gets a fresh delay. The default adds no wait. Leave room on the battle clock
because the delay comes **after** `--search-time-ms`. A manual choice during
that wait still cancels the pending search result.

This flag does not change Showdown's bot designation or matchmaking rules.

## Coach mode

Both `--coach` and `--attach` keep listening during preview, turns and
forced switches. Once Showdown reports your choice or advances the battle,
the coach drops stale advice and follows the next open request. Neural
search stops between batches. Already running standard MCTS jobs can finish
in the background. Showdown may keep a browser choice private until both
players have chosen.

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
If Showdown makes a game private as it starts, the coach follows the updated
room ID for that game. If the original room is missing, it waits up to five
seconds for the updated ID.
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

The terminal shows up to five eligible preview lineups and every eligible
turn choice, highest probability first. An unrestricted preview has 15 lead
pairs and six reserve pairs per lead. MCTS gives extra exploration priority
to lead pairs with fewer visits across all their reserve choices.

At preview, **Other leads** shows up to three additional lead pairs even if
the bot would always pick one lineup. Each percentage in this section is
the lead's share of MCTS visits across all reserve choices. The coach shows
the most visited reserves for each lead.

```text
Coach | Turn 1 | Bot selection probability
   81.76%  Raichu (Mega) → Zap Cannon → Gholdengo (foe 2)  |  Arcanine → Protect
   18.24%  Raichu → switch to Dragonite  |  Arcanine → Protect
```

**Bot selection probability** describes how often the bot would select each pair after its
85% visit cutoff, neural [endgame tiebreaker](docs/neural-search.md#final-action-selection) and softmax.
These percentages do not estimate your chance of winning. The coach uses the
four Pokémon you actually bring. It works with standard and neural search.

### Taking over a turn during autoplay

You can play a turn in your browser while the bot searches. Once Showdown
reports a submitted choice, battle action or new request, the bot discards
the old result and resumes on the next open request. This also covers team
preview and forced switches. Neural search stops between batches. Active
standard MCTS workers can finish in the background.

Showdown may keep a click in another window private until both players
have chosen. Use `--coach` if you need full control while waiting for the
opponent.

## Battle logging

Use `--log-level` for the console. To keep the console concise and save a
detailed log for reviewing decisions later, append these flags to `run.py`.

```sh
--log-level INFO --log-to-file --file-log-level TRACE
```

Each level also includes the levels below it in this table.

| Level | What you see |
| --- | --- |
| `TRACE` | Showdown messages, serialized simulator states, neural search seed and sample schedule, and damage rolls |
| `DEBUG` | Our neural move rankings, visits and average scores for each root action, opponent visit shares, cache and batching statistics |
| `VERBOSE` | Opponent spread predictions, sample details, moves, weather, stat changes and other battle events |
| `INFO` | Turns, search summaries, top five visit shares, final selection probabilities and the bot's choice |
| `WARNING` | Missing data and other warnings |
| `ERROR` | Failed requests and other errors |
| `CRITICAL` | Critical failures |

The console defaults to `DEBUG` for the bot and `WARNING` for coach mode.
Coach recommendations always print. File logging is off by default.
`--log-to-file` saves logs under `logs/` at `DEBUG` unless you set
`--file-log-level`. Review trace logs before sharing them. They can include
private team data and battle room links.

In neural searches, `neural_rank=1` is the model's first choice for widening.
An unvisited action has `avg_score=n/a`. The opponent rows combine visits
across sampled teams and are sorted by visits. Their scores are from the
opponent's perspective.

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
