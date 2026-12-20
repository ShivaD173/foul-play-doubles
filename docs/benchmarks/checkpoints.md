# Do the neural move rankings hold up after MCTS?

This compares `ckpt_75000.pt` and `ckpt_87000.pt` with the same Foul Play
search and simulator on Regulation M-D. The ranking comparison tests how
well neural predictions anticipate search. The paired games test whether
the bot actually wins more often under a short decision budget.

## Paired battles

**70 wins for 87k and 50 for 75k** gives 87k a 58.3% game win rate.
Of 60 matchups, 87k swept 20, 75k swept 10, and 30 split. Every pair
reused the two lineups and swapped the checkpoints. Treating the
matchup as the unit of comparison gives a two-sided exact sign test
of 20 vs 10 decisive pairs (p = 0.099). This suggests an advantage,
but the evidence is inconclusive.

Both models completed a median of 47 simulations per non-forced neural
search at 250 ms. The result may change at multi-second budgets.

## How often did the predicted top eight include the MCTS winner?

The 87k ranking found eight more leaders across 120 positions at 512
simulations with either checkpoint running the search. Against 75k
search it picked up ten leaders that the old ranking missed and dropped
two. Against 87k search it picked up eleven and dropped three. The two
rankings shared an average of 6.01 of their top eight actions in positions
with more than eight options.

Each cell counts positions where the neural ranking included the visit
leader within the specified cutoff. Compare adjacent rows to keep the
search result fixed while changing the predictions.

| Simulations | MCTS | Prediction | First | Top 8 | Top 16 | Top 24 | Top 32 |
|---:|---|---|---:|---:|---:|---:|---:|
| 512 | 75k | 75k | 12/120 | 56/120 | 86/120 | 98/120 | 109/120 |
| 512 | 75k | 87k | 16/120 | 64/120 | 83/120 | 100/120 | 110/120 |
| 512 | 87k | 75k | 11/120 | 57/120 | 81/120 | 98/120 | 110/120 |
| 512 | 87k | 87k | 12/120 | 65/120 | 87/120 | 101/120 | 110/120 |
| 2,048 | 75k | 75k | 7/30 | 19/30 | 25/30 | 26/30 | 29/30 |
| 2,048 | 75k | 87k | 9/30 | 20/30 | 26/30 | 29/30 | 30/30 |
| 2,048 | 87k | 75k | 10/30 | 18/30 | 28/30 | 29/30 | 29/30 |
| 2,048 | 87k | 87k | 13/30 | 22/30 | 27/30 | 29/30 | 30/30 |

## How many strong alternatives did the top eight capture?

The threshold columns count positions where at least one of the eight
predictions reached that percentage of the leader's visits. Overlap is
the average number of predictions that finished in the MCTS top eight.
Visit share is the mean fraction of visits spent on the predicted eight.
The last two columns exclude positions with eight or fewer joint actions,
leaving 112 and 29 positions at the respective budgets.

| Simulations | MCTS | Prediction | ≥75% | ≥80% | ≥85% | Overlap out of 8 | Visit share |
|---:|---|---|---:|---:|---:|---:|---:|
| 512 | 75k | 75k | 90/120 | 84/120 | 74/120 | 2.55 | 24.5% |
| 512 | 75k | 87k | 95/120 | 89/120 | 81/120 | 2.80 | 25.5% |
| 512 | 87k | 75k | 86/120 | 80/120 | 71/120 | 2.69 | 24.5% |
| 512 | 87k | 87k | 91/120 | 85/120 | 79/120 | 2.74 | 25.4% |
| 2,048 | 75k | 75k | 25/30 | 25/30 | 24/30 | 3.67 | 29.0% |
| 2,048 | 75k | 87k | 27/30 | 27/30 | 25/30 | 3.98 | 30.6% |
| 2,048 | 87k | 75k | 24/30 | 23/30 | 23/30 | 3.16 | 28.3% |
| 2,048 | 87k | 87k | 28/30 | 27/30 | 27/30 | 3.56 | 30.1% |

## What the difference means

Averaging the two search references equally within each position, the
87k top eight covered the leader **6.7 percentage points** more often
at 512 simulations (95% interval +2.5 to +11.3). At 2,048 simulations
the gain was **8.3 points** (−1.7 to +20.0). For the 85% cutoff the
corresponding gains were 6.3 points (+1.7 to +10.8) and 8.3 points
(−3.3 to +21.7). These are percentile intervals from 10,000 bootstrap
resamples of whole games with replacement, using seed 0. They describe
variation across the sampled games and do not account for changes of
seed or search settings.

The searches agreed on the exact leader in only 20/120 positions at 512
simulations and 16/30 at 2,048. In the deeper check the 75k leader
cleared the 87k search's 85% cutoff in 25/30 positions, and the reverse
held in 23/30. Several actions can be competitive even when the two
models disagree on first place.

The results favor 87k for ordering the first few actions. They give
little reason to tighten the root cap. At 2,048 simulations its first
eight missed the leader in 8–10 positions, its first 16 missed in 3–4,
and its first 32 covered all 30 with either reference. The smaller
sample leaves considerable uncertainty about rarer misses. A longer
paired battle test would help establish the effect on win rate under
normal play. These results do not isolate the leaf value head.

## How to read the comparison

The [rankings CSV](checkpoint-ranks.csv) records each combination of position,
simulation budget, search checkpoint and prior checkpoint. `old` is
`ckpt_75000.pt` and `new` is `ckpt_87000.pt`. A rank of 1 is the highest
neural probability for one legal joint action, including both Pokémon,
targets, switches and Mega choices. Before comparing the two neural rankings
I matched every legal action by its pair of commands. The
[action CSV](checkpoint-actions.csv) gives both ranks and all root visit
counts per joint action. Blank cells mean no deeper search was run on
that position. Zero means that action received no visits.

* **Leader coverage** counts positions where the neural top K contained
  the most visited action after search. As in the [action cap audit](action-cap.md),
  the earlier rank in the searching model breaks a tie for first.
* **Top-eight overlap** counts how many of the model's eight predictions
  were also in the eight most visited actions. Ties that cross eighth place
  receive fractional credit. For example, if four moves tie for two
  remaining spots, each earns half a hit. The overlap and share of visits
  use only positions with more than eight legal options.
* **Candidate coverage** counts positions where at least one prediction
  reached a given fraction of the leader's completed visits. The CSV gives
  all qualifying ranks, with exact ties at each threshold included. At 85%
  a qualifying action clears the bot's visit cutoff before final selection.
* Neither checkpoint is an independent judge. Each influences both its
  rollout values and the order in which actions enter its tree. To assess
  ranking quality on equal terms, score both rankings against the same
  search, then repeat using the other search as the reference.

### Search settings

The [120 saved positions](md-action-cap.jsonl.gz) are four decisions from
each of 30 M-D games. The 30-position check takes the same one position
per game as the earlier benchmark. These positions overlap the larger set.
The original [512](action-cap-50-screen.csv) and [2,048](action-cap-50-check.csv)
visit counts are reused for the old model. I regenerated the old neural
order and verified every saved leader by rank and command. The new model
searched the same states with the same seed rules (bases 42 and 515),
opponent samples, schedules, CPU BF16, batch 64 and virtual loss 0.05.
The screen uses one inference thread for the new checkpoint, and the
original screen and both deeper searches use four. Budgets are counts
of completed simulations. On four spot checks per model, rerunning
with the alternate thread count reproduced every root visit count.

Both sides could choose from the first 64 ranked actions immediately
at the root. Both used exponent 0.50 below it. Every admitted player
action received at least one visit. Ranks above 64 in the searcher's
ordering could not be tested. This measures how the ranking holds up
under broad search. A live search with tighter widening can behave
differently.

### Local battles

The [game results](checkpoint-games.csv) use Foul Play
[`068bf57`](https://github.com/ShivaD173/foul-play-doubles/tree/068bf57)
and [Showdown](https://github.com/smogon/pokemon-showdown/tree/71f3f3178ae50583272f9686a29c6c3a877f3e6f)
as referee. The [30 team files](../../scripts/benchmark_teams/hibiki-md/README.md)
are numbered in sheet order. Every team appears in four distinct pairings.
For each matchup, the team order, preview selections and Showdown seed
are fixed across both games. The checkpoints switch sides. The result
counts include both games. A split is a tied pair.

The local harness uses the referee and turn handling from
[`benchmark_battles.py`](../../scripts/benchmark_battles.py) with a neural
player on each side. It uses default offline spreads, four samples,
250 ms per decision, two CPU threads, BF16, batch 16 and virtual loss
0.05. Both sides widen at 0.40 with a cap of 32 at the root and 0.30
with a cap of 16 below it. Minimum eligibility is one. Each game runs
its players sequentially, with two games running concurrently on
separate CPU cores. The time budget makes exact replay nondeterministic.

### Checkpoint compatibility

The old player used [openVGCengine v0.3.3](https://github.com/HibikiDev/openVGCengine/releases/tag/v0.3.3).
The new player used a separate [v0.3.6](https://github.com/HibikiDev/openVGCengine/releases/tag/v0.3.6)
build of both native extensions with the Special Order fallback removed
from the temporary adapter. A Mega Tatsugiri probe confirmed ability ID
319 in the new inputs. Neither the simulator nor the live model was
upgraded in the branch. Both players use Foul Play's simulator. The
30-team pool includes Mega Heatran but no Tatsugirinite or Toxic Boost
sets, so these games cannot measure all of the M-D corrections.
