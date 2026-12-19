# -*- coding: utf-8 -*-
"""
V4 FVG 三级策略 · 可回测、可复用的纯函数核心
================================================
目标：把原始 V4（hist_bt_dyn.py）的策略规则原样固定下来，同时修掉
未来数据、数据边界、成交假设和资金曲线上的执行 Bug。

V4 原始口径（不改策略参数）：
  - 4 个标的：BTCUSDT, ETHUSDT, SOLUSDT, BNBUSDT（USDT 永续）
  - 4H FVG 最小缺口宽度：全局固定 2%（(top-bottom)/bottom >= 0.02）
  - 15m 连续 K=4 根同向收盘（每根收盘高于/低于前一根，即 4 次比较）
  - 价格回到缺口区后，最近 32 根 15m 内到过缺口远端 2% 以内
  - L3 第 4 根 15m 收盘确认；下一根开始挂限价：多=第4根 low，空=第4根 high；
    限价单等 32 根 15m，不成交作废
  - 止损：从 FVG 确认（右根 4H 收盘 born+4h）到 L3 第4根 15m 的区间极值影线
    外扩 0.2%（多=最低 low*(1-0.002)，空=最高 high*(1+0.002)）
  - 止盈：1:3（RR=3）
  - 单笔风险：当前权益 5%，杠杆 = round(5% / 止损距离)，限制 1~20x
  - 成本：入场 maker 0.02%，止盈 maker 0.02%，止损/超时 taker 0.05% + 滑点 0.02%
  - 每品种独立 1000U，动态权益

本文件修复的关键点（均不依赖未来数据）：
  1. FVG 右根 4H 收盘 born+4h 之后才开始扫描 15m，确认前 15m 不参与。
  2. 缺口失效 = 4H 收盘穿透远端，失效时点是该 4H 收盘时刻（open+4h），不是开盘。
  3. 最长跟踪 max_age_4h 根 4H（与实盘 max_age_bars 对齐）。
  4. 原代码 `any(... L[s:e])` 会把确认后的未来 15m 也算进前置判断；改为只用 j 及以前。
  5. K=4 连续收盘从 j-K+1 与 j-K 比较，边界 s<1 直接跳过，避免 C[-1] 负索引。
  6. 同品种同一时间最多一笔持仓：信号 bar j 早于上一笔平仓 bar 的跳过（不重用保证金）。
  7. 同一根 15m 成交后若同根触及止损，按止损优先且取 open/stop 更差价；同根不判止盈。
  8. 跳空穿越止损按开盘价成交；超时平仓按收盘价且按 taker+滑点收费。
  9. 资金费只用 (fill_time, exit_time] 区间，按 CST 与 K 线对齐，缺数据直接报错不静默当 0。
 10. 动态权益连续跨 2025/2026，不再在数据集边界把仓位重置回 1000U。
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Optional

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class V4Config:
    # 策略参数（V4 原口径）
    min_gap_pct: float = 0.02       # 4H FVG 最小宽度 2%
    near_far_pct: float = 0.02      # L2 价格到缺口远端 2% 以内
    k_consec: int = 4               # 15m 连续同向收盘 K=4
    max_wait_15m: int = 32          # L2 到 L3 最多等 32 根 15m
    wait_bars_15m: int = 32         # 限价单等待成交 32 根 15m
    max_hold_15m: int = 480         # 入场后最多持有 480 根 15m
    max_age_4h: int = 90            # 缺口最长跟踪 90 根 4H
    stop_buf: float = 0.002         # 止损影线外 0.2%
    rr: float = 3.0                 # 盈亏比 1:3
    risk_pct: float = 0.05          # 单笔风险 5% 权益
    max_leverage: int = 20          # 杠杆上限

    # 成本与资金（与 V4 原脚本一致，超时按真实 taker 修）
    fee_maker: float = 0.0002
    fee_taker: float = 0.0005
    slip: float = 0.0002
    capital: float = 1000.0

    # 时间周期（固定）
    fvg_hours: int = 4
    l3_minutes: int = 15


@dataclass
class Candidate:
    symbol: str
    gap_index: int
    kind: str                       # bullish / bearish
    born: pd.Timestamp              # 4H 右根开盘
    confirm: pd.Timestamp           # born + 4h（可开始扫描 15m 的时刻）
    expire: pd.Timestamp            # 缺口失效时刻（收盘穿透或最大跟踪）
    signal_idx: int                 # L3 第 4 根 15m 的 bar index（bar 开盘时间编号）
    zone_idx: int                   # L1 首次回到缺口区的 15m bar index
    near_idx: int                   # L2 最近一次进入远端 2% 的 15m bar index
    direction: int                  # +1 多 / -1 空
    limit_price: float
    stop_price: float
    tp_price: float
    risk_per_unit: float
    risk_dist: float
    width_pct: float


def to_cst_naive(values) -> pd.DatetimeIndex:
    """把时间统一转成 Asia/Shanghai 无时区墙钟，与 4H/15m CSV 的 dt 对齐。"""
    idx = pd.DatetimeIndex(pd.to_datetime(values))
    if idx.tz is not None:
        idx = idx.tz_convert("Asia/Shanghai").tz_localize(None)
    return idx


def _as_series(index: pd.DatetimeIndex, name: str) -> pd.Series:
    return pd.Series(index=index, data=np.arange(len(index)), name=name)


def validate_ohlcv(df: pd.DataFrame, name: str) -> pd.DataFrame:
    """严格校验行情；发现坏数据直接抛错，避免静默污染回测。"""
    need = {"open", "high", "low", "close"}
    if not need.issubset(df.columns):
        raise ValueError(f"{name} 缺列: {need - set(df.columns)}")
    out = df.copy()
    out.index = to_cst_naive(out.index)
    out = out.sort_index()
    if out.index.duplicated().any():
        raise ValueError(f"{name} 有重复时间戳 {int(out.index.duplicated().sum())} 条")
    if len(out) == 0:
        raise ValueError(f"{name} 为空")
    for c in ("open", "high", "low", "close"):
        out[c] = pd.to_numeric(out[c], errors="raise")
    bad = (
        ~np.isfinite(out[["open", "high", "low", "close"]].to_numpy()).all(axis=1)
        | (out[["open", "high", "low", "close"]] <= 0).any(axis=1)
        | (out["high"] < out[["open", "close"]].max(axis=1))
        | (out["low"] > out[["open", "close"]].min(axis=1))
        | (out["high"] < out["low"])
    )
    if bad.any():
        raise ValueError(f"{name} 有 {int(bad.sum())} 根非法 OHLC，首条 {out.index[bad][0]}")
    return out


def drop_unclosed(df: pd.DataFrame, tf: pd.Timedelta, as_of: pd.Timestamp) -> pd.DataFrame:
    """只保留在 as_of 时已经收盘的 K 线（bar 开盘 + 周期 <= as_of）。"""
    as_of = pd.Timestamp(as_of)
    if as_of.tz is not None:
        as_of = as_of.tz_convert("Asia/Shanghai").tz_localize(None)
    return df[df.index + tf <= as_of]


def find_fvgs(df4: pd.DataFrame, min_gap_pct: float) -> list[dict]:
    """与 V4 原始 find_fvgs 完全同口径（仅把 min_gap 参数化）。"""
    out: list[dict] = []
    h = df4["high"].to_numpy(dtype=float)
    l = df4["low"].to_numpy(dtype=float)
    for i in range(2, len(df4)):
        if l[i - 2] > h[i]:
            top, bot = float(l[i - 2]), float(h[i])
            if (top - bot) / bot >= min_gap_pct:
                out.append(dict(
                    i=i, kind="bearish", top=top, bottom=bot,
                    born=df4.index[i], confirm=df4.index[i] + pd.Timedelta(hours=4),
                    width=(top - bot) / bot * 100.0,
                ))
        elif h[i - 2] < l[i]:
            bot, top = float(h[i - 2]), float(l[i])
            if (top - bot) / bot >= min_gap_pct:
                out.append(dict(
                    i=i, kind="bullish", top=top, bottom=bot,
                    born=df4.index[i], confirm=df4.index[i] + pd.Timedelta(hours=4),
                    width=(top - bot) / bot * 100.0,
                ))
    return out


def gap_expiry(df4: pd.DataFrame, fvg: dict, cfg: V4Config) -> pd.Timestamp:
    """缺口失效时点（因果）：
    1) 右根之后首根 4H 收盘穿破远端 -> 那根 4H 的收盘时刻（open+4h）；
    2) born + 4h*(max_age_4h+1) 到达最大跟踪期限。
    """
    top, bot, kind = fvg["top"], fvg["bottom"], fvg["kind"]
    born = pd.Timestamp(fvg["born"])
    sub = df4.iloc[fvg["i"] + 1:]
    c = sub["close"].to_numpy(dtype=float)
    hit = (c < bot) if kind == "bullish" else (c > top)
    idx = np.flatnonzero(hit)
    if len(idx):
        expire = pd.Timestamp(sub.index[idx[0]]) + pd.Timedelta(hours=cfg.fvg_hours)
    else:
        expire = born + pd.Timedelta(days=36500)
    max_age = born + pd.Timedelta(hours=cfg.fvg_hours * (cfg.max_age_4h + 1))
    return min(expire, max_age)


def find_v4_signal(df15: pd.DataFrame, fvg: dict, expire: pd.Timestamp,
                   cfg: V4Config, symbol: str = "") -> Optional[Candidate]:
    """在确认后的 15m 上寻找 V4 的 L1/L2/L3 和入场/止损/止盈。只使用 j 及以前的数据。"""
    T = df15.index
    L = df15["low"].to_numpy(dtype=float)
    H = df15["high"].to_numpy(dtype=float)
    C = df15["close"].to_numpy(dtype=float)
    N = len(df15)
    top, bot, kind = fvg["top"], fvg["bottom"], fvg["kind"]
    sgn = 1 if kind == "bullish" else -1
    confirm = pd.Timestamp(fvg["confirm"])
    step = pd.Timedelta(minutes=cfg.l3_minutes)
    # 15m bar 的收盘时间要早于失效时刻；等于失效时刻的边界 bar 保守排除
    start = int(np.searchsorted(T.values, np.datetime64(confirm), side="left"))
    end = int(np.searchsorted(T.values, np.datetime64(expire), side="left"))
    # 若最后一根 15m 的收盘刚等于 expire，也排除
    while end > start and T[end - 1] + step >= expire:
        end -= 1
    if end - start <= cfg.k_consec:
        return None

    # L1：确认后首次回到缺口区（low<=top 且 high>=bottom）
    zone_rel = (L[start:end] <= top) & (H[start:end] >= bot)
    if not zone_rel.any():
        return None
    zone_idx = start + int(np.argmax(zone_rel))

    # 远端 2% 阈值（多=回踩到 bottom 上方 2% 内；空=反弹到 top 下方 2% 内）
    far_line = bot * (1.0 + cfg.near_far_pct) if sgn > 0 else top * (1.0 - cfg.near_far_pct)
    far_hit = (L <= far_line) if sgn > 0 else (H >= far_line)

    # L3：从确认后第 K 根开始找，要求 j-K+1 >= 1，避免 C[x-1] 取到负索引
    j0 = max(start + cfg.k_consec - 1, cfg.k_consec)
    for j in range(j0, end):
        # K=4：C[s]>C[s-1] ... C[j]>C[j-1]，共 K 次比较；s=j-K+1
        s = j - cfg.k_consec + 1
        if s < 1:
            continue
        if sgn > 0:
            if not all(C[x] > C[x - 1] for x in range(s, j + 1)):
                continue
        else:
            if not all(C[x] < C[x - 1] for x in range(s, j + 1)):
                continue
        # L2 必须在 L1 之后（zone_idx），且在最近 max_wait_15m 根内到过远端
        ws = max(zone_idx, j - cfg.max_wait_15m)
        seg = far_hit[ws:j + 1]
        if not seg.any():
            continue
        near_idx = ws + int(np.flatnonzero(seg)[-1])  # 最近一次达到远端条件的 bar

        # V4 止损：确认后→L3 第4根的区间极值影线外 0.2%
        wick = float(L[start:j + 1].min()) if sgn > 0 else float(H[start:j + 1].max())
        stop = wick * (1.0 - cfg.stop_buf) if sgn > 0 else wick * (1.0 + cfg.stop_buf)
        limit = float(L[j]) if sgn > 0 else float(H[j])
        if (limit - stop) * sgn <= 0:
            continue
        tp = limit + sgn * cfg.rr * abs(limit - stop)
        return Candidate(
            symbol=symbol, gap_index=int(fvg["i"]), kind=kind,
            born=pd.Timestamp(fvg["born"]), confirm=confirm, expire=pd.Timestamp(expire),
            signal_idx=int(j), zone_idx=int(zone_idx), near_idx=int(near_idx),
            direction=sgn, limit_price=limit, stop_price=stop, tp_price=tp,
            risk_per_unit=abs(limit - stop), risk_dist=abs(limit - stop) / limit,
            width_pct=float(fvg["width"]),
        )
    return None


def build_candidates(symbol: str, df4: pd.DataFrame, df15: pd.DataFrame,
                     cfg: V4Config) -> list[Candidate]:
    cands: list[Candidate] = []
    first15 = df15.index[0]
    for f in find_fvgs(df4, cfg.min_gap_pct):
        if f["confirm"] >= df15.index[-1]:
            continue
        expire = gap_expiry(df4, f, cfg)
        c = find_v4_signal(df15, f, expire, cfg, symbol=symbol)
        if c is None:
            continue
        # 基本因果断言：信号 bar 的收盘时间必须不早于确认时刻，且早于失效
        sig_close = df15.index[c.signal_idx] + pd.Timedelta(minutes=cfg.l3_minutes)
        assert sig_close >= c.confirm, (symbol, c)
        assert sig_close < c.expire, (symbol, c)
        cands.append(c)
    # 按信号发生时间排序（原代码按缺口出生顺序遍历，可能让晚出生但更早触发的缺口先执行）
    cands.sort(key=lambda x: (x.signal_idx, x.gap_index))
    return cands


def load_funding(path: str) -> tuple[np.ndarray, np.ndarray]:
    """加载资金费，返回 (CST naive 时间数组, rate 数组)，按时间升序。"""
    df = pd.read_csv(path, parse_dates=["dt"])
    if "fr" not in df.columns or "dt" not in df.columns:
        raise ValueError(f"{path} 缺少 dt/fr 列: {df.columns.tolist()}")
    dt = to_cst_naive(df["dt"]).values.astype("datetime64[ns]")
    fr = pd.to_numeric(df["fr"], errors="raise").to_numpy(dtype=float)
    order = np.argsort(dt)
    dt, fr = dt[order], fr[order]
    # 同一时间戳保留最后一条
    if len(dt) > 1:
        keep = np.concatenate([dt[1:] != dt[:-1], [True]])
        dt, fr = dt[keep], fr[keep]
    return dt, fr


def simulate_symbol(symbol: str, df4: pd.DataFrame, df15: pd.DataFrame,
                    funding: tuple[np.ndarray, np.ndarray], cfg: V4Config,
                    start_time: Optional[pd.Timestamp] = None) -> tuple[pd.DataFrame, dict]:
    """单品种独立账户模拟。严格串行：同一时间最多一笔持仓，不使用未来数据。"""
    cands = build_candidates(symbol, df4, df15, cfg)
    if start_time is not None:
        st = pd.Timestamp(start_time)
        cands = [c for c in cands if df15.index[c.signal_idx] >= st]
    T = df15.index
    O = df15["open"].to_numpy(dtype=float)
    H = df15["high"].to_numpy(dtype=float)
    L = df15["low"].to_numpy(dtype=float)
    C = df15["close"].to_numpy(dtype=float)
    N = len(df15)
    FT, FR = funding
    step = pd.Timedelta(minutes=cfg.l3_minutes)

    equity = float(cfg.capital)
    peak_real = equity
    max_dd_real = 0.0
    peak_mtm = equity
    max_dd_mtm = 0.0
    rows: list[dict] = []
    skipped_overlap = 0
    skipped_no_capital = 0
    unfilled = 0
    last_exit_idx: Optional[int] = None
    blown = False

    for c in cands:
        if equity <= 0:
            blown = True
            break
        j = c.signal_idx
        # 串行：上一个仓位在 j 之前（不含 j 收盘同时平仓）仍持有 -> 放弃本信号
        if last_exit_idx is not None and j < last_exit_idx:
            skipped_overlap += 1
            continue

        sgn = c.direction
        limit, stop, tp = c.limit_price, c.stop_price, c.tp_price
        fill = None
        fill_idx = None
        wait_end = min(N, j + 1 + cfg.wait_bars_15m)  # j+1 .. j+wait_bars_15m
        for m in range(j + 1, wait_end):
            if sgn > 0:
                if L[m] <= limit:
                    fill = min(limit, O[m]) if O[m] < limit else limit
                    fill_idx = m
                    break
            else:
                if H[m] >= limit:
                    fill = max(limit, O[m]) if O[m] > limit else limit
                    fill_idx = m
                    break
        if fill is None:
            unfilled += 1
            continue

        dist = abs(fill - stop) / fill
        if dist <= 0:
            unfilled += 1
            continue
        lev = max(1, min(int(round(cfg.risk_pct / dist)), cfg.max_leverage))
        notional = equity * lev
        qty = notional / fill
        tp_fill = fill + sgn * cfg.rr * abs(fill - stop)

        # ---- 出场：先从成交 bar 自身开始做保守判断 ----
        exit_idx = None
        exit_price = None
        reason = None
        # 成交同根：只处理止损（保守），止盈不认同一根
        if sgn > 0 and L[fill_idx] <= stop:
            exit_idx = fill_idx
            exit_price = min(stop, O[fill_idx])  # 开盘直接跳空穿 stop 时按更差开盘
            reason = "止损(同根)"
        elif sgn < 0 and H[fill_idx] >= stop:
            exit_idx = fill_idx
            exit_price = max(stop, O[fill_idx])
            reason = "止损(同根)"

        if exit_idx is None:
            # 持仓 bar 从 fill_idx+1 起最多 max_hold_15m 根
            last_idx = min(N - 1, fill_idx + cfg.max_hold_15m)
            for k in range(fill_idx + 1, last_idx + 1):
                if sgn > 0:
                    if O[k] <= stop:
                        exit_idx, exit_price, reason = k, float(O[k]), "止损(跳空)"
                        break
                    if L[k] <= stop:
                        exit_idx, exit_price, reason = k, stop, "止损"
                        break
                    if H[k] >= tp_fill:
                        exit_idx, exit_price, reason = k, tp_fill, "止盈"
                        break
                else:
                    if O[k] >= stop:
                        exit_idx, exit_price, reason = k, float(O[k]), "止损(跳空)"
                        break
                    if H[k] >= stop:
                        exit_idx, exit_price, reason = k, stop, "止损"
                        break
                    if L[k] <= tp_fill:
                        exit_idx, exit_price, reason = k, tp_fill, "止盈"
                        break
            if exit_idx is None:
                exit_idx = last_idx
                exit_price = float(C[exit_idx])
                reason = "超时"

        entry_ts = T[fill_idx]
        exit_ts = T[exit_idx] + step
        eq_before = equity

        # ---- 成本 ----
        entry_fee = notional * cfg.fee_maker
        exit_notional = qty * exit_price
        if reason == "止盈":
            exit_fee_rate = cfg.fee_maker
            slip = 0.0
        else:  # 止损(含同根/跳空) 或 超时：吃单 + 滑点
            exit_fee_rate = cfg.fee_taker
            slip = cfg.slip
        total_cost = entry_fee + exit_notional * (exit_fee_rate + slip)

        # ---- 资金费：(entry_ts, exit_ts]，不把入场之前的资金费算进来 ----
        funding_pnl = 0.0
        if len(FT):
            t0 = np.datetime64(entry_ts.to_datetime64())
            t1 = np.datetime64(exit_ts.to_datetime64())
            mask = (FT > t0) & (FT <= t1)
            if mask.any():
                funding_pnl = -sgn * float(FR[mask].sum()) * notional

        gross = sgn * (exit_price - fill) * qty
        pnl = gross - total_cost + funding_pnl
        equity_after = equity + pnl

        # ---- 逐笔盯市回撤（只在该笔持仓区间，使用 15m 收盘）----
        peak_mtm = max(peak_mtm, eq_before)
        for k in range(fill_idx, exit_idx + 1):
            if k == exit_idx:
                mtm = equity_after  # 最后一根按已实现权益（含双边成本/资金费）
            else:
                mark = fill if k == fill_idx else C[k]
                unreal = sgn * (mark - fill) * qty
                mtm = eq_before + unreal - entry_fee
            peak_mtm = max(peak_mtm, mtm)
            dd = (mtm - peak_mtm) / peak_mtm if peak_mtm > 0 else 0.0
            if dd < max_dd_mtm:
                max_dd_mtm = dd

        equity = equity_after
        peak_real = max(peak_real, equity)
        dd_now = (equity - peak_real) / peak_real if peak_real > 0 else 0.0
        max_dd_real = min(max_dd_real, dd_now)
        # 最终亏到负值时的回撤按 -100% 处理
        if equity <= 0:
            max_dd_real = min(max_dd_real, -1.0)
            max_dd_mtm = min(max_dd_mtm, -1.0)
            blown = True

        rows.append(dict(
            symbol=symbol, kind=c.kind, direction=sgn,
            gap_born=c.born, confirm=c.confirm, expire=c.expire,
            signal_time=T[j] + step, signal_idx=j,
            entry_time=entry_ts, exit_time=exit_ts,
            fill_idx=fill_idx, exit_idx=exit_idx,
            fill=float(fill), limit=float(limit), stop=float(stop), tp=float(tp_fill),
            exit_price=float(exit_price), reason=reason,
            lev=int(lev), notional=float(notional), qty=float(qty),
            gross=float(gross), cost=float(total_cost), funding=float(funding_pnl),
            pnl=float(pnl), equity=float(equity),
            R=float(sgn * (exit_price - fill) / abs(fill - stop)),
            width_pct=c.width_pct,
            equity_before=float(eq_before),
        ))
        last_exit_idx = exit_idx
        if equity <= 0:
            break

    trades = pd.DataFrame(rows)
    if len(trades):
        trades["year"] = pd.DatetimeIndex(trades["entry_time"]).year
    stats = dict(
        symbol=symbol, trades=len(trades), unfilled=unfilled,
        skipped_overlap=skipped_overlap,
        win_rate=float((trades["pnl"] > 0).mean() * 100) if len(trades) else 0.0,
        final_equity=float(equity),
        return_pct=float((equity / cfg.capital - 1) * 100),
        dd_real_pct=float(max_dd_real * 100),
        dd_mtm_pct=float(max_dd_mtm * 100),
        tp=int((trades["reason"] == "止盈").sum()) if len(trades) else 0,
        sl=int(trades["reason"].astype(str).str.startswith("止损").sum()) if len(trades) else 0,
        timeout=int((trades["reason"] == "超时").sum()) if len(trades) else 0,
        blown=blown,
        avg_lev=float(trades["lev"].mean()) if len(trades) else 0.0,
        avg_R=float(trades["R"].mean()) if len(trades) else 0.0,
    )
    return trades, stats


def yearly_table(trades: pd.DataFrame, capital: float = 1000.0) -> pd.DataFrame:
    """按入场年份汇总单品种账户（动态权益）。"""
    years = [2022, 2023, 2024, 2025, 2026]
    rows = []
    if not len(trades):
        return pd.DataFrame()
    start_eq = capital
    for y in years:
        sub = trades[trades["year"] == y]
        pnl = float(sub["pnl"].sum()) if len(sub) else 0.0
        end_eq = start_eq + pnl
        rows.append(dict(year=y, trades=len(sub), pnl=pnl,
                         ret_pct=pnl / start_eq * 100 if start_eq > 0 else 0.0,
                         start_eq=start_eq, end_eq=end_eq))
        start_eq = end_eq
    return pd.DataFrame(rows)