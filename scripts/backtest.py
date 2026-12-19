# -*- coding: utf-8 -*-
"""FVG 三级信号 · 回测引擎（可移植版，v5.7 中点L2+确认后L3）
口径与实盘一致：
  4H FVG 宽度 >= 该品种近 365 天 4H FVG 宽度均值 + 加点（虚拟币永续 +1.0% / 股票类 SKHYNIX·SPCX +0.5%）（逐缺口时点计算）
  -> 缺口未被 4H 实体收盘穿透远端前有效（最长跟踪 90 根 4H）
  -> 15m 先回到缺口区、再至少回踩缺口一半（中点 mid=(bot+top)/2，L2；v5.7 替代原远端 2%）
  -> L2 之后 15m 连续 K=4 根同向收盘（L3，第 4 根收盘触发）；L3 仅在缺口右根 4H 收盘确认（born+4h）后扫描，确认前旧信号不回溯
  -> 限价单挂第 4 根 15m 的低点（多）/高点（空），等回踩成交（32 根 15m 有效）
  -> 止损（--stop-mode l1l2，v5.5 默认）= L1 首次进缺口 → L2 首次贴远端 之间的极值影线（多=最低 low / 空=最高 high）外扩 0.2%；
     --stop-mode farwick 为 v5.4 旧口径（L1 → L3 第四根之间最贴近远端的影线）-> 止盈 RR（v5.5 默认 1:1.5，可用 --rr 2 / --rr 3 对比）
  杠杆 = 5% ÷ 入场到止损距离（1~20 倍），动态权益（亏损后仓位自动缩小），maker 费率 + 滑点 + 币安资金费

v5.6 执行修正（对照 GPT 独立复核，仅修回测执行正确性；杠杆/5% 反推公式按用户决定保留不动）：
  1. 信号确认时点：FVG 右根 4H 收盘（born+4h）后才允许在 15m 上找 L1/L2/L3，消除“缺口未确认即成交”的未来函数；
  2. 同品种重叠持仓：同一品种同一时间最多持有一笔，新信号若在上一笔平仓前成交则弃单（重叠计数），不再资金复用；
  3. 资金费时区：fundingTime 统一转 Asia/Shanghai 墙钟，与 K 线索引对齐（原 UTC naive 差 8 小时）；
  4. 回撤双口径：主回撤按持仓期 15m 收盘盯市（含浮动盈亏），另保留仅平仓已实现权益的旧口径 dd_real；
  5. 均值预热：4H 数据多取 AVG_DAYS+40 天用于“近一年平均缺口宽度”，窗口早期不再因样本不足回退 2%；
  6. 负索引边界：四连收盘判断在 s=0（无前置 K 线）时不再误取 C[-1]，改为从 s+1 起比较。

v5.7 规则收紧（与实盘 fvg_l3.py 对齐，RR/风险/杠杆不变）：
  1. L2 门槛由「远端 2% 以内」改为「至少回踩缺口一半（中点）」：多头 15m low<=mid、空头 high>=mid（--retrace 可调，默认 0.5）；
  2. L3 只在缺口确认（born+4h）之后形成：find_signal 本就从 confirm 起扫描，确认前 15m 不参与，天然满足；实盘 check_levels 另加 sig_close_time>=confirm 下界。

用法：
  python backtest.py                       # 默认最近 365 天、默认 6 品种
  python backtest.py --days 730            # 两年
  python backtest.py --symbols BTCUSDT,ETHUSDT
  python backtest.py --k 3 --min-gap 0.02  # 换参数做敏感性（--min-gap 现在是 30天无样本时的回退值）
数据自动下载并缓存到 ./data/bt_cache/<SYMBOL>_<tf>.csv
"""
import sys, os, time, argparse, glob, re
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fvg_l3 as M
import pandas as pd, numpy as np, requests

SYMS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "BNBUSDT",
        "XAUUSDT", "XAGUSDT", "SKHYNIXUSDT", "SPCXUSDT"]   # v5.8：9 个（原 6 + SOL/XRP/BNB）
BLACKLIST = {"DOGEUSDT"}    # v5.8：永久黑名单；每月更新 SYMS 时自动剔除
SYMS = [s for s in SYMS if s not in BLACKLIST]
NAMES = {"BTCUSDT": "BTC", "ETHUSDT": "ETH", "SOLUSDT": "SOL", "XRPUSDT": "XRP", "BNBUSDT": "BNB",
         "XAUUSDT": "黄金", "XAGUSDT": "白银",
         "SKHYNIXUSDT": "SK海力士", "SPCXUSDT": "SpaceX", "DOGEUSDT": "DOGE"}
DATA = os.path.join(HERE, "data", "bt_cache")
os.makedirs(DATA, exist_ok=True)

K, MIN_GAP, NEAR, RR = 4, 0.02, 0.02, 3.0   # NEAR 仅为兼容旧 --near 保留；v5.7 起 L2 用 RETRACE 中点；v6.0 RR=3.0
RETRACE = 0.5   # v5.7：L2 回踩缺口比例，0.5=中点（替代原 NEAR 远端 2%）
STOP_BUF, MAX_WAIT, WAIT_BARS, MAX_HOLD = 0.002, 32, 32, 480
AVG_DAYS, AVG_ADD_PCT, MAX_AGE_BARS = 365, 0.2, 90
STOCK_ADD_PCT = 0.2
STOCK_SYMS = {"SKHYNIXUSDT", "SPCXUSDT"}     # 股票类永续：+0.5%；其余（虚拟币等）：+1.0%
RISK, MAX_LEV = 0.05, 20
FEE_MAKER, FEE_TAKER, SLIP = 0.0002, 0.0005, 0.0002  # 挂单0.02% / 吃单0.05% / 止损额外滑点0.02%
CAP0 = 1000.0
DAYS = 365
WARMUP_DAYS = AVG_DAYS + 40                  # 4H 预热天数（近一年均值样本）
CACHE_FRESH_HOURS = 24 * 7                   # 历史回测缓存新鲜度：7 天内直接复用，避免无网重下
# 止损模式：l1l2=v5.5 新规则（L1 首次进缺口 → L2 首次贴远端 之间的极值影线外扩）；
#          farwick=v5.4 旧规则（L1 → L3 影线）
STOP_MODE = "l1l2"
TREND_MODE = "sma200"    # v6.0 默认：4H 趋势同向（none / sma50 / sma200）
LONG_ONLY = False        # v6.1 默认：多空双向（加 --long-only 可切回只做多）
LEV_MIN, LEV_MAX = 4.0, 10.0   # v6.0 默认：杠杆过滤 4~10x（按 5%/止损距离 取整后的杠杆）

_ap = argparse.ArgumentParser()
_ap.add_argument("--days", type=int, default=365)
_ap.add_argument("--symbols", default="")
_ap.add_argument("--k", type=int, default=K)
_ap.add_argument("--min-gap", type=float, default=MIN_GAP)
_ap.add_argument("--near", type=float, default=NEAR, help="[v5.7 废弃] 原远端 2% 门槛，已被 --retrace 中点替代，保留仅兼容旧命令")
_ap.add_argument("--retrace", type=float, default=RETRACE, help="L2 回踩缺口比例，0.5=缺口一半（中点），默认 0.5")
_ap.add_argument("--rr", type=float, default=RR)
_ap.add_argument("--risk", type=float, default=RISK)
_ap.add_argument("--max-lev", type=int, default=MAX_LEV)
_ap.add_argument("--capital", type=float, default=CAP0)
_ap.add_argument("--stop-mode", default=STOP_MODE, choices=["l1l2", "farwick"],
                help="l1l2=v5.5 L1→L2 极值影线；farwick=v5.4 L1→L3 影线")
_ap.add_argument("--trend", default=TREND_MODE, choices=["none", "sma50", "sma200"],
                help="趋势过滤：信号方向须与 4H 均线方向一致（多=收盘>均线，空=收盘<均线）")
_ap.add_argument("--long-only", action="store_true", default=LONG_ONLY, help="只做多（默认多空双向）")
_ap.add_argument("--lev-min", type=float, default=LEV_MIN, help="只保留该杠杆及以上的信号")
_ap.add_argument("--lev-max", type=float, default=LEV_MAX, help="只保留该杠杆及以下的信号")
if __name__ == "__main__":
    _a = _ap.parse_args()
    DAYS, K, MIN_GAP, NEAR, RR, RETRACE = _a.days, _a.k, _a.min_gap, _a.near, _a.rr, _a.retrace
    RISK, MAX_LEV, CAP0 = _a.risk, _a.max_lev, _a.capital
    STOP_MODE = _a.stop_mode
    TREND_MODE, LONG_ONLY, LEV_MIN, LEV_MAX = _a.trend, _a.long_only, _a.lev_min, _a.lev_max
    if _a.symbols:
        SYMS = [s.strip().upper() for s in _a.symbols.split(",") if s.strip()]
        SYMS = [s for s in SYMS if s not in BLACKLIST]
        for s in SYMS:
            NAMES.setdefault(s, s)

NOW = pd.Timestamp.now("Asia/Shanghai").tz_localize(None)   # v6.2fix: 统一用北京时间墙钟，和 K 线索引一致
START = (NOW - pd.Timedelta(days=DAYS)).normalize()
START_MS = int(START.tz_localize("Asia/Shanghai").timestamp() * 1000)

COLS = ["open_time", "open", "high", "low", "close", "volume", "close_time", "qv", "n", "tb", "tq", "ig"]


def _tf_td(interval):
    m = re.match(r"^(\d+)([mhd])$", str(interval))
    if not m:
        return pd.Timedelta(hours=4)
    n, u = int(m.group(1)), m.group(2)
    return pd.Timedelta(minutes=n) if u == "m" else (pd.Timedelta(hours=n) if u == "h" else pd.Timedelta(days=n))


def _valid_cache(df, interval, need_start):
    """缓存完整性校验：起点覆盖（新上线品种允许从上市日开始）、末根接近已收盘最新、中间没有大规模缺失。"""
    if df is None or len(df) < 10:
        return False
    td = _tf_td(interval)
    if df.index[0] > need_start and df.index[0] > NOW - pd.Timedelta(days=30):
        return False
    if df.index[-1] < NOW - 2 * td:
        return False
    span = df.index[-1] - df.index[0]
    expected = int(span / td) + 1
    return len(df) >= expected * 0.98


def _reuse_longer_cache(sym, interval, need_start):
    """预热复用：只在缓存完整且覆盖所需起点/最新已收盘时复用，避免半截旧缓存污染。"""
    best, best_len = None, -1
    for fp in glob.glob(os.path.join(DATA, f"{sym}_{interval}_*d*.csv")):
        try:
            df = pd.read_csv(fp, parse_dates=["dt"]).set_index("dt").sort_index()
        except Exception:
            continue
        df = df[~df.index.duplicated(keep="first")]
        if _valid_cache(df, interval, need_start) and len(df) > best_len:
            best, best_len = df, len(df)
    return best


def download(sym, interval, warmup_days=0):
    # 缓存文件名带窗口长度（如 BTCUSDT_15m_1825d.csv）：不同 --days 各有各的缓存，互不污染；
    # warmup_days>0 时文件名带 _w<天数>，表示 4H 预热数据（起点提前，供近一年均值计算）。
    tag = f"_w{warmup_days}" if warmup_days else ""
    path = os.path.join(DATA, f"{sym}_{interval}_{DAYS}d{tag}.csv")
    need_start = START - pd.Timedelta(days=warmup_days)
    cached_df = None
    if os.path.exists(path):
        try:
            cdf = pd.read_csv(path, parse_dates=["dt"])
            if len(cdf):
                cached_df = cdf.set_index("dt").sort_index()
                cached_df = cached_df[~cached_df.index.duplicated(keep="first")]
                if _valid_cache(cached_df, interval, need_start):
                    return cached_df
        except Exception:
            cached_df = None
    long_df = _reuse_longer_cache(sym, interval, need_start)
    if long_df is not None:
        return long_df
    td = _tf_td(interval)
    base_df = cached_df if (cached_df is not None and cached_df.index[0] <= need_start) else None
    if base_df is not None:
        cur = int((base_df.index[-1] + td).tz_localize("Asia/Shanghai").timestamp() * 1000)
    else:
        cur = int(need_start.tz_localize("Asia/Shanghai").timestamp() * 1000)
    out, fail_streak = [], 0
    for _ in range(200):
        try:
            r = requests.get("https://fapi.binance.com/fapi/v1/klines",
                             params=dict(symbol=sym, interval=interval, startTime=cur, limit=1500), timeout=20)
        except Exception:
            fail_streak += 1
            if fail_streak >= 5:
                break
            time.sleep(2); continue
        if r.status_code != 200:
            fail_streak += 1
            if fail_streak >= 5:
                break
            time.sleep(2); continue
        k = r.json()
        if not k:
            break
        fail_streak = 0
        out += k
        cur = k[-1][0] + 1
        if len(k) < 1500:
            break
        time.sleep(0.12)
    if not out:
        # 网络失败：回退已有旧缓存，但要提示；无缓存才放弃
        if base_df is not None:
            print(f"  [warn] {sym} {interval} 增量下载失败，沿用本地缓存（末根 {base_df.index[-1]}）")
            return base_df
        return None
    df = pd.DataFrame(out, columns=COLS)
    df["dt"] = pd.to_datetime(df["open_time"], unit="ms", utc=True).dt.tz_convert("Asia/Shanghai").dt.tz_localize(None)
    for c in ["open", "high", "low", "close", "volume"]:
        df[c] = df[c].astype(float)
    df = df[["dt", "open", "high", "low", "close", "volume"]].set_index("dt").sort_index()
    if base_df is not None:
        df = pd.concat([base_df, df])
    df = df[~df.index.duplicated(keep="last")].sort_index()
    # 关键修复：丢掉未收盘的当前 K 线（close_time = open_time + interval）
    df = df[df.index + td <= NOW]
    if not _valid_cache(df, interval, need_start):
        print(f"  [warn] {sym} {interval} 数据不完整（{len(df)} 根，{df.index[0] if len(df) else None} ~ {df.index[-1] if len(df) else None}），不写入缓存")
    else:
        df.to_csv(path)
    return df


def download_funding(sym):
    # 资金费本地缓存（带窗口长度）；必须覆盖到最近才有资格直接命中，否则重下
    fpath = os.path.join(DATA, f"{sym}_funding_{DAYS}d.csv")
    if os.path.exists(fpath):
        try:
            fdf = pd.read_csv(fpath, parse_dates=["dt"])
            first_ok = len(fdf) and (fdf["dt"].min() <= START + pd.Timedelta(days=2) or fdf["dt"].min() <= NOW - pd.Timedelta(days=30))
            if len(fdf) and first_ok and fdf["dt"].max() >= NOW - pd.Timedelta(days=2):
                fdf = fdf.sort_values("dt").drop_duplicates("dt", keep="last")
                return fdf["dt"].values, fdf["fr"].values
        except Exception:
            pass
    out, cur, fail_streak = [], START_MS, 0
    for _ in range(40):   # 5 年=5475 条，每页 1000 条，约 6 页；留足余量
        try:
            r = requests.get("https://fapi.binance.com/fapi/v1/fundingRate",
                             params=dict(symbol=sym, startTime=cur, limit=1000), timeout=10)
        except Exception:
            fail_streak += 1
            if fail_streak >= 3:
                break
            time.sleep(1); continue
        if r.status_code != 200:
            break
        k = r.json()
        if not k:
            break
        fail_streak = 0
        out += k
        cur = k[-1]["fundingTime"] + 1
        if len(k) < 1000:
            break
        time.sleep(0.12)
    if not out:
        return np.array([]), np.array([])
    ft = pd.to_datetime([x["fundingTime"] for x in out], unit="ms", utc=True).tz_convert("Asia/Shanghai").tz_localize(None).values
    fr = np.array([float(x["fundingRate"]) for x in out])
    order = np.argsort(ft)
    ft, fr = ft[order], fr[order]
    keep = np.concatenate(([True], ft[1:] != ft[:-1]))
    ft, fr = ft[keep], fr[keep]
    try:
        first_ok = pd.Timestamp(ft[0]) <= START + pd.Timedelta(days=2) or pd.Timestamp(ft[0]) <= NOW - pd.Timedelta(days=30)
        # 只有头尾覆盖完整时才落盘；半截数据不污染缓存（新上线品种按上市日起算）
        if first_ok and pd.Timestamp(ft[-1]) >= NOW - pd.Timedelta(days=2):
            pd.DataFrame({"dt": ft, "fr": fr}).to_csv(fpath, index=False)
        else:
            print(f"  [warn] {sym} 资金费数据不完整（{pd.Timestamp(ft[0])} ~ {pd.Timestamp(ft[-1])}），不写缓存")
    except Exception:
        pass
    return ft, fr


def run_symbol(sym, cap0=CAP0):
    # 4H 多取预热段（近一年均值样本）；15m 只取交易窗口
    d4_full = download(sym, "4h", warmup_days=WARMUP_DAYS)
    d15 = download(sym, "15m", warmup_days=0)
    if d4_full is None or d15 is None or len(d4_full) < 30 or len(d15) < 100:
        return None
    # 可选趋势过滤：用信号确认时点之前最近一根已收盘 4H 的收盘价 vs SMA50/SMA200
    _d4c = d4_full["close"].values
    _d4idx = d4_full.index.values
    _sma = None
    if TREND_MODE == "sma50":
        _sma = pd.Series(_d4c).rolling(50).mean().values
    elif TREND_MODE == "sma200":
        _sma = pd.Series(_d4c).rolling(200).mean().values

    def trend_ok(ts, sgn):
        if _sma is None:
            return True
        cut = np.datetime64(pd.Timestamp(ts) - pd.Timedelta(hours=4))
        p = int(np.searchsorted(_d4idx, cut, side="right")) - 1
        if p < 0 or not np.isfinite(_sma[p]):
            return False
        return (_d4c[p] > _sma[p]) if sgn > 0 else (_d4c[p] < _sma[p])
    # 交易窗口统一裁到 START 之后（d4_full 可能含预热/更长历史）
    d4 = d4_full[d4_full.index >= START]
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
        # v5.6：缺口右根 4H 收盘（born=右根开盘，+4h）后才确认，确认前的 15m 回踩不算信号
        confirm = norm(fvg["born"]) + pd.Timedelta(hours=4)
        start = np.searchsorted(T, np.datetime64(confirm))
        end = np.searchsorted(T, np.datetime64(norm(exp)))
        if end <= start + K:
            return None
        # 先回到缺口区（L1），之后至少回踩缺口一半（中点）才算 L2（v5.7，与实盘对齐）
        touch = (L[start:end] <= top) & (H[start:end] >= bot)
        if not touch.any():
            return None
        zone_at = start + int(np.argmax(touch))
        mid = bot + (top - bot) * RETRACE
        near = ((L[start:end] <= mid) if kind == "bullish"
                else (H[start:end] >= mid))
        hit_idx = np.flatnonzero(near) + start
        hit_idx = hit_idx[hit_idx >= zone_at]
        if len(hit_idx) == 0:
            return None
        h0 = int(hit_idx[0])   # 首次 L2（回踩中点）那根 15m，用于 v5.5 的 L1→L2 止损窗口
        for j in range(max(start + K - 1, K), end):
            s = j - K + 1
            # v5.6：s=0 时没有前置 K 线，从 s+1 起比较，避免 C[x-1] 误取 C[-1]
            x0 = max(s, 1)
            if kind == "bullish":
                if not all(C[x] > C[x - 1] for x in range(x0, j + 1)):
                    continue
            else:
                if not all(C[x] < C[x - 1] for x in range(x0, j + 1)):
                    continue
            # 三级必须在二级之后：四连第一根 >= 二级那根，且距二级不超过窗口
            if not np.any((hit_idx <= s) & (j - hit_idx <= MAX_WAIT)):
                continue
            return j, s, zone_at, h0
        return None

    # 每个缺口的最小宽度 = 出生时往前 AVG_DAYS（365 天）的 4H FVG 宽度均值 + 加点（虚拟币 1.0 / 股票类 0.5）
    # 均值样本用含预热的 d4_full（窗口早期也有前 365 天样本）；交易缺口只取 START 之后出生的
    add_pct = STOCK_ADD_PCT if sym in STOCK_SYMS else AVG_ADD_PCT
    raw_all = M.find_fvgs(d4_full, 0.0)   # 含预热段，仅用于“近一年平均缺口宽度”样本
    raw = M.find_fvgs(d4, 0.0)            # 交易窗口内缺口，f["i"] 与裁剪后的 d4 对齐
    born_arr = pd.DatetimeIndex([norm(f["born"]) for f in raw_all])
    width_arr = np.array([f["width"] for f in raw_all], dtype=float)
    sigs = []
    for k_i, f in enumerate(raw):
        t_born = norm(f["born"])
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
        exp_raw = M.expire_time(d4, f)
        # expire_time 返回的是“穿透缺口那根 4H 的开盘时间”，真正失效要等它收盘（+4h）
        exp = exp_raw + pd.Timedelta(hours=4)
        # 与实盘对齐：缺口出生 bar 之后最多跟踪 MAX_AGE_BARS 根已收盘 4H（最后一根收盘时点在 +（MAX_AGE_BARS+1）*4h）
        exp_age = born + pd.Timedelta(hours=4 * (MAX_AGE_BARS + 1))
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
            # v5.5：止损窗口 = L1 首次进缺口(za) → L2 首次回踩中点(h0)，取区间极值影线外扩 STOP_BUF
            wick = L[za:h0 + 1].min() if sgn > 0 else H[za:h0 + 1].max()
        else:
            # v5.4：窗口 = L1(za) → L3 第四根(j)，取最贴近远端的影线
            zi = za if za <= j else b
            wick = L[zi:j + 1].min() if sgn > 0 else H[zi:j + 1].max()
        stop = wick * (1 - STOP_BUF) if sgn > 0 else wick * (1 + STOP_BUF)
        if (limit - stop) * sgn <= 0:
            continue
        if LEV_MIN > 0 or LEV_MAX < 999:
            _dist0 = abs(limit - stop) / limit
            _lev0 = max(1, min(int(round(RISK / _dist0)), MAX_LEV))
            if _lev0 < LEV_MIN or _lev0 > LEV_MAX:
                continue
        if LONG_ONLY and sgn < 0:
            continue
        if not trend_ok(Tn[j], sgn):
            continue
        sigs.append(dict(j=j, sgn=sgn, limit=limit, stop=stop))

    # ---- 先为每个信号模拟限价成交与出场（不依赖权益），得到候选交易 ----
    cand, unfilled = [], 0
    for s in sigs:
        j, sgn, limit, stop = s["j"], s["sgn"], s["limit"], s["stop"]
        dist = abs(limit - stop) / limit
        if dist <= 0:
            continue
        fill = f_idx = None
        for m in range(j + 1, min(N, j + 1 + WAIT_BARS)):
            if sgn > 0:
                if L[m] <= limit:
                    fill = O[m] if O[m] < limit else limit
                    f_idx = m; break
            else:
                if H[m] >= limit:
                    fill = O[m] if O[m] > limit else limit
                    f_idx = m; break
        if fill is None:
            unfilled += 1; continue
        tp = fill + sgn * RR * abs(fill - stop)
        exit_p = None
        reason = "超时"
        for m in range(f_idx, min(N, f_idx + 1 + MAX_HOLD)):
            if sgn > 0:
                # 同一根同时触发止损/止盈时按止损先成交（保守）；跳空开盘穿过止损按开盘价成交，再加滑点
                if L[m] <= stop:
                    raw = O[m] if O[m] < stop else stop
                    exit_p, reason = raw * (1 - SLIP), "止损"; break
                if H[m] >= tp:
                    exit_p, reason = tp, "止盈"; break
            else:
                if H[m] >= stop:
                    raw = O[m] if O[m] > stop else stop
                    exit_p, reason = raw * (1 + SLIP), "止损"; break
                if L[m] <= tp:
                    exit_p, reason = tp, "止盈"; break
        if exit_p is None:
            m = min(N, f_idx + MAX_HOLD) - 1
            # 超时按收盘市价平仓，吃单 + 滑点
            exit_p, reason = (C[m] * (1 - SLIP) if sgn > 0 else C[m] * (1 + SLIP)), "超时"
        cand.append(dict(f_idx=f_idx, exit_idx=m, sgn=sgn, fill=fill, exit_p=exit_p,
                         reason=reason, dist=dist, stop=stop, limit=limit))

    # ---- 按成交时间串行：同品种同一时间最多一笔，上一笔未平则新信号弃单（不资金复用）----
    cand.sort(key=lambda x: x["f_idx"])
    rows, overlap_skip = [], 0
    eq = cap0
    eq_curve = [eq]        # 主口径：含持仓浮动盈亏（按 15m 收盘盯市）
    realized_curve = [eq]  # 旧口径：仅平仓后已实现权益
    busy_until = -1
    for c in cand:
        f_idx, exit_idx, sgn, fill, exit_p, reason, dist = (
            c["f_idx"], c["exit_idx"], c["sgn"], c["fill"], c["exit_p"], c["reason"], c["dist"])
        stop = c.get("stop")
        if f_idx < busy_until:
            overlap_skip += 1
            continue
        # 杠杆公式按用户决定保留：5% ÷ 止损距离，1~20x，max(1) 下限不动
        lev = max(1, min(int(round(RISK / dist)), MAX_LEV))
        notional = eq * lev
        if notional > eq * 20:
            notional = eq * 20
        qty = notional / fill
        # 持仓期按 15m 收盘盯市，记录浮动权益（不含资金费，资金费平仓时一次性计）
        for m in range(f_idx + 1, exit_idx):
            eq_curve.append(eq + sgn * (C[m] - fill) * qty)
        gross = sgn * (exit_p - fill) * qty
        # 手续费分边：入场限价挂单 maker 0.02%；止盈限价 maker 0.02%；止损/超时吃单 0.05%（滑点已计入 exit_p）
        entry_fee = fill * qty * FEE_MAKER
        exit_rate = FEE_MAKER if reason == "止盈" else FEE_TAKER
        exit_fee = exit_p * qty * exit_rate
        cost = entry_fee + exit_fee
        fpv = 0.0
        if len(FT):
            t0 = np.datetime64(Tn[f_idx]); t1 = np.datetime64(Tn[exit_idx])
            mask = (FT >= t0) & (FT <= t1)
            fpv = -sgn * (FR[mask].sum() if mask.any() else 0.0) * notional
        pnl = gross - cost + fpv
        eq += pnl
        eq_curve.append(eq)
        realized_curve.append(eq)
        busy_until = exit_idx
        rows.append(dict(t=Tn[f_idx], exit_t=Tn[exit_idx], sgn=sgn, fill=fill, stop=stop, exit_p=exit_p,
                         pnl=pnl, lev=lev, reason=reason, eq=eq, dist=dist))

    if not rows:
        return dict(sym=sym, start=d4.index[0], end=d4.index[-1], sigs=len(sigs), filled=0,
                    unfilled=unfilled, overlap=overlap_skip, eq=cap0, ret=0.0, dd=0.0, dd_real=0.0,
                    win=0.0, stop=0, tp=0, to=0, lev=0, trades=pd.DataFrame())
    df = pd.DataFrame(rows)
    curve = pd.Series(eq_curve)
    dd = ((curve - curve.cummax()) / curve.cummax()).min() * 100
    rcurve = pd.Series(realized_curve)
    dd_real = ((rcurve - rcurve.cummax()) / rcurve.cummax()).min() * 100
    return dict(sym=sym, start=d4.index[0], end=d4.index[-1], sigs=len(sigs), filled=len(df),
                unfilled=unfilled, overlap=overlap_skip, eq=eq, ret=(eq / cap0 - 1) * 100, dd=dd,
                dd_real=dd_real,
                win=(df["pnl"] > 0).mean() * 100, stop=(df["reason"] == "止损").sum(),
                tp=(df["reason"] == "止盈").sum(), to=(df["reason"] == "超时").sum(),
                lev=df["lev"].mean(), maxlev=df["lev"].max(), worst=df["pnl"].min(),
                monthly=len(df) / max(1, (d4.index[-1] - d4.index[0]).days) * 30, trades=df)


if __name__ == "__main__":
    print(f"[v6.0 9品种 RR1:{RR:g} 趋势={TREND_MODE} 只多={LONG_ONLY} 杠杆={LEV_MIN:g}-{LEV_MAX:g}x] 窗口：最近 {DAYS} 天（{START:%Y-%m-%d} ~ {NOW:%Y-%m-%d}）　K={K} 缺口>=近1年均值+加密{AVG_ADD_PCT:g}%/股票{STOCK_ADD_PCT:g}%　L2=回踩缺口{RETRACE*100:.0f}%中点　RR=1:{RR:g}　止损模式={STOP_MODE}（外扩{STOP_BUF*100:.1f}%）　风险{RISK*100:.0f}%　杠杆上限{MAX_LEV}x（杠杆公式保留不动）")
    print()
    res = []
    for s in SYMS:
        try:
            r = run_symbol(s)
        except Exception as e:
            import traceback
            print(f"{NAMES[s]:<10} 异常 {type(e).__name__}: {e}")
            traceback.print_exc()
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
              f"期末{r['eq']:>8,.0f}U  收益{r['ret']:>+7.2f}%  "
              f"回撤{r['dd']:>+6.2f}%(浮)/{r['dd_real']:>+6.2f}%(已)  "
              f"重叠弃{r['overlap']:>2}  均杠杆{r['lev']:>4.1f}x  月均{per_month:>3.1f}笔")
    print("-" * 132)
    if res:
        rets = [r["ret"] for r in res]
        print(f"各自 1000U 动态权益：平均 {np.mean(rets):+.2f}%　正收益 {sum(1 for x in rets if x>0)}/{len(rets)}　"
              f"最好 {max(rets):+.2f}%　最差 {min(rets):+.2f}%")

    print()
    print("组合口径（每品种等分 1000U，各 166.7U 起，动态权益；同品种不重叠，跨品种仍独立账户）：")
    # 仓位/杠杆都按权益等比例缩放（lev 只由止损距离决定），所以 166.7U 的收益% 和 1000U 完全一样，直接按比例换算，不重跑
    cap_each = CAP0 / len(SYMS)
    total = 0.0
    for r in res:
        eq_c = cap_each * (1 + r["ret"] / 100)
        total += eq_c
        print(f"  {NAMES[r['sym']]:<10} {cap_each:>7.1f}U -> {eq_c:>8.1f}U  ({r['ret']:>+6.2f}%)")
    if total:
        print(f"  合计 {CAP0:,.0f}U -> {total:,.0f}U  ({(total/CAP0-1)*100:+.2f}%)")
    print()
    print("回撤口径：(浮)=持仓按 15m 收盘盯市、含浮动盈亏（主口径，对照 GPT 修正版）；(已)=仅平仓已实现权益（旧口径）。")

