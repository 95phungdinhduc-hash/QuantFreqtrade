// Kiểm tra docs/js/indicators.js cho ra cùng kết quả với bản Python (fixture do tools/make_web_fixture.py tạo).
// Chạy: node --test tests/web
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import {
  addIndicators, adfPvalue, mackinnonP, planPosition, pickSignal, buildPlan, btcRegime, marketAllows,
  rsi, rollingAdf, corr, signalOf, regimeSignal, signalMarkers, MODERATE_GAP,
} from '../../docs/js/indicators.js';

const fx = JSON.parse(readFileSync(new URL('./fixture.json', import.meta.url)));

const close = (a, b, rel = 1e-6, abs = 1e-9, msg = '') => {
  if (a == null || b == null || !Number.isFinite(a) || !Number.isFinite(b)) {
    assert.equal(Number.isFinite(a ?? NaN), Number.isFinite(b ?? NaN), `${msg}: ${a} vs ${b}`);
    return;
  }
  assert.ok(Math.abs(a - b) <= abs + rel * Math.abs(b), `${msg}: ${a} vs ${b}`);
};

test('MacKinnon p-value khớp statsmodels', () => {
  for (const { t, p } of fx.mackinnon) close(mackinnonP(t), p, 1e-5, 1e-6, `t=${t}`);
});

test('ADF p-value khớp statsmodels.adfuller', () => {
  for (const { values, p } of fx.adf) close(adfPvalue(values), p, 1e-4, 1e-6, `n=${values.length}`);
});

for (const ds of fx.datasets) {
  test(`Chỉ báo khớp quant_core (${ds.kind})`, () => {
    const rows = addIndicators(ds.candles, { window: 50 });
    rows.forEach((r, i) => {
      const py = ds.rows[i];
      for (const k of ['mean', 'std', 'z', 'emaFast', 'emaSlow', 'gap', 'atr', 'rsi']) close(r[k], py[k], 1e-7, 1e-9, `${k}[${i}]`);
      close(r.adf, py.adf, 1e-4, 1e-6, `adf[${i}]`);
    });
  });

  test(`Tín hiệu nến cuối giống alert bot (${ds.kind})`, () => {
    const rows = addIndicators(ds.candles, { window: 50 });
    const r = rows.at(-1);
    const s = pickSignal(r);
    if (ds.signal == null) assert.equal(s, null);
    else {
      assert.ok(ds.signal.strategy.toUpperCase().includes(s.strategy.toUpperCase()));
      for (const k of ['isLong', 'strong', 'slMult', 'tpMult', 'useMean', 'leverage']) assert.equal(s[k], ds.signal[k], k);
    }
    const [buy, sell] = signalMarkers(rows);
    assert.deepEqual(buy, ds.markers.buy, `${ds.kind} markers.buy`);
    assert.deepEqual(sell, ds.markers.sell, `${ds.kind} markers.sell`);
  });
}

test('pickSignal giống alert_bot.pick_signal', () => {
  for (const { row, out } of fx.signals) {
    const s = pickSignal(row);
    if (out == null) { assert.equal(s, null, JSON.stringify(row)); continue; }
    assert.ok(out[0].toUpperCase().includes(s.strategy.toUpperCase()));
    assert.deepEqual([s.isLong, s.strong, s.slMult, s.tpMult, s.useMean, s.leverage], out.slice(1), JSON.stringify(row));
  }
});

test('planPosition giống risk.plan_position', () => {
  for (const { args, out } of fx.plans) {
    const p = planPosition({ capital: args.capital, riskPct: args.risk_pct, entry: args.entry, std: args.std,
                             mean: args.mean, isLong: args.is_long, slMult: args.sl_std_mult, tpMult: args.tp_std_mult,
                             minNotional: args.min_notional ?? 0, feePct: args.fee_pct ?? 0 });
    for (const k of Object.keys(out)) close(p[k], out[k], 1e-12, 1e-12, k);
  }
});

test('buildPlan: Spot không Short, khối lượng không vượt vốn, Futures bị ép Min Notional', () => {
  const r = { c: 100, std: 0.5, mean: 101 };
  const long = buildPlan(r, { isLong: true, slMult: 2, tpMult: 1.5, useMean: true, leverage: 5 },
                         { capital: 100, riskPct: 2, minNotional: 300, maxLeverage: 3 });
  assert.equal(long.spot.usd, 100);          // lý tưởng 200 > vốn 100 -> giới hạn bằng vốn
  assert.ok(long.spot.capped);
  assert.equal(long.leverage, 3);            // trần đòn bẩy người dùng
  assert.ok(long.forcedMin && long.fplan.positionUsd === 300);
  const short = buildPlan(r, { isLong: false, slMult: 2, tpMult: 1.5, useMean: true, leverage: 2 },
                          { capital: 100, riskPct: 2 });
  assert.equal(short.spot, null);
});

test('Bộ lọc thị trường: BTC dưới SMA200 chỉ cho Short', () => {
  const days = Array.from({ length: 220 }, (_, i) => ({ t: i * 864e5, c: 100 + (i < 200 ? i : 400 - i * 1.5) }));
  const reg = btcRegime(days);
  assert.equal(reg.up, false);
  assert.equal(marketAllows(true, reg), false);
  assert.equal(marketAllows(false, reg), true);
  assert.equal(marketAllows(true, null), true);
  assert.equal(btcRegime(days.slice(0, 150)), null);
});

test('rsi: giá phẳng = 50, chỉ tăng = 100', () => {
  const flat = rsi(Array(30).fill(100));
  assert.equal(flat.at(-1), 50);
  const up = rsi(Array.from({ length: 30 }, (_, i) => i + 1));
  assert.equal(up.at(-1), 100);
});

test('planPosition: kiểm tra đầu vào lỗi, chặn SL/TP 1% và feePct', () => {
  for (const bad of [
    { capital: 1000, riskPct: 1.5, entry: 0, std: 2, minNotional: 21 },
    { capital: -10, riskPct: 1.5, entry: 100, std: 2, minNotional: 21 },
    { capital: 1000, riskPct: 1.5, entry: 100, std: 0, minNotional: 21 },
    { capital: 1000, riskPct: 1.5, entry: 100, std: NaN, minNotional: 21 },
    { capital: 1000, riskPct: 1.5, entry: 100, std: 2, slMult: 0, minNotional: 21 },
  ]) {
    const p = planPosition(bad);
    assert.equal(p.positionUsd, 0, JSON.stringify(bad));
    assert.equal(p.riskUsd, 0, JSON.stringify(bad));
    assert.equal(p.stopLoss, 0, JSON.stringify(bad));
    assert.equal(p.takeProfit, 0, JSON.stringify(bad));
  }
  const longClamp = planPosition({ capital: 1000, riskPct: 1, entry: 100, std: 80, isLong: true, slMult: 2 });
  assert.equal(longClamp.stopLoss, 1);
  const shortClamp = planPosition({ capital: 1000, riskPct: 1, entry: 100, std: 80, isLong: false, tpMult: 2 });
  assert.equal(shortClamp.takeProfit, 1);
  const badMean = planPosition({ capital: 1000, riskPct: 1, entry: 100, std: 2, mean: -5, isLong: false, slMult: 1, tpMult: 1.5 });
  assert.equal(badMean.takeProfit, 97);
  const withFee = planPosition({ capital: 1000, riskPct: 1.5, entry: 100, std: 2, isLong: true, slMult: 1, tpMult: 1.5, feePct: 0.001 });
  close(withFee.positionUsd, 15 / 0.021, 1e-12, 1e-12, 'feePct positionUsd');
});

test('pickSignal: MODERATE_GAP = 1.0 và adf: null không ép thành đi ngang', () => {
  assert.equal(MODERATE_GAP, 1.0);
  assert.equal(pickSignal({ z: -2.7, gap: 0.3, adf: null }), null);
  const trend = pickSignal({ z: 0.5, gap: 1.1, adf: 0.5 });
  assert.ok(trend && trend.strategy === 'Trend Following' && trend.isLong === true);
});

test('btcRegime: trả về null khi close hoặc SMA không hợp lệ', () => {
  const zeros = Array.from({ length: 210 }, (_, i) => ({ t: i * 864e5, c: 0 }));
  assert.equal(btcRegime(zeros), null);
  const nanEnd = Array.from({ length: 210 }, (_, i) => ({ t: i * 864e5, c: i === 209 ? NaN : 50000 }));
  assert.equal(btcRegime(nanEnd), null);
});

test('corr: hỗ trợ n >= 2 và chặn phương sai bằng 0', () => {
  close(corr([1, 2], [2, 4]), 1.0, 1e-12, 1e-12, 'n=2 pos');
  close(corr([1, 2], [4, 2]), -1.0, 1e-12, 1e-12, 'n=2 neg');
  assert.ok(Number.isNaN(corr([1], [2])));
  assert.ok(Number.isNaN(corr([5, 5, 5], [1, 2, 3])));
});

test('ols: ma trận suy biến trả về null thay vì Infinity/NaN', async () => {
  const mod = await import('../../docs/js/indicators.js');
  assert.equal(typeof mod.ols, 'function');
  assert.equal(mod.ols([[1, 2], [2, 4], [3, 6]], [1, 2, 3]), null);
});

test('rollingAdf: cửa sổ hằng số không dùng lại giá trị cũ và trả NaN', () => {
  const n = 260;
  const times = Array.from({ length: n }, (_, i) => 1700000000000 + i * 3600e3);
  const closeArr = Array.from({ length: n }, (_, i) => i < 40 ? 100 + Math.sin(i) : 100);
  const out = rollingAdf(closeArr, times, 200, 12);
  assert.ok(Number.isNaN(out.at(-1)));
});

test('signalOf / regimeSignal / signalMarkers: khớp dashboard.app và an toàn với null/NaN', () => {
  for (const { row, signalOf: expSo, regimeSignal: expRs } of fx.dashboard_signals) {
    const so = signalOf(row);
    assert.equal(so.kind, expSo.kind, JSON.stringify(row));
    assert.equal(so.label, expSo.label, JSON.stringify(row));
    assert.equal(so.act, expSo.act, JSON.stringify(row));
    if ('isLong' in expSo) assert.equal(so.isLong, expSo.isLong, JSON.stringify(row));
    assert.equal(regimeSignal(row), expRs, JSON.stringify(row));
  }
  const [, sell] = signalMarkers([{ z: 2.5, adf: null }, { z: 2.1, adf: null }]);
  assert.deepEqual(sell, []);
  const sig = signalOf({ z: 0, adf: NaN, gap: null });
  assert.equal(sig.kind, 'wait');
  assert.match(regimeSignal({ z: 0, adf: NaN, gap: 1.2 }), /TĂNG/);
});

test('corr / rsi / rollingAdf edge fixtures khớp Python', () => {
  for (const { a, b, expected } of fx.corr) close(corr(a, b), expected, 1e-12, 1e-12, JSON.stringify({ a, b }));
  for (const { close: arr, expected } of fx.rsi_edge) {
    const got = rsi(arr);
    got.forEach((v, i) => close(v, expected[i], 1e-12, 1e-12, `rsi[${i}]`));
  }
  const radf = rollingAdf(fx.rolling_adf_edge.close, fx.rolling_adf_edge.times, 200, 12);
  radf.forEach((v, i) => close(v, fx.rolling_adf_edge.expected[i], 1e-4, 1e-6, `radf[${i}]`));
});
