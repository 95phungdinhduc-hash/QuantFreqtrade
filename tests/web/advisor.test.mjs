// Kiểm tra docs/js/advisor.js (tab 🧭 Tư vấn) + kurtosis/VaR cho ra cùng kết quả với quant_core (Python).
// Fixture do tools/make_web_fixture.py tạo. Chạy: node --test tests/web
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { enrich, assess, allocate, mood, regimeOf, PROFILES } from '../../docs/js/advisor.js';
import { kurtosis, valueAtRisk, pctChange } from '../../docs/js/indicators.js';
import * as API from '../../docs/js/api.js';

const fx = JSON.parse(readFileSync(new URL('./fixture.json', import.meta.url)));
const close = (a, b, rel = 1e-6, abs = 1e-9, msg = '') => {
  if (a == null || b == null || !Number.isFinite(a) || !Number.isFinite(b)) {
    assert.equal(Number.isFinite(a ?? NaN), Number.isFinite(b ?? NaN), `${msg}: ${a} vs ${b}`);
    return;
  }
  assert.ok(Math.abs(a - b) <= abs + rel * Math.abs(b), `${msg}: ${a} vs ${b}`);
};

let candles;
const items = [];
for (const c of fx.advisor) {
  if (c.candles) candles = c.candles;
  const cs = candles;
  test(`Tư vấn khớp advisor.assess (${c.kind}, ${c.profile})`, () => {
    const rows = enrich(cs, 50);
    rows.slice(-60).forEach((r, i) => {
      for (const k of ['emaSlow4h', 'roc7d', 'volAnn', 'volPct', 'dcHigh', 'ema200']) close(r[k], c.tail[i][k], 1e-7, 1e-9, `${k}[-${60 - i}]`);
    });
    const a = assess(`${c.kind.toUpperCase()}/USDT`, rows, { newsScore: c.news, capital: 1000, riskPct: PROFILES[c.profile].risk_pct, allowFutures: c.futures });
    if (c.profile === 'can_bang') items.push(a);
    const o = c.out;
    assert.equal(a.regime, o.regime); assert.equal(a.stance, o.stance); assert.equal(a.kind, o.kind); assert.equal(a.playbook, o.playbook);
    close(a.score, o.score, 1e-6, 1e-6, 'score');
    for (const k of Object.keys(o.factors)) close(a.factors[k], o.factors[k], 1e-6, 1e-9, `factor ${k}`);
    assert.equal(a.zone, o.zone);
    assert.deepEqual(a.reasons, o.reasons);
    if (o.plan == null) assert.equal(a.plan, null);
    else for (const k of ['stopLoss', 'takeProfit', 'positionUsd', 'riskUsd']) close(a.plan[k], o.plan[k], 1e-9, 1e-9, k);
    close(kurtosis(rows.map(r => r.logRet)), c.kurtosis, 1e-9, 1e-9, 'kurtosis');
    const [v, cv] = valueAtRisk(pctChange(rows.map(r => r.c)));
    close(v, c.var[0], 1e-9, 1e-12, 'VaR'); close(cv, c.var[1], 1e-9, 1e-12, 'CVaR');
  });
}

test('Phân bổ vốn + nhiệt kế khớp advisor.allocate / mood', () => {
  const alloc = allocate(items, 'mao_hiem', 1000);
  assert.equal(alloc.length, fx.allocate.length);
  alloc.forEach((r, i) => { assert.equal(r.asset, fx.allocate[i].asset); close(r.weight, fx.allocate[i].weight, 1e-9, 1e-12, 'weight'); });
  assert.deepEqual(mood(items.map(a => a.score)), fx.mood);

  const edgeItems = [
    { pair: 'A/USDT', score: 80, regime: 'up', stance: 'Mua', metrics: { volAnn: 10 } },
    { pair: 'B/USDT', score: 40, regime: 'up', stance: 'Mua', metrics: { volAnn: 20 } },
    { pair: 'C/USDT', score: 20, regime: 'up', stance: 'Mua', metrics: { volAnn: NaN } },
  ];
  const allocEdge = allocate(edgeItems, 'mao_hiem', 1000);
  assert.equal(allocEdge.length, fx.allocate_edge.length);
  allocEdge.forEach((r, i) => {
    assert.equal(r.asset, fx.allocate_edge[i].asset);
    close(r.weight, fx.allocate_edge[i].weight, 1e-9, 1e-12, `edge weight ${i}`);
  });
});

import { scoreText, newsSentiment } from '../../docs/js/api.js';
test('Chấm điểm tin tức khớp market_context.score_text', () => {
  for (const { text, score } of fx.news_scores) assert.equal(scoreText(text), score, text);
  assert.equal(newsSentiment([{ score: 3 }, { score: -1 }, { score: 0 }, { score: -2 }]), -1);
});

test('regimeOf: trả về unclear khi emaSlow4h/gap/c là NaN hoặc c === emaSlow4h', () => {
  assert.deepEqual(regimeOf({ adf: NaN, emaSlow4h: NaN, c: 100, gap: -2.0 }), ['unclear', 'Chưa rõ xu hướng']);
  assert.deepEqual(regimeOf({ adf: 0.5, emaSlow4h: 100, c: 100, gap: -2.0 }), ['unclear', 'Chưa rõ xu hướng']);
});

test('assess: kiểm tra đầu vào rỗng/giá<=0, Spot overbought kind=wait, NaN format, atr<=0', () => {
  assert.throws(() => assess('BTC/USDT', []));
  const baseRow = {
    t: 1700000000000, o: 100, h: 102, l: 98, c: 100, v: 10,
    mean: 95, std: 2, z: 2.5, emaFast: 99, emaSlow: 98, gap: NaN,
    atr: NaN, rsi: 65, adf: 0.05, dcHigh: 99, dcLow: 90, ema200: 95,
    emaSlow4h: NaN, roc7d: 1, volAnn: 40, volPct: 0.5, logRet: 0.01,
  };
  assert.throws(() => assess('BTC/USDT', [baseRow], { price: 0 }));

  const spotOB = assess('BTC/USDT', [baseRow], { allowFutures: false });
  assert.equal(spotOB.kind, 'wait');
  assert.equal(spotOB.plan, null);

  const unclear = assess('BTC/USDT', [{ ...baseRow, adf: NaN, gap: NaN }]);
  assert.equal(unclear.regime, 'unclear');
  assert.ok(unclear.reasons.some(r => r.includes('—') && !r.includes('NaN')));

  const breakoutNoAtr = assess('BTC/USDT', [{ ...baseRow, adf: 0.5, gap: 1.5, emaSlow4h: 95, dcHigh: 99, atr: NaN }]);
  assert.equal(breakoutNoAtr.playbook, 'breakout');
  assert.equal(breakoutNoAtr.plan, null);
});

test('allocate: xử lý volAnn=NaN (fallback 100) và phân bổ lặp water-filling tới invest', () => {
  const items = [
    { pair: 'A/USDT', score: 80, regime: 'up', stance: 'Mua', metrics: { volAnn: 10 } },
    { pair: 'B/USDT', score: 40, regime: 'up', stance: 'Mua', metrics: { volAnn: 20 } },
    { pair: 'C/USDT', score: 20, regime: 'up', stance: 'Mua', metrics: { volAnn: NaN } },
  ];
  const res = allocate(items, 'mao_hiem', 1000);
  const byAsset = Object.fromEntries(res.map(r => [r.asset, r.weight]));
  // avg score = 140/3 ≈ 46.67 -> conviction = 140/150; invest = 0.9 * (140/150) = 0.84
  // max_weight = 0.40: A=0.40, remaining=0.44 -> B capped at 0.40, C gets 0.04, cash=0.16
  close(byAsset['A/USDT'], 0.40, 1e-9, 1e-12, 'A');
  close(byAsset['B/USDT'], 0.40, 1e-9, 1e-12, 'B');
  close(byAsset['C/USDT'], 0.04, 1e-9, 1e-12, 'C');
  close(byAsset['USDT (tiền mặt)'], 0.16, 1e-9, 1e-12, 'cash');
});

test('api.js: parsePubDate / liveNews không lỗi RangeError và safeHttpUrl chỉ cho http/https', async () => {
  assert.equal(typeof API.parsePubDate, 'function');
  assert.equal(typeof API.safeHttpUrl, 'function');
  assert.equal(API.parsePubDate('2026-12-02 10:00:00'), '2026-12-02T10:00:00.000Z');
  assert.equal(API.parsePubDate('Wed, 02 Dec 2026 10:00:00 +0000'), '2026-12-02T10:00:00.000Z');
  assert.equal(API.parsePubDate('2026-12-02T10:00:00Z'), '2026-12-02T10:00:00.000Z');
  assert.equal(API.parsePubDate('not-a-date'), '');

  assert.equal(API.safeHttpUrl('https://coindesk.com/news'), 'https://coindesk.com/news');
  assert.equal(API.safeHttpUrl('http://localhost:8502/'), 'http://localhost:8502/');
  assert.equal(API.safeHttpUrl('javascript:alert(1)'), '');
  assert.equal(API.safeHttpUrl('data:text/html,<script>'), '');
  assert.equal(API.safeHttpUrl(''), '');

  const origFetch = globalThis.fetch;
  globalThis.fetch = async () => ({
    ok: true,
    json: async () => ({
      status: 'ok',
      items: [
        { title: 'Bitcoin rally', link: 'https://example.com/1', pubDate: 'Wed, 02 Dec 2026 10:00:00 +0000', description: '' },
        { title: 'Bad date', link: 'javascript:alert(1)', pubDate: 'invalid-date', description: '' },
      ],
    }),
  });
  try {
    const items = await API.liveNews(2);
    assert.ok(items.length >= 2);
    assert.equal(items[0].published, '2026-12-02T10:00:00.000Z');
    assert.equal(items[1].published, '');
  } finally {
    globalThis.fetch = origFetch;
  }
});

test('app.js: không crash khi import ở Node, xử lý null metrics, lọc link XSS và howTo dùng buildPlan', async () => {
  const app = await import('../../docs/js/app.js');
  assert.equal(typeof app.backtestCard, 'function');
  assert.equal(typeof app.howTo, 'function');
  assert.equal(typeof app.renderNewsHtml, 'function');

  const cardHtml = app.backtestCard({
    backtest_summary: {
      start: '2026-01-01', end: '2026-06-01', market: null,
      rows: [{ name: 'QuantHybridStrategy', profit: null, dd: null, trades: 0 }],
    },
  });
  assert.ok(cardHtml.includes('—'));

  const howHtml = app.howTo(
    'BTC/USDT',
    { c: 100, std: 0, mean: 100, z: 0, gap: 1.2, adf: 0.5 },
    { mr: false, isLong: true },
    100,
    null,
    5,
    21,
  );
  // std=0 -> buildPlan returns 0 positionUsd without forcing minNotional=21
  assert.ok(howHtml.includes('$0.00') && !howHtml.includes('$21'));

  const howActive = app.howTo(
    'BTC/USDT',
    { c: 100, std: 2, mean: 100, z: 0, gap: 1.2, adf: 0.5 },
    { mr: false, isLong: true },
    100,
    null,
    5,
    21,
    { capital: 1000, riskPct: 1.5 },
  );
  assert.ok(howActive.includes('3x') && howActive.includes('96.00') && howActive.includes('106.00'));

  const btHtml = app.renderBacktestHtml({
    generated: '2026-12-02T10:00:00Z',
    walk_forward: {
      filter: {
        windows: [{ label: 'W1', market_pct: 1.0 }],
        strategies: { QuantHybridStrategy: [{ profit_pct: null }] },
        summary: { QuantHybridStrategy: { profitable: 0, n: 1, beat_market: 0, sum_profit_pct: null, worst_dd_pct: null } },
      },
    },
    backtest: {
      file: 'bt.zip', market: null,
      comparison: [{ key: 'Hybrid', trades: 0, profit_pct: null, profit_abs: null, wins: 0, losses: 0, dd_pct: null, hold: '—' }],
      strategies: [{ name: 'QuantHybridStrategy', n: 0, kelly: null, equity: [[1700000000000, 1000]], exits: [], last_trades: [] }],
    },
  });
  assert.ok(btHtml.includes('bt.zip') && btHtml.includes('—'));

  const newsHtml = app.renderNewsHtml({
    live: true, score: 1, at: Date.now(),
    items: [
      { source: 'Test', title: 'XSS', link: 'javascript:alert(1)', published: '', score: 0 },
      { source: 'Test', title: 'OK', link: 'https://coindesk.com/a', published: '', score: 1 },
    ],
  });
  assert.ok(!newsHtml.includes('javascript:alert(1)'));
  assert.ok(newsHtml.includes('https://coindesk.com/a'));
});
