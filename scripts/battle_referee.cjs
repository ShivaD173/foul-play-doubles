// One local Showdown battle. Exchange one JSON line per request with benchmark_battles.py.
'use strict';
const path = require('node:path');
const readline = require('node:readline');
const sim = path.resolve(process.argv[2]);
const {Battle, Teams, TeamValidator} = require(sim);
const {extractChannelMessages} = require(path.join(sim, 'battle'));

let battle;
let cursor = 0;
let rqid = 0;
let teams;
function start({format, seed, exports}) {
  const validator = new TeamValidator(format);
  teams = exports.map((text, i) => {
    const team = Teams.import(text);
    if (team?.length !== 6) throw Error('Expected six Pokémon on team ' + (i + 1));
    const errors = validator.validateTeam(team);
    if (errors) throw Error('Invalid team ' + (i + 1) + '\n' + errors.join('\n'));
    return team;
  });
  battle = new Battle({formatid: format, seed});
  teams.forEach((team, i) => {
    const id = 'p' + (i + 1);
    battle.setPlayer(id, {name: id, team: structuredClone(team)});
  });
  battle.showOpenTeamSheets();
}

function step(choices) {
  // Capture the requests before the last choice advances to a new turn.
  const required = battle.sides.map(side => !side.activeRequest.wait);
  for (const [i, needed] of required.entries()) {
    if (!needed) continue;
    const side = battle.sides[i];
    if (!choices[i] || !battle.choose(side.id, choices[i])) {
      throw Error(`Turn ${battle.turn} ${side.id} rejected "${choices[i]}": ${side.choice.error}`);
    }
  }
}

const input = readline.createInterface({input: process.stdin});
input.on('line', line => {
  const msg = JSON.parse(line);
  if (!battle) start(msg);
  else step(msg);
  const events = extractChannelMessages(battle.log.slice(cursor).join('\n'), [0, 1, 2]);
  cursor = battle.log.length;
  rqid++;
  const views = battle.ended ? [] : battle.sides.map((side, i) => ({
    events: events[i + 1],
    request: {...side.activeRequest, rqid},
    team: rqid === 1 ? teams[i] : undefined,
  }));
  console.log(JSON.stringify({
    views, turn: battle.turn, ended: battle.ended, winner: battle.winner, log: events[0],
  }));
  if (battle.ended) input.close();
});
