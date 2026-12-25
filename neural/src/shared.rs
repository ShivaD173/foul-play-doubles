// Compile the pinned engine's actual shared-tree implementation in this
// module so the batching adapter can call its private search primitives.
include!("../../.build/poke-engine-doubles/src/mcts_threaded.rs");

use crate::observe::{code, Adapter, Batch, Trace};
use poke_engine::state::SlotReference;

type Pair = (MoveChoice, MoveChoice);
pub type Row = ((String, String), f32, u32);
pub type ResultRows = (u32, Vec<Row>, Vec<Row>);

use std::cell::{Cell, OnceCell, RefCell};
use std::collections::HashMap;
use std::rc::Rc;

#[derive(Clone, Copy)]
pub struct Widening {
    pub our_widening: f64,
    pub opp_widening: f64,
    pub min_actions: usize,
    pub max_actions: usize,
}

#[derive(Clone, Copy)]
pub struct SearchPolicy {
    pub root: Widening,
    pub descendants: Widening,
    pub virtual_loss: f32,
    pub ucb_cap: f32,
    pub min_visits: u32,
    pub visit_divisor: u32,
    pub crit_delay: Option<u32>,
    pub root_opp_exploration: f64,
    pub root_opp_mix: Option<OpponentMix>,
}

#[derive(Clone, Copy)]
pub struct OpponentMix {
    pub softmax: f64,
    pub uniform: f64,
    pub temperature: f64,
}

impl OpponentMix {
    // None delegates to ordinary UCB, with its usual virtual loss and smoothing.
    fn sample(&self, arms: &[MoveNode], rng: &mut StdRng) -> Option<usize> {
        let draw = rng.random::<f64>();
        if draw < self.uniform {
            return Some(rng.random_range(0..arms.len()));
        }
        if draw >= self.uniform + self.softmax {
            return None;
        }

        // Only completed visits contribute to Q. Subtract the maximum so even
        // very low temperatures give finite weights with at least one 1.
        let mut scratch = [0.0; MAX_WIDEN];
        let weights = &mut scratch[..arms.len()];
        let mut best = f64::NEG_INFINITY;
        for (q, arm) in weights.iter_mut().zip(arms) {
            let n = arm.visits.load(Ordering::Relaxed);
            *q = if n == 0 {
                f64::from(FPU_DEFAULT_Q)
            } else {
                f64::from(arm.total_score_f32()) / f64::from(n)
            };
            best = best.max(*q);
        }
        let mut sum = 0.0;
        for weight in weights.iter_mut() {
            *weight = ((*weight - best) / self.temperature).exp();
            sum += *weight;
        }
        let mut target = rng.random::<f64>() * sum;
        for (i, weight) in weights.iter().enumerate() {
            target -= weight;
            if target < 0.0 {
                return Some(i);
            }
        }
        Some(arms.len() - 1)
    }
}

impl Widening {
    fn width(&self, visits: u32, legal: usize, exponent: f64) -> usize {
        let k = (visits.max(1) as f64).powf(exponent).ceil() as usize;
        k.max(self.min_actions).min(self.max_actions).min(legal)
    }
}

// Only the ranked prefix needs counters. Allocate on demand, and never
// add fractional weights to the engine's completed integer visit counts.
#[derive(Default)]
struct PendingArms(RefCell<Vec<u16>>);

impl PendingArms {
    fn reserve(&self, i: usize) {
        let mut counts = self.0.borrow_mut();
        if i >= counts.len() {
            counts.resize(i + 1, 0);
        }
        counts[i] += 1; // At most 512 in-flight walks.
    }

    fn release(&self, i: usize) {
        self.0.borrow_mut()[i] -= 1;
    }

    // Split the quota evenly, giving any remainder to the highest-ranked
    // replies. A pending walk fills one slot regardless of virtual loss.
    fn underexplored(&self, arms: &[MoveNode], quota: u32) -> Option<usize> {
        let pending = self.0.borrow();
        let width = arms.len() as u32;
        let mut lowest = quota;
        let mut choice = None;
        for (i, arm) in arms.iter().enumerate() {
            let visits = arm.visits.load(Ordering::Relaxed)
                + u32::from(pending.get(i).copied().unwrap_or(0));
            // Index of this reply's next slot in round-robin order.
            let slot = visits * width + i as u32;
            if slot < lowest {
                lowest = slot;
                choice = Some(i);
            }
        }
        choice
    }

    // Treat each reservation as one selection, independent of virtual loss.
    // Reservoir sampling breaks ties uniformly without allocating a list.
    fn below_floor(&self, arms: &[MoveNode], floor: u32, rng: &mut StdRng) -> Option<usize> {
        let pending = self.0.borrow();
        let mut lowest = floor;
        let mut choice = None;
        let mut ties = 0u32;
        for (i, arm) in arms.iter().enumerate() {
            let visits = arm.visits.load(Ordering::Relaxed)
                + u32::from(pending.get(i).copied().unwrap_or(0));
            if visits < lowest {
                lowest = visits;
                choice = Some(i);
                ties = 1;
            } else if visits == lowest && visits < floor {
                ties += 1;
                if rng.random_range(0..ties) == 0 {
                    choice = Some(i);
                }
            }
        }
        choice
    }

    // Keep Node::maximize_ucb_for_side's first-play urgency and tie order.
    // Only moves inside the widened prefix participate in first-play urgency.
    fn select(&self, arms: &[MoveNode], parent_visits: u32, loss: f32, cap: f32) -> usize {
        let counts = self.0.borrow();
        let mut completed = 0u32;
        let mut score = 0.0;
        for arm in arms {
            completed += arm.visits.load(Ordering::Relaxed);
            score += arm.total_score_f32();
        }
        let pending: u16 = counts.iter().take(arms.len()).sum();
        let weight = loss * pending as f32;
        let fpu = if completed == 0 {
            // The engine starts at 0.5 with no data and uses 0 after one loss.
            FPU_DEFAULT_Q * (1.0 - weight).max(0.0)
        } else {
            (score / (completed as f32 + weight) - FPU_REDUCTION).max(0.0)
        };
        // Limit smoothing so a rarely tried move's bonus can recover as the
        // parent accumulates visits. This never changes Q or recorded visits.
        let v_min = (parent_visits as f32 / arms.len() as f32).clamp(1.0, cap);
        let two_log_n = 2.0 * (parent_visits as f32).ln();
        let mut best = 0;
        let mut best_ucb = f32::NEG_INFINITY;
        for (i, arm) in arms.iter().enumerate() {
            let n = arm.visits.load(Ordering::Relaxed);
            let virtual_visits = loss * counts.get(i).copied().unwrap_or(0) as f32;
            let visits = n as f32 + virtual_visits;
            let avg = if n == 0 {
                // A tiny reservation should not immediately erase the prior.
                fpu * (1.0 - virtual_visits).max(0.0)
            } else {
                arm.total_score_f32() / visits
            };
            let ucb = avg + (two_log_n / (visits + v_min)).sqrt();
            if ucb > best_ucb {
                best = i;
                best_ucb = ucb;
            }
        }
        best
    }
}

// The history is implicit in the parent. Never key a decision by private
// spreads, opponent command indices, exact hidden HP, or a hash alone.
#[derive(Hash, PartialEq, Eq)]
struct Observation {
    action: usize,
    frame: Vec<u32>,
    legal: Vec<Pair>,
}

impl Observation {
    fn new(action: usize, view: &Batch, legal: &[Pair]) -> Self {
        debug_assert_eq!(view.players, [0]);
        let frame = view
            .field
            .iter()
            .chain(&view.features)
            .map(|x| x.to_bits())
            .chain(view.ids.iter().chain(&view.history).map(|&x| x as u32))
            .collect();
        Self {
            action,
            frame,
            legal: legal.to_vec(),
        }
    }
}

// One decision tree shared by all sampled teams. Every private transition
// retains its own engine node, opponent arms and weighted instruction list.
#[derive(Default)]
struct Decision {
    arms: OnceCell<Vec<MoveNode>>,
    ranking: Cell<bool>,
    visits: Cell<u32>,
    pending: Cell<u32>,
    ours: PendingArms,
    children: RefCell<HashMap<Observation, Rc<Decision>>>,
}

fn pairs(arms: &[MoveNode]) -> Vec<Pair> {
    arms.iter().map(|a| a.move_choice).collect()
}

fn copy_order(arms: &[MoveNode]) -> Vec<MoveNode> {
    arms.iter().map(|a| MoveNode::new(a.move_choice)).collect()
}

#[derive(Default)]
struct Binding {
    public: Option<Rc<Decision>>,
    // The engine's i8 in-flight count is too small for 512 concurrent walks.
    pending: Cell<u32>,
    ours: PendingArms,
    theirs: PendingArms,
    ranking: Cell<Option<usize>>,
}

struct Step<'a> {
    parent: &'a Node,
    binding: Rc<Binding>,
    i: usize,
    j: usize,
}

impl Step<'_> {
    fn ours(&self) -> &PendingArms {
        self.binding
            .public
            .as_ref()
            .map_or(&self.binding.ours, |d| &d.ours)
    }

    fn reserve(&self) {
        // One pending walk counts once for widening, independently of
        // the number of temporary zero-score visits on the chosen arms.
        self.binding.pending.set(self.binding.pending.get() + 1);
        if let Some(d) = &self.binding.public {
            d.pending.set(d.pending.get() + 1);
        }
        self.ours().reserve(self.i);
        self.binding.theirs.reserve(self.j);
    }

    fn backup(&self, score: f32) {
        let options = self.parent.options.get().unwrap();
        if let Some(d) = &self.binding.public {
            d.arms.get().unwrap()[self.i].add_result(score);
            d.visits.set(d.visits.get() + 1);
        }
        // Retain per-sample diagnostics, never use their side-one scores
        // for shared selection. The state belongs to this walk and is dropped.
        options.s1[self.i].add_result(score);
        options.s2[self.j].add_result(1.0 - score);
        self.parent.times_visited.fetch_add(1, Ordering::Relaxed);
    }
}

impl Drop for Step<'_> {
    fn drop(&mut self) {
        self.binding.pending.set(self.binding.pending.get() - 1);
        if let Some(d) = &self.binding.public {
            d.pending.set(d.pending.get() - 1);
        }
        self.ours().release(self.i);
        self.binding.theirs.release(self.j);
    }
}

// Each concrete team owns its transitions. A later branch is installed once,
// keeping the initial nodes alive for walks still awaiting batched inference.
struct Transition {
    initial: SharedBranch,
    selections: u32,
    with_crits: Option<Box<SharedBranch>>,
}

pub struct World {
    policy: SearchPolicy,
    shared: bool,
    bindings: RefCell<HashMap<usize, Rc<Binding>>>,
    pub hits: Cell<usize>,
    pub merges: Cell<usize>,
    pub coalesced: Cell<usize>,
    root: Arc<Node>,
    children: RefCell<HashMap<(usize, usize, usize), Transition>>,
    pub crit_rebuilds: Cell<usize>,
    start: State,
    adapter: Adapter,
    trace: Trace,
}

impl World {
    pub fn only_action(&self) -> bool {
        self.root.options.get().unwrap().s1.len() == 1
    }

    // Batch our public policy once and each distinct opponent policy once.
    // Use the engine's root-specific legal pairs, including forced switches.
    pub fn root_batch(worlds: &[Self], forced: bool) -> Result<Batch, String> {
        let first = &worlds[0];
        let team = (worlds.len() > 1).then(|| first.start.sides[0].serialize());
        let ours = &first.root.options.get().unwrap().s1;
        let mut batch = Batch::default();
        for (i, world) in worlds.iter().enumerate() {
            let opts = world.root.options.get().unwrap();
            let reuse = i > 0;
            if reuse
                && (team.as_ref().unwrap() != &world.start.sides[0].serialize()
                    || !opts
                        .s1
                        .iter()
                        .map(|a| a.move_choice)
                        .eq(ours.iter().map(|a| a.move_choice)))
            {
                return Err(
                    "shared search requires identical player teams and root actions".into(),
                );
            }
            // Still check shared root compatibility before skipping inference.
            if forced {
                continue;
            }
            let b = world.adapter.project(&world.start, &world.trace, 0)?;
            for (side, arms) in [&opts.s1, &opts.s2].into_iter().enumerate() {
                if arms.len() > 1 && !(side == 0 && reuse) {
                    world.adapter.encode(&b, side as u8, &mut batch);
                    actions(&mut batch, side, &pairs(arms));
                }
            }
        }
        Ok(batch)
    }

    pub fn install_roots(worlds: &mut [Self], mut scores: &[f32]) {
        // With a forced root there are no rankings, even for the opponent.
        let rank_opponent = !scores.is_empty();
        let public = (worlds.len() > 1).then(|| Rc::new(Decision::default()));
        for world in worlds {
            // Before any walks start the world owns the only root reference.
            let opts = Arc::get_mut(&mut world.root)
                .unwrap()
                .options
                .get_mut()
                .unwrap();
            if let Some(root) = &public {
                let order = root
                    .arms
                    .get_or_init(|| ranked(&mut pairs(&opts.s1), &mut scores));
                opts.s1 = copy_order(order);
            } else {
                opts.s1 = ranked(&mut pairs(&opts.s1), &mut scores);
            }
            if rank_opponent {
                opts.s2 = ranked(&mut pairs(&opts.s2), &mut scores);
            }
            world.shared = public.is_some();
            world.bindings.get_mut().insert(
                world.root.as_key(),
                Rc::new(Binding {
                    public: public.clone(),
                    ..Default::default()
                }),
            );
        }
        debug_assert!(scores.is_empty());
    }

    pub fn combined(worlds: &[Self]) -> ResultRows {
        let first = &worlds[0];
        let bindings = first.bindings.borrow();
        let root = bindings[&first.root.as_key()].public.as_ref().unwrap();
        let mut ours = first.result().1;
        for (row, arm) in ours.iter_mut().zip(root.arms.get().unwrap()) {
            row.1 = arm.total_score_f32();
            row.2 = arm.visits.load(Ordering::Relaxed);
        }
        // Opponent switch indices can name different Pokémon across samples.
        // Combine by command label for reporting only, never during selection.
        let mut theirs = std::collections::BTreeMap::new();
        for world in worlds {
            for (cmd, score, visits) in world.result().2 {
                let entry = theirs.entry(cmd).or_insert((0.0, 0));
                entry.0 += score;
                entry.1 += visits;
            }
        }
        (
            root.visits.get(),
            ours,
            theirs
                .into_iter()
                .map(|(cmd, (s, n))| (cmd, s, n))
                .collect(),
        )
    }

    pub fn root_key(&self) -> usize {
        self.root.as_key()
    }

    pub fn visits(&self) -> u32 {
        self.root.times_visited.load(Ordering::Relaxed)
    }
    pub fn transitions(&self) -> usize {
        self.children.borrow().len() + self.crit_rebuilds.get()
    }

    fn transition(
        &self,
        node: &Node,
        state: &mut State,
        (i, j): (usize, usize),
        parent_is_root: bool,
        rng: &mut StdRng,
    ) -> Option<(&Node, bool)> {
        use std::collections::hash_map::Entry;
        let delay = self.policy.crit_delay;
        let mut cache = self.children.borrow_mut();
        let mut fresh = false;
        let entry = match cache.entry((node.as_key(), i, j)) {
            Entry::Vacant(slot) => {
                let initial =
                    node.generate_branch(state, i, j, parent_is_root, delay == Some(0))?;
                fresh = true;
                slot.insert(Transition {
                    initial,
                    selections: 0,
                    with_crits: None,
                })
            }
            Entry::Occupied(slot) => slot.into_mut(),
        };
        let branch = match delay {
            Some(n) if n > 0 && entry.selections >= n => {
                if entry.with_crits.is_none() {
                    let branch = node.generate_branch(state, i, j, parent_is_root, true)?;
                    entry.with_crits = Some(Box::new(branch));
                    self.crit_rebuilds.set(self.crit_rebuilds.get() + 1);
                    fresh = true;
                }
                entry.with_crits.as_deref().unwrap()
            }
            _ => {
                entry.selections += 1;
                &entry.initial
            }
        };
        if !fresh {
            self.hits.set(self.hits.get() + 1);
        }
        // SAFETY: sampled nodes live in stable Arc slices. The cache only
        // grows, and both slices remain owned by this World for its lifetime.
        Some((unsafe { &*branch.sample(rng) }, fresh))
    }

    pub fn new(
        mut state: State,
        turn: u16,
        seen: [u8; 2],
        policy: SearchPolicy,
    ) -> Result<Self, String> {
        let adapter = Adapter::new(&state, turn)?;
        let trace = Trace::root(&state, seen);
        // Unpicked sheet members exist only in the observation context.
        for side in &mut state.sides {
            for mon in &mut side.pokemon.pkmn[4..] {
                *mon = poke_engine::state::Pokemon {
                    hp: 0,
                    ..Default::default()
                };
            }
        }
        // Recompute conditional mechanics without the discarded sets.
        state.use_damage_dealt = false;
        state.set_conditional_mechanics();
        // Request last-move instructions for the model history even on
        // teams without moves like Encore that require them mechanically.
        state.use_last_used_move = true;
        let (a, b) = state.root_get_all_options();
        let pass = (MoveChoice::None, MoveChoice::None);
        if a.is_empty()
            || b.is_empty()
            || (a == [pass] && b == [pass])
            || state.battle_is_over() != 0.
        {
            return Err("no root decision".into());
        }
        let root = Node::new_root(a, b);
        Ok(Self {
            policy,
            shared: false,
            bindings: RefCell::new(HashMap::from([(root.as_key(), Rc::default())])),
            hits: Cell::new(0),
            merges: Cell::new(0),
            coalesced: Cell::new(0),
            root,
            children: RefCell::new(HashMap::new()),
            crit_rebuilds: Cell::new(0),
            start: state,
            adapter,
            trace,
        })
    }

    pub fn result(&self) -> ResultRows {
        let options = self.root.options.get().unwrap();
        let rows = |side: usize, arms: &[MoveNode]| {
            let label = |m: MoveChoice, slot: SlotReference| {
                let name = m.to_string(&self.start.sides[side], &slot);
                if matches!(m, MoveChoice::Switch(_)) {
                    format!("switch {name}")
                } else {
                    name
                }
            };
            arms.iter()
                .map(|a| {
                    (
                        (
                            label(a.move_choice.0, SlotReference::SlotA),
                            label(a.move_choice.1, SlotReference::SlotB),
                        ),
                        a.total_score_f32(),
                        a.visits.load(Ordering::Acquire),
                    )
                })
                .collect::<Vec<_>>()
        };
        (
            self.root.times_visited.load(Ordering::Acquire),
            rows(0, &options.s1),
            rows(1, &options.s2),
        )
    }
}

// A walk is one in-flight iteration of do_mcts. It can yield at either
// network boundary without resampling chance or earning an extra visit.
pub struct Walk<'a> {
    world: &'a World,
    node: &'a Node,
    path: Vec<Step<'a>>,
    requested_ours: bool,
    state: State,
    trace: Trace,
    moves: MoveOptions,
}

pub enum Request {
    Rank(usize),
    Value(usize),
    Terminal(f32),
}

fn actions(batch: &mut Batch, side: usize, pairs: &[Pair]) {
    let row = batch.players.len() as i32 - 1;
    for &(a, b) in pairs {
        let [a, ma] = code(a, side, 0);
        let [b, mb] = code(b, side, 1);
        batch.actions.extend([row, a, ma, b, mb]);
    }
}

fn ranked(pairs: &mut Vec<Pair>, scores: &mut &[f32]) -> Vec<MoveNode> {
    if pairs.len() == 1 {
        return vec![MoveNode::new(pairs.pop().unwrap())];
    }
    let (head, rest) = scores.split_at(pairs.len());
    *scores = rest;
    build_sorted_movenodes(pairs, &mut head.to_vec(), &mut Vec::new())
}

impl<'a> Walk<'a> {
    pub fn new(world: &'a World) -> Self {
        Self {
            world,
            requested_ours: false,
            node: &world.root,
            state: world.start.clone(),
            trace: world.trace,
            path: Vec::with_capacity(8),
            moves: MoveOptions::new(),
        }
    }

    fn options(&mut self) -> Result<(), String> {
        self.state.get_all_options(&mut self.moves);
        if self.moves.side_one_combined_options.is_empty()
            || self.moves.side_two_combined_options.is_empty()
        {
            return Err("engine returned no legal actions".into());
        }
        Ok(())
    }

    // Match the public decision even on the first visit from a new team.
    fn bind(&self, view: &Batch) -> Rc<Binding> {
        let previous = self.path.last().expect("root is already bound");
        let public = previous.binding.public.as_ref().map(|parent| {
            let key = Observation::new(previous.i, view, &self.moves.side_one_combined_options);
            let mut children = parent.children.borrow_mut();
            let d = children
                .entry(key)
                .and_modify(|_| {
                    self.world.merges.set(self.world.merges.get() + 1);
                })
                .or_default()
                .clone();
            // A concrete leaf may have received value backups before its
            // first selection. Credit those visits exactly once.
            d.visits
                .set(d.visits.get() + self.node.times_visited.load(Ordering::Relaxed));
            d
        });
        let binding = Rc::new(Binding {
            public,
            ..Default::default()
        });
        self.world
            .bindings
            .borrow_mut()
            .insert(self.node.as_key(), binding.clone());
        binding
    }

    pub fn install(&mut self, mut scores: &[f32]) {
        let binding = self.world.bindings.borrow()[&self.node.as_key()].clone();
        binding.ranking.set(None);
        self.node.options.get_or_init(|| {
            // Another sampled team can finish the same public ranking in
            // this batch. Consume exactly the logits this walk requested.
            let pairs = &mut self.moves.side_one_combined_options;
            let s1 = if let Some(d) = &binding.public {
                if self.requested_ours {
                    let order = ranked(pairs, &mut scores);
                    let _ = d.arms.set(order);
                    d.ranking.set(false);
                }
                copy_order(d.arms.get().unwrap())
            } else {
                ranked(pairs, &mut scores)
            };
            Box::new(SharedNodeOptions {
                s1,
                s2: ranked(&mut self.moves.side_two_combined_options, &mut scores),
            })
        });
        self.moves.side_one_combined_options.clear();
        self.moves.side_two_combined_options.clear();
    }

    fn append_view(batch: &mut Batch, view: Batch) {
        batch.field.extend(view.field);
        batch.ids.extend(view.ids);
        batch.features.extend(view.features);
        batch.history.extend(view.history);
        batch.players.push(0);
    }

    fn value(&self, batch: &mut Batch) -> Result<Request, String> {
        let outcome = self.state.battle_is_over();
        if outcome != 0. {
            return Ok(Request::Terminal(outcome.max(0.)));
        }
        let row = batch.players.len();
        let b = self
            .world
            .adapter
            .project(&self.state, &self.trace, self.node.depth)?;
        self.world.adapter.encode(&b, 0, batch);
        Ok(Request::Value(row))
    }

    pub fn advance(&mut self, rng: &mut StdRng, batch: &mut Batch) -> Result<Request, String> {
        let mut fresh = false;
        loop {
            let node = self.node;
            if self.path.len() > 64 {
                return Err("too many unresolved replacement phases".into());
            }
            // World::new already rejects finished roots. Reuse the outcome
            // here instead of checking both teams again inside value().
            if node.depth >= MCTS_MAX_DEPTH {
                return self.value(batch);
            }
            if !node.root {
                let outcome = self.state.battle_is_over();
                if outcome != 0.0 {
                    return Ok(Request::Terminal(outcome.max(0.)));
                }
            }
            let bound = self.world.bindings.borrow().get(&node.as_key()).cloned();
            let binding = if node.options.get().is_some() {
                bound.expect("ranked node has a binding")
            } else {
                // The owner installs the ranking first, before any walks resume.
                if let Some(offset) = bound.as_ref().and_then(|b| b.ranking.get()) {
                    self.world.coalesced.set(self.world.coalesced.get() + 1);
                    return Ok(Request::Rank(offset));
                }
                self.options()?;
                let b = self
                    .world
                    .adapter
                    .project(&self.state, &self.trace, node.depth)?;
                let mut view = Batch::default();
                if self.world.shared {
                    self.world.adapter.encode(&b, 0, &mut view);
                }
                let binding = bound.unwrap_or_else(|| self.bind(&view));
                // A new concrete transition can lead to an existing public
                // position. Expand one new public decision per simulation.
                if fresh && binding.public.as_ref().unwrap().visits.get() == 0 {
                    let row = batch.players.len();
                    Self::append_view(batch, view);
                    return Ok(Request::Value(row));
                }
                let need_ours = binding
                    .public
                    .as_ref()
                    .is_none_or(|d| d.arms.get().is_none());
                // Another team can be waiting for exactly the same public
                // ordering. Queue only our private opponent row in that case.
                let waiting = need_ours
                    && binding
                        .public
                        .as_ref()
                        .is_some_and(|d| d.ranking.replace(true));
                if waiting {
                    self.world.coalesced.set(self.world.coalesced.get() + 1);
                }
                self.requested_ours = need_ours && !waiting;
                let offset = batch.actions.len() / 5;
                if self.requested_ours && self.moves.side_one_combined_options.len() > 1 {
                    if self.world.shared {
                        Self::append_view(batch, view);
                    } else {
                        self.world.adapter.encode(&b, 0, batch);
                    }
                    actions(batch, 0, &self.moves.side_one_combined_options);
                }
                if self.moves.side_two_combined_options.len() > 1 {
                    self.world.adapter.encode(&b, 1, batch);
                    actions(batch, 1, &self.moves.side_two_combined_options);
                }
                if waiting || batch.actions.len() / 5 > offset {
                    binding.ranking.set(Some(offset));
                    return Ok(Request::Rank(offset));
                }
                self.install(&[]);
                binding
            };

            // Use separate parent counts for public and private decisions.
            let opts = node.options.get().unwrap();
            // Upstream counts this walk on entry to a child. The adapter
            // reserves the outgoing edge only after choosing the moves.
            let entered = u32::from(!node.root);
            let private_n =
                node.times_visited.load(Ordering::Relaxed) + binding.pending.get() + entered;
            let (ours, our_n, our_counts) = match &binding.public {
                Some(d) => (
                    d.arms.get().unwrap(),
                    d.visits.get() + d.pending.get() + entered,
                    &d.ours,
                ),
                None => (&opts.s1, private_n, &binding.ours),
            };
            let policy = &self.world.policy;
            let widening = if node.root {
                &policy.root
            } else {
                &policy.descendants
            };
            let mut select = |arms: &[MoveNode],
                              visits: u32,
                              exponent: f64,
                              counts: &PendingArms,
                              root_opponent: bool| {
                let k = widening.width(visits, arms.len(), exponent);
                if k <= 1 {
                    return 0;
                }
                if root_opponent && policy.root_opp_exploration > 0.0 {
                    let quota = (policy.root_opp_exploration * f64::from(visits + 1)) as u32;
                    if let Some(i) = counts.underexplored(&arms[..k], quota) {
                        return i;
                    }
                }
                if policy.min_visits > 0 {
                    let floor = (visits / k as u32 / policy.visit_divisor).min(policy.min_visits);
                    if floor > 0 {
                        if let Some(i) = counts.below_floor(&arms[..k], floor, rng) {
                            return i;
                        }
                    }
                }
                if root_opponent {
                    if let Some(mix) = policy.root_opp_mix {
                        if let Some(i) = mix.sample(&arms[..k], rng) {
                            return i;
                        }
                    }
                }
                // Apply the same smoothing even on the first walk in a batch
                // and when virtual loss is disabled.
                counts.select(
                    &arms[..k],
                    visits.max(1),
                    policy.virtual_loss,
                    policy.ucb_cap,
                )
            };
            let i = select(ours, our_n, widening.our_widening, our_counts, false);
            let j = select(
                &opts.s2,
                private_n,
                widening.opp_widening,
                &binding.theirs,
                node.root,
            );
            let Some((child, new_branch)) =
                self.world
                    .transition(node, &mut self.state, (i, j), self.path.len() == 1, rng)
            else {
                return self.value(batch);
            };
            let step = Step {
                parent: node,
                binding,
                i,
                j,
            };
            step.reserve();
            self.path.push(step);
            let ins = &child.instructions;
            self.trace.advance(
                &self.state,
                &ins.instruction_list,
                ins.end_of_turn_triggered,
                &self.world.adapter,
            );
            self.state.apply_instructions(&ins.instruction_list);
            self.trace.faints(&self.state, &ins.instruction_list);
            self.node = child;
            fresh = new_branch;
            if fresh && !self.world.shared {
                return self.value(batch);
            }
        }
    }

    // All shared worlds install the same ranked side-one root. Only count
    // engine outcomes here, never a value prediction rounded to 1.0.
    pub fn record_terminal(&self, finishes: &mut [(u32, u32, u32)], value: f32) {
        let (wins, losses, turns) = &mut finishes[self.path[0].i];
        if value > 0.0 {
            *wins += 1;
            // Engine depth counts completed turns, excluding replacement steps.
            *turns += u32::from(self.node.depth);
        } else {
            *losses += 1;
        }
    }

    pub fn root_pair(&self) -> (usize, usize, usize) {
        let first = &self.path[0];
        (self.world.root_key(), first.i, first.j)
    }

    pub fn depth(&self) -> usize {
        self.node.depth as usize
    }

    pub fn finish(self, score: f32) -> usize {
        self.node.times_visited.fetch_add(1, Ordering::Relaxed);
        if self.world.shared {
            if let Some(binding) = self.world.bindings.borrow().get(&self.node.as_key()) {
                if let Some(d) = &binding.public {
                    d.visits.set(d.visits.get() + 1);
                }
            }
        }
        for step in self.path.iter().rev() {
            step.backup(score);
        }
        self.depth()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn fixture() -> World {
        let widening = Widening {
            our_widening: 0.5,
            opp_widening: 0.5,
            min_actions: 1,
            max_actions: MAX_WIDEN,
        };
        World::new(
            State::deserialize(include_str!("../opening.state").trim()),
            1,
            [0; 2],
            SearchPolicy {
                root: widening,
                descendants: widening,
                virtual_loss: VIRTUAL_LOSS_VISITS as f32,
                ucb_cap: f32::INFINITY,
                min_visits: 0,
                visit_divisor: 32,
                crit_delay: None,
                root_opp_exploration: 0.0,
                root_opp_mix: None,
            },
        )
        .unwrap()
    }

    #[test]
    fn hidden_stats_do_not_split_public_decisions() {
        let world = fixture();
        let mut state = world.start.clone();
        let key = |s: &State, action| {
            let mut view = Batch::default();
            let b = world.adapter.project(s, &world.trace, 1).unwrap();
            world.adapter.encode(&b, 0, &mut view);
            Observation::new(action, &view, &[])
        };
        let before = key(&state, 1);
        state.sides[1].pokemon.pkmn[0].speed += 10;
        state.sides[1].pokemon.pkmn[2].attack += 20;
        assert!(before == key(&state, 1));
        assert!(before != key(&state, 2));
        state.sides[0].pokemon.pkmn[0].hp -= 1;
        assert!(before != key(&state, 1));
    }

    #[test]
    fn width_is_bounded_at_every_depth() {
        let policy = Widening {
            our_widening: 0.3,
            opp_widening: 0.25,
            min_actions: 1,
            max_actions: 16,
        };
        assert_eq!(policy.width(0, 60, policy.our_widening), 1);
        assert_eq!(policy.width(13453, 60, policy.our_widening), 16);
        assert_eq!(policy.width(3363, 60, policy.opp_widening), 8);
        assert_eq!(policy.width(13453, 3, policy.our_widening), 3);
        let wider = Widening {
            min_actions: 3,
            ..policy
        };
        assert_eq!(wider.width(0, 60, 0.30), 3);
        assert_eq!(wider.width(1, 1, 0.30), 1);
        assert_eq!(wider.width(38, 60, 0.30), 3);
        assert_eq!(wider.width(39, 60, 0.30), 4);
        assert_eq!(wider.width(100, 60, 0.0), 3);
        let capped = Widening {
            max_actions: 2,
            ..wider
        };
        assert_eq!(capped.width(0, 60, 0.30), 2);
        let wide_root = Widening {
            max_actions: 64,
            ..policy
        };
        assert_eq!(wide_root.width(1024, 64, 0.50), 32);
        assert_eq!(wide_root.width(1025, 64, 0.50), 33);
    }

    #[test]
    fn opponent_mix_samples_completed_values_and_leaves_ucb_the_remainder() {
        let world = fixture();
        let arms = &world.root.options.get().unwrap().s2[..2];
        // The second arm is unvisited, with a neutral prior of 0.5.
        arms[0].add_result(0.6);
        let mix = OpponentMix {
            softmax: 0.15,
            uniform: 0.05,
            temperature: 0.10,
        };
        let mut rng = StdRng::seed_from_u64(17);
        let mut counts = [0; 3];
        for _ in 0..100_000 {
            counts[mix.sample(arms, &mut rng).unwrap_or(2)] += 1;
        }
        // Softmax picks arm 0 with sigmoid(1), uniform splits evenly.
        let first = 0.025 + 0.15 / (1.0 + (-1.0_f64).exp());
        for (count, expected) in counts.iter().zip([first, 0.20 - first, 0.80]) {
            assert!((f64::from(*count) / 100_000.0 - expected).abs() < 0.005);
        }
        let cold = OpponentMix {
            softmax: 1.0,
            uniform: 0.0,
            temperature: 1e-15,
        };
        assert_eq!(cold.sample(arms, &mut rng), Some(0));
        arms[0].add_result(0.0);
        assert_eq!(cold.sample(arms, &mut rng), Some(1));
    }

    #[test]
    fn opponent_quota_credits_ucb_visits_and_tracks_widening() {
        let world = fixture();
        let arms = &world.root.options.get().unwrap().s2[..3];
        let pending = PendingArms::default();
        for _ in 0..12 {
            arms[0].add_result(1.0);
        }
        arms[1].add_result(0.0);
        assert_eq!(pending.underexplored(&arms[..2], 3), None);
        assert_eq!(pending.underexplored(&arms[..2], 4), Some(1));
        // A newly eligible move catches up before splitting the remainder.
        assert_eq!(pending.underexplored(arms, 5), Some(2));
        pending.reserve(2);
        assert_eq!(pending.underexplored(arms, 5), Some(1));
        pending.reserve(1);
        assert_eq!(pending.underexplored(arms, 5), None);
        pending.release(2);
        assert_eq!(pending.underexplored(arms, 5), Some(2));
    }

    #[test]
    fn cap_revisits_a_neglected_move_with_or_without_pending_walks() {
        let world = fixture();
        let arms = &world.root.options.get().unwrap().s2[..2];
        let pending = PendingArms::default();
        for _ in 0..4093 {
            arms[0].add_result(0.25);
        }
        for _ in 0..3 {
            arms[1].add_result(0.0);
        }
        // The three losses initially make the second move look hopeless.
        // At 4096 parent visits the capped bonus makes it worth retrying.
        assert_eq!(pending.select(arms, 4096, 0.0, f32::INFINITY), 0);
        assert_eq!(pending.select(arms, 4096, 0.0, 64.0), 1);
        pending.reserve(1);
        assert_eq!(pending.select(arms, 4097, 0.05, 64.0), 1);
        assert_eq!(arms[1].visits.load(Ordering::Relaxed), 3);
    }

    #[test]
    fn fractional_weight_changes_selection_without_changing_results() {
        let world = fixture();
        let arms = &world.root.options.get().unwrap().s1[..2];
        let pending = PendingArms::default();
        for _ in 0..20 {
            arms[0].add_result(0.7);
            arms[1].add_result(0.6);
        }
        for _ in 0..10 {
            pending.reserve(0);
        }
        // Q for the first move drops from 14/22 to 14/24, crossing 0.6.
        assert_eq!(pending.select(arms, 50, 0.2, 64.0), 0);
        assert_eq!(pending.select(arms, 50, 0.4, 64.0), 1);
        assert_eq!(arms[0].visits.load(Ordering::Relaxed), 20);
    }

    #[test]
    fn tiny_weight_preserves_first_play_urgency() {
        let world = fixture();
        let arms = &world.root.options.get().unwrap().s1[..2];
        let pending = PendingArms::default();
        for _ in 0..10 {
            arms[1].add_result(0.7);
        }
        pending.reserve(0);
        assert_eq!(pending.select(arms, 11, 0.0, 64.0), 0);
        assert_eq!(pending.select(arms, 11, 0.01, 64.0), 0);
        assert_eq!(pending.select(arms, 11, 1.0, 64.0), 1);
    }

    #[test]
    fn cancellation_releases_all_512_reservations() {
        let mut worlds = [fixture(), fixture()];
        let batch = World::root_batch(&worlds, false).unwrap();
        World::install_roots(&mut worlds, &vec![1.; batch.actions.len() / 5]);
        let w = &worlds[0];
        let binding = w.bindings.borrow()[&w.root.as_key()].clone();
        let public = binding.public.as_ref().unwrap();
        let arm = &public.arms.get().unwrap()[0];
        let pending: Vec<_> = (0..512)
            .map(|_| {
                let step = Step {
                    parent: &w.root,
                    binding: binding.clone(),
                    i: 0,
                    j: 0,
                };
                step.reserve();
                step
            })
            .collect();
        assert_eq!(binding.pending.get(), 512);
        assert_eq!(public.pending.get(), 512);
        assert_eq!(arm.visits.load(Ordering::Relaxed), 0);
        assert_eq!(public.ours.0.borrow()[0], 512);
        assert_eq!(binding.theirs.0.borrow()[0], 512);
        drop(pending);
        assert_eq!(public.ours.0.borrow()[0], 0);
        assert_eq!(binding.theirs.0.borrow()[0], 0);
        assert_eq!(binding.pending.get(), 0);
        assert_eq!(public.pending.get(), 0);
        assert_eq!(arm.visits.load(Ordering::Relaxed), 0);
        assert_eq!(
            w.root.options.get().unwrap().s2[0]
                .visits
                .load(Ordering::Relaxed),
            0
        );
    }

    #[test]
    fn same_search_as_upstream_below_a_forced_root() {
        // Upstream exposes every root action. Force the same first turn in
        // both searches so we can check exact parity below it.
        let mut reference = fixture();
        let mut adapted = fixture();
        for w in [&mut reference, &mut adapted] {
            let opts = Arc::get_mut(&mut w.root)
                .unwrap()
                .options
                .get_mut()
                .unwrap();
            opts.s1.truncate(1);
            opts.s2.truncate(1);
        }
        let mut state = reference.start.clone();
        let mut path = Vec::new();
        let mut moves = MoveOptions::new();
        let mut rng = StdRng::seed_from_u64(42);
        let mut replay = rng.clone();
        let children = ChildMap::new();
        let base = evaluate(&state);
        let mut rankings = 0;
        for _ in 0..512 {
            do_mcts(
                &reference.root,
                &mut state,
                base,
                &mut rng,
                &children,
                &mut path,
                &mut moves,
            );
            let mut w = Walk::new(&adapted);
            loop {
                match w.advance(&mut replay, &mut Batch::default()).unwrap() {
                    Request::Rank(_) => {
                        // Substitute the engine's own ranker for the network,
                        // keeping the same suspend/resume boundary.
                        w.state.get_all_options_keep_slot_buffers(&mut moves);
                        let opts =
                            SharedNodeOptions::from_ranked_move_options(&w.state, &mut moves);
                        assert!(w.node.options.set(Box::new(opts)).is_ok());
                        adapted.bindings.borrow()[&w.node.as_key()]
                            .ranking
                            .set(None);
                        w.moves = MoveOptions::new();
                        rankings += 1;
                    }
                    Request::Terminal(v) => {
                        w.finish(v);
                        break;
                    }
                    Request::Value(_) => {
                        let score = w.node.rollout(&w.state, base);
                        w.finish(score);
                        break;
                    }
                }
            }
        }
        assert!(rankings > 0);
        assert_eq!(adapted.result(), reference.result());
    }

    #[test]
    fn child_ranking_and_cancel_release_losses() {
        let world = fixture();
        let before = world.result();
        let mut rng = StdRng::seed_from_u64(21);
        let mut w = Walk::new(&world);
        let mut batch = Batch::default();
        assert!(matches!(
            w.advance(&mut rng, &mut batch).unwrap(),
            Request::Value(_)
        ));
        assert!(batch.actions.is_empty());
        assert!(w.node.options.get().is_none());
        assert!(matches!(
            w.advance(&mut rng, &mut batch).unwrap(),
            Request::Rank(_)
        ));
        assert!(!batch.actions.is_empty());
        let first = *w.moves.side_one_combined_options.last().unwrap();
        let second = *w.moves.side_two_combined_options.last().unwrap();
        let n = w.moves.side_one_combined_options.len() + w.moves.side_two_combined_options.len();
        w.install(&(0..n).map(|x| x as f32).collect::<Vec<_>>());
        let opts = w.node.options.get().unwrap();
        assert_eq!(opts.s1[0].move_choice, first);
        assert_eq!(opts.s2[0].move_choice, second);
        for n in [1, 25, 10000] {
            assert_eq!(world.policy.descendants.width(n, 100, 0.5), widen_k(n, 100));
        }
        drop(w);
        assert_eq!(before, world.result());
    }
}
