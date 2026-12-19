// Read a built Pokémon Showdown checkout without changing it.
const {Dex, toID} = require(require('node:path').resolve(process.argv[2]));
const format = Dex.formats.get('gen9championsvgc2026regmdbo3');
const dex = Dex.mod(format.mod);
if (!format.exists || dex.species.get('Tatsugiri-Curly-Mega').abilities[0] !== 'Special Order') {
  throw Error('Build the M-D Showdown revision documented in docs/neural-search.md');
}
const species = dex.species.all().filter(s =>
  !s.isNonstandard && !['Illegal', 'Unreleased', 'Past'].includes(s.tier));
const megas = species.filter(s => s.isMega).map(s => {
  const base = dex.species.get(s.battleOnly);
  return {
    name: s.id, base: base.id, item: toID(s.requiredItem),
    ability: toID(s.abilities[0]), original: toID(base.abilities[0]), weight: s.weightkg,
    stats: ['hp', 'atk', 'def', 'spa', 'spd', 'spe'].map(k => s.baseStats[k]),
  };
});
console.log(JSON.stringify({
  megas,
  items: dex.items.all().filter(item => !item.isNonstandard).map(item => item.id),
  species: species.map(s => [s.id, toID(s.abilities[0]), toID(s.requiredItem)]),
}));
