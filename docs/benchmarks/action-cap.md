# How often does a neural action cap exclude a candidate?

A candidate has **at least 75%, 80% or 85% of the most visited joint
action's completed visits** in that position. The benchmark applies all
three thresholds to the same search using integer arithmetic, including
ties at the cutoff. Both slots together form one action. Rank 1 is the
first move pair in neural order, before MCTS. Live selection uses 85%.
This audit stops before the endgame tiebreaker and softmax.

The [75k and 87k checkpoint comparison](checkpoints.md) revisits these
positions with both models and includes paired M-D battles. The tables
below report the original 75k runs. The commands use 87k so you can
repeat the experiments on the current build. Results may differ.

## Minimum actions below the root

The [timed runs](min-actions.csv) compare minimums of 1, 2, 3 and 4
per side at every decision below the root. The root always starts at
one action, widens at 0.40 and caps at 32. Children widen at 0.30 and
cap at 16. With that exponent and enough legal moves, the original
minimum of one permits two actions at 2 visits, three at 11 and four
at 39. A higher minimum changes how soon actions can be chosen. Each
simulation still takes one action per side at each decision.

The sample has three positions each from turns 1, 2, 3 and 4 or later,
drawn from the earlier 30-position check. Each gets four seconds per
setting on CPU BF16 with four threads, batch 64, VL 0.05 and four opponent
draws. All settings use the same per-position seed. After a warmup on
the first position, the run order cycles through 1/2/4/3, 2/3/1/4,
3/4/2/1 and 4/1/3/2. Wall time includes the search call and result
conversion, excluding model loading. Depth counts completed turns.

| Minimum | Mean wall time | Simulations/s change | Mean depth | Change in simulations reaching depth 3+ | Visit leader changed |
|---:|---:|---:|---:|---:|---:|
| 1 | 4,003 ms | Baseline | 1.640 | Baseline | — |
| 2 | 3,998 ms | +0.7% | 1.644 | +0.8% | 0/12 |
| 3 | 3,995 ms | +5.6% | 1.596 | −40.3% | 4/12 |
| 4 | 3,991 ms | +9.0% | 1.561 | −51.2% | 4/12 |

Each percentage is the median of the 12 per-position changes relative
to minimum 1. This gives the fast endgame as much weight as any opening.
Mean depth also weights each position equally. At minimum 3 or 4 the
search often completed more simulations while reaching fewer third turns.
One timed run per position and setting cannot establish small speed
differences or tell us whether a changed move was better.

As a cross-check, `g05-p1-t1`, `g01-p2-t2`, `g02-p1-t3` and `g07-p2-t4`
were replayed at exactly 1,024 simulations each. Minimums 1 and 2 produced
identical root visit counts and depth histograms on all four. A new child
often receives a leaf evaluation before move selection. On the next visit
the selector counts the current traversal too, so two actions can already
be eligible with the original settings. Minimum 3 changed the visit counts
in all four replays and the leader in one.

To repeat a setting, change the minimum and the output filename together.
The benchmark script runs one setting at a time.

```sh
python scripts/benchmark_action_cap.py --natural \
  --neural-checkpoint ../openVGCengine/models/ckpt_87000.pt \
  --neural-device cpu --neural-precision bf16 --neural-threads 4 \
  --neural-batch-size 64 --neural-virtual-loss 0.05 \
  --neural-our-widening 0.30 --neural-opp-widening 0.30 \
  --neural-root-our-widening 0.40 --neural-root-opp-widening 0.40 \
  --neural-root-min-actions 1 --neural-root-max-actions 32 \
  --neural-min-actions 2 --neural-max-actions 16 \
  --seed 515 --search-time-ms 4000 --output min2.csv \
  --only g05-p1-t1 g09-p1-t1 g17-p2-t1 g01-p2-t2 g13-p2-t2 g22-p1-t2 \
    g02-p1-t3 g08-p1-t3 g27-p2-t3 g07-p2-t4 g12-p2-t5 g25-p1-t10
```

## Widening only at the root

The [paired root comparison](action-cap-root.csv) uses all five positions
with at least 64 legal actions in the original one-per-game sample. Each
position gets 4,096 simulations with normal widening, four opponent draws,
batch 64, VL 0.05, CPU BF16 and seed base 515. The order of the three
settings rotates by position. Both sides use the same root exponent.
Every deeper decision keeps exponent 0.30 and cap 16.

| Root cap | Root exponent | Our actions tried per position | Mean depth | Mean CPU time per search | Positions with a visit leader past rank 16 |
|---:|---:|---:|---:|---:|---:|
| 32 | 0.40 | 28 | 1.846 | 13.29 s | 0/5 |
| 32 | 0.50 | 32 | 1.589 | 12.04 s | 1/5 |
| 64 | 0.50 | 64 | 1.469 | 11.27 s | 1/5 |

At 0.50, increasing the cap from 32 to 64 left the visit leader unchanged
in all five positions. Ranks 33–64 received **8,590 of 20,480 visits (41.9%)**.
Rank 46 in `g17-p2-t1` received 144 visits versus 184 for the leader, the
only action beyond 32 to reach 75%. None reached 80% or 85%. Changing
the exponent from 0.40 to 0.50 at cap 32 changed the leader in three
positions. The fixed simulation budget allows depth comparisons, but
the faster runs could fit more simulations in a fixed time.

At this budget, 0.40 can admit at most 28 of our actions. At 0.50, rank 64
becomes eligible after 3,970 root visits, leaving only 126 simulations.
Opponent replies widen separately per configuration, so the opponent
may see fewer options. This small sample focuses on wide positions and
does not estimate win rate or performance at longer budgets.

To repeat one setting after rebuilding with `make neural`, run the command
below. For the other two runs, use root cap 32 and set both root exponents
to 0.40 or 0.50. Choose a separate output file for each run.

```sh
python scripts/benchmark_action_cap.py --natural \
  --neural-checkpoint ../openVGCengine/models/ckpt_87000.pt \
  --neural-device cpu --neural-precision bf16 --neural-threads 4 \
  --neural-batch-size 64 --neural-virtual-loss 0.05 \
  --neural-max-actions 16 --neural-our-widening 0.30 --neural-opp-widening 0.30 \
  --neural-root-max-actions 64 --neural-root-our-widening 0.50 --neural-root-opp-widening 0.50 \
  --seed 515 --iterations 4096 --output root64.csv \
  --only g06-p1-t1 g09-p1-t1 g13-p2-t2 g17-p2-t1 g19-p2-t1
```

## Cap 64 with 0.50 widening

Both sides used exponent 0.50. The [512-simulation screen](action-cap-50-screen.csv)
opened the first 64 legal actions per side immediately at the root so
ranks 33–64 could compete. The [2,048-simulation repeat](action-cap-50-check.csv)
did the same on the original one-per-game sample. The paired
[normal widening run](action-cap-50-natural.csv) used those same 30
positions, seeds and budgets with 0.50 widening at the root too.
The screen and repeat use 0.50 only below the root.

With normal widening, rank 33 becomes eligible once the root has 1,025
completed or pending visits. At 512 simulations only ranks 1–23 can compete,
and at 2,048 the limit is rank 46. Each opponent configuration widens
separately. We count our actions across the shared tree.

### 120 positions at 512 simulations with the root fully open

Each cell counts **positions**. The three numbers in a column correspond
to **75% / 80% / 85%** of the leader's visits. “Any” means at least one
qualifying action ranked below the cutoff. “All” means the top ranks held
no qualifying action. “Tried” counts positions with at least one visit
beyond the cutoff, regardless of whether the action qualified. Leader
ties go to the best neural rank.

| Outside top | Legal | Tried | Any beyond | All beyond | Leader beyond |
|---:|---:|---:|---:|---:|---:|
| 8 | 112 | 112 | 98 / 95 / 92 | 30 / 36 / 46 | 64 |
| 16 | 106 | 106 | 78 / 72 / 68 | 10 / 13 / 18 | 34 |
| 24 | 99 | 99 | 61 / 54 / 45 | 3 / 6 / 11 | 22 |
| 32 | 94 | 94 | 47 / 39 / 32 | 1 / 3 / 4 | 11 |

All 5,505 admitted actions earned visits. At 85%, 69 of 521 qualifying
actions ranked 33–64. In 28 of the 32 positions with such an action,
at least one top-32 action also qualified. Tightening the threshold
can increase the “all” count when it eliminates the last top-32 candidate.
These are exclusions from one search. Changing the cap and rerunning
can redistribute visits.

### 30 positions at 2,048 simulations

With **the root fully open**, all 1,348 admitted actions earned visits.
The same 30 positions had 12 / 9 / 8 cases with a candidate outside the
top 32 at 512 simulations, compared with 7 / 7 / 6 here. Both the seed
and the budget changed. Only four positions kept the same visit leader.

| Outside top | Legal | Tried | Any beyond (75 / 80 / 85%) | All beyond (75 / 80 / 85%) | Leader beyond |
|---:|---:|---:|---:|---:|---:|
| 8 | 29 | 29 | 22 / 22 / 21 | 5 / 5 / 6 | 11 |
| 16 | 28 | 28 | 19 / 18 / 17 | 0 / 0 / 1 | 5 |
| 24 | 25 | 25 | 10 / 10 / 9 | 0 / 0 / 1 | 4 |
| 32 | 24 | 24 | 7 / 7 / 6 | 0 / 0 / 0 | 1 |

The only leader past 32 was rank 49 in `g13-p2-t2`, with 127 visits.
The best top-32 action earned 119 visits (94% of the leader).

With **normal widening**, the search tried at least one action beyond 32
in all 24 positions where one was legal. It tried 1,169 actions in total.

| Outside top | Legal | Tried | Any beyond (75 / 80 / 85%) | All beyond (75 / 80 / 85%) | Leader beyond |
|---:|---:|---:|---:|---:|---:|
| 8 | 29 | 29 | 21 / 20 / 18 | 4 / 5 / 5 | 10 |
| 16 | 28 | 28 | 15 / 14 / 13 | 0 / 0 / 0 | 5 |
| 24 | 25 | 25 | 8 / 7 / 7 | 0 / 0 / 0 | 3 |
| 32 | 24 | 24 | 6 / 5 / 5 | 0 / 0 / 0 | 3 |

All 30 positions retained at least one top-16 candidate at 85%. The three
leaders outside the top 32 had close alternatives inside it. In `g01-p2-t2`
the best top-32 action received 103 of the leader's 107 visits, in
`g07-p2-t4` it received 48 versus 50, and in `g27-p2-t3` it received
68 versus 75. Opening the root immediately and widening normally produced
the same leader in 12 of 30 positions. Neither result measures win rate.

### Rechecking the 11 leaders outside the top 32

The [4,096-simulation retest](action-cap-50-retest.csv) used normal
widening, batch 64 and seed base 2026 on all 11 positions where a rank
33–64 action led the 512-simulation screen. All 639 admitted actions
earned visits. None of those 11 original leaders cleared even 75% on
the repeat. Other actions past 32 still qualified in two positions.

| Outside top | Any beyond (75 / 80 / 85%) | All beyond (75 / 80 / 85%) | Leader beyond |
|---:|---:|---:|---:|
| 8 | 10 / 10 / 10 | 3 / 4 / 4 | 7 |
| 16 | 6 / 5 / 4 | 2 / 2 / 2 | 3 |
| 24 | 3 / 3 / 2 | 1 / 1 / 1 | 2 |
| 32 | 2 / 2 / 2 | 0 / 0 / 0 | 0 |

In `g07-p1-t1`, ranks 32 and 46 earned 227 and 225 visits. The best
top-24 action earned 158. In `g26-p2-t3`, rank 18 earned 348 visits
against 180 for the best top-16 action. These cases show what a smaller
cap could miss. This selected sample cannot estimate how often it happens.

### 52,000 simulations with normal widening

The [long replay of `g02-p2-t4`](action-cap-50-long.csv) used batch 512
and seed base 42. All 52 legal actions earned visits. Rank 7 (switch to
Heatran and use Fake Out on foe B) led with 7,377 visits. Only that action
cleared 75%. Rank 17 earned 3,546 and the strongest action past 32 earned
2,032. The earlier 0.30 search tried 12 actions and chose rank 1. Both the
cap and the exponent changed, so this comparison cannot separate their
effects or tell us which move was better.

## Cap 32 with 0.30 widening and a 75% threshold

For the [120-position screen](action-cap-screen.csv), both sides could select
up to 32 neural-ranked actions from the start at the root. Below the root,
both kept the normal 0.30 widening exponent. The data cover all 3,431
eligible joint actions on our side, each with at least one visit.

| Rank cutoff | Positions with more legal actions | Any candidate beyond | All candidates beyond | Individual candidates beyond | Visit leader beyond |
|---:|---:|---:|---:|---:|---:|
| 8 | 112 | 95 | 25 | 394 | 52 |
| 16 | 106 | 65 | 6 | 199 | 18 |
| 24 | 99 | 40 | 3 | 80 | 8 |

Each position counts once in the **any** and **all** columns, regardless
of how many moves qualify. The individual counts are out of 680 qualifying
actions across the 120 positions. Tied visit leaders use the earliest neural
rank. The cutoffs overlap. For example, rank 25 is beyond all three.
The table describes which candidates would be excluded from this search's
results. Rerunning with a different cap can redistribute visits.

### Larger searches

For a second [one-position-per-game sample](action-cap-check.csv), one
position was drawn from each group of four in file order using Python
`random.Random(515).choice`, independently of the screen's results.
These searches used the same BF16 settings with 2,048 simulations and
seed base 515. The average search depth was 1.41 turns.

| Rank cutoff | Positions with more legal actions | Any candidate beyond | All candidates beyond | Individual candidates beyond | Visit leader beyond |
|---:|---:|---:|---:|---:|---:|
| 8 | 29 | 21 | 6 | 149 | 11 |
| 16 | 28 | 16 | 0 | 81 | 5 |
| 24 | 25 | 8 | 0 | 27 | 1 |

At 512 simulations, 17 of those same 30 positions had a qualifying
candidate beyond rank 16. At 2,048, six of the 16 positions with an
outside candidate had **every** admitted action within the threshold.
The median number of candidates was three in both samples.

The [FP32 follow-up](action-cap-retest.csv) repeats all 18 cases whose
leader ranked 17 or worse. Each gets 2,048 simulations, batch 128 and
seed base 2026. Thirteen had a qualifying action beyond 16, five had a
leader beyond 16, and two chose the same leader as in the first pass.
This subset was selected for unusual results and cannot estimate their
frequency in the full population.

* `g02-p2-t4` had rank 17 (switch to Heatran and use Focus Blast on foe A)
  lead with 29 visits in the screen and 144 on the repeat. Ranks 7, 15
  and 27 also passed the 108-visit cutoff on the repeat.
* `g27-p1-t2` had rank 18 (Mega Zap Cannon and Wave Crash into foe A)
  lead with 38 and then 221 visits. On the repeat it was the only
  action to clear 166 visits. The best top-16 action had 126.

### Normal widening spot check

For [one 52,000-simulation check](action-cap-natural.csv), I chose the first
repeat leader, `g02-p2-t4`, and restored normal progressive widening while
keeping the cap at 32. The search used CPU BF16, batch 512, base seed 42,
four opponent draws and VL 0.05. Of the 52 legal moves, ranks 1–26 became
eligible, but only ranks 1–12 earned visits. Rank 1 (switch to Rillaboom and
use Fake Out on foe B) earned 31,625 visits and was the only move to clear
the 23,719-visit cutoff. Rank 17 earned zero.

This example shows how a move can go untested even with a large cap.
The search budget, batching and widening differed from the screen, so
it cannot isolate their effects or establish which move was stronger.
To repeat it, add `--natural --iterations 52000 --neural-batch-size 512
--only g02-p2-t4` to the CPU command below.

## Method

The [frozen input file](md-action-cap.jsonl.gz) contains 120 distinct
post-preview decision snapshots from 30 local Showdown Regulation M-D
games. Each of [Hibiki’s 30 teams](../../scripts/benchmark_teams/hibiki-md/README.md)
appears as our team four times. Both players used standard Foul Play MCTS,
50 ms per search and generic Champions spread priors to generate the
positions. The neural model evaluated the resulting decisions separately.
There are 32 turn-one positions, 60 from turns two and three and 28 from
turn four or later. No forced replacement prompts were sampled.

Each record contains the serialized states, visibility masks and draw
schedule from four opponent samples. Repeated draws keep their weight.
The benchmark uses one shared tree per position. Opponent columns count
distinct private configurations with a qualifying reply beyond each cutoff,
using the visit leader and neural ranking **within that configuration**.
Opponent counts are blank for normal widening runs.

The screen used `ckpt_75000.pt`, CPU BF16 encoder with FP32 heads,
512 simulations, batch 64, VL 0.05 and seed base 42. Each search adds
100 times the zero-based game index, 10 times the side number and the turn
to the seed base. The average depth was 1.10 turns. With a shallow search,
visits can be spread nearly uniformly. A large candidate set can reflect
uncertainty. These measurements do not establish win rate.

## Reproduce

From the Foul Play checkout after `source .venv/bin/activate` and `make neural`,
run the cap 64 experiments with the following commands.

```sh
audit() {
  python scripts/benchmark_action_cap.py \
    --neural-checkpoint ../openVGCengine/models/ckpt_87000.pt \
    --neural-device cpu --neural-precision bf16 --neural-threads 4 \
    --neural-max-actions 64 --neural-our-widening 0.50 --neural-opp-widening 0.50 \
    --neural-virtual-loss 0.05 "$@"
}
audit --iterations 512 --seed 42 --output screen50.csv
ids=$(tail -n +2 docs/benchmarks/action-cap-check.csv | cut -d, -f1)
audit --iterations 2048 --seed 515 --only $ids --output check50.csv
audit --iterations 2048 --seed 515 --only $ids --natural --output natural50.csv
outliers=$(awk -F, 'NR>1 && $7>32 {print $1}' screen50.csv)
audit --iterations 4096 --seed 2026 --only $outliers --natural --output retest50.csv
audit --iterations 52000 --seed 42 --only g02-p2-t4 --neural-batch-size 512 \
  --natural --output long50.csv
```

The original cap 32 screen uses the benchmark defaults.

```sh
python scripts/benchmark_action_cap.py \
  --neural-checkpoint ../openVGCengine/models/ckpt_87000.pt \
  --neural-precision bf16 --output screen.csv
```

For a live-style test on Apple Silicon using a 20-second budget per position:

```sh
python scripts/benchmark_action_cap.py \
  --neural-checkpoint ../openVGCengine/models/ckpt_87000.pt \
  --neural-device mps --neural-precision fp32 --neural-batch-size 512 \
  --neural-max-actions 32 --natural --search-time-ms 20000 \
  --output natural.csv
```

Omit `--natural` to open the top 32 at the root immediately. Use
`--only g02-p2-t4 g03-p1-t1` to replay particular rows. The script defaults
to VL 0.05, both exponents 0.30, four threads and 16,384 cache entries.
For the one-per-game check, add `--iterations 2048 --seed 515` and
`--only` followed by the first-column IDs in the check CSV.

For the FP32 follow-up, use `--iterations 2048 --neural-batch-size 128
--seed 2026 --neural-precision fp32` with the `--only` position IDs from
the first column of the follow-up CSV.

The CSV's candidate and opponent columns retain the original 75% definition.
The terminal report computes all three thresholds from `visits_by_rank`,
the completed counts for the first 64 legal actions, the largest supported
cap. The report skips cutoffs at or above the search cap. The benchmark
leaves live search settings unchanged.

With normal widening, an action at rank `k+1` becomes eligible only when
`ceil(visits ** 0.30) > k`. That requires roughly 1,025 visits for rank 9,
10,322 for rank 17 and 39,876 for rank 25. Eligibility does not guarantee
selection by UCB. Our root shares visits across draws. Each opponent
configuration widens on its own visits.
