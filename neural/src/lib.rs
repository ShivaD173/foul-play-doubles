mod diagnostics;
mod observe;
use poke_engine::{engine, heuristics, instruction, mcts, state};
#[allow(dead_code)]
mod shared;

use numpy::{IntoPyArray, PyReadonlyArray1};
use observe::Batch;
use pyo3::{exceptions::PyValueError, prelude::*, types::PyDict};
use rand::{rngs::StdRng, seq::SliceRandom, SeedableRng};
use shared::{Request, SearchPolicy, Walk, Widening, World};
use std::time::{Duration, Instant};

// poke_engine's Python extension already embeds mimalloc. On macOS both
// copies would use the same fixed TLS slots (108/109) for independent heaps.
// Keep fp_neural on Rust's system allocator there, including on worker threads.
#[cfg(not(any(target_os = "macos", feature = "system_allocator")))]
#[global_allocator]
static ALLOCATOR: mimalloc::MiMalloc = mimalloc::MiMalloc;

fn infer(py: Python<'_>, evaluate: &Bound<'_, PyAny>, b: Batch) -> PyResult<Vec<f32>> {
    let rows = b.players.len();
    if rows == 0 {
        return Ok(Vec::new());
    }
    let count = rows + b.actions.len() / 5;
    let output = evaluate.call1((
        b.field.into_pyarray(py),
        b.ids.into_pyarray(py),
        b.features.into_pyarray(py),
        b.history.into_pyarray(py),
        b.actions.into_pyarray(py),
        b.players.into_pyarray(py),
    ))?;
    let output = output.extract::<PyReadonlyArray1<f32>>()?;
    let scores = output.as_slice()?;
    if scores.len() != count
        || !scores.iter().all(|x| x.is_finite())
        || scores[rows..].iter().any(|x| *x < 0.)
    {
        return Err(PyValueError::new_err(
            "expected finite values and nonnegative probabilities",
        ));
    }
    Ok(scores.to_vec())
}

/// Each walk keeps its sampled team through all ranking and chance steps.
/// Repeated indices in the shuffled schedule preserve empirical sample weights.
#[pyfunction]
#[pyo3(signature=(
    states, evaluate, *, milliseconds=1000, iterations=0, batch_size=32, seed=0,
    turn=1, seen=None, shared=true, schedule=None, our_widening=0.30,
    opp_widening=0.25, max_actions=16, virtual_loss=1.0, cancelled=None,
    diagnostics=false, benchmark_open_root=false, root_our_widening=None,
    root_opp_widening=None, root_max_actions=None, min_actions=1, root_min_actions=None
))]
#[allow(clippy::too_many_arguments)]
fn search<'py>(
    py: Python<'py>,
    states: Vec<String>,
    evaluate: &Bound<'py, PyAny>,
    milliseconds: u64,
    iterations: u32,
    batch_size: usize,
    seed: u64,
    turn: u16,
    seen: Option<Vec<[u8; 2]>>,
    shared: bool,
    schedule: Option<Vec<usize>>,
    our_widening: f64,
    opp_widening: f64,
    max_actions: usize,
    virtual_loss: f64,
    cancelled: Option<&Bound<'py, PyAny>>,
    diagnostics: bool,
    benchmark_open_root: bool,
    root_our_widening: Option<f64>,
    root_opp_widening: Option<f64>,
    root_max_actions: Option<usize>,
    min_actions: usize,
    root_min_actions: Option<usize>,
) -> PyResult<Bound<'py, PyDict>> {
    let start = Instant::now();
    let limit = if iterations == 0 {
        25_000_000
    } else {
        iterations
    };
    if states.is_empty()
        || !(1..=512).contains(&batch_size)
        || (!shared
            && (batch_size < states.len() || (limit as usize) < states.len() || schedule.is_some()))
        || (milliseconds == 0 && iterations == 0)
        || limit > 25_000_000
        || schedule
            .as_ref()
            .is_some_and(|s| s.is_empty() || s.iter().any(|&i| i >= states.len()))
        || seen.as_ref().is_some_and(|m| m.len() != states.len())
    {
        return Err(PyValueError::new_err(
            "invalid samples, batch size, masks or budget",
        ));
    }
    let descendants = Widening {
        our_widening,
        opp_widening,
        min_actions,
        max_actions,
    };
    let root = Widening {
        our_widening: root_our_widening.unwrap_or(our_widening),
        opp_widening: root_opp_widening.unwrap_or(opp_widening),
        min_actions: root_min_actions.unwrap_or(min_actions),
        max_actions: root_max_actions.unwrap_or(max_actions),
    };
    for limits in [root, descendants] {
        if !(0.0..=1.0).contains(&limits.our_widening)
            || !(0.0..=1.0).contains(&limits.opp_widening)
        {
            return Err(PyValueError::new_err(
                "widening exponents must be between 0 and 1",
            ));
        }
        if !(1..=64).contains(&limits.min_actions) {
            return Err(PyValueError::new_err(
                "min_actions must be between 1 and 64",
            ));
        }
        if !(1..=64).contains(&limits.max_actions) {
            return Err(PyValueError::new_err(
                "max_actions must be between 1 and 64",
            ));
        }
    }
    if !(0.0..=255.0).contains(&virtual_loss) {
        return Err(PyValueError::new_err(
            "virtual_loss must be between 0 and 255",
        ));
    }
    let policy = SearchPolicy {
        root,
        descendants,
        benchmark_open_root,
        virtual_loss: virtual_loss as f32,
    };
    let budget = Duration::from_millis(milliseconds - (milliseconds / 20).min(20));
    let mut worlds = Vec::new();
    for (i, s) in states.iter().enumerate() {
        let state = std::panic::catch_unwind(|| state::State::deserialize(s.trim()))
            .map_err(|_| PyValueError::new_err("invalid Foul Play state"))?;
        worlds.push(
            World::new(state, turn, seen.as_ref().map_or([0, 0], |v| v[i]), policy)
                .map_err(PyValueError::new_err)?,
        );
    }

    let combine = shared && worlds.len() > 1;
    let forced = worlds.iter().all(World::only_action);
    let root_batch = World::root_batch(&worlds, combine, forced).map_err(PyValueError::new_err)?;
    let mut rows = root_batch.players.len();
    let mut batches = usize::from(rows > 0);
    let now = Instant::now();
    let scores = infer(py, evaluate, root_batch)?;
    let mut inference = if forced {
        Duration::ZERO
    } else {
        now.elapsed()
    };
    // The root pass only orders moves. Its value predictions earn no visits.
    World::install_roots(&mut worlds, combine, &scores[rows..]);
    let mut order = schedule.unwrap_or_else(|| (0..worlds.len()).collect());
    let mut sampler = StdRng::seed_from_u64(seed ^ 0xb377cce5);
    let mut rng = StdRng::seed_from_u64(seed);
    let mut active = Vec::new();
    let mut stats = diagnostics.then(diagnostics::Diagnostics::default);
    let mut started = 0;
    let mut depths = [0u32; 7];
    // One counter tuple per selectable joint action, independent of tree size.
    let mut finishes = vec![(0u32, 0u32, 0u32); root.max_actions];
    let mut estimate = Duration::ZERO;
    let limit = if forced { 0 } else { limit };
    let mut next_poll = start;
    while started < limit || !active.is_empty() {
        let before = Instant::now();
        // Even fully cached endgames can run for seconds without calling infer.
        if let Some(stop) = cancelled {
            if before >= next_poll {
                if stop.call0()?.is_truthy()? {
                    break;
                }
                next_poll = before + Duration::from_millis(20);
            }
        }
        let mut target = batch_size;
        if milliseconds > 0 {
            if started == 0 {
                target = worlds.len().min(batch_size);
            } else {
                let left = budget.saturating_sub(start.elapsed());
                if left <= estimate {
                    break;
                }
                if !estimate.is_zero() {
                    target = target.min((left.as_secs_f64() / estimate.as_secs_f64()) as usize);
                }
            }
        }
        active.truncate(target);
        while active.len() < target && started < limit {
            let slot = started as usize % order.len();
            if combine && slot == 0 {
                order.shuffle(&mut sampler);
            }
            active.push(Walk::new(&worlds[order[slot]]));
            started += 1;
        }
        let mut batch = Batch::default();
        let count = active.len() as u32;
        let mut pending = Vec::with_capacity(active.len());
        for mut walk in active.drain(..) {
            let req = walk
                .advance(&mut rng, &mut batch)
                .map_err(PyValueError::new_err)?;
            pending.push((walk, req));
        }
        if let Some(stats) = &mut stats {
            stats.record(batches, &batch, &pending);
        }
        let n = batch.players.len();
        let now = Instant::now();
        let scores = infer(py, evaluate, batch)?;
        inference += now.elapsed();
        batches += usize::from(n > 0);
        rows += n;
        for (mut walk, req) in pending {
            let value = match req {
                Request::Rank(offset) => {
                    walk.install(&scores[n + offset..]);
                    active.push(walk);
                    continue;
                }
                Request::Terminal(value) => {
                    if shared {
                        walk.record_terminal(&mut finishes, value);
                    }
                    value
                }
                Request::Value(i) => (scores[i].clamp(-1., 1.) + 1.) * 0.5,
            };
            depths[walk.finish(value)] += 1;
        }
        let cost = before.elapsed() / count;
        estimate = if estimate.is_zero() {
            cost
        } else {
            (estimate * 3 + cost) / 4
        };
        py.check_signals()?;
    }
    drop(active);
    let results = if combine {
        vec![World::combined(&worlds)]
    } else {
        worlds.iter().map(World::result).collect::<Vec<_>>()
    };
    let visits = depths.iter().sum::<u32>();
    debug_assert_eq!(visits, results.iter().map(|r| r.0).sum::<u32>());
    let result = PyDict::new(py);
    result.set_item(
        "root_actions_visited",
        results
            .iter()
            .map(|r| r.1.iter().filter(|a| a.2 > 0).count())
            .collect::<Vec<_>>(),
    )?;
    if shared {
        finishes.truncate(results[0].1.len());
        result.set_item("root_finishes", finishes)?;
    }
    if let Some(stats) = stats {
        stats.report(&result, &worlds)?;
    }
    if benchmark_open_root {
        // Opponent rankings differ across samples. Aggregated command labels
        // in the shared output would lose each private neural rank.
        result.set_item(
            "opponent_rank_visits",
            worlds
                .iter()
                .map(|w| {
                    w.result()
                        .2
                        .into_iter()
                        .map(|row| row.2)
                        .collect::<Vec<_>>()
                })
                .collect::<Vec<_>>(),
        )?;
    }
    result.set_item("worlds", results)?;
    result.set_item(
        "sample_visits",
        worlds.iter().map(World::visits).collect::<Vec<_>>(),
    )?;
    result.set_item(
        "transition_hits",
        worlds.iter().map(|w| w.hits.get()).sum::<usize>(),
    )?;
    result.set_item(
        "transition_misses",
        worlds.iter().map(World::transitions).sum::<usize>(),
    )?;
    result.set_item(
        "shared_decision_reuses",
        worlds.iter().map(|w| w.merges.get()).sum::<usize>(),
    )?;
    result.set_item(
        "coalesced_rankings",
        worlds.iter().map(|w| w.coalesced.get()).sum::<usize>(),
    )?;
    result.set_item("simulations", visits)?;
    result.set_item("depth_counts", depths)?;
    result.set_item(
        "max_depth",
        depths.iter().rposition(|&n| n > 0).unwrap_or(0),
    )?;
    result.set_item(
        "mean_depth",
        depths
            .iter()
            .enumerate()
            .map(|(i, &n)| i * n as usize)
            .sum::<usize>() as f64
            / visits.max(1) as f64,
    )?;
    result.set_item("batches", batches)?;
    result.set_item("rows", rows)?;
    result.set_item("inference_ms", inference.as_secs_f64() * 1000.)?;
    result.set_item("elapsed_ms", start.elapsed().as_secs_f64() * 1000.)?;
    Ok(result)
}

#[pymodule]
fn fp_neural(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("SEARCH_API_VERSION", 11)?;
    m.add("OBS_VERSION", engine_obs::OBS_VERSION)?;
    m.add("ABILITY_VOCAB", engine_obs::ABILITY_VOCAB)?;
    m.add_function(wrap_pyfunction!(search, m)?)?;
    Ok(())
}
