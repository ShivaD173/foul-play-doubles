// Compile the pinned engine's actual shared-tree implementation in this
// module so the batching adapter can call its private search primitives.
include!("../../../poke-engine-doubles/src/mcts_threaded.rs");

use crate::observe::{code, Adapter, Batch, Trace};
use poke_engine::state::SlotReference;

type Pair = (MoveChoice, MoveChoice);
pub type Row = ((String, String), f32, u32);
pub type ResultRows = (u32, Vec<Row>, Vec<Row>);

pub struct World {
    root: Arc<Node>,
    children: ChildMap,
    start: State,
    adapter: Adapter,
    trace: Trace,
}

impl World {
    pub fn new(mut state: State, turn: u16, seen: [u8; 2]) -> Result<Self, String> {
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
        Ok(Self {
            root: Node::new_root(a, b),
            children: ChildMap::new(),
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
    path: Vec<PathStep>,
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

    pub fn install(&mut self, mut scores: &[f32]) {
        // Several in-flight paths can reach the same outcome before inference.
        // Never replace options once visits have been recorded on them.
        self.node.options.get_or_init(|| {
            Box::new(SharedNodeOptions {
                s1: ranked(&mut self.moves.side_one_combined_options, &mut scores),
                s2: ranked(&mut self.moves.side_two_combined_options, &mut scores),
            })
        });
        self.moves.side_one_combined_options.clear();
        self.moves.side_two_combined_options.clear();
    }

    fn value(&mut self, batch: &mut Batch) -> Result<Request, String> {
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
        // Most leaves are never revisited. Defer generating legal pairs and
        // scoring both policies until selection actually enters this node.
        Ok(Request::Value(row))
    }

    pub fn advance(&mut self, rng: &mut StdRng, batch: &mut Batch) -> Result<Request, String> {
        loop {
            let node = self.node;
            if self.path.len() > 64 {
                return Err("too many unresolved replacement phases".into());
            }
            if node.depth >= MCTS_MAX_DEPTH || self.state.battle_is_over() != 0. {
                return self.value(batch);
            }
            if node.options.get().is_none() {
                self.options()?;
                let pairs = [
                    &self.moves.side_one_combined_options,
                    &self.moves.side_two_combined_options,
                ];
                if pairs.iter().any(|p| p.len() > 1) {
                    let b = self
                        .world
                        .adapter
                        .project(&self.state, &self.trace, node.depth)?;
                    let offset = batch.actions.len() / 5;
                    for (s, p) in pairs.into_iter().enumerate() {
                        if p.len() > 1 {
                            self.world.adapter.encode(&b, s as u8, batch);
                            actions(batch, s, p);
                        }
                    }
                    return Ok(Request::Rank(offset));
                }
                self.install(&[]);
            }

            // With options already installed, the engine uses its unmodified
            // root policy, widen_k, first-play urgency and UCB on both sides.
            let (i, j) = node.select_move_pair(&self.state, &mut self.moves);
            let children = &self.world.children;
            let existing = children.get(&(node.as_key(), i, j)).map(|b| b.sample(rng));
            let child = match existing {
                Some(ptr) => ptr,
                None => {
                    match node.expand(&mut self.state, i, j, self.path.len() == 1, rng, children) {
                        Some(ptr) => ptr,
                        None => return self.value(batch),
                    }
                }
            };
            // SAFETY: the child is inside a branch's Arc<[Node]>. World owns
            // every branch until all borrowing walks finish, and never removes
            // or replaces one. The root is likewise owned by World.
            let child = unsafe { &*child };
            let opts = node.options.get().unwrap();
            opts.s1[i].add_virtual_loss();
            opts.s2[j].add_virtual_loss();
            child.virtual_losses.fetch_add(1, Ordering::AcqRel);
            self.path.push(PathStep {
                parent: node,
                child,
                s1_index: i,
                s2_index: j,
            });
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
            if existing.is_none() {
                return self.value(batch);
            }
        }
    }

    pub fn finish(mut self, score: f32) -> usize {
        Node::backpropagate(&self.path, self.node, score, &mut self.state);
        self.path.clear();
        self.node.depth as usize
    }
}

impl Drop for Walk<'_> {
    fn drop(&mut self) {
        // A deadline can interrupt an iteration after ranking, before rollout.
        // Release its reservations without adding any visits or rewards.
        for step in self.path.iter().rev() {
            // SAFETY: as in advance, the borrowed World still owns the path.
            let (parent, child) = unsafe { (&*step.parent, &*step.child) };
            let options = parent.options.get().unwrap();
            options.s1[step.s1_index].remove_virtual_loss();
            options.s2[step.s2_index].remove_virtual_loss();
            child.virtual_losses.fetch_sub(1, Ordering::AcqRel);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn fixture() -> World {
        World::new(
            State::deserialize(include_str!("../opening.state").trim()),
            1,
            [0; 2],
        )
        .unwrap()
    }

    #[test]
    fn same_search_as_upstream_when_given_upstream_predictions() {
        let reference = fixture();
        let adapted = fixture();
        let mut state = reference.start.clone();
        let mut path = Vec::new();
        let mut moves = MoveOptions::new();
        let mut rng = StdRng::seed_from_u64(42);
        let mut replay = rng.clone();
        let base = evaluate(&state);
        let mut rankings = 0;
        for _ in 0..512 {
            do_mcts(
                &reference.root,
                &mut state,
                base,
                &mut rng,
                &reference.children,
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
    fn ranking_changes_only_non_root_order_and_cancel_releases_losses() {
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
        assert_eq!(widen_k(1, 100), 1);
        assert_eq!(widen_k(25, 100), 5);
        assert_eq!(widen_k(10000, 100), 64);
        drop(w);
        assert_eq!(before, world.result());
    }
}
