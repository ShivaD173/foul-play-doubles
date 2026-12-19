//! Project a sampled Champions position into the model's observation frame.
//! Never step or resolve a move in openVGCengine.
use engine_core::{
    battle::Battle,
    event::{Event, EventKind, EventRing, NO_MON},
    field::{Terrain, Weather},
    mon::{mon_flags, volatile_flags, Mon},
    pending::Pending,
    rules::Format,
    stats::Nature,
    status::Status,
    team,
};
use engine_data::{lookup, type_chart::Type};
use engine_obs::{ObsBuffers, ObsContext, BUFFER_SIZES};
use poke_engine::{
    engine::state::{MoveChoice, Terrain as FT, Weather as FW},
    instruction::Instruction,
    state::{LastUsedMove, Pokemon, PokemonMoveIndex as M, PokemonStatus as PS, State},
};
use std::cell::RefCell;
use std::collections::HashMap;

const MOVES: [M; 4] = [M::M0, M::M1, M::M2, M::M3];

// The data crate's name lookup scans the entire dex. Only resolve new names once.
type Lookup = fn(&str) -> Option<u16>;
thread_local! {
    static IDS: RefCell<HashMap<(u8,String),u16>> = RefCell::new(HashMap::new());
}
fn id(kind: u8, name: String, resolve: Lookup) -> Result<u16, String> {
    if name == "NONE" {
        return Ok(0);
    }
    IDS.with(|ids| {
        let mut ids = ids.borrow_mut();
        let key = (kind, name);
        if let Some(&v) = ids.get(&key) {
            return Ok(v);
        }
        let v = resolve(&key.1).ok_or_else(|| format!("no openVGCengine id for {}", key.1))?;
        ids.insert(key, v);
        Ok(v)
    })
}
fn set(p: &Pokemon) -> Result<team::MonSet, String> {
    let species = id(0, p.id.to_string(), lookup::species)?;
    if species == 0 || p.maxhp <= 0 || p.terastallized {
        return Err("expected four Champions Pokémon in slots 0..3 per side".into());
    }
    let mut moves = [0; 4];
    for (i, m) in MOVES.iter().enumerate() {
        moves[i] = id(3, p.moves[m].id.to_string(), lookup::move_id)?;
    }
    let set = team::MonSet {
        species,
        moves,
        item: id(1, p.item.to_string(), lookup::item)?,
        // The M-C checkpoint predates Special Order. Use its empty token
        // while keeping the actual Mega species, stats and boost stages.
        ability: if p.ability == poke_engine::engine::abilities::Abilities::SPECIALORDER {
            0
        } else {
            id(2, p.ability.to_string(), lookup::ability)?
        },
        nature: Nature::neutral(),
        stat_points: [0; 6],
        ivs: [31; 6],
        gender: Default::default(),
        happiness: 255,
        tera_type: None,
        dynamax_level: 10,
        gigantamax: false,
    };
    if let Some(why) = team::unsupported(&set) {
        return Err(why);
    }
    Ok(set)
}

pub struct Adapter {
    base: Battle,
    ctx: [ObsContext; 2],
    original: [[team::MonSet; 4]; 2],
}

#[derive(Clone, Copy, Default)]
pub struct Trace {
    events: EventRing,
    seen: [u8; 2],
    age: [[u8; 4]; 2],
}

fn active(state: &State) -> [[u8; 2]; 2] {
    state
        .sides
        .each_ref()
        .map(|s| [s.slot_a.active_index as u8, s.slot_b.active_index as u8])
}

impl Trace {
    pub fn root(state: &State, seen: [u8; 2]) -> Self {
        let mut t = Self {
            seen,
            ..Default::default()
        };
        for (s, pair) in active(state).iter().enumerate() {
            for &i in pair {
                t.seen[s] |= 1 << i;
            }
            for (i, p) in state.sides[s].pokemon.pkmn[..4].iter().enumerate() {
                if p.hp < p.maxhp || p.status != PS::NONE || p.mega_evolved {
                    t.seen[s] |= 1 << i;
                }
            }
        }
        t
    }
    // Foul Play records changes to the last move, not a complete Showdown log.
    pub fn advance(
        &mut self,
        before: &State,
        ins: &[Instruction],
        completed: bool,
        adapter: &Adapter,
    ) {
        let mut slots = active(before);
        if completed {
            for (s, pair) in slots.iter().enumerate() {
                for &i in pair {
                    self.age[s][i as usize] = self.age[s][i as usize].saturating_add(1);
                }
            }
        }
        for inst in ins {
            match inst {
                Instruction::Switch(x) => {
                    let (s, i, k) = (x.side_ref as usize, x.next_index as u8, x.slot_ref as usize);
                    let old = slots[s][k];
                    slots[s][k] = i;
                    self.age[s][i as usize] = 0;
                    self.seen[s] |= 1 << i;
                    self.events.push(Event {
                        actor: 4 * s as u8 + i,
                        kind: EventKind::Switch,
                        target: 4 * s as u8 + old,
                        subject: k as u16,
                        outcome: 0,
                    });
                }
                Instruction::SetLastUsedMove(x) => {
                    if let LastUsedMove::Move(m) = x.last_used_move {
                        let s = x.side_ref as usize;
                        let i = slots[s][x.slot_ref as usize] as usize;
                        let subject = adapter.original[s][i].moves[m as usize];
                        self.events.push(Event {
                            actor: (4 * s + i) as u8,
                            kind: EventKind::Move,
                            target: NO_MON,
                            subject,
                            outcome: 1,
                        });
                    }
                }
                _ => {}
            }
        }
    }
    pub fn faints(&mut self, state: &State, ins: &[Instruction]) {
        let mut done = 0u8;
        for inst in ins {
            if let Instruction::Damage(x) = inst {
                let (s, i) = (x.side_ref as usize, x.pokemon_index as usize);
                let actor = (4 * s + i) as u8;
                if i < 4 && state.sides[s].pokemon.pkmn[i].hp <= 0 && done & (1 << actor) == 0 {
                    done |= 1 << actor;
                    self.events.push(Event {
                        actor,
                        kind: EventKind::Faint,
                        target: NO_MON,
                        subject: 0,
                        outcome: 0,
                    });
                }
            }
        }
    }
}

fn update_mon(m: &mut Mon, p: &Pokemon, seen: bool) {
    let ty = |t: poke_engine::state::PokemonType| Type::from_name(&t.to_string());
    m.types = [ty(p.types.0), ty(p.types.1), None];
    m.hp = p.hp.max(0) as u16;
    m.max_hp = p.maxhp as u16;
    m.stats = [
        p.attack,
        p.defense,
        p.special_attack,
        p.special_defense,
        p.speed,
    ]
    .map(|v| v.max(0) as u16);
    for (i, j) in MOVES.iter().enumerate() {
        m.pp[i] = m.pp[i].min(p.moves[j].pp.max(0) as u8);
    }
    // build_mon substitutes the species default (Commander) for ID zero.
    if p.ability == poke_engine::engine::abilities::Abilities::SPECIALORDER {
        m.ability = 0;
    }
    m.mega.active = p.mega_evolved;
    m.status = match p.status {
        PS::NONE => Status::None,
        PS::BURN => Status::Burn,
        PS::FREEZE => Status::Freeze,
        PS::PARALYZE => Status::Paralysis,
        PS::POISON => Status::Poison,
        PS::TOXIC => Status::Toxic,
        PS::SLEEP => Status::Sleep,
    };
    if seen {
        m.flags.set(mon_flags::REVEALED);
    }
}

impl Adapter {
    pub fn new(state: &State, turn: u16) -> Result<Self, String> {
        if state.team_preview
            || state.sides.iter().any(|s| {
                s.pokemon.pkmn[4..].iter().any(|p| p.hp > 0)
                    || s.slot_a.active_index as usize >= 4
                    || s.slot_b.active_index as usize >= 4
                    || s.slot_a.active_index == s.slot_b.active_index
            })
        {
            return Err("expected a post-preview four-per-side state, active indices 0..3".into());
        }
        let side = |s: usize| -> Result<[team::MonSet; 4], String> {
            let p = &state.sides[s].pokemon.pkmn;
            Ok([set(&p[0])?, set(&p[1])?, set(&p[2])?, set(&p[3])?])
        };
        let original = [side(0)?, side(1)?];
        let sides = original.map(|team| team::build_side(team.map(|m| team::build_mon(&m))));
        // The model reads this snapshot. Never call start_battle or resolve
        // switches here, since Foul Play has already applied their effects.
        let base = Battle {
            sides,
            turn,
            started: true,
            format: Format::ChampionsMC,
            field: Default::default(),
            rng: engine_core::rng::Rng::new(0),
            pending: Pending::Turn,
            history: Default::default(),
            resume: None,
            end_turn_pending: false,
            opportunist: [[0; 7]; 4],
            opportunist_bank: 0,
            speed_order: [0, 1, 2, 3],
            ability_seq: 0,
            dance_move: 0,
            active_target: 0,
        };
        let mut ctx = ObsContext::from_battle(&base);
        ctx.open_sheets = true;
        for (s, side) in state.sides.iter().enumerate() {
            // build_mon leaves base_ability unset until lead activation.
            // Use the set's ability for every unseen member, brought or not.
            for k in 0..4 {
                ctx.sheets[s].mons[k].ability = original[s][k].ability;
            }
            for k in 4..6 {
                let p = &side.pokemon.pkmn[k];
                if p.id != poke_engine::pokemon::PokemonName::NONE {
                    let m = set(p)?;
                    ctx.sheets[s].mons[k] = engine_obs::SheetMon {
                        species: m.species,
                        ability: m.ability,
                        item: m.item,
                        moves: m.moves,
                        tera_type: 0,
                    };
                }
            }
        }
        // Keep our command indices aligned with the model's bench gather.
        // Give the other player a fixed public roster order across hidden worlds.
        let ctx = [1, 0].map(|foe| {
            let mut view = ctx;
            let mut order = [0, 1, 2, 3, 4, 5];
            order[2..].sort_by_key(|&i| {
                let species = ctx.sheets[foe].mons[i].species;
                (species == 0, species)
            });
            for (dst, src) in order.into_iter().enumerate() {
                view.sheets[foe].mons[dst] = ctx.sheets[foe].mons[src];
                if src < 4 {
                    view.brought[foe][src] = dst as u8;
                }
            }
            view
        });
        Ok(Self {
            base,
            ctx,
            original,
        })
    }

    pub fn project(&self, state: &State, trace: &Trace, depth: u8) -> Result<Battle, String> {
        let mut b = self.base;
        b.turn = b.turn.saturating_add(depth as u16);
        b.history = trace.events;
        b.field.weather = match state.weather.weather_type {
            FW::NONE => Weather::None,
            FW::SUN => Weather::Sun,
            FW::RAIN => Weather::Rain,
            FW::SNOW => Weather::Snow,
            FW::HAIL => Weather::Hail,
            FW::SAND => Weather::Sand,
            FW::HARSHSUN => Weather::DesolateLand,
            FW::HEAVYRAIN => Weather::PrimordialSea,
        };
        b.field.terrain = match state.terrain.terrain_type {
            FT::NONE => Terrain::None,
            FT::GRASSYTERRAIN => Terrain::Grassy,
            FT::MISTYTERRAIN => Terrain::Misty,
            FT::ELECTRICTERRAIN => Terrain::Electric,
            FT::PSYCHICTERRAIN => Terrain::Psychic,
        };
        let turns = |n: i8| n.max(0) as u8;
        b.field.weather_turns = turns(state.weather.turns_remaining);
        b.field.terrain_turns = turns(state.terrain.turns_remaining);
        if state.trick_room.active {
            b.field.trick_room_turns = turns(state.trick_room.turns_remaining);
        }
        let mut forced = [false; 2];
        for (s, side) in state.sides.iter().enumerate() {
            let out = &mut b.sides[s];
            let c = &side.side_conditions;
            out.side_conditions.reflect_turns = turns(c.reflect);
            out.side_conditions.light_screen_turns = turns(c.light_screen);
            out.side_conditions.aurora_veil_turns = turns(c.aurora_veil);
            out.side_conditions.tailwind_turns = turns(c.tailwind);
            for (i, m) in out.mons.iter_mut().enumerate() {
                let p = &side.pokemon.pkmn[i];
                let current = set(p)?;
                if current != self.original[s][i] {
                    *m = team::build_mon(&current);
                }
                update_mon(m, p, trace.seen[s] & (1 << i) != 0);
                out.mega_used |= p.mega_evolved;
            }
            out.active[..2].copy_from_slice(&active(state)[s]);
            let reserve = out
                .mons
                .iter()
                .enumerate()
                .any(|(i, m)| m.hp > 0 && !out.active[..2].contains(&(i as u8)));
            for (k, slot) in [&side.slot_a, &side.slot_b].into_iter().enumerate() {
                let i = slot.active_index as usize;
                let m = &mut out.mons[i];
                forced[s] |= slot.force_switch || (m.hp == 0 && reserve);
                m.turns_active = trace.age[s][i];
                m.boosts = [
                    slot.attack_boost,
                    slot.defense_boost,
                    slot.special_attack_boost,
                    slot.special_defense_boost,
                    slot.speed_boost,
                    slot.accuracy_boost,
                    slot.evasion_boost,
                ];
                use poke_engine::{
                    engine::state::PokemonVolatileStatus as V, state::SlotReference as S,
                };
                let has = |v| slot.volatile_statuses.contains(&v);
                if has(V::COMMANDING) {
                    m.flags.set(mon_flags::COMMANDING);
                }
                if has(V::COMMANDED) {
                    m.flags.set(mon_flags::COMMANDED);
                    use poke_engine::pokemon::PokemonName as Name;
                    match side.pokemon.pkmn[out.active[1 - k] as usize].id {
                        Name::TATSUGIRIDROOPY => m.flags.set(mon_flags::COMMANDED_DROOPY),
                        Name::TATSUGIRISTRETCHY => m.flags.set(mon_flags::COMMANDED_STRETCHY),
                        _ => (),
                    }
                }
                let d = &slot.volatile_status_durations;
                m.taunt_turns = turns(d.taunt).max(has(V::TAUNT) as u8);
                m.encore_turns = turns(d.encore).max(has(V::ENCORE) as u8);
                m.disable_turns =
                    turns(d.disable).max(slot.get_disable_pokemon_move_index().is_some() as u8);
                m.confusion_turns = turns(d.confusion).max(has(V::CONFUSION) as u8);
                m.yawn_turns = turns(d.yawn).max(has(V::YAWN) as u8);
                m.trap_turns = has(V::PARTIALLYTRAPPED) as u8;
                m.perish_turns = [V::PERISH1, V::PERISH2, V::PERISH3, V::PERISH4]
                    .into_iter()
                    .position(has)
                    .map_or(0, |i| i as u8 + 1);
                if has(V::MUSTRECHARGE) {
                    m.volatiles.set(volatile_flags::MUSTRECHARGE);
                }
                if side
                    .active_is_charging_move([S::SlotA, S::SlotB][k])
                    .is_some()
                {
                    m.volatiles.set(volatile_flags::CHARGING);
                }
                use poke_engine::engine::items::Items;
                if matches!(
                    side.pokemon.pkmn[i].item,
                    Items::CHOICESCARF | Items::CHOICEBAND | Items::CHOICESPECS
                ) && matches!(slot.last_used_move, LastUsedMove::Move(_))
                {
                    m.volatiles.set(volatile_flags::CHOICE_LOCKED);
                }
                m.sub_hp = slot.substitute_health.max(0) as u16;
                m.protect_counter = turns(d.protect) as u16;
                if m.status == Status::Toxic {
                    m.status_counter = turns(c.toxic_count);
                }
            }
        }
        if forced[0] || forced[1] {
            b.pending = Pending::ForcedSwitch {
                side0: forced[0],
                side1: forced[1],
            };
        }
        Ok(b)
    }
    pub fn encode(&self, b: &Battle, side: u8, batch: &mut Batch) {
        batch.players.push(side);
        let [f, i, m, h] = BUFFER_SIZES;
        engine_obs::encode(
            b,
            &self.ctx[side as usize],
            side,
            ObsBuffers {
                field: append(&mut batch.field, f),
                mon_ids: append(&mut batch.ids, i),
                mon_features: append(&mut batch.features, m),
                history: append(&mut batch.history, h),
            },
        );
    }
}

fn append<T: Default + Clone>(v: &mut Vec<T>, n: usize) -> &mut [T] {
    let start = v.len();
    v.resize(start + n, T::default());
    &mut v[start..]
}
#[derive(Default)]
pub struct Batch {
    pub players: Vec<u8>,
    pub field: Vec<f32>,
    pub ids: Vec<i32>,
    pub features: Vec<f32>,
    pub history: Vec<i32>,
    // One row per legal joint action: observation index, slot A, Mega A, slot B, Mega B.
    pub actions: Vec<i32>,
}
pub fn code(m: MoveChoice, side: usize, slot: usize) -> [i32; 2] {
    use MoveChoice::*;
    match m {
        Move(t, s, i) | MoveMega(t, s, i) => {
            let target = if s as usize != side {
                t as i32
            } else if t as usize != slot {
                2
            } else {
                3
            };
            [4 * i as i32 + target, matches!(m, MoveMega(..)) as i32]
        }
        Switch(i) => [16 + i as i32, 0],
        None => [20, 0],
        _ => unreachable!("Champions turn actions only"),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use poke_engine::state::{PokemonIndex, SideReference as S, SlotReference as L};

    #[test]
    fn special_order_keeps_actual_mega_stats_and_stage_without_commander() {
        use poke_engine::engine::abilities::Abilities;
        use poke_engine::engine::items::Items;
        use poke_engine::pokemon::PokemonName;
        let mut state = State::deserialize(include_str!("../opening.state").trim());
        let p = &mut state.sides[0].pokemon.pkmn[0];
        p.id = PokemonName::TATSUGIRI;
        p.ability = Abilities::COMMANDER;
        p.item = Items::TATSUGIRINITE;
        let adapter = Adapter::new(&state, 1).unwrap();
        let p = &mut state.sides[0].pokemon.pkmn[0];
        p.id = PokemonName::TATSUGIRICURLYMEGA;
        p.ability = Abilities::SPECIALORDER;
        p.special_attack = 187;
        p.mega_evolved = true;
        state.sides[0].slot_a.special_attack_boost = 1;
        let b = adapter
            .project(&state, &Trace::root(&state, [0, 0]), 1)
            .unwrap();
        let mon = &b.sides[0].mons[0];
        assert_eq!(mon.species, lookup::species("TATSUGIRICURLYMEGA").unwrap());
        assert_eq!(mon.ability, 0);
        assert_eq!(mon.stats[2], 187);
        assert_eq!(mon.boosts[2], 1);
        assert!(mon.mega.active);
    }

    #[test]
    fn slot_targets_and_gimmicks() {
        assert_eq!(
            code(MoveChoice::Move(L::SlotB, S::SideTwo, M::M1), 0, 0),
            [5, 0]
        );
        assert_eq!(
            code(MoveChoice::MoveMega(L::SlotA, S::SideTwo, M::M3), 1, 1),
            [14, 1]
        );
        assert_eq!(
            code(MoveChoice::Move(L::SlotA, S::SideOne, M::M3), 0, 0),
            [15, 0]
        );
        assert_eq!(code(MoveChoice::Switch(PokemonIndex::P2), 0, 1), [18, 0]);
        assert_eq!(code(MoveChoice::None, 0, 0), [20, 0]);
    }

    #[test]
    fn project_keeps_perspective_and_field_without_replaying_switch_in() {
        let mut state = State::deserialize(include_str!("../opening.state").trim());
        state.weather.weather_type = FW::SUN;
        state.weather.turns_remaining = 4;
        state.sides[0].side_conditions.tailwind = 3;
        state.sides[0].slot_a.attack_boost = -2;
        state.sides[0].pokemon.pkmn[0].hp = 61;
        state.sides[1].slot_a.force_switch = true;
        let adapter = Adapter::new(&state, 7).unwrap();
        let battle = adapter
            .project(&state, &Trace::root(&state, [0, 0]), 2)
            .unwrap();
        assert_eq!(battle.turn, 9);
        assert_eq!(battle.sides[0].mons[0].boosts[0], -2);
        assert_eq!(battle.field.weather, Weather::Sun);
        assert_eq!(battle.sides[0].side_conditions.tailwind_turns, 3);
        let mut b = Batch::default();
        adapter.encode(&battle, 0, &mut b);
        adapter.encode(&battle, 1, &mut b);
        use engine_obs::{field, mon_feature as f, MON_FEATURES as M};
        assert_eq!(b.features[f::HP], 1. / 3.);
        assert_eq!(b.features[M * 6 + f::IN_BATTLE], 1.);
        assert_eq!(b.features[M * 8 + f::IN_BATTLE], 0.);
        assert_eq!(b.features[M * 12 + f::IS_MINE], 1.);
        assert_eq!(b.field[field::DECISION + 2], 1.);
        assert_eq!(b.field[field::COUNT + field::DECISION + 1], 1.);
    }
}
