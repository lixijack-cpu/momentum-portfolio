'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {harness} = require('./test_dashboard_dom');

function verifyShortWeights(h, snapshot) {
  const rows = h.document.getElementById('hedged-holdings').querySelectorAll('tbody tr');
  for (const p of snapshot.holdings.positions.filter(p => p.side === 'SHORT')) {
    const row = rows.find(row => p.position_count ? row.querySelector('td').textContent.includes('30D EMBARGO') && row.querySelectorAll('td')[1].textContent === p.sector && row.querySelector('.short-badge') : row.querySelector('td').textContent === `${p.ticker} SHORT`);
    assert.ok(row, `${p.ticker} short holding is rendered`);
    assert.equal(row.querySelector('.short-badge').textContent, 'SHORT');
    const locked = /^LOCKED-SHORT-#[1-9][0-9]*$/.test(p.ticker);
    const weight = locked ? p.target_weight : p.weight;
    assert.equal(row.querySelectorAll('td')[2].textContent,
      (weight * 100).toFixed(2) + '%' + (locked ? ' target' : ''), p.ticker);
    assert.ok(p.value < 0);
    assert.match(row.querySelectorAll('td')[3].textContent, /^-\$\d/);
  }
}

(async () => {
  const snapshot = JSON.parse(fs.readFileSync(path.join(__dirname, 'institutional_hedged_snapshot.json')));
  const h = await harness('?account=hedged');
  assert.equal(h.run('CFG.label'), 'Hedged [Exp]');
  assert.equal(h.run('CFG.scale'), 1);
  assert.equal(h.run('CFG.base'), 10000);
  assert.equal(h.document.querySelectorAll('#account-tabs .tab').length, 4);
  assert.equal(h.document.getElementById('view-overview').hidden, true);
  assert.equal(h.document.getElementById('view-hedged').hidden, false);
  assert.equal(h.document.getElementById('view-tabs').hidden, false);
  assert.equal(h.document.getElementById('regime-banner').hidden, true);
  assert.equal(h.charts.length, 1, 'hedged has only its forward chart');
  const chart = h.charts[0];
  assert.equal(chart.data.datasets.map(d => d.label).join('|'), 'Hedged [Exp]|S&P 500');
  assert.equal(chart.data.labels.join('|'), snapshot.equity_curve.live.map(p => p.d).join('|'));
  assert.equal(chart.data.datasets[0].data.join('|'), snapshot.equity_curve.live.map(p => p.v).join('|'));
  assert.equal(chart.data.datasets[1].data.join('|'), snapshot.equity_curve.spy.map(p => p.v).join('|'));
  assert.equal(chart.data.datasets[0].data.length, snapshot.live.days_live);
  const signed = v => (v >= 0 ? '+' : '') + (100 * v).toFixed(2) + '%';
  const bps = v => (v >= 0 ? '+' : '') + Math.round(v * 10000) + ' bps';
  assert.equal(h.text('h-ret'), signed(snapshot.live.since_inception_return));
  assert.equal(h.text('h-spy'), signed(snapshot.live.benchmark_return));
  assert.equal(h.text('h-iwm'), signed(snapshot.live.benchmark_return_iwm));
  assert.equal(h.text('h-alpha'), bps(snapshot.live.excess_return));
  assert.ok(h.text('h-iwm-foot').includes(bps(snapshot.live.excess_return_iwm)));
  const window = snapshot.live.inception_date + ' to ' + snapshot.live.last_updated;
  assert.ok(h.text('h-spy-foot').includes(window));
  assert.ok(h.text('hedged-chart-sub').includes(window));
  assert.ok(h.text('h-daily').includes(signed(snapshot.live.daily_return)));
  assert.ok(h.text('h-daily-spy').includes(signed(snapshot.live.benchmark_daily_return)));
  assert.ok(h.text('h-daily-iwm').includes(signed(snapshot.live.benchmark_daily_return_iwm)));
  assert.ok(h.text('hedged-regime').includes(snapshot.regime.sleeve === 'DEFENSIVE_MACRO' ? 'Defensive Macro Sleeve' : snapshot.regime.sleeve));
  assert.ok(h.text('hedged-regime').includes(snapshot.regime.state.replaceAll('_', ' ').toUpperCase()));
  assert.ok(chart.options.plugins.zoom.zoom.wheel.enabled);
  h.run('setTheme(true); setTheme(false);');
  assert.equal(h.charts.length, 1, 'theme switches reuse the active chart');
  assert.equal(chart.destroyed, undefined);
  assert.ok(fs.statSync(path.join(__dirname, 'institutional_hedged_snapshot.json')).size < 15000);
  assert.ok(h.text('pill-sub').includes('Live (simulated)'));
  assert.ok(h.text('hedged-asof').includes(snapshot.as_of));
  const rendered = h.text('hedged-holdings');
  assert.match(rendered, /Long Equity Book.*Macro ETF Sleeve.*Short Overlay/);
  for (const p of snapshot.holdings.positions) {
    assert.ok(rendered.includes(p.position_count ? '30D EMBARGO' : p.ticker), p.ticker);
  }
  verifyShortWeights(h, snapshot);
  assert.doesNotMatch(rendered, /NaN|undefined|null/);
  // Locked shorts show target weights; disclosed shorts show marked weights.
  // Exercise both displays even when the published short sleeve is empty.
  const masked = structuredClone(snapshot);
  masked.holdings.positions = [
    {ticker: 'LOCKED-MACRO', position_count: 2, side: 'LONG', weight: .5, target_weight: .5},
    {ticker: 'BBB', side: 'SHORT', weight: -.125, target_weight: -.10},
    {ticker: 'LOCKED-SHORT-#1', side: 'SHORT', weight: -.125, target_weight: -.05},
  ].map(p => ({...p, sector: 'Energy', value: p.weight * masked.nav}));
  Object.assign(masked, {gross_exposure: .75, net_exposure: .25, cash_weight: .75,
    cash: .75 * masked.nav, sector_weights: {Energy: .25}});
  const maskedHarness = await harness('?account=hedged', {'institutional_hedged_snapshot.json': masked});
  assert.match(maskedHarness.text('hedged-holdings'), /DEFENSIVE MACRO SLEEVE.*2 positions/);
  verifyShortWeights(maskedHarness, masked);
  assert.doesNotMatch(maskedHarness.text('hedged-holdings'), /NaN|undefined|null/);
  assert.equal(maskedHarness.errors.length, 0);
  // Both the canonical account and its existing alias support journal deep links.
  const alias = await harness('?account=institutional_hedged&view=journal');
  assert.equal(alias.document.getElementById('view-hedged').hidden, true);
  assert.equal(alias.document.getElementById('view-journal').hidden, false);
  assert.equal(alias.document.getElementById('view-tabs').hidden, false);
  assert.ok(alias.text('history-title').includes('Hedged'));
  assert.ok(alias.text('history-book').includes('$10,000'));
  assert.ok(alias.text('history-note').includes('Completed exits and holdings past the 30-day embargo window are fully unmasked'));
  assert.ok(alias.document.getElementById('history-body').children.length > 0);
  for (const account of ['shadow', 'hedged', 'institutional', 'hedged', '']) {
    await h.run(`loadModelData(${JSON.stringify(account)})`);
    assert.equal(h.document.getElementById('view-hedged').hidden, account !== 'hedged');
    assert.equal(h.document.getElementById('view-overview').hidden, account === 'hedged');
    assert.equal(h.document.getElementById('view-tabs').hidden, false);
    assert.equal(h.document.getElementById('view-journal').hidden, true);
  }
  await h.run("setView('journal')");
  for (const account of ['hedged', 'institutional', 'shadow', '', 'hedged']) {
    await h.run(`loadModelData(${JSON.stringify(account)})`);
    assert.equal(h.document.getElementById('view-journal').hidden, false);
    assert.equal(h.document.getElementById('view-hedged').hidden, true);
    assert.equal(h.document.getElementById('view-overview').hidden, true);
    const rowCount = h.document.getElementById('history-body').children.length;
    assert.equal(rowCount > 0, account !== 'shadow', `${account} clears and reloads its rows`);
    assert.doesNotMatch(h.text('history-body'), /NaN|undefined|null/);
  }
  await h.run("setView('overview')");
  assert.equal(h.document.getElementById('view-hedged').hidden, false);
  assert.equal(h.document.getElementById('view-journal').hidden, true);

  // A late hedged response cannot replace a more recently selected book's rows.
  h.run(`const originalFetch = fetch; let finishHistory;
    delete HISTORY_CACHE.hedged;
    fetch = url => String(url).includes('hedged_holdings_history')
      ? new Promise(resolve => { finishHistory = () => originalFetch(url).then(resolve); })
      : originalFetch(url);
    globalThis.pendingHistory = loadHistory('hedged');`);
  await h.run("loadModelData('institutional')");
  await h.run("loadHistory('institutional')");
  const institutionalRows = h.text('history-body');
  await h.run('finishHistory(); pendingHistory');
  assert.equal(h.text('history-body'), institutionalRows);
  assert.ok(h.text('history-book').includes('Institutional'));
  h.run(`fetch = url => String(url).includes('institutional_hedged_snapshot')
      ? new Promise(resolve => { finishHistory = () => originalFetch(url).then(resolve); })
      : originalFetch(url);
    globalThis.pendingModel = loadModelData('hedged');`);
  await h.run("loadModelData('')");
  await h.run('finishHistory(); pendingModel');
  assert.equal(h.run('CFG.label'), 'Retail');
  assert.equal(h.document.getElementById('view-hedged').hidden, true);
  assert.equal(h.errors.length, 0);
  assert.equal(chart.destroyed, true, 'switching accounts destroys the old forward chart');
  assert.equal(h.errors.length, 0);
  console.log('PASS hedged: $10,000 scale, journal deep links, all-account view switching, stale-fetch guard, masked shorts');
})().catch(err => { console.error(err); process.exitCode = 1; });
