# -*- coding: utf-8 -*-
"""FVG 三级信号 · 回测引擎（可移植版，v5.5 口径）
口径与实盘完全一致：
  4H FVG 宽度 >= 该品种近 365 天 4H FVG 宽度均值 + 加点（虚拟币永续 +1.0% / 股票类 SKHYNIX·SPCX +0.5%）（逐缺口时点计算）
  -> 缺口未被 4H 实体收盘穿透远端前有效（最长跟踪 90 根 4H）
  -> 15m 先回到缺口区、再到远端 2% 以内（L2）
  -> L2 之后 15m 连续 K=4 根同向收盘（L3，第 4 根收盘触发）
  -> 限价单挂第 4 根 15m 的低点（多）/高点（空），等回踩成交（32 根 15m 有效）
  -> 止损（--stop-mode l1l2，v5.5 默认）= L1 首次进缺口 → L2 首次贴远端 之间的极值影线（多=最低 low / 空=最高 high）外扩 0.2%；
     --stop-mode farwick 为 v5.4 旧口径（L1 → L3 第四根之间最贴近远端的影线）-> 止盈 RR（v5.5 默认 1:1.5，可用 --rr 2 / --rr 3 对比）
杠杆 = 5% ÷ 入场到止损距离（1~20 倍），动态权益（亏损后仓位自动缩小），maker 费率 + 滑点 + 币安资金费

用法：
  python backtest.py                       # 默认最近 365 天、默认 6 品种
  python backtest.py --days 730            # 两年
  python backtest.py --symbols BTCUSDT,ETHUSDT
  python backtest.py --k 3 --min-gap 0.02  # 换参数做敏感性（--min-gap 现在是 30天无样本时的回退值）
数据自动下载并缓存到 ./data/bt_cache/<SYMBOL>_<tf>.csv
"""
import sys, os, time, argparse
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fvg_l3 as M
import pandas as pd, numpy as np, requests

SYMS = ["BTCUSDT", "ETHUSDT", "XAUUSDT", "XAGUSDT", "SKHYNIXUSDT", "SPCXUSDT"]
NAMES = {"BTCUSDT": "BTC", "ETHUSDT": "ETH", "XAUUSDT": "黄金", "XAGUSDT": "白银",
         "SKHYNIXUSDT": "SK海力士", "SPCXUSDT": "SpaceX"}
DATA = os.path.join(HERE, "data", "bt_cache")
os.makedirs(DATA, exist_ok=True)

K, MIN_GAP, NEAR, RR = 4, 0.02, 0.02, 1.5
STOP_BUF, MAX_WAIT, WAIT_BARS, MAX_HOLD = 0.002, 32, 32, 480
AVG_DAYS, AVG_ADD_PCT, MAX_AGE_BARS = 365, 1.0, 90
STOCK_ADD_PCT = 0.5
STOCK_SYMS = {"SKHYNIXUSDT", "SPCXUSDT"}     # 股票类永续：+0.5%；其余（虚拟币等）：+1.0%
RISK, MAX_LEV = 0.05, 20
FEE, SLIP = 0.0005, 0.0002
CAP0 = 1000.0
DAYS = 365
# 止损模式：l1l2=v5.5 新规则（L1 首次进缺口 → L2 首次贴远端 之间的极值影线外扩）；
#          farwick=v5.4 旧规则（L1 → L3 第四根 之间最贴近远端的影线）
STOP_MODE = "l1l2"

_ap = argparse.ArgumentParser()
_ap.add_argument("--days", type=int, default=365)
_ap.add_argument("--symbols", default="")
_ap.add_argument("--k", type=int, default=K)
_ap.add_argument("--min-gap", type=float, default=MIN_GAP)
_ap.add_argument("--near", type=float, default=NEAR)
_ap.add_argument("--rr", type=float, default=RR)
_ap.add_argument("--risk", type=float, default=RISK)
_ap.add_argument("--max-lev", type=int, default=MAX_LEV)
_ap.add_argument("--capital", type=float, default=CAP0)
_ap.add_argument("--stop-mode", default=STOP_MODE, choices=["l1l2", "farwick"],
                help="l1l2=v5.5 L1→L2 极值影线；farwick=v5.4 L1→L3 影线")
if __name__ == "__main__":
    _a = _ap.parse_args()
    DAYS, K, MIN_GAP, NEAR, RR = _a.days, _a.k, _a.min_gap, _a.near, _a.rr
    RISK, MAX_LEV, CAP0 = _a.risk, _a.max_lev, _a.capital
    STOP_MODE = _a.stop_mode
    if _a.symbols:
        SYMS = [s.strip().upper() for s in _a.symbols.split(",") if s.strip()]
        for s in SYMS:
            NAMES.setdefault(s, s)

NOW = pd.Timestamp.now("UTC").tz_localize(None)
START = (NOW - pd.Timedelta(days=DAYS)).normalize()
START_MS = int(START.tz_localize("Asia/Shanghai").timestamp() * 1000)

COLS = ["open_time", "open", "high", "low", "close", "volume", "close_time", "qv", "n", "tb", "tq", "ig"]


def download(sym, interval):
    # 缓存文件名带窗口长度（如 BTCUSDT_15m_1825d.csv）：不同 --days 各有各的缓存，互不污染；
    # 首根可能是上市日、晚于 START（新币种没有 5 年数据），所以只要末根够新就复用
    path = os.path.join(DATA, f"{sym}_{interval}_{DAYS}d.csv")
    if os.path.exists(path):
        df = pd.read_csv(path, parse_dates=["dt"])
        if len(df) and df["dt"].iloc[-1] >= (NOW - pd.Timedelta(hours=8)):
            return df.set_index("dt").sort_index()
    start_ms = START_MS
    out, cur = [], start_ms
    for _ in range(200):
        try:
            r = requests.get("https://fapi.binance.com/fapi/v1/klines",
                             params=dict(symbol=sym, interval=interval, startTime=cur, limit=1500), timeout=20)
        except Exception:
            time.sleep(2); continue
        if r.status_code != 200:
            time.sleep(2); continue
        k = r.json()
        if not k:
            break
        out += k
        cur = k[-1][0] + 1
        if len(k) < 1500:
            break
        time.sleep(0.12)
    if not out:
        return None
    df = pd.DataFrame(out, columns=COLS)
    df["dt"] = pd.to_datetime(df["open_time"], unit="ms", utc=True).dt.tz_convert("Asia/Shanghai").dt.tz_localize(None)
    for c in ["open", "high", "low", "close", "volume"]:
        df[c] = df[c].astype(float)
    df = df[["dt", "open", "high", "low", "close", "volume"]].set_index("dt").sort_index()
    df = df[~df.index.duplicated(keep="first")]
    df.to_csv(path)
    return df


def download_funding(sym):
    out, cur = [], START_MS
    for _ in range(40):   # 5 年=5475 条，每页 1000 条，约 6 页；留足余量
        try:
            r = requests.get("https://fapi.binance.com/fapi/v1/fundingRate",
                             params=dict(symbol=sym, startTime=cur, limit=1000), timeout=20)
        except Exception:
            time.sleep(2); continue
        if r.status_code != 200:
            break
        k = r.json()
        if not k:
            break
        out += k
        cur = k[-1]["fundingTime"] + 1
        if len(k) < 1000:
            break
        time.sleep(0.12)
    if not out:
        return np.array([]), np.array([])
    ft = pd.to_datetime([x["fundingTime"] for x in out], unit="ms").values
    fr = np.array([float(x["fundingRate"]) for x in out])
    return ft, fr


def run_symbol(sym, cap0=CAP0):
    d4 = download(sym, "4h")
    d15 = download(sym, "15m")
    if d4 is None or d15 is None or len(d4) < 30 or len(d15) < 100:
        return None
    # 缓存里可能存着比本次窗口更长的数据（比如 5 年缓存跑 --days 365），统一裁到 START 之后
    d4 = d4[d4.index >= START]
    d15 = d15[d15.index >= START]
    if len(d4) < 30 or len(d15) < 100:
        return None
    FT, FR = download_funding(sym)

    def norm(x):
        return pd.Timestamp(x).tz_localize(None) if getattr(x, "tzinfo", None) else pd.Timestamp(x)

    O, H, L, C = d15["open"].values, d15["high"].values, d15["low"].values, d15["close"].values
    T, N = d15.index.values, len(d15)
    Tn = d15.index

    def find_signal(fvg, exp):
        top, bot, kind = fvg["top"], fvg["bottom"], fvg["kind"]
        start = np.searchsorted(T, np.datetime64(norm(fvg["born"])))
        end = np.searchsorted(T, np.datetime64(norm(exp)))
        if end <= start + K:
            return None
        # 先回到缺口区（L1），之后再轮到「贴近远端 2% 以内」（L2）
        touch = (L[start:end] <= top) & (H[start:end] >= bot)
        if not touch.any():
            return None
        zone_at = start + int(np.argmax(touch))
        near = ((L[start:end] <= bot * (1 + NEAR)) if kind == "bullish"
                else (H[start:end] >= top * (1 - NEAR)))
        hit_idx = np.flatnonzero(near) + start
        hit_idx = hit_idx[hit_idx >= zone_at]
        if len(hit_idx) == 0:
            return None
        h0 = int(hit_idx[0])   # 首次 L2（贴远端）那根 15m，用于 v5.5 的 L1→L2 止损窗口
        for j in range(max(start + K - 1, K), end):
            s = j - K + 1
            if kind == "bullish":
                if not all(C[x] > C[x - 1] for x in range(s, j + 1)):
                    continue
            else:
                if not all(C[x] < C[x - 1] for x in range(s, j + 1)):
                    continue
            # 三级必须在二级之后：四连第一根 >= 二级那根，且距二级不超过窗口
            if not np.any((hit_idx <= s) & (j - hit_idx <= MAX_WAIT)):
                continue
            return j, s, zone_at, h0
        return None

    # 每个缺口的最小宽度 = 出生时往前 AVG_DAYS（365 天）的 4H FVG 宽度均值 + 加点（虚拟币 1.0 / 股票类 0.5）
    add_pct = STOCK_ADD_PCT if sym in STOCK_SYMS else AVG_ADD_PCT
    raw = M.find_fvgs(d4, 0.0)
    born_arr = pd.DatetimeIndex([norm(f["born"]) for f in raw])
    width_arr = np.array([f["width"] for f in raw], dtype=float)
    sigs = []
    for k_i, f in enumerate(raw):
        t_born = born_arr[k_i]
        if t_born < Tn[0]:
            continue
        if AVG_DAYS > 0:
            w = width_arr[(born_arr >= t_born - pd.Timedelta(days=AVG_DAYS)) & (born_arr <= t_born)]
            thr_pct = float(np.mean(w)) + add_pct if len(w) else MIN_GAP * 100
        else:
            thr_pct = MIN_GAP * 100
        if f["width"] < thr_pct:
            continue
        born = norm(f["born"])
        exp = M.expire_time(d4, f)
        exp_age = born + pd.Timedelta(hours=4 * MAX_AGE_BARS)   # 最多跟踪 90 根 4H，和实盘一致
        if exp_age < exp:
            exp = exp_age
        r = find_signal(f, exp)
        if r is None:
            continue
        j, b, za, h0 = r
        if j + 1 >= N:
            continue
        sgn = 1 if f["kind"] == "bullish" else -1
        limit = L[j] if sgn > 0 else H[j]
        if STOP_MODE == "l1l2":
            # v5.5：止损窗口 = L1 首次进缺口(za) → L2 首次贴远端(h0)，取区间极值影线外扩 STOP_BUF
            wick = L[za:h0 + 1].min() if sgn > 0 else H[za:h0 + 1].max()
        else:
            # v5.4：窗口 = L1(za) → L3 第四根(j)，取最贴近远端的影线
            zi = za if za <= j else b
            wick = L[zi:j + 1].min() if sgn > 0 else H[zi:j + 1].max()
        stop = wick * (1 - STOP_BUF) if sgn > 0 else wick * (1 + STOP_BUF)
        if (limit - stop) * sgn <= 0:
            continue
        sigs.append(dict(j=j, sgn=sgn, limit=limit, stop=stop))

    rows, unfilled = [], 0
    eq = cap0
    eq_curve = [eq]
    for s in sigs:
        j, sgn, limit, stop = s["j"], s["sgn"], s["limit"], s["stop"]
        dist = abs(limit - stop) / limit
        if dist <= 0:
            continue
        fill = f_idx = None
        for m in range(j + 1, min(N, j + 1 + WAIT_BARS)):
            if sgn > 0:
                if L[m] <= limit:
                    fill = min(limit, O[m]) if O[m] < limit else limit
                    f_idx = m; break
            else:
                if H[m] >= limit:
                    fill = max(limit, O[m]) if O[m] > limit else limit
                    f_idx = m; break
        if fill is None:
            unfilled += 1; continue

        lev = max(1, min(int(round(RISK / dist)), MAX_LEV))
        notional = eq * lev
        if notional > eq * 20:
            notional = eq * 20
        qty = notional / fill
        tp = fill + sgn * RR * abs(fill - stop)

        exit_p = None
        reason = "超时"
        for m in range(f_idx, min(N, f_idx + 1 + MAX_HOLD)):
            if sgn > 0:
                if L[m] <= stop:
                    exit_p, reason = stop, "止损"; break
                if H[m] >= tp:
                    exit_p, reason = tp, "止盈"; break
            else:
                if H[m] >= stop:
                    exit_p, reason = stop, "止损"; break
                if L[m] <= tp:
                    exit_p, reason = tp, "止盈"; break
        if exit_p is None:
            m = min(N, f_idx + MAX_HOLD) - 1
            exit_p, reason = C[m], "超时"

        gross = sgn * (exit_p - fill) * qty
        cost = notional * (FEE + SLIP) * 2
        fpv = 0.0
        if len(FT):
            t0 = np.datetime64(Tn[f_idx]); t1 = np.datetime64(Tn[m])
            mask = (FT >= t0) & (FT <= t1)
            fpv = -sgn * (FR[mask].sum() if mask.any() else 0.0) * notional
        pnl = gross - cost + fpv
        eq += pnl
        eq_curve.append(eq)
        rows.append(dict(t=Tn[f_idx], pnl=pnl, lev=lev, reason=reason, eq=eq, dist=dist))

    if not rows:
        return dict(sym=sym, start=d4.index[0], end=d4.index[-1], sigs=len(sigs), filled=0,
                    unfilled=unfilled, eq=cap0, ret=0.0, dd=0.0, win=0.0, stop=0, tp=0, to=0, lev=0)
    df = pd.DataFrame(rows)
    curve = pd.Series(eq_curve)
    dd = ((curve - curve.cummax()) / curve.cummax()).min() * 100
    return dict(sym=sym, start=d4.index[0], end=d4.index[-1], sigs=len(sigs), filled=len(df),
                unfilled=unfilled, eq=eq, ret=(eq / cap0 - 1) * 100, dd=dd,
                win=(df["pnl"] > 0).mean() * 100, stop=(df["reason"] == "止损").sum(),
                tp=(df["reason"] == "止盈").sum(), to=(df["reason"] == "超时").sum(),
                lev=df["lev"].mean(), maxlev=df["lev"].max(), worst=df["pnl"].min(),
                monthly=len(df) / max(1, (d4.index[-1] - d4.index[0]).days) * 30)


if __name__ == "__main__":
    print(f"窗口：最近 {DAYS} 天（{START:%Y-%m-%d} ~ {NOW:%Y-%m-%d}）　K={K} 缺口>=近1年均值+加密{AVG_ADD_PCT:g}%/股票{STOCK_ADD_PCT:g}%　RR=1:{RR:g}　止损模式={STOP_MODE}（外扩{STOP_BUF*100:.1f}%）　风险{RISK*100:.0f}%　杠杆上限{MAX_LEV}x")
    print()
    res = []
    for s in SYMS:
        try:
            r = run_symbol(s)
        except Exception as e:
            print(f"{NAMES[s]:<10} 异常 {type(e).__name__}: {e}")
            continue
        if r is None:
            print(f"{NAMES[s]:<10} 数据不足，跳过")
            continue
        res.append(r)
        fill_rate = r["filled"] / r["sigs"] * 100 if r["sigs"] else 0
        days = (r["end"] - r["start"]).days
        per_month = r["filled"] / days * 30 if days else 0
        print(f"{NAMES[s]:<10} {r['start']:%m-%d}~{r['end']:%m-%d} {days:>3}d  "
              f"信号{r['sigs']:>3}  成交{r['filled']:>3}({fill_rate:>3.0f}%)  胜率{r['win']:>5.1f}%  "
              f"止盈{r['tp']:>2}/止损{r['stop']:>2}/超时{r['to']:>2}  "
              f"期末{r['eq']:>8,.0f}U  收益{r['ret']:>+7.2f}%  回撤{r['dd']:>+6.2f}%  "
              f"均杠杆{r['lev']:>4.1f}x  月均{per_month:>3.1f}笔")
    print("-" * 118)
    if res:
        rets = [r["ret"] for r in res]
        print(f"各自 1000U 动态权益：平均 {np.mean(rets):+.2f}%　正收益 {sum(1 for x in rets if x>0)}/{len(rets)}　"
              f"最好 {max(rets):+.2f}%　最差 {min(rets):+.2f}%")

    print()
    print("组合口径（每品种等分 1000U，各 166.7U 起，动态权益）：")
    # 仓位/杠杆都按权益等比例缩放（lev 只由止损距离决定），所以 166.7U 的收益% 和 1000U 完全一样，直接按比例换算，不重跑
    cap_each = CAP0 / len(SYMS)
    total = 0.0
    for r in res:
        eq_c = cap_each * (1 + r["ret"] / 100)
        total += eq_c
        print(f"  {NAMES[r['sym']]:<10} {cap_each:>7.1f}U -> {eq_c:>8.1f}U  ({r['ret']:>+6.2f}%)")
    if total:
        print(f"  合计 {CAP0:,.0f}U -> {total:,.0f}U  ({(total/CAP0-1)*100:+.2f}%)")