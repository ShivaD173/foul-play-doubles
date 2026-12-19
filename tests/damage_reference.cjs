// Read-only differential test against the pinned Showdown Champions simulator.
const {Battle} = require(require("node:path").resolve(process.argv[2]));
const battle = new Battle({formatid: 'gen9championsvgc2026regmdbo3'});
const member = (species, ability, item, nature, evs, moves) =>
  ({name: species, species, ability, item, nature, level: 50, evs, moves});
const partner = species => member(species, 'Inner Focus', '', 'Serious', {}, ['protect']);
battle.setPlayer('p1', {name: 'One', team: [
  partner('Whimsicott'),
  member('Rillaboom', 'Grassy Surge', 'Assault Vest', 'Adamant',
    {hp: 24, atk: 15, spd: 14, spe: 13}, ['grassyglide']),
  partner('Regidrago'), partner('Charizard'),
]});
battle.setPlayer('p2', {name: 'Two', team: [
  partner('Froslass'),
  member('Primarina', 'Liquid Voice', 'Leftovers', 'Modest',
    {hp: 28, def: 23, spa: 14, spe: 1}, ['hypervoice', 'moonblast']),
  partner('Incineroar'), partner('Sneasler'),
]});
battle.makeChoices('team 1234', 'team 1234');
const [, rilla] = battle.p1.active;
const [foe, prim] = battle.p2.active;
battle.field.setWeather('snowscape', foe, battle.dex.abilities.get('snowwarning'));
const results = {};
function record(label, source, target, id) {
  results[label] = [false, true].map(critical => Array.from({length: 16}, (_, i) => {
    battle.randomizer = damage => Math.floor(damage * (85 + i) / 100);
    const move = battle.dex.getActiveMove(id);
    move.willCrit = critical;
    battle.runEvent('ModifyType', source, target, move, move);
    move.spreadHit = move.target === 'allAdjacentFoes';
    return battle.actions.getDamage(source, target, move, true);
  }));
}
record('glide', rilla, prim, 'grassyglide');
record('voice', prim, rilla, 'hypervoice');
record('moonblast', prim, rilla, 'moonblast');
battle.field.setWeather('raindance', foe, battle.dex.abilities.get('drizzle'));
record('rain', prim, rilla, 'hypervoice');
prim.side.addSideCondition('reflect', prim);
record('reflect', rilla, prim, 'grassyglide');
rilla.setItem('lifeorb');
record('orb', rilla, prim, 'grassyglide');
rilla.boosts.atk = -1;
prim.boosts.def = 1;
record('stages', rilla, prim, 'grassyglide');
console.log(JSON.stringify(results));
