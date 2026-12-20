//! Optional offline measurements. Count completed walks, never pending selections.
use crate::observe::Batch;
use crate::shared::{Request, Walk, World};
use engine_obs::BUFFER_SIZES;
use pyo3::{prelude::*, types::PyDict};
use std::collections::{BTreeMap, HashMap, HashSet};

#[derive(Default)]
pub struct Diagnostics {
    // Match the evaluator's exact key, even after LRU eviction. The value
    // stores the last batch and a bit per depth, so we only keep one copy.
    leaves: HashMap<Vec<u32>, (usize, u8)>,
    unique_by_depth: [u32; 7],
    requests: u32,
    duplicates: u32,
    // Rank indices are local to a sampled world. Resolve labels once at the end.
    pairs: HashMap<(usize, usize, usize), u32>,
}

impl Diagnostics {
    pub fn record(&mut self, batch_id: usize, batch: &Batch, pending: &[(Walk<'_>, Request)]) {
        for (walk, req) in pending {
            if matches!(req, Request::Rank(_)) {
                continue;
            }
            *self.pairs.entry(walk.root_pair()).or_default() += 1;
            if let Request::Value(row) = req {
                self.leaf(batch_id, observation(batch, *row), walk.depth());
            }
        }
    }

    fn leaf(&mut self, batch_id: usize, key: Vec<u32>, depth: usize) {
        self.requests += 1;
        let (last, depths) = self.leaves.entry(key).or_insert((usize::MAX, 0));
        if *last == batch_id {
            self.duplicates += 1;
        }
        *last = batch_id;
        if *depths & (1 << depth) == 0 {
            self.unique_by_depth[depth] += 1;
            *depths |= 1 << depth;
        }
    }

    pub fn report(&self, result: &Bound<'_, PyDict>, worlds: &[World]) -> PyResult<()> {
        let roots: HashMap<_, _> = worlds.iter().map(|w| (w.root_key(), w.result())).collect();
        let mut pairs = HashSet::new();
        let mut ours = BTreeMap::new();
        let mut theirs = BTreeMap::new();
        for (&(id, i, j), &count) in &self.pairs {
            let (_, us, them) = &roots[&id];
            let (a, b) = (&us[i].0, &them[j].0);
            pairs.insert((a, b));
            *ours.entry(a).or_insert(0u32) += count;
            *theirs.entry(b).or_insert(0u32) += count;
        }
        let total = ours.values().sum::<u32>();
        let entropy = |counts: &BTreeMap<_, u32>| {
            counts.values().fold(0.0, |h, &count| {
                let p = count as f64 / total as f64;
                h - p * p.log2()
            })
        };
        let percent = |n: usize| 100.0 * n as f64 / self.requests.max(1) as f64;
        result.set_item("leaf_requests", self.requests)?;
        result.set_item("unique_leaves", self.leaves.len())?;
        result.set_item("unique_leaf_pct", percent(self.leaves.len()))?;
        result.set_item("unique_leaves_by_depth", self.unique_by_depth)?;
        result.set_item("same_batch_duplicates", self.duplicates)?;
        result.set_item(
            "same_batch_duplicate_pct",
            percent(self.duplicates as usize),
        )?;
        result.set_item("root_pairs_visited", pairs.len())?;
        result.set_item("root_entropy_bits", entropy(&ours))?;
        result.set_item("opponent_root_entropy_bits", entropy(&theirs))?;
        Ok(())
    }
}

fn observation(batch: &Batch, row: usize) -> Vec<u32> {
    let [f, i, m, h] = BUFFER_SIZES;
    let range = |n| row * n..(row + 1) * n;
    let mut key = Vec::with_capacity(1 + f + i + m + h);
    key.push(batch.players[row] as u32);
    key.extend(batch.field[range(f)].iter().map(|x| x.to_bits()));
    key.extend(batch.ids[range(i)].iter().map(|&x| x as u32));
    key.extend(batch.features[range(m)].iter().map(|x| x.to_bits()));
    key.extend(batch.history[range(h)].iter().map(|&x| x as u32));
    key
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn repeated_observations_count_once_per_depth_and_once_per_batch() {
        let mut stats = Diagnostics::default();
        stats.leaf(0, vec![1], 2);
        stats.leaf(0, vec![1], 2);
        stats.leaf(0, vec![1], 3);
        stats.leaf(1, vec![1], 3);
        stats.leaf(1, vec![2], 3);
        assert_eq!(stats.requests, 5);
        assert_eq!(stats.leaves.len(), 2);
        assert_eq!(stats.duplicates, 2);
        assert_eq!(stats.unique_by_depth, [0, 0, 1, 2, 0, 0, 0]);
    }
}
