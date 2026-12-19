# -*- coding: utf-8 -*-
"""V4 修复版核心逻辑的回归/因果测试。"""
import os, sys
import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from v4_core import (V4Config, build_candidates, find_fvgs, gap_expiry,
                     simulate_symbol, load_funding)
from v4_backtest import load_orig, sanitize_window, SYMS  # noqa


def test_gap_confirm_and_expiry():
    cfg = V4Config(min_gap_pct=0.02, max_age_4h=90)
    # 4H: 三根构成 bullish FVG (h[i-2] < l[i])，born = 第3根开盘 t=8h
    idx = pd.date_range("2026-01-01", periods=8, freq="4h", tz="Asia/Shanghai").tz_localize(None)
    df4 = pd.DataFrame({
        "open": [99, 99, 102, 103, 103, 95, 95, 95],
        "high": [100, 101, 104, 104, 104, 96, 96, 96],
        "low":  [98, 98, 102, 102, 102, 94, 94, 94],
        "close":[99, 100, 103, 103, 103, 95, 95, 95],
    }, index=idx)
    fvgs = [x for x in find_fvgs(df4, cfg.min_gap_pct) if x["i"] == 2]
    assert len(fvgs) == 1
    f = fvgs[0]
    assert f["kind"] == "bullish"
    assert f["born"] == idx[2]
    assert f["confirm"] == idx[2] + pd.Timedelta(hours=4)
    exp = gap_expiry(df4, f, cfg)
    # 第6根(index 5)收盘 95 < bottom(=100)，失效应为该4H收盘 idx[5]+4h
    assert exp == idx[5] + pd.Timedelta(hours=4), exp


def test_signal_not_before_fvg_confirm():
    cfg = V4Config()
    idx4 = pd.date_range("2026-01-01", periods=6, freq="4h", tz="Asia/Shanghai").tz_localize(None)
    # 第3根（born=idx4[2], 08:00）完成后的缺口：h[0]=100 < l[2]=102
    df4 = pd.DataFrame({
        "open": [99, 99, 102, 103, 103, 103],
        "high": [100, 101, 104, 105, 105, 105],
        "low":  [98, 98, 102, 102, 102, 102],
        "close":[99, 100, 103, 104, 104, 104],
    }, index=idx4)
    # 15m 从 born 开始：确认前一路涨、确认后也涨；构造最近 32 根到过 bottom*1.02
    idx15 = pd.date_range(idx4[2], periods=80, freq="15min")
    # 先在 09:00 附近把 low 打到 102（缺口底部 100 * 1.02 = 102），之后连续 4 根收高
    c = np.linspace(103, 106, 80)
    l = c - 0.5
    h = c + 0.5
    l[0] = 101.9; h[0] = 103.5; c[0] = 103.0
    # 从 09:00(第5根)开始连续上涨，满足 K=4 与近端条件
    for k in range(4, 70):
        c[k] = 103 + 0.05 * (k - 4)
        l[k] = c[k] - 0.2; h[k] = c[k] + 0.2
    df15 = pd.DataFrame({"open": c, "high": h, "low": l, "close": c}, index=idx15)
    conf = idx4[2] + pd.Timedelta(hours=4)
    exp = conf + pd.Timedelta(hours=20)
    cands = build_candidates("TEST", df4, df15, cfg)
    # 注意：df4只有6根，第4根会破坏缺口；取expire前行
    for cand in cands:
        sig_close = df15.index[cand.signal_idx] + pd.Timedelta(minutes=15)
        assert sig_close >= conf, (sig_close, conf)


def test_real_data_causality_and_serial():
    cfg = V4Config()
    d4, d15, fund = load_orig("BTCUSDT")
    as_of = pd.Timestamp.now("Asia/Shanghai").tz_localize(None)
    d4, d15, fund = sanitize_window(d4, d15, fund, None, None, as_of)
    # 取一段数据加速
    lo = pd.Timestamp("2024-01-01")
    hi = pd.Timestamp("2025-03-01")
    d4 = d4[(d4.index >= lo) & (d4.index <= hi)]
    d15 = d15[(d15.index >= lo) & (d15.index <= hi)]

    full = build_candidates("BTCUSDT", d4, d15, cfg)
    assert len(full) > 0, "测试窗口内应至少有候选信号"
    step = pd.Timedelta(minutes=15)
    # 1) 所有候选：信号收盘 >= 确认时刻，且 < 失效
    for c in full:
        sig_close = d15.index[c.signal_idx] + step
        assert sig_close >= c.confirm
        assert sig_close < c.expire

    # 2) 因果检查：截断到各 checkpoint 后，候选集合应恰好等于全量里信号已发生的那些
    for cut in pd.date_range("2024-03-01", "2025-02-01", freq="45D"):
        cut = pd.Timestamp(cut.to_datetime64())
        d4t = d4[d4.index + pd.Timedelta(hours=4) <= cut]
        d15t = d15[d15.index + step <= cut]
        got = build_candidates("BTCUSDT", d4t, d15t, cfg)
        got_keys = [(c.signal_idx, c.gap_index, c.kind, round(c.limit_price, 8), round(c.stop_price, 8)) for c in got]
        exp = [c for c in full if d15.index[c.signal_idx] + step <= cut]
        exp_keys = [(c.signal_idx, c.gap_index, c.kind, round(c.limit_price, 8), round(c.stop_price, 8)) for c in exp]
        assert got_keys == exp_keys, (cut, len(got_keys), len(exp_keys), set(got_keys) ^ set(exp_keys))
        # 截断版本里也不允许早于确认
        for c in got:
            assert d15t.index[c.signal_idx] + step >= c.confirm

    # 3) 串行与成本检查
    trades, st = simulate_symbol("BTCUSDT", d4, d15, fund, cfg)
    assert len(trades) > 0
    for i in range(1, len(trades)):
        assert trades.loc[i, "entry_time"] >= trades.loc[i - 1, "exit_time"], "同品种交易重叠"
    for r in trades.itertuples():
        exit_notional = r.qty * r.exit_price
        if r.reason == "止盈":
            expect_cost = r.notional * cfg.fee_maker + exit_notional * cfg.fee_maker
        else:
            expect_cost = r.notional * cfg.fee_maker + exit_notional * (cfg.fee_taker + cfg.slip)
        assert abs(r.cost - expect_cost) < 1e-6, (r.reason, r.cost, expect_cost)
    print("real-data causality OK: full candidates =", len(full), "trades =", len(trades))


if __name__ == "__main__":
    test_gap_confirm_and_expiry()
    test_signal_not_before_fvg_confirm()
    test_real_data_causality_and_serial()
    print("ALL V4 CORE TESTS PASSED")