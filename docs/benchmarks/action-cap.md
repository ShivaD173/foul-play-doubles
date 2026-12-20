# How often does a neural action cap exclude a candidate?

A candidate has **at least 75% as many completed visits as the most visited
joint action** in that position. Both slots together form one action. A rank
of 1 is the first move pair in neural order, before MCTS. The benchmark
uses integer arithmetic, including ties at the cutoff. It applies no softmax
or endgame tiebreaker. Live selection still uses its own 85% cutoff.

## Results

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

From the Foul Play checkout after `source .venv/bin/activate` and `make neural`:

```sh
python scripts/benchmark_action_cap.py \
  --neural-checkpoint ../openVGCengine/models/ckpt_75000.pt \
  --neural-precision bf16 --output screen.csv
```

For a live-style test on Apple Silicon using a 20-second budget per position:

```sh
python scripts/benchmark_action_cap.py \
  --neural-checkpoint ../openVGCengine/models/ckpt_75000.pt \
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

The CSV includes the neural ranks that qualified and the completed visit
counts in rank order for the first 64 legal actions, the largest supported
cap. The benchmark leaves live search settings unchanged.

With normal widening, an action at rank `k+1` becomes eligible only when
`ceil(visits ** 0.30) > k`. That requires roughly 1,025 visits for rank 9,
10,322 for rank 17 and 39,876 for rank 25. Eligibility does not guarantee
selection by UCB. Our root shares visits across draws. Each opponent
configuration widens on its own visits.
