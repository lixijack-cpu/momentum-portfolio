'use strict';
// Run the actual dashboard in a standards-based DOM with offline data/Chart adapters.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {JSDOM} = require('jsdom');

const source = fs.readFileSync(path.join(__dirname, 'index.html'), 'utf8');
const script = [...source.matchAll(/<script>([\s\S]*?)<\/script>/g)].map(m => m[1]).join('\n');
const files = {'': 'portfolio_snapshot.json', institutional: 'institutional_snapshot.json', shadow: 'shadow_snapshot.json'};

const briefFile = path.join(__dirname, 'market_commentary.json');
const sampleBrief = fs.existsSync(briefFile) ? JSON.parse(fs.readFileSync(briefFile)) : {
  schema_version: 'commentary-v1', as_of: '2026-12-14', period_label: 'December 2026',
  headline: 'Monthly review', macro_tape: 'Credit spreads widened.', risk_posture: 'Selective.',
  themes: ['Rates', 'Equities', 'Global'].map(area => ({region_or_area: area, stance: 'Watching', note: 'Mixed conditions.'})),
  disclaimer: 'Personal macro research notes. Not investment advice.'
};

const money = value => value.toLocaleString('en-US', {style: 'currency', currency: 'USD'});
async function verify(account, missingDates) {
  const dom = new JSDOM(source.replace(/<script\b[^>]*>[\s\S]*?<\/script>/g, ''), {
    url: 'https://dashboard.invalid/' + (account ? '?account=' + account : ''), runScripts: 'outside-only'
  });
  const w = dom.window, errors = [];
  w.console.error = (...args) => errors.push(args.join(' '));
  w.matchMedia = () => ({matches: false, addEventListener() {}});
  w.HTMLCanvasElement.prototype.getContext = function () { return {canvas: this}; };
  w.Chart = class {
    static defaults = {font: {}, animation: {}, plugins: {tooltip: {}}};
    constructor(el, config) { this.data = config.data; this.options = config.options; }
    update() {} destroy() {} resetZoom() {}
  };
  w.fetch = async url => {
    const name = path.basename(url.split('?')[0]);
    assert.match(name, /^[\w-]+\.json$/);
    if (name === 'market_commentary.json') return missingDates ? {ok: false, status: 404} : {ok: true, json: async () => sampleBrief};
    const payload = JSON.parse(fs.readFileSync(path.join(__dirname, name), 'utf8'));
    if (missingDates && payload.holdings) {
      payload.verification = {holdings_sha256: 'b'.repeat(64)};
      for (const key of ['price_as_of', 'last_rebalance', 'target_as_of', 'latest_filing_date']) {
        payload.holdings[key] = null;
      }
    }
    return {ok: true, json: async () => payload};
  };
  w.eval(script.replace('\nboot();', '\nwindow.dashboardTest = {ready: boot(), cards: swapHeroCards, history: loadHistory, metrics: RiskMetrics, renderRisk: renderRiskMetrics};'));
  await w.dashboardTest.ready;
  const brief = w.document.getElementById('market-brief');
  assert.equal(brief.nextElementSibling.id, 'sector-conviction-section');
  assert.equal(brief.hidden, Boolean(missingDates));
  assert.equal(w.document.getElementById('main').hidden, false);
  if (!missingDates) {
    const note = sampleBrief;
    for (const field of ['period_label', 'as_of', 'headline', 'macro_tape', 'risk_posture', 'disclaimer'])
      assert.ok(brief.textContent.includes(note[field]));
    assert.equal(brief.querySelectorAll('.brief-theme').length, 3);
    assert.deepEqual([...brief.querySelectorAll('.brief-theme .brief-pill')].map(el => el.textContent),
      note.themes.map(t => t.stance));
  }
  if (missingDates) {
    assert.equal(w.document.getElementById('hold-verification').hidden, false);
    assert.match(w.document.getElementById('hold-digest').textContent, /bbbbbbbbbbbb…bbbbbb/);
  }
  await w.dashboardTest.history(account);
  const s = JSON.parse(fs.readFileSync(path.join(__dirname, files[account]), 'utf8'));
  const holdings = w.document.getElementById('holdings');
  const reserve = holdings.lastElementChild;
  const scale = account ? 500 : 1;
  assert.equal(reserve.querySelector('.num').textContent,
    (s.holdings.cash_weight * 100).toFixed(2) + '% · ' + money(s.live.cash * scale));
  holdings.querySelector('.show-all')?.click();
  const weight = [...holdings.querySelectorAll('.holding .pct')]
    .reduce((sum, el) => sum + parseFloat(el.textContent), parseFloat(reserve.querySelector('.num').textContent));
  assert.ok(Math.abs(weight - 100) < .1, 'displayed weights, including cash, reconcile');
  const values = [...holdings.querySelectorAll('.holding .position-meta')].map(el =>
    Number(el.textContent.match(/\$([\d,.]+) value/)[1].replaceAll(',', '')));
  assert.equal(values.length, s.holdings.positions.length);
  const total = values.reduce((sum, value) => sum + value, s.live.cash * scale);
  assert.ok(Math.abs(total - s.live.nav * scale) <= (values.length + 2) * .005 * scale,
    'each position and cash are rounded to source cents before scaling');
  for (const id of ['holdings', 'hold-disclaimer', 'history-body']) {
    assert.doesNotMatch(w.document.getElementById(id).textContent, /\b1 (?:names|positions|days)\b/);
  }
  for (const id of ['live-quarterly-strip', 'quarterly-body']) {
    assert.ok(w.document.getElementById(id).textContent.trim().length > 0);
    assert.doesNotMatch(w.document.getElementById(id).textContent, /NaN|null|undefined|Annualised|realised/i);
  }
  assert.equal(w.document.querySelectorAll('#quarterly-body tr').length, 8);
  assert.equal(w.document.getElementById('livestats').nextElementSibling.id, 'live-quarterly-strip');
  verifyMetricEdges(w.dashboardTest, s);
  for (const view of ['backtest', 'live']) {
    w.dashboardTest.cards(view);
    assert.equal(w.document.getElementById('hero-live-quarterly').hidden, view === 'backtest');
    assert.doesNotMatch(w.document.body.textContent, /\b(?:null|undefined|NaN)\b/);
    if (account) assert.doesNotMatch(w.document.body.textContent, /buy-and-hold/i);
  }
  for (const id of ['k-sharpe-foot', 'k-dd-foot']) {
    assert.ok(w.document.getElementById(id).textContent.includes(`${s.live.inception_date} to ${s.live.last_updated}`));
  }
  if (missingDates) {
    assert.equal(w.document.getElementById('hold-sub').textContent, '');
    assert.equal(w.document.getElementById('hold-sub').hidden, true);
  }
  assert.deepEqual(errors, []);
  dom.window.close();
  console.log(`PASS jsdom: ${account || 'retail'}; ${missingDates ? 'missing dates hidden' : 'real snapshot'}; no null/NaN/undefined; benchmark windows`);
}

async function verifyHedged(syntheticEmbargo = false) {
  const dom = new JSDOM(source.replace(/<script\b[^>]*>[\s\S]*?<\/script>/g, ''), {
    url: 'https://dashboard.invalid/?account=hedged', runScripts: 'outside-only'
  });
  const w = dom.window, errors = [];
  w.console.error = (...args) => errors.push(args.join(' '));
  w.matchMedia = () => ({matches: false, addEventListener() {}});
  const charts = [];
  w.Chart = class {
    static defaults = {font: {}, animation: {}, plugins: {tooltip: {}}};
    constructor(_el, config) { this.data = config.data; this.options = config.options; charts.push(this); }
    update() {} destroy() { this.destroyed = true; } resetZoom() { this.reset = true; }
  };
  w.fetch = async url => {
    const name = path.basename(url.split('?')[0]);
    const payload = JSON.parse(fs.readFileSync(path.join(__dirname, name), 'utf8'));
    if (syntheticEmbargo && name === 'institutional_hedged_snapshot.json') {
      Object.assign(payload.holdings, {positions: [
        {ticker: 'SYNTH', sector: 'Macro ETF', side: 'LONG', value: 500, weight: .05},
      ]});
    }
    if (syntheticEmbargo && name === 'hedged_holdings_history.json') {
      // Keep masking covered even when every live position has cleared its embargo.
      const columns = ['dates', 'tickers', 'sides', 'shares', 'prices', 'values', 'daily_return_pct', 'daily_pnl', 'status'];
      const lockedRows = [
        [payload.as_of, 'LOCKED-#1', 'LONG', null, null, null, null, null, 'IN'],
        [payload.as_of, 'LOCKED-SHORT-#1', 'SHORT', null, null, null, null, null, 'IN'],
      ];
      columns.forEach((column, i) => payload.live_daily[column].unshift(...lockedRows.map(row => row[i])));
    }
    return {ok: true, json: async () => payload};
  };
  w.eval(script.replace('\nboot();', '\nwindow.dashboardTest = {metrics: RiskMetrics, renderRisk: renderRiskMetrics}; window.ready = boot();'));
  await w.ready;
  assert.deepEqual(errors, []);
  assert.equal(w.document.getElementById('view-hedged').hidden, false);
  assert.equal(w.document.getElementById('view-overview').hidden, true);
  const snapshot = JSON.parse(fs.readFileSync(path.join(__dirname, 'institutional_hedged_snapshot.json')));
  const book = w.document.getElementById('hedged-holdings');
  if (syntheticEmbargo) {
    assert.match(w.document.querySelector('[data-account="hedged"] .count').textContent, /^1 name$/);
    assert.match(book.textContent, /Macro ETF Sleeve · 1 position/);
    assert.doesNotMatch(book.textContent, /1 (?:positions|names)\b/);
  }
  const collateral = book.querySelector('.reserve-row');
  assert.match(collateral.textContent, /Cash Collateral/);
  assert.ok(collateral.textContent.includes((snapshot.cash_weight * 100).toFixed(2) + '%'));
  assert.ok(collateral.textContent.includes(money(snapshot.cash)));
  if (!snapshot.holdings.positions.some(p => p.side === 'SHORT')) {
    const overlay = [...book.querySelectorAll('h3')].find(el => el.textContent.includes('Short Overlay'));
    assert.equal(overlay.nextElementSibling.textContent, 'No active short positions');
  }
  const risk = w.document.getElementById('hedged-quarterly');
  assert.ok(risk.textContent.trim().length > 0);
  const actualRisk = w.dashboardTest.metrics.getPerformanceMetrics(snapshot);
  assert.ok(risk.textContent.includes(actualRisk.current.label));
  assert.match(risk.textContent, /Live \(simulated\)/);
  assert.doesNotMatch(risk.textContent, /paper account/i);
  assert.doesNotMatch(risk.textContent, /NaN|null|undefined|Annualised|realised/i);
  const values = () => [...risk.querySelectorAll('.v')].map(e => e.textContent);
  // Freeze a four-mark example so this guard stays tested after nightly refreshes.
  const short = structuredClone(snapshot);
  short.monthly_returns = [];
  short.equity_curve.live = [{d:'2026-11-10',v:10000},{d:'2026-11-11',v:10057.9},
    {d:'2026-11-12',v:10038.21},{d:'2026-11-13',v:10053.1}];
  short.live.days_live = 4;
  short.as_of = short.live.last_updated = '2026-11-13';
  short.live.inception_date = '2026-11-10';short.live.inception_nav = 10000;short.live.rebase_factor = 1;
  short.equity_curve.spy = [{d:'2026-11-10',v:10000},{d:'2026-11-13',v:10059.34}];
  w.dashboardTest.renderRisk(short);
  assert.match(risk.textContent, /Needs ≥15 sessions/);
  assert.match(risk.textContent, /4 trading sessions · 3 daily return intervals/);
  assert.deepEqual(values(), ['+0.53%', '—', '-0.20%', '+0.53%', '—', '-0.20%']);
  assert.match(risk.textContent, /Sortino — · Realized Vol —/);
  // A new weekday mark automatically enables all annualized metrics at n=15.
  const extended = structuredClone(short);
  let date = new Date(extended.equity_curve.live.at(-1).d + 'T00:00:00Z');
  while (extended.equity_curve.live.length < 17) {
    date.setUTCDate(date.getUTCDate() + 1);
    if ([0, 6].includes(date.getUTCDay())) continue;
    const v = extended.equity_curve.live.at(-1).v * (extended.equity_curve.live.length % 3 ? 1.004 : .997);
    extended.equity_curve.live.push({d: date.toISOString().slice(0,10), v});
  }
  extended.as_of = extended.live.last_updated = extended.equity_curve.live.at(-1).d;
  extended.live.benchmark_return = null; // No benchmark was observed for the synthetic extension.
  w.dashboardTest.renderRisk(extended);
  const computed = w.dashboardTest.metrics.getPerformanceMetrics(extended);
  assert.equal(computed.live.n, 16);
  assert.equal(values()[1], computed.current.sharpe.toFixed(2));
  assert.equal(values()[4], computed.live.sharpe.toFixed(2));
  assert.match(risk.textContent, new RegExp('Sortino ' + computed.live.sortino.toFixed(2).replace('.', '\\.')));
  assert.ok(Number.isFinite(computed.live.vol));
  assert.doesNotMatch(risk.textContent, /Needs ≥15|NaN|null|undefined|Annualised|realised/i);
  // SPY still ends on Nov 13: extending strategy marks cannot extend its comparison.
  assert.equal(computed.current.spy, null);
  assert.equal(computed.live.spy, null);
  w.dashboardTest.renderRisk(snapshot);
  const signed = v => (v >= 0 ? '+' : '') + (100 * v).toFixed(2) + '%';
  for (const [id, field] of [['h-ret', 'since_inception_return'], ['h-spy', 'benchmark_return'], ['h-iwm', 'benchmark_return_iwm']]) {
    assert.equal(w.document.getElementById(id).textContent, signed(snapshot.live[field]));
  }
  assert.match(w.document.getElementById('h-alpha').textContent, /^[+-]\d+ bps$/);
  assert.equal(charts.length, 1);
  assert.equal(charts[0].data.datasets.length, 2);
  assert.equal(charts[0].data.datasets[0].data.length, snapshot.live.days_live);
  assert.ok(w.document.getElementById('hedged-canvas'));
  w.document.getElementById('hedged-reset').click();
  assert.equal(charts[0].reset, true);
  w.document.getElementById('theme-toggle').click();
  assert.deepEqual(errors, []);
  const shorts = w.document.querySelectorAll('#hedged-holdings .short-badge');
  assert.equal(shorts.length, syntheticEmbargo ? 0 : snapshot.holdings.positions.filter(p => p.side === 'SHORT').length);
  for (const badge of shorts) {
    const row = badge.closest('tr');
    assert.match(row.textContent, /SHORT/);
    assert.match(row.querySelector('td:nth-child(3)').textContent, /-\d/);
    assert.match(row.querySelector('td:nth-child(4)').textContent, /-\$\d/);
  }
  assert.doesNotMatch(w.document.getElementById('view-hedged').textContent, /NaN|undefined|null/);
  w.document.querySelector('[data-view="journal"]').click();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(w.document.getElementById('view-tabs').hidden, false);
  assert.equal(w.document.getElementById('view-journal').hidden, false);
  assert.equal(w.document.getElementById('view-hedged').hidden, true);
  const more = w.document.getElementById('history-more');
  if (!more.hidden) more.click();
  const journal = w.document.getElementById('history-body');
  assert.ok(journal.children.length > 0);
  assert.doesNotMatch(journal.textContent, /NaN|undefined|null/);
  for (const row of journal.children) {
    assert.equal(row.children[1].childElementCount, 0, 'Side belongs in the action column');
    assert.doesNotMatch(row.children[1].textContent, / SHORT$/);
    assert.doesNotMatch(row.textContent, /NaN|undefined|null/);
    const ticker = row.querySelector('.ticker-cell').firstChild.textContent.trim();
    if (ticker.startsWith('LOCKED-')) {
      for (const index of [3, 4, 5, 6, 7, 9]) assert.equal(row.children[index].textContent, '—', `${ticker} column ${index}`);
      assert.equal(row.children[1].textContent, ticker);
    }
  }
  if (syntheticEmbargo) {
    for (const ticker of ['LOCKED-#1', 'LOCKED-SHORT-#1']) {
      const row = [...journal.children].find(r => r.querySelector('.ticker-cell').firstChild.textContent.trim() === ticker);
      assert.ok(row, `${ticker} appears in synthetic embargo journal`);
      assert.equal(row.children[2].textContent, ticker === 'LOCKED-SHORT-#1' ? 'SHORT' : 'BUY');
    }
  }
  w.document.querySelector('[data-view="overview"]').click();
  assert.equal(w.document.getElementById('view-hedged').hidden, false);
  assert.equal(w.document.getElementById('view-journal').hidden, true);
  assert.deepEqual(errors, []);
  dom.window.close();
  console.log(`PASS jsdom: hedged overview and journal, macro disclosure, masked values, SHORT badges; ${syntheticEmbargo ? 'synthetic LONG/SHORT embargo' : 'real history'}`);
}

function verifyMetricEdges(api, snapshot) {
  const m = api.metrics, before = JSON.stringify(snapshot);
  const live = m.getLiveSeries(snapshot);
  assert.ok(live.every(p => ![0,6].includes(new Date(p.d+'T00:00:00Z').getUTCDay())));
  const retail = snapshot.live.inception_date === '2026-07-27';
  assert.equal(!!live[0].syntheticAnchor, retail);
  if (retail) {
    assert.equal(live[0].d,live[1].d);
    assert.equal(live[0].v,snapshot.live.inception_nav);
    assert.ok(live[1].v < live[0].v, 'opening-day loss remains observable');
  }
  // Zero deviation and a zero-length window stay finite or unavailable.
  const flat = Array.from({length: 17}, (_,i)=>({d:String(i),v:100}));
  const constant = m.computeWindowMetrics(flat);
  assert.equal(constant.vol,0);assert.equal(constant.sharpe,null);assert.equal(constant.sortino,null);
  assert.equal(m.computeWindowMetrics([]).ret,null);
  const varied = flat.map((p,i)=>({...p,v:100 + i + (i%2 ? 2 : -2)}));
  for (const n of [14,15,16]) {
    const result = m.computeWindowMetrics(varied.slice(0,n+1));
    for (const field of ['sharpe','sortino','vol']) {
      if (n<15) assert.equal(result[field],null); else assert.ok(Number.isFinite(result[field]));
    }
  }
  const q3 = m.getQuarterMetrics(snapshot,'2026-Q3');
  assert.equal(q3.start,snapshot.live.inception_date);
  assert.equal(q3.partial,true);
  assert.equal(q3.basis,'live');
  const changed = structuredClone(snapshot);
  // A huge simulation-end jump and weekend NAV cannot affect live quarter risk.
  changed.equity_curve.simulation.at(-1).v *= 100;
  changed.equity_curve.live.push({d:'2026-09-19',v:1});
  changed.equity_curve.live.reverse();
  assert.equal(JSON.stringify(m.getQuarterMetrics(changed,'2026-Q3')),JSON.stringify(q3));
  assert.equal(m.getQuarterMetrics(snapshot,'2025-Q4').basis,'backtest');
  // Incomplete months use daily endpoints for both sides, without stale SPY tails.
  changed.monthly_returns = changed.monthly_returns.filter(r=>r.month!=='2026-10');
  const missing = m.getQuarterMetrics(changed,'2026-Q4');
  assert.equal(missing.retBasis,'daily');assert.equal(missing.spy,null);
  const noSpy = structuredClone(snapshot);
  noSpy.monthly_returns.find(r=>r.month==='2026-10').spy = null;
  assert.equal(m.getQuarterMetrics(noSpy,'2026-Q4').spy,null);
  const q2 = m.getQuarterMetrics(snapshot,'2026-Q2');
  assert.equal(q2.start,'2026-03-31');assert.equal(q2.end,'2026-06-30');
  assert.equal(q2.basis,'simulation');assert.ok(Number.isFinite(q2.spy));
  // Rebased chart scales cannot change any live risk statistic.
  const scaled = structuredClone(snapshot);
  scaled.equity_curve.live.forEach(p=>p.v*=10);
  scaled.live.rebase_factor*=10;
  const scaledMetrics = m.computeWindowMetrics(m.getLiveSeries(scaled)), original = m.computeWindowMetrics(live);
  for(const field of ['ret','sharpe','sortino','vol','maxDD'])assert.ok(Math.abs(scaledMetrics[field]-original[field])<1e-10);
  assert.equal(JSON.stringify(snapshot),before,'pure helpers do not mutate snapshots');
}

(async () => {
  await verifyHedged();
  await verifyHedged(true);
  for (const account of Object.keys(files)) {
    await verify(account, false);
    await verify(account, true);
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
