r"""
V4 修复版回测运行器
用法（Windows PowerShell）：
  & 'D:\Projects\freqtrade\.venv\Scripts\python.exe' 'D:\Projects\quant\v4_clean\v4_backtest.py' --mode orig
  & 'D:\Projects\freqtrade\.venv\Scripts\python.exe' 'D:\Projects\quant\v4_clean\v4_backtest.py' --mode extended

--mode orig     : 原始 V4 数据（data\fvg_bt_hist + data\fvg_bt，2022-12-01 ~ 2026-12-12）
--mode extended : 技能缓存 1825d（2021-12-20 ~ 2026-12-19，四币种同一窗口，5 年）
输出：逐笔成交 v4_trades_<mode>.csv；控制台打印单品种、分年度、组合视图。
"""
from __future__ import annotations

import argparse
import os
import sys

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from v4_core import (V4Config, build_candidates, drop_unclosed, find_fvgs,
                     load_funding, simulate_symbol, to_cst_naive, validate_ohlcv)

SYMS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT"]
NAMES = {"BTCUSDT": "BTC", "ETHUSDT": "ETH", "SOLUSDT": "SOL", "BNBUSDT": "BNB"}
PROJECT = os.environ.get("FVG_PROJECT_DIR", r"D:\Projects\quant")
ORIG_HIST = os.path.join(PROJECT, "data", "fvg_bt_hist")
ORIG_CUR = os.path.join(PROJECT, "data", "fvg_bt")
SKILL_CACHE = os.environ.get("FVG_SKILL_CACHE", os.path.join(PROJECT, "data", "bt_cache"))
OUT_DIR = HERE


def _read_ohlcv(path: str, name: str) -> pd.DataFrame:
    df = pd.read_csv(path, parse_dates=["dt"]).set_index("dt")
    df = validate_ohlcv(df, name)
    return df[["open", "high", "low", "close"]].astype(float)


def _concat_priority(frames: list[pd.DataFrame]) -> pd.DataFrame:
    """按列表顺序合并，后面的数据源覆盖前面的重叠时间戳。"""
    out = pd.concat(frames)
    out = out[~out.index.duplicated(keep="last")].sort_index()
    return out


def load_orig(sym: str) -> tuple[pd.DataFrame, pd.DataFrame, tuple[np.ndarray, np.ndarray]]:
    parts4, parts15 = [], []
    for base in (ORIG_HIST, ORIG_CUR):
        parts4.append(_read_ohlcv(os.path.join(base, f"{sym}_4h.csv"), f"{sym} 4h {base}"))
        parts15.append(_read_ohlcv(os.path.join(base, f"{sym}_15m.csv"), f"{sym} 15m {base}"))
    d4 = _concat_priority(parts4)
    d15 = _concat_priority(parts15)
    fp = os.path.join(SKILL_CACHE, f"{sym}_funding_1825d.csv")
    if not os.path.exists(fp):
        raise FileNotFoundError(f"缺资金费文件: {fp}")
    fund = load_funding(fp)
    return d4, d15, fund


def load_extended(sym: str) -> tuple[pd.DataFrame, pd.DataFrame, tuple[np.ndarray, np.ndarray]]:
    p15 = os.path.join(SKILL_CACHE, f"{sym}_15m_1825d.csv")
    p4a = os.path.join(SKILL_CACHE, f"{sym}_4h_1825d_w405.csv")
    p4b = os.path.join(SKILL_CACHE, f"{sym}_4h_1825d.csv")
    p4 = p4b if os.path.exists(p4b) else p4a
    d4 = _read_ohlcv(p4, f"{sym} 4h {p4}")
    d15 = _read_ohlcv(p15, f"{sym} 15m {p15}")
    fp = os.path.join(SKILL_CACHE, f"{sym}_funding_1825d.csv")
    if not os.path.exists(fp):
        raise FileNotFoundError(f"缺资金费文件: {fp}")
    fund = load_funding(fp)
    return d4, d15, fund


def sanitize_window(d4: pd.DataFrame, d15: pd.DataFrame, fund, start: str | None, end: str | None,
                    as_of: pd.Timestamp):
    d4 = drop_unclosed(d4, pd.Timedelta(hours=4), as_of)
    d15 = drop_unclosed(d15, pd.Timedelta(minutes=15), as_of)
    if start:
        st = pd.Timestamp(start)
        d4 = d4[d4.index >= st]
        d15 = d15[d15.index >= st]
    if end:
        en = pd.Timestamp(end)
        d4 = d4[d4.index <= en]
        d15 = d15[d15.index <= en]
    return d4, d15, fund


def check_continuity(d15: pd.DataFrame, name: str) -> dict:
    dif = d15.index.to_series().diff().dropna()
    step = pd.Timedelta(minutes=15)
    gaps = dif[dif > step]
    return dict(rows=len(d15), start=d15.index[0], end=d15.index[-1],
                missing_gaps=int(len(gaps)), max_gap=gaps.max() if len(gaps) else pd.Timedelta(0))


def combined_summary(all_trades: dict[str, pd.DataFrame], cfg: V4Config,
                     start_eq_each: float = 250.0) -> tuple[pd.DataFrame, dict]:
    """
    组合口径：4 品种各 250U 独立滚动，允许同一时间不同品种各自持仓。
    依据单品种 1000U 的收益率等比折算到 250U（仓位是权益的线性函数）。
    """
    scale = start_eq_each / cfg.capital
    # 汇总所有平仓事件（按平仓时间排序），按等比折算后的 PnL
    rows = []
    for sym, t in all_trades.items():
        if not len(t):
            continue
        for r in t.itertuples():
            rows.append(dict(exit_time=r.exit_time, entry_time=r.entry_time, symbol=sym,
                             year=r.year, pnl=float(r.pnl) * scale))
    ev = pd.DataFrame(rows).sort_values(["exit_time", "symbol"]).reset_index(drop=True)
    if not len(ev):
        return pd.DataFrame(), dict(final=0.0, ret_pct=0.0, dd_real_pct=0.0, trades=0)
    seq = ev["pnl"].cumsum()
    eq = (start_eq_each * len(all_trades)) + seq
    peak = eq.cummax()
    dd = ((eq - peak) / peak).min() * 100
    # 分年度组合收益（按各品种年末权益合计）
    # 单品种折算后独立权益路径
    yearly = []
    for y in sorted(ev["year"].unique()):
        # 组合全部起始 1000U，按各年组合盈亏/年初合计权益
        py = ev[ev["year"] == y]["pnl"].sum()
        before = 1000.0 + ev[ev["year"] < y]["pnl"].sum()
        yearly.append(dict(year=int(y), pnl=float(py), start_eq=float(before),
                           ret_pct=float(py / before * 100) if before > 0 else 0.0,
                           trades=int((ev["year"] == y).sum())))
    ydf = pd.DataFrame(yearly)
    final = float(1000.0 + ev["pnl"].sum())
    stat = dict(final=final, ret_pct=(final / 1000.0 - 1) * 100, dd_real_pct=float(dd),
                trades=len(ev), yearly=ydf)
    return ev, stat


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["orig", "extended"], default="orig")
    ap.add_argument("--start", default=None)
    ap.add_argument("--end", default=None)
    ap.add_argument("--symbols", default="")
    ap.add_argument("--capital", type=float, default=1000.0)
    ap.add_argument("--max-age", type=int, default=90)
    ap.add_argument("--no-max-age", action="store_true")
    ap.add_argument("--out", default="")
    args = ap.parse_args()

    cfg = V4Config(capital=args.capital, max_age_4h=10**9 if args.no_max_age else args.max_age)
    syms = [s.strip().upper() for s in args.symbols.split(",") if s.strip()] if args.symbols else SYMS
    as_of = pd.Timestamp.now("Asia/Shanghai").tz_localize(None)
    print(f"V4 修复版回测 | mode={args.mode} | 数据截至 now={as_of:%Y-%m-%d %H:%M} CST")
    print(f"参数: min_gap={cfg.min_gap_pct*100:.1f}% near={cfg.near_far_pct*100:.1f}% "
          f"K={cfg.k_consec} RR=1:{cfg.rr:g} risk={cfg.risk_pct*100:.0f}% max_lev={cfg.max_leverage}x "
          f"max_age={cfg.max_age_4h} | 资金费=CST对齐")
    print("=" * 126)

    all_trades = {}
    stats_list = []
    print("数据质量：")
    for sym in syms:
        d4, d15, fund = load_orig(sym) if args.mode == "orig" else load_extended(sym)
        d4, d15, fund = sanitize_window(d4, d15, fund, args.start, args.end, as_of)
        # 只取行情与资金费共同覆盖的窗口，避免“资金费缺数据静默当 0”或边界 fail
        fmin, fmax = pd.Timestamp(fund[0][0]), pd.Timestamp(fund[0][-1])
        lo = max(d4.index[0], d15.index[0], fmin)
        hi = min(d4.index[-1] + pd.Timedelta(hours=4), d15.index[-1] + pd.Timedelta(minutes=15), fmax)
        d4 = d4[(d4.index >= lo) & (d4.index + pd.Timedelta(hours=4) <= hi)]
        d15 = d15[(d15.index >= lo) & (d15.index + pd.Timedelta(minutes=15) <= hi)]
        if len(d4) < 100 or len(d15) < 1000:
            raise ValueError(f"{sym} 对齐后数据不足: 4h={len(d4)}, 15m={len(d15)}")
        cont = check_continuity(d15, sym)
        print(f"  {NAMES.get(sym,sym):<4} 4H {d4.index[0]:%Y-%m-%d}~{d4.index[-1]:%Y-%m-%d} ({len(d4)}) "
              f"15m {d15.index[0]:%Y-%m-%d}~{d15.index[-1]:%Y-%m-%d} ({len(d15)}, missing_gaps={cont['missing_gaps']}) "
              f"funding {fmin:%Y-%m-%d}~{fmax:%Y-%m-%d}")
        if cont["missing_gaps"] > 0:
            print(f"    [warn] {sym} 15m 有断档，最大 {cont['max_gap']}；回测按缺失 bar 直接跳过，不做插值。")

        trades, st = simulate_symbol(sym, d4, d15, fund, cfg,
                                     start_time=pd.Timestamp(args.start) if args.start else None)
        all_trades[sym] = trades
        stats_list.append(st)

    print("\n单品种独立 1000U 动态权益：")
    print(f"{'品种':<5}{'笔数':>5}{'胜率':>8}{'止盈':>5}{'止损':>5}{'超时':>5}{'均杠杆':>7}"
          f"{'期末U':>10}{'总收益':>10}{'已实现DD':>10}{'盯市DD':>10}{'弃重叠':>7}{'未成交':>7}")
    for st in stats_list:
        print(f"{NAMES.get(st['symbol'],st['symbol']):<5}{st['trades']:>5}{st['win_rate']:>7.1f}%"
              f"{st['tp']:>5}{st['sl']:>5}{st['timeout']:>5}{st['avg_lev']:>6.1f}x"
              f"{st['final_equity']:>10.1f}{st['return_pct']:>+9.2f}%{st['dd_real_pct']:>9.2f}%"
              f"{st['dd_mtm_pct']:>9.2f}%{st['skipped_overlap']:>7}{st['unfilled']:>7}")

    print("\n分年度单品种收益（%）：")
    years = [2022, 2023, 2024, 2025, 2026]
    print("年份   " + "".join(f"{NAMES.get(s,s):>12}" for s in syms))
    for y in years:
        line = f"{y}   "
        for sym in syms:
            t = all_trades[sym]
            sub = t[t["year"] == y] if len(t) else t
            if not len(t):
                line += f"{'—':>12}"; continue
            before = cfg.capital + (t[t["year"] < y]["pnl"].sum() if len(t[t["year"] < y]) else 0.0)
            ret = sub["pnl"].sum() / before * 100 if before > 0 else 0.0
            line += f"{ret:>+11.1f}%"
        print(line)

    ev, cst = combined_summary(all_trades, cfg)
    print("\n四品种等分组合（各 250U，合计 1000U，动态权益）：")
    if len(cst.get("yearly", [])):
        for r in cst["yearly"].itertuples():
            print(f"  {r.year}: {r.ret_pct:>+7.2f}%   权益 {r.start_eq:>8.1f} -> {r.start_eq+r.pnl:>8.1f}   笔数 {r.trades}")
    print(f"  合计: 1000U -> {cst['final']:.1f}U ({cst['ret_pct']:+.2f}%) | "
          f"已实现最大回撤 {cst['dd_real_pct']:.2f}% | 总成交 {cst['trades']} 笔")

    outp = args.out or os.path.join(OUT_DIR, f"v4_trades_{args.mode}.csv")
    if len(ev):
        frames = []
        for sym in syms:
            t = all_trades[sym]
            if len(t):
                t = t.copy(); t.insert(0, "Symbol", sym)
                frames.append(t)
        pd.concat(frames, ignore_index=True).to_csv(outp, index=False, encoding="utf-8-sig")
        print(f"\n逐笔明细已存: {outp}")
    else:
        print("\n[WARN] 没有成交记录")


if __name__ == "__main__":
    main()