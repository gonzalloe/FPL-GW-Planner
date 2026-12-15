const {test} = require('node:test');
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = readFileSync(path.join(__dirname, '..', 'dashboard.html'), 'utf8');

function dashboard() {
  const elements = new Map();
  const context = {
    document: {getElementById(id) {
      if (!elements.has(id)) elements.set(id, {style: {}});
      return elements.get(id);
    }},
    window: {_gwInfoData: {gameweek: 14, total_fixtures: 8}},
    SEASON_CHIPS_DATA: null,
  };
  vm.createContext(context);
  for (const name of ['escapeHtml', 'renderChipSummary', 'renderChipPage', 'renderSeasonChips']) {
    const fn = source.match(new RegExp(`function ${name}\\([^]*?\\n\\}`));
    assert.ok(fn, `Missing ${name}`);
    vm.runInContext(fn[0], context);
  }
  const summary = () => elements.get('chip-gw-info').innerHTML;
  return {context, elements, summary};
}

function season(gameweek = 15, score = 54) {
  const row = {gameweek, chip: 'FH', score, reason: '+10.8 xPts'};
  return {
    from_gw: 15,
    current_half: 1,
    gw_metadata: {15: {total_fixtures: 10, is_dgw: false}},
    user_chips_available: ['FH'],
    recommended_sequence: score == null ? [] : [row],
    chip_analysis: {FH: {best_gw: score == null ? null : gameweek, best_score: score, all_scores: [row]}},
  };
}

test('Current summary follows the GW15 Free Hit schedule through prediction refresh', () => {
  const {context, summary} = dashboard();
  context.renderChipPage(context.window._gwInfoData);
  assert.match(summary(), /Pending analysis/);
  const data = season();
  context.SEASON_CHIPS_DATA = data;
  context.renderSeasonChips(data);
  assert.match(summary(), /Current GW15 Summary/);
  assert.match(summary(), /FH \(54\/100\)/);
  assert.match(summary(), /\+10\.8 xPts/);
  context.renderChipPage(context.window._gwInfoData);
  assert.match(summary(), /FH \(54\/100\)/);
  context.renderChipPage({gameweek: 16, total_fixtures: 10});
  assert.match(summary(), /Pending analysis/);
});

test('Save identifies the gameweek scheduled for later', () => {
  const {context, summary} = dashboard();
  context.renderSeasonChips(season(18, 45));
  assert.match(summary(), /SAVE/);
  assert.match(summary(), /FH is scheduled for GW18/);
});

test('Missing scores and exhausted chip inventory have distinct states', () => {
  const {context, summary, elements} = dashboard();
  const data = season(15, null);
  context.renderSeasonChips(data);
  assert.match(summary(), /Unavailable/);
  assert.match(elements.get('chip-heatmap').innerHTML, />—<\/span>/);
  assert.doesNotMatch(elements.get('chip-cards').innerHTML, /GWnull/);
  context.renderSeasonChips({...data, all_used: true, chip_analysis: {}});
  assert.match(summary(), /No chips left/);
  assert.equal(elements.get('chip-heatmap-card').style.display, 'none');
});

test('Used chip result shows a negative impact and distinguishes unavailable scores', () => {
  const {context} = dashboard();
  vm.runInContext(source.match(/function renderUsedChipResult\([^]*?\n\}/)[0], context);
  const row = {};
  context.renderUsedChipResult(row, {actual_points: 53, without_chip_points: 60, difference: -7});
  assert.match(row.innerHTML, /53/);
  assert.match(row.innerHTML, /60/);
  assert.match(row.innerHTML, /var\(--red\).*?-7/);
  context.renderUsedChipResult(row, {error:'GW15 results are pending <final points>'});
  assert.match(row.innerHTML, /pending &lt;final points&gt;/);
  assert.doesNotMatch(row.innerHTML, /-7/);
});
