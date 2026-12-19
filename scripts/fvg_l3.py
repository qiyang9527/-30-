# -*- coding: utf-8 -*-
"""
FVG 三级信号监控器 v6.2（修复版，可移植，逻辑与用户实盘一致）
=====================================================
v6.2（2026-12-19）：在 v6.1（多空双向 + 4H SMA200 趋势同向 + 杠杆 4~10x + RR 1:3）基础上
把缺口加点统一降到 +0.2%，扩大机会池。
本版 = v6.2 审计修复版 + 实盘链路修复（15m 窗口覆盖满跟踪期 / 翻页不丢已收盘K线 / 归档守门 /
Gate 代理 / 历史缓存 / 每轮心跳 / state 版本自动归档）。
v5.8（2026-12-19）：① 盈亏比 RR 1:1.5 -> 1:2.5；② 标的扩到 9 个：原 6 个 + SOLUSDT / XRPUSDT / BNBUSDT；
③ 新增 BLACKLIST 永久黑名单（DOGEUSDT），每月更新标的时自动剔除。实盘与回测同步。
v5.7（2026-12-19）：① L2 收紧——价格至少回踩缺口一半（中点 mid=(bot+top)/2）才算二级信号
（多头 15m low<=mid / 空头 high>=mid），替代原「远端 2% 以内」；② L3 只推缺口右根 4H 收盘确认
（born+4h）之后新形成的信号，确认前已形成的旧 L3 不再回溯补推。止损窗口仍为 L1→首次 L2 极值影线外 0.2%。
v5.6（2026-12-19）：L3 四连判断在首根 s=0 时不再误取 c[-1]（最新一根），与回测引擎 v5.6 对齐；
止损窗口兜底与实盘一致；策略参数（止损 L1→首次L2、RR1.5、缺口阈值、5% 杠杆）不变。全程只用已收盘 K 线。
4H 三根 K 线留下缺口，宽度 >= 该品种「近 365 天（1 年）4H FVG 平均宽度 + 加点」-> 才跟踪
加点：虚拟币永续 +0.2 个百分点；股票类永续（stock_symbols：SKHYNIX / SPCX）+0.2 个百分点
有效：未被 4H 实体收盘穿透远端（影线刺穿不算），最多跟踪 90 根 4H

L1  价格回到缺口区间                                     -> 内部记录，不推送
L2  价格至少回踩缺口一半（中点 mid=(bot+top)/2）         -> 默认推，只报时点不带价
L3  二级信号之后，15m 连续 consec_bars（4）根收盘同向     -> 第 4 根收盘时推送挂单价/止损价/杠杆；
      仅推缺口右根 4H 收盘确认（born+4h）之后新形成的 L3，确认前旧信号不回溯补推

做多：上涨缺口（bullish），回踩至缺口中点或更深（15m low<=mid），L2 之后 15m 连出 4 根收盘抬高
做空：下跌缺口（bearish），镜像（15m high>=mid）

入场：挂单价 = 第 4 根 15m 的低点（多）/高点（空），等回踩成交，不追市价
止损（v5.5）：一级(L1)→首次二级(L2) 之间的 15m 极值影线外 stop_buffer（0.2%）
      做多 = 该区间最低价 ×(1-0.2%)；做空 = 该区间最高价 ×(1+0.2%)。
      L1 后无 L2、或 L2 后无 L3 都直接弃掉，不产生信号。
杠杆：risk_pct(5%) ÷ |挂单价-止损价|/挂单价，取整，1~20 倍封顶（杠杆只由止损距离决定，与盈亏比无关）
盈亏比：1:3（v6.0）（v5.8；1:1.5/2/2.5/3 回测对比见 references/backtest-history.md）

路径：所有文件相对本脚本所在目录（可移植），也可用环境变量覆盖：
  FVG_ROOT      项目根目录，默认 = 本脚本所在目录
  FVG_WEBHOOK   企业微信机器人地址；为空则只写日志不推送
"""
import requests, pandas as pd, numpy as np, json, os, time, sys, socket
from datetime import datetime, timezone, timedelta

API = "https://fapi.binance.com/fapi/v1/klines"
CST = timezone(timedelta(hours=8))
LOCK_PORT = 59991

ROOT = os.environ.get("FVG_ROOT") or os.path.dirname(os.path.abspath(__file__))
WEBHOOK = os.environ.get("FVG_WEBHOOK", "")


def _load_dotenv():
    """读项目根目录的 .env 文件（KEY=VALUE 每行一个），环境变量优先；没有 .env 就跳过。"""
    if WEBHOOK:
        return
    path = os.path.join(ROOT, ".env")
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip().strip('"').strip("'")
            if k and v and k not in os.environ:
                os.environ[k] = v


_load_dotenv()
WEBHOOK = os.environ.get("FVG_WEBHOOK", "")

CFG = dict(
    # 每月更新标的：只在 symbols 里增删，并把不做的品种放进 blacklist，黑名单优先、永不加入
    symbols=["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "BNBUSDT",
             "XAUUSDT", "XAGUSDT", "SKHYNIXUSDT", "SPCXUSDT"],  # v5.8：9 个（原 6 + SOL/XRP/BNB）
    blacklist=["DOGEUSDT"],     # v5.8：永久拉黑；每月更新 symbols 前自动剔除黑名单品种
    # SKHYNIX/SPCX 是股票类永续
    tf_fvg="4h",
    tf_l1="5m",                 # 一级信号：5m 回到缺口区域
    tf_l3="15m",                # 三级信号：15m 连续收盘确认
    min_gap_pct=0.02,           # 4H 缺口最小宽度回退值（仅当近 avg_days 天一个 FVG 都没有时才用）
    avg_days=365,               # 每品种最小缺口宽度 = 该品种近 N 天（1 年）4H FVG 宽度的算术平均
    avg_add_pct=0.2,            # v6.2：所有品种均值 + 0.2 个百分点
    stock_add_pct=0.2,          # v6.2：股票类永续同样 + 0.2 个百分点
    stock_symbols=["SKHYNIXUSDT", "SPCXUSDT"],  # 股票类永续名单（v6.2 起与虚拟币统一 +0.2%）
    fvg_hist_bars=2400,         # 拉 4H 历史根数（1 年 2190 根 + 余量），用于算上面这个均值
    max_age_bars=90,            # 缺口最多跟踪 90 根 4H
    near_far_pct=0.02,          # [v5.7 废弃] 原「远端 2%」L2 门槛，保留仅为兼容旧引用，不再参与命中
    l2_retrace_ratio=0.5,       # v5.7：L2 回踩缺口比例，0.5=缺口一半（中点 mid=(bot+top)/2）；多头 low<=mid / 空头 high>=mid
    consec_bars=4,              # 连续 4 根收盘价（回测最优，K=3 只有 49% 正收益）
    l2_to_l3_max_bars=32,       # 二级到三级最多等 32 根 15m（8小时）
    max_signal_age_bars=8,      # 信号必须在最近 8 根 15m 内
    stop_buffer=0.002,          # 止损：L1→首次L2 区间极值影线（多=最低 low / 空=最高 high）外 0.2%
    rr=3.0,                     # v6.0：止盈 1:3（精华组合回测 RR1.5/2/2.5/3 中 RR3 收益最高、回撤最小）
    # ---- v6.0 精华过滤（历代正收益因子：4H SMA200 趋势同向 + 只做多 + 杠杆 4~10x）----
    trend_filter=True,          # 4H 趋势过滤：信号确认时最近已收盘 4H 收盘价须在 SMA200 上方（做多）
    trend_ma=200,               # 趋势均线根数（4H）
    long_only=False,            # v6.2：多空双向都做（做空仍需 4H 趋势同向：收盘 < SMA200）
    lev_min=4,                  # 杠杆下限：5% ÷ 止损距离 取整后 <4x 的信号过滤
    lev_max=10,                 # 杠杆上限：>10x 的信号过滤
    capital=1000.0,             # 账户本金（U），用于算杠杆和仓位
    risk_pct=0.05,              # 单笔愿意亏本金的比例
    max_leverage=20,            # 杠杆上限，超过就截断
    scan_interval=300,
    dry_run=False,
    # ---------- 推送开关 ----------
    notify_enabled=True,        # 总开关，False 则一条都不推（仍写日志）
    notify_l1=False,            # 一级信号（5m 价格回到缺口区间）：默认不推
    notify_l2=True,             # 二级信号（15m 回踩缺口一半/中点）：默认推
    notify_l3=True,             # 三级信号（15m 连续 N 根同向收盘）：默认推
    l1_fresh_bars=3,            # 一级信号只推最近 3 根 5m（15分钟）内新发生的，更早的只记录
    l2_fresh_bars=2,            # 二级信号只推最近 2 根 15m（30分钟）内新发生的，更早的只记录
    l2_visit_gap_bars=8,        # 离远端隔开 8 根 15m（2小时）以上再回来，算新的一回，会再推一次
    data_fail_alert_rounds=3,   # 连续 3 轮（约 15 分钟）所有品种都取不到 K 线 -> 推数据源中断告警
    state_file=os.path.join(ROOT, "signals_v4_state.json"),
    log_file=os.path.join(ROOT, "logs", "fvg_v4.log"),
)
# v5.8：黑名单优先，任何情况下都不盯（每月更新 symbols 后自动剔除）
CFG["symbols"] = [s for s in CFG["symbols"] if s not in set(CFG.get("blacklist", []))]
os.makedirs(os.path.dirname(CFG["log_file"]), exist_ok=True)


def log(msg):
    line = f"[{datetime.now(CST):%Y-%m-%d %H:%M:%S}] {msg}"
    try: print(line)
    except Exception: pass
    try:
        with open(CFG["log_file"], "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception: pass


def acquire_single_instance():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", LOCK_PORT)); s.listen(1); return s
    except OSError:
        return None


BINANCE_OK = True

def _detect_proxy():
    """代理地址：环境变量 FVG_PROXY 优先，其次读 Windows 系统代理设置。"""
    p = (os.environ.get("FVG_PROXY") or "").strip()
    if p:
        return p if "://" in p else "http://" + p
    try:
        import winreg
        k = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                           r"Software\Microsoft\Windows\CurrentVersion\Internet Settings")
        on, _ = winreg.QueryValueEx(k, "ProxyEnable")
        srv, _ = winreg.QueryValueEx(k, "ProxyServer")
        if on and srv:
            if "=" in srv:
                for part in srv.split(";"):
                    if part.lower().startswith("https="):
                        srv = part.split("=", 1)[1]
            return "http://" + srv.replace("http://", "").replace("https://", "")
    except Exception:
        pass
    return ""


PROXY = _detect_proxy()
_USE_PROXY_FIRST = False     # 直连失败一次后，后续先走代理，避免每轮白等超时
_PREF_FAILS = 0              # 首选路连续失败次数，满 3 次才换路
_BINANCE_DOWN_AT = 0.0       # 切到 Gate 的时刻，满 1 小时回切试探一次


# 数据源中断告警：连续 N 轮全部品种取数失败就推一条，恢复后再推一条（避免沉默失明）
_FAIL_ROUNDS = 0
_OUTAGE_ON = False


def fetch(symbol, tf, limit=500, retries=2, end_time=None, force=None):
    global BINANCE_OK, _USE_PROXY_FIRST, _PREF_FAILS, _BINANCE_DOWN_AT
    if force == "gate":
        return fetch_gate(symbol, tf, limit, end_time=end_time)
    # 掉到 Gate 满 1 小时回切试探币安，代理恢复后能自己回来
    if not BINANCE_OK and _BINANCE_DOWN_AT and time.time() - _BINANCE_DOWN_AT > 3600:
        BINANCE_OK = True
        _BINANCE_DOWN_AT = 0.0
        log("回切试探 Binance 主源")
    if BINANCE_OK:
        # 路线粘性：首选路保持不动，只有连续 3 次首选失败才换路（避免每轮来回抖）
        if PROXY:
            routes = [PROXY, None] if _USE_PROXY_FIRST else [None, PROXY]
        else:
            routes = [None]
        got, ok_idx = None, None
        for idx, route in enumerate(routes[:2]):
            px = {"http": route, "https": route} if route else None
            try:
                params = dict(symbol=symbol, interval=tf, limit=min(limit, 1500))
                if end_time is not None:
                    params["endTime"] = int(end_time)
                r = requests.get(API, params=params,
                                 timeout=15 if px else 6, proxies=px)
                if r.status_code != 200:
                    time.sleep(1); continue
                k = r.json()
                if not k: break
                df = pd.DataFrame(k, columns=["open_time","open","high","low","close","volume",
                                             "close_time","qv","n","tb","tq","ig"])
                df["dt"] = pd.to_datetime(df["open_time"], unit="ms", utc=True).dt.tz_convert(CST)
                for c in ["open","high","low","close","volume"]:
                    df[c] = df[c].astype(float)
                _d = df[["dt","open","high","low","close","volume"]].set_index("dt")
                if end_time is None:   # 只有“取最新”那一次末根才是未收盘K线；翻页取历史时末根已收盘，必须保留
                    _d = _d.iloc[:-1]
                if len(_d) > 0:
                    got, ok_idx = _d, idx
                    break
            except Exception:
                time.sleep(1)
        if got is not None:
            if ok_idx == 0:
                _PREF_FAILS = 0
            else:
                _PREF_FAILS += 1
                if _PREF_FAILS >= 3:
                    _USE_PROXY_FIRST = not _USE_PROXY_FIRST
                    _PREF_FAILS = 0
                    log(f"数据源换路：首选连挂 3 次，改为{'走代理' if _USE_PROXY_FIRST else '直连'}")
            got.attrs["source"] = "binance"
            return got
        if force == "binance":
            return None
        BINANCE_OK = False
        _BINANCE_DOWN_AT = time.time()
        log("Binance 直连与代理均失败，已切换到 Gate.io 永续备用源")
    if force == "binance":
        return None
    return fetch_gate(symbol, tf, limit, end_time=end_time)


GATE_API = "https://api.gateio.ws/api/v4/futures/usdt/candlesticks"


def fetch_gate(symbol, tf, limit=500, retries=3, end_time=None):
    contract = symbol.replace("USDT", "_USDT")
    # 修复：本机直连 Gate 常超时，备用源必须也能走代理，否则"切 Gate"等于没切
    routes = [PROXY, None] if PROXY else [None]
    for _ in range(max(retries, len(routes) * 2)):
        route = routes[_ % len(routes)]
        px = {"http": route, "https": route} if route else None
        try:
            params = dict(contract=contract, interval=tf, limit=min(limit, 1000))
            if end_time is not None:
                params["to"] = int(end_time // 1000)
            r = requests.get(GATE_API, params=params, timeout=12, proxies=px)
            if r.status_code != 200:
                time.sleep(2); continue
            k = r.json()
            if not k:
                time.sleep(2); continue
            df = pd.DataFrame(k)
            df["dt"] = pd.to_datetime(df["t"].astype("int64"), unit="s", utc=True).dt.tz_convert(CST)
            df = df.rename(columns={"o": "open", "h": "high", "l": "low", "c": "close", "v": "volume"})
            for c in ["open", "high", "low", "close", "volume"]:
                df[c] = df[c].astype(float)
            df = df.sort_values("dt")
            out = df[["dt", "open", "high", "low", "close", "volume"]].set_index("dt")
            if end_time is None:
                out = out.iloc[:-1]
            if len(out) == 0:
                continue
            out.attrs["source"] = "gate"
            return out
        except Exception:
            time.sleep(2)
    return None


_HIST_CACHE = {}          # (symbol, tf) -> DataFrame，进程内历史缓存（重启后自动重建）


def get_hist(sym, tf, limit, force=None):
    """带缓存的历史取数：缓存命中就只拉最近 60 根做增量拼接；拉不到尾部时返回 None（绝不用过期数据出信号）。"""
    key = (sym, tf)
    cached = _HIST_CACHE.get(key)
    if cached is not None and len(cached) >= min(limit, 200):
        tail = fetch(sym, tf, 60, force=force)
        if tail is not None and len(tail) > 0:
            src0 = cached.attrs.get("source")
            src1 = tail.attrs.get("source")
            if src0 and src1 and src0 != src1:
                d = fetch_hist(sym, tf, limit, force=force)     # 换源了，整段重建，避免两个交易所价格混拼
            else:
                d = pd.concat([cached, tail])
                d = d[~d.index.duplicated(keep="last")].sort_index().iloc[-limit:]
                d.attrs["source"] = src1 or src0 or "unknown"
        else:
            return None
    else:
        d = fetch_hist(sym, tf, limit, force=force)
    if d is not None and len(d) > 0:
        _HIST_CACHE[key] = d
    return d


def fetch_hist(symbol, tf, limit, force=None):
    """取最近 limit 根 K 线；单页上限 1000，超过就按 endTime 往前翻页拼起来（1 年 4H ≈ 2190 根）。
    force=binance/gate 时同一轮所有分页强制同一交易所，避免混源。"""
    parts, got, end, src = [], 0, None, force
    while got < limit:
        n = min(1000, limit - got)
        d = None
        for _try in range(3):          # 单页抖动重试，避免 2400 根历史因一次网络抖动整体作废
            d = fetch(symbol, tf, n, end_time=end, force=src)
            if d is not None and len(d) > 0:
                break
            time.sleep(1 + _try)
        if d is None or len(d) == 0:
            if parts:
                return None          # 翻页中途失败就整轮作废，交给上层整体切源重取
            break
        s = d.attrs.get("source")
        if src is None:
            src = s
        elif s != src:
            return None
        parts.append(d); got += len(d)
        if len(d) < n - 1:      # Binance 会丢掉未收盘的那一根，少 1 根算正常；再少就是翻到头了
            break
        end = int(d.index[0].value // 10**6) - 1
        time.sleep(0.12)
    if not parts:
        return None
    out = pd.concat(parts).sort_index()
    out = out[~out.index.duplicated(keep="last")]
    out.attrs["source"] = src or "unknown"
    return out


def find_fvgs(df, min_pct):
    out = []
    h, l = df["high"].values, df["low"].values
    for i in range(2, len(df)):
        if l[i-2] > h[i]:
            top, bot = l[i-2], h[i]
            if (top-bot)/bot >= min_pct:
                out.append(dict(i=i, kind="bearish", top=top, bottom=bot,
                                born=df.index[i], width=(top-bot)/bot*100))
        elif h[i-2] < l[i]:
            bot, top = h[i-2], l[i]
            if (top-bot)/bot >= min_pct:
                out.append(dict(i=i, kind="bullish", top=top, bottom=bot,
                                born=df.index[i], width=(top-bot)/bot*100))
    return out


def gap_mean_pct(df4, days=365):
    """最近 days 天 4H FVG 宽度的算术平均值（百分数，如 0.37 表示 0.37%）；样本不足返回 None。"""
    if df4 is None or len(df4) < 3:
        return None
    cut = df4.index[-1] - pd.Timedelta(days=days)
    sub = df4[df4.index >= cut]
    if len(sub) < 3:
        return None
    fvgs = find_fvgs(sub, 0.0)
    if not fvgs:
        return None
    return float(np.mean([f["width"] for f in fvgs]))


def add_pct_for(sym, cfg):
    """该品种的加点：股票类永续 stock_add_pct（0.2），其余（虚拟币等）avg_add_pct（0.2）。"""
    stocks = [x.upper() for x in cfg.get("stock_symbols", [])]
    if sym and sym.upper() in stocks:
        return cfg.get("stock_add_pct", 0.2)
    return cfg.get("avg_add_pct", 0.2)


def symbol_min_gap(df4, cfg, sym=None):
    """该品种 4H FVG 的最小宽度（比例）与均值（百分数）。
    规则：近 avg_days 天 FVG 宽度算术平均 + 加点；无样本回退 min_gap_pct。"""
    avg = gap_mean_pct(df4, cfg.get("avg_days", 365))
    if avg is None:
        return cfg["min_gap_pct"], None
    return (avg + add_pct_for(sym, cfg)) / 100.0, avg


def eligible_fvgs(d4, cfg, sym=None):
    """逐缺口按出生时点往前 avg_days 天的均值 + 加点判定，避免用当前阈值回头改历史缺口。"""
    raw = find_fvgs(d4, 0.0)
    if not raw:
        return []
    days = cfg.get("avg_days", 365)
    addp = add_pct_for(sym, cfg)
    fallback_pct = cfg["min_gap_pct"] * 100
    born = pd.DatetimeIndex([f["born"] for f in raw])
    widths = np.array([f["width"] for f in raw], dtype=float)
    out = []
    for f in raw:
        t = f["born"]
        w = widths[(born >= t - pd.Timedelta(days=days)) & (born <= t)]
        thr_pct = float(np.mean(w)) + addp if len(w) else fallback_pct
        if f["width"] >= thr_pct:
            out.append(f)
    return out


def trend_ok(d4, ts, sgn, cfg):
    """v6.0 4H 趋势过滤：取信号时点前最近一根已收盘 4H（索引 <= ts-4h），
    做多要求 close > SMA(trend_ma)，做空要求 close < SMA(trend_ma)。d4 只含已收盘 4H。"""
    if not cfg.get("trend_filter", True):
        return True, None
    n = int(cfg.get("trend_ma", 200))
    if d4 is None or len(d4) < n:
        return False, None
    cut = pd.Timestamp(ts) - pd.Timedelta(hours=4)
    sub = d4[d4.index <= cut]
    if len(sub) < n:
        return False, None
    sma = float(sub["close"].iloc[-n:].mean())
    close = float(sub["close"].iloc[-1])
    ok = (close > sma) if sgn > 0 else (close < sma)
    return ok, dict(close=close, sma=sma)


def expire_time(df4, fvg):
    """返回缺口被 4H 实体收盘穿透远端的时间；永不失效则返回一个极远时间。
    用于回测时点判断：只看信号发生时缺口是否还活着，不看它后来死没死。"""
    top, bot, kind = fvg["top"], fvg["bottom"], fvg["kind"]
    sub = df4[df4.index > fvg["born"]]
    c = sub["close"].values
    hit = (c < bot) if kind == "bullish" else (c > top)
    idx = np.flatnonzero(hit)
    if len(idx) == 0:
        return df4.index[-1] + pd.Timedelta(days=36500)
    return sub.index[idx[0]]


def is_valid(df4, fvg):
    """4H 实体收盘是否已穿透远端 -> 失效（实时用，df4 只到当前时刻）
    注意：回测/统计不要用它做全期过滤，会引入未来函数，改用 expire_time。"""
    top, bot, kind = fvg["top"], fvg["bottom"], fvg["kind"]
    sub = df4[df4.index > fvg["born"]]
    c = sub["close"].values
    if kind == "bullish":
        return not (c < bot).any()
    return not (c > top).any()


def check_levels(df5, df15, fvg, cfg):
    """
    返回各级信号"首次发生"的时点：
      l1_time / l1_rows_from_end / l1_close : 5m 首次回到缺口区间
      l2_time / l2_rows_from_end / l2_price : 15m 首次回踩缺口一半（中点 l2_retrace_ratio）
      l3 : 三级信号（含挂单价/止损位所需数据），没有则 None
    """
    top, bot, kind = fvg["top"], fvg["bottom"], fvg["kind"]
    res = dict(l1_time=None, l1_rows_from_end=None, l1_close=None,
               l2_time=None, l2_rows_from_end=None, l2_price=None, l2_events=[], l3=None)

    # ---- L1：5m 首次进入缺口（必须在缺口 4H 右根收盘确认之后，避免用未收盘 4H 的临时缺口）----
    confirm_time = fvg["born"] + pd.Timedelta(hours=4)
    sub5 = df5[df5.index >= confirm_time]
    if len(sub5) >= 2:
        h5 = sub5["high"].values; l5 = sub5["low"].values; c5 = sub5["close"].values
        n5 = len(sub5)
        for j in range(n5):
            if l5[j] <= top and h5[j] >= bot:
                res.update(l1_time=sub5.index[j], l1_rows_from_end=n5 - 1 - j, l1_close=c5[j])
                break

    # ---- L2 / L3：15m（v5.7：缺口右根 4H 收盘 born+4h 确认后才开始找，确认前的 15m 不参与，与回测一致）----
    sub = df15[df15.index >= confirm_time]
    if len(sub) < cfg["consec_bars"] + 1: return res
    h = sub["high"].values; l = sub["low"].values; c = sub["close"].values
    n = len(sub); k = cfg["consec_bars"]

    # ---- L2（v5.7）：价格先回到缺口区（L1），之后至少回踩缺口一半（中点）才算，只记这一回的第一次 ----
    # 多头门槛 mid=(bot+top)/2，15m low<=mid；空头镜像 high>=mid。原 near_far_pct 远端 2% 已废弃。
    retrace = cfg.get("l2_retrace_ratio", 0.5)
    mid = bot + (top - bot) * retrace
    sep = cfg.get("l2_visit_gap_bars", 8)
    in_zone = (l <= top) & (h >= bot)
    zone_idx = int(np.argmax(in_zone)) if in_zone.any() else n   # 首次回到缺口区的 15m 序号
    hits = []
    last_j = -10 ** 9
    for j in range(zone_idx, n):
        hit = (l[j] <= mid) if kind == "bullish" else (h[j] >= mid)
        if not hit: continue
        if j - last_j > sep:                      # 隔开 sep 根以上算新的一回
            hits.append(dict(time=sub.index[j], price=c[j], rows_from_end=n - 1 - j, idx=j, mid=float(mid)))
        last_j = j
    res["l2_events"] = hits
    if hits:
        res.update(l2_time=hits[0]["time"], l2_rows_from_end=hits[0]["rows_from_end"],
                   l2_price=hits[0]["price"])

    # ---- L3：二级信号之后，15m 连续 consec_bars 根收盘同向 ----
    hit_idx = [e["idx"] for e in hits]
    for j in range(k-1, n):
        s = j - k + 1                              # 四连第一根的序号
        x0 = max(s, 1)   # v5.6：s=0 时没有前置 K 线，从 1 起比较，避免 c[-1] 误取最新一根（未来数据）
        if kind == "bullish":
            if not all(c[x] > c[x-1] for x in range(x0, j+1)): continue
        else:
            if not all(c[x] < c[x-1] for x in range(x0, j+1)): continue

        # 必须已有二级信号：二级在四连第一根之前/当根，且三级距二级不超过窗口
        if not any(e <= s and j - e <= cfg["l2_to_l3_max_bars"] for e in hit_idx):
            continue
        # 止损参照（v5.5）：L1（15m 首次回区 zone_idx）→ 首次 L2（hits[0]）之间的区间极值影线
        # 做多取该区间最低 low、做空取最高 high，再外 stop_buffer；能走到这里说明已有 L2（上面已要求 hit_idx）
        # v5.6：与实盘对齐，hits 为空或 h0<zone_idx 时退回四连区间兜底，避免从数组开头 0 取无关历史极值
        h0 = hits[0]["idx"] if hits else None
        if h0 is not None and h0 >= zone_idx:
            stop_wick = l[zone_idx:h0+1].min() if kind == "bullish" else h[zone_idx:h0+1].max()
        else:
            zi = zone_idx if zone_idx <= j else s
            stop_wick = l[zi:j+1].min() if kind == "bullish" else h[zi:j+1].max()
        res["l3"] = dict(time=sub.index[j], close=c[j],
                         bar_low=l[j], bar_high=h[j],              # 第四根 15m 的高低点（挂单位置）
                         first_low=l[s], first_high=h[s],          # 四连第一根的低/高点（旧口径，保留）
                         stop_wick=float(stop_wick),               # L1→首次L2 区间极值影线（多=最低 low / 空=最高 high）
                         rows_from_end=n-j)
        break
    return res


def check_signal(df5, df15, fvg, cfg):
    """兼容旧接口：(三级信号, 是否发生过一级回区)"""
    r = check_levels(df5, df15, fvg, cfg)
    return r["l3"], r["l1_time"] is not None


def push(text):
    if CFG.get("dry_run"):
        log("[dry_run] 不推送"); return True
    if not WEBHOOK:
        log("未配置 FVG_WEBHOOK，本次不推送（内容见下行）"); log(text.replace("\n", " | ")); return False
    try:
        r = requests.post(WEBHOOK, json={"msgtype": "markdown", "markdown": {"content": text}}, timeout=15)
        j = r.json(); ok = j.get("errcode") == 0
        log(f"推送{'成功' if ok else '失败'} {j}")
        return ok
    except Exception as e:
        log(f"推送异常 {e}"); return False


def _prune_l2(st, keep_days=3):
    """清掉 pushed_l2 里超过 keep_days 天的事件记录（只删带时间戳的），防止状态文件无限膨胀。
    老事件远超 2 根 15m 的新鲜窗口，删了只会被静默重新登记，不会补推。"""
    from datetime import datetime, timedelta
    cut = datetime.now(CST) - timedelta(days=keep_days)
    out, dropped = [], 0
    for k in st.get("pushed_l2", []):
        parts = k.split("|")
        if len(parts) < 5:          # SYM|kind|born|L2 这种缺口级标记，保留
            out.append(k); continue
        try:
            t = datetime.fromisoformat(parts[4])
            if t < cut:
                dropped += 1; continue
        except Exception:
            pass
        out.append(k)
    st["pushed_l2"] = out
    return dropped


STATE_VERSION = "v6.2-r2"      # 与旧版本 state 区分；不一致就自动重新归档，避免旧缺口被当成新信号重推


def load_state():
    st = {"pushed": [], "pushed_l1": [], "pushed_l2": [], "version": ""}
    if os.path.exists(CFG["state_file"]):
        try:
            old = json.load(open(CFG["state_file"], encoding="utf-8"))
            for key in ("pushed", "pushed_l1", "pushed_l2"):
                st[key] = old.get(key, [])
            st["version"] = old.get("version", "")
        except Exception:
            pass
    n = _prune_l2(st)
    if n:
        log(f"状态清理：删除 {n} 条 3 天前的二级事件记录，剩余 {len(st['pushed_l2'])} 条")
    return st


def save_state(st):
    json.dump(st, open(CFG["state_file"], "w", encoding="utf-8"), ensure_ascii=False, indent=1)


def init_state(cfg):
    """全新归档：把当前窗口内所有合格缺口的三级都记为已推，之后只推新信号。"""
    st = {"pushed": [], "pushed_l1": [], "pushed_l2": [], "version": STATE_VERSION}
    n, failed = 0, []
    for sym in cfg["symbols"]:
        d4 = fetch_hist(sym, cfg["tf_fvg"], limit=cfg.get("fvg_hist_bars", 2400))
        if d4 is None:
            failed.append(sym)
            log(f"{sym} 初始化取数失败，跳过（该品种旧缺口可能被当成新信号）")
            continue
        min_pct, med = symbol_min_gap(d4, cfg, sym)
        days = cfg.get("avg_days", 365)
        if med is None:
            log(f"{sym} 近{days}天无 FVG 样本，用回退值 {min_pct*100:.2f}%")
        else:
            log(f"{sym} 最小缺口宽度 {min_pct*100:.2f}%（近{days}天均值 {med:.2f}% + {add_pct_for(sym, cfg):g}%）")
        for f in eligible_fvgs(d4, cfg, sym):
            base = key_of(sym, f)
            for lst, sfx in (("pushed", ""), ("pushed_l1", "|L1"), ("pushed_l2", "|L2")):
                st[lst].append(base + sfx)
            n += 1
    save_state(st)
    log(f"初始化完成：归档 {n} 个缺口（三级都归档），state 版本={STATE_VERSION}"
        + (f"，失败品种 {','.join(failed)}" if failed else "") + "，之后只推新信号")
    return st


def key_of(sym, fvg):
    return f"{sym}|{fvg['kind']}|{fvg['born'].isoformat()}"


_MINPCT_SEEN = {}


def _log_min_pct(sym, avg, min_pct, cfg):
    """最小缺口宽度变化时才写日志，避免每轮刷屏。"""
    addp = add_pct_for(sym, cfg)
    if avg is None:
        tag = f"fallback:{min_pct:.4f}"
    else:
        tag = f"{avg:.2f}+{addp:g}={min_pct*100:.2f}%"
    if _MINPCT_SEEN.get(sym) == tag:
        return
    _MINPCT_SEEN[sym] = tag
    days = cfg.get("avg_days", 365)
    if avg is None:
        log(f"{sym} 近{days}天无 FVG 样本 -> 最小缺口宽度用回退值 {min_pct*100:.2f}%")
    else:
        log(f"{sym} 近{days}天 FVG 宽度均值 {avg:.2f}% + {addp:g}% "
            f"-> 最小缺口宽度 {min_pct*100:.2f}%")


def scan_once(cfg, st):
    global _FAIL_ROUNDS, _OUTAGE_ON
    new = 0
    ok_syms, bad_syms = [], []
    save_state(st)          # 心跳：轮询开始先落一次 state，避免网络慢导致看门狗误判停滞
    for sym in cfg["symbols"]:
        # 同一轮 4H/5m/15m 强制同一交易所，翻页失败整轮换 Gate 重取，避免 Binance/Gate 价格混用
        d4 = d5 = d15 = None
        for attempt in (None, "gate"):
            d4 = get_hist(sym, cfg["tf_fvg"], cfg.get("fvg_hist_bars", 2400), force=attempt)
            if d4 is None:
                continue
            # 修复：15m 窗口必须覆盖缺口最大跟踪期（max_age_bars 90 根 4H = 15 天 = 1440 根 15m）。
            # 原来只取 600 根（6.25 天），出生超过 6 天的缺口看不到 L1/回踩，静默丢单、止损区间也被截断。
            d15 = get_hist(sym, cfg["tf_l3"], 1500, force=attempt)
            if d15 is None:
                d4 = None
                continue
            # 一级推送关掉时不必取 5m（省一次请求）；L1 用 15m 代算，反正不推
            d5 = get_hist(sym, cfg["tf_l1"], 1500, force=attempt) if cfg.get("notify_l1") else d15
            if d5 is not None:
                break
            d4 = d5 = d15 = None
        if d4 is None or d5 is None or d15 is None:
            bad_syms.append(sym)
            log(f"{sym} 数据拉取失败"); continue
        ok_syms.append(sym)

        # 每品种最小缺口宽度 = 该品种近 avg_days 天 4H FVG 宽度均值 + 加点（v6.2 统一 0.2）
        min_pct, med = symbol_min_gap(d4, cfg, sym)
        _log_min_pct(sym, med, min_pct, cfg)

        for f in eligible_fvgs(d4, cfg, sym):
            if len(d4)-1-f["i"] > cfg["max_age_bars"]: continue
            base = key_of(sym, f)
            # 修复：已归档（初始化归档 / 已失效 / 已推过 L3）的缺口，二级也不能再推。
            # 原来二级只查 "base|L2|时间" 事件键，初始化写的 "base|L2" 标记拦不住它，旧缺口会漏推。
            if base in st["pushed"]:
                continue
            sgn = 1 if f["kind"] == "bullish" else -1
            direction = "做多" if f["kind"] == "bullish" else "做空"
            kind_txt = "上涨缺口" if f["kind"] == "bullish" else "下跌缺口"
            # 只做多开关：默认 v6.2 双向（long_only=False），仅开关打开时跳过空头缺口
            if cfg.get("long_only", False) and sgn < 0:
                continue

            # 4H 实体收盘已穿透远端 -> 整个缺口作废，三个级别一起归档
            if not is_valid(d4, f):
                if base not in st["pushed"]: st["pushed"].append(base)
                if (base + "|L1") not in st["pushed_l1"]: st["pushed_l1"].append(base + "|L1")
                if (base + "|L2") not in st["pushed_l2"]: st["pushed_l2"].append(base + "|L2")
                continue

            lv = check_levels(d5, d15, f, cfg)

            # ================= 一级信号：价格回到缺口区间 =================
            if cfg["notify_l1"] and lv["l1_time"] is not None and (base + "|L1") not in st["pushed_l1"]:
                if lv["l1_rows_from_end"] <= cfg["l1_fresh_bars"]:
                    msg = (f"### ⚪ FVG 一级信号 · {sym}\n"
                           f"**{direction}（{kind_txt}）· 价格已回到缺口区间**\n"
                           f"> 缺口 `{f['bottom']:,.4f} ~ {f['top']:,.4f}`（宽 {f['width']:.2f}%）\n"
                           f"> 回区时间：`{lv['l1_time']:%m-%d %H:%M}`　当时价 `{lv['l1_close']:,.4f}`\n"
                           f"> 一级只是回到缺口，还没到缺口一半（中点），先不给挂单价")
                    log(f"{sym} L1 触发 {f['kind']} 缺口 {f['bottom']:.4f}~{f['top']:.4f}")
                    if cfg["notify_enabled"] and push(msg):
                        st["pushed_l1"].append(base + "|L1"); new += 1
                else:
                    st["pushed_l1"].append(base + "|L1")   # 发生太久，只记录不补推

            # ================= 二级信号：回踩缺口一半（中点）（每一回只报第一次）=================
            if cfg["notify_l2"]:
                mid_price = f["bottom"] + (f["top"] - f["bottom"]) * cfg.get("l2_retrace_ratio", 0.5)
                for ev in lv.get("l2_events", []):
                    key2 = f"{base}|L2|{ev['time'].isoformat()}"
                    if key2 in st["pushed_l2"]: continue
                    # v6.0 趋势过滤：L2 只推顺势方向（用 L2 当时最近一根已收盘 4H 判定，而不是用当前时间）
                    if cfg.get("trend_filter", True):
                        _ok_now, _ = trend_ok(d4, ev["time"], sgn, cfg)
                        if not _ok_now:
                            st["pushed_l2"].append(key2)   # 逆势不推，只记录
                            continue
                    if ev["rows_from_end"] <= cfg["l2_fresh_bars"]:
                        msg = (f"### 🟡 FVG 二级信号 · {sym}\n"
                               f"**{direction}（{kind_txt}）· 价格已回踩缺口一半（中点 {cfg['l2_retrace_ratio']*100:g}%）**\n"
                               f"> 缺口 `{f['bottom']:,.4f} ~ {f['top']:,.4f}`（宽 {f['width']:.2f}%）· 中点 `{mid_price:,.4f}`\n"
                               f"> 到达时间：`{ev['time']:%m-%d %H:%M}`　当时价 `{ev['price']:,.4f}`\n"
                               f"> 接下来等 15m 连续 {cfg['consec_bars']} 根同向收盘，出三级信号再给挂单价")
                        log(f"{sym} L2 触发 {f['kind']} 缺口 {f['bottom']:.4f}~{f['top']:.4f} 中点{mid_price:.4f}")
                        if cfg["notify_enabled"] and push(msg):
                            st["pushed_l2"].append(key2); new += 1
                    else:
                        st["pushed_l2"].append(key2)   # 发生太久，只记录不补推

            # ================= 三级信号 =================
            if not cfg["notify_l3"] or base in st["pushed"]:
                continue
            sig = lv["l3"]
            if sig is None: continue

            if sig["rows_from_end"] > cfg["max_signal_age_bars"]:
                st["pushed"].append(base); continue        # 信号太旧，归档

            # 挂单价：第四根 15m 的低点（做多）/ 高点（做空），等回踩成交
            limit_price = sig["bar_low"] if sgn > 0 else sig["bar_high"]
            # 止损（v5.5）：L1→首次L2 区间极值影线（多=最低 low / 空=最高 high），再外 0.2%
            stop = (sig["stop_wick"] * (1 - cfg["stop_buffer"]) if sgn > 0
                    else sig["stop_wick"] * (1 + cfg["stop_buffer"]))
            if (limit_price - stop) * sgn <= 0:
                st["pushed"].append(base); continue

            dist_pct = abs(limit_price - stop) / limit_price
            lev_raw = cfg["risk_pct"] / dist_pct if dist_pct > 0 else cfg["max_leverage"]
            lev = max(1, min(int(round(lev_raw)), cfg["max_leverage"]))
            # v6.0 杠杆过滤 4~10x
            if lev < cfg.get("lev_min", 4) or lev > cfg.get("lev_max", 10):
                log(f"{sym} L3 过滤：杠杆 {lev}x 不在 {cfg.get('lev_min',4)}~{cfg.get('lev_max',10)}x（止损距 {dist_pct*100:.2f}%），归档")
                st["pushed"].append(base); continue
            # v6.0 4H SMA200 趋势过滤（信号确认时点前最近一根已收盘 4H）
            t_ok, t_info = trend_ok(d4, sig["time"], sgn, cfg)
            if not t_ok:
                log(f"{sym} L3 过滤：4H 趋势不满足（close={t_info['close'] if t_info else None} vs SMA{cfg.get('trend_ma',200)}={t_info['sma'] if t_info else None}），归档")
                st["pushed"].append(base); continue
            lev_capped = lev_raw > cfg["max_leverage"]
            notional = cfg["capital"] * lev
            loss_at_stop = notional * dist_pct
            tp = limit_price + sgn * cfg["rr"] * abs(limit_price - stop)
            arrow = "🟢" if f["kind"] == "bullish" else "🔴"
            far = "下沿" if f["kind"] == "bullish" else "上沿"
            msg = (f"### {arrow} FVG 三级信号 · {sym}\n"
                   f"**方向：{direction}**\n"
                   f"> **挂单价：`{limit_price:,.4f}`**（第 4 根 15m {'低点' if sgn>0 else '高点'}，等回踩成交）\n"
                   f"> **止损价：`{stop:,.4f}`**（L1→首次L2 区间{'最低' if sgn>0 else '最高'}影线外 0.2%，距挂单 {dist_pct*100:.2f}%）\n"
                   f"> **建议杠杆：`{lev} 倍`**（{cfg['risk_pct']*100:g}% ÷ {dist_pct*100:.2f}%{('，已封顶 ' + str(cfg['max_leverage']) + 'x') if lev_capped else ''}）\n"
                   f"> 名义 `≈ {notional:,.0f} U`　打到止损亏 `≈ {loss_at_stop:,.0f} U`（本金 {loss_at_stop/cfg['capital']*100:.1f}%）\n"
                   f"> 1:{cfg['rr']:g} 止盈参考：`{tp:,.4f}`\n"
                   f"> 4H 缺口 `{f['bottom']:,.4f} ~ {f['top']:,.4f}`（宽 {f['width']:.2f}%）· 现价 `{sig['close']:,.4f}`\n"
                   f"> 15m 收盘价连续 {cfg['consec_bars']} 根{'涨' if f['kind']=='bullish' else '跌'}确认 · {sig['time']:%m-%d %H:%M}")
            log(f"{sym} L3 触发 {f['kind']} 缺口 {f['bottom']:.4f}~{f['top']:.4f} 现价 {sig['close']:.4f}")
            if cfg["notify_enabled"] and push(msg):
                st["pushed"].append(base); new += 1

    # ================= 数据源中断告警（全部品种取不到就算瞎了） =================
    if not ok_syms:
        _FAIL_ROUNDS += 1
        mins = _FAIL_ROUNDS * cfg["scan_interval"] // 60
        if _FAIL_ROUNDS >= cfg.get("data_fail_alert_rounds", 3) and not _OUTAGE_ON:
            _OUTAGE_ON = True
            log(f"数据源中断：连续 {_FAIL_ROUNDS} 轮全部品种失败，发告警")
            if cfg["notify_enabled"]:
                push(f"### ⚠️ 数据源中断\n"
                     f"**监控现在取不到任何 K 线，等于瞎了**\n"
                     f"> 连续 `{_FAIL_ROUNDS}` 轮（约 `{mins}` 分钟）全部 `{len(cfg['symbols'])}` 个品种拉取失败\n"
                     f"> 币安合约接口与 Gate 备用源都没响应，请检查网络/路由器；恢复后会自动再推一条")
        elif _FAIL_ROUNDS < cfg.get("data_fail_alert_rounds", 3):
            log(f"本轮全部品种取数失败（第 {_FAIL_ROUNDS} 轮，暂不告警）")
    else:
        if _OUTAGE_ON:
            log(f"数据源恢复（中断约 {_FAIL_ROUNDS * cfg['scan_interval'] // 60} 分钟）")
            if cfg["notify_enabled"]:
                push(f"### ✅ 数据源已恢复\n"
                     f"> 中断约 `{_FAIL_ROUNDS * cfg['scan_interval'] // 60}` 分钟，现已恢复取数\n"
                     f"> 本轮正常 `{len(ok_syms)}/{len(cfg['symbols'])}` 个品种")
        elif bad_syms:
            log(f"部分品种取数失败：{','.join(bad_syms)}")
        _OUTAGE_ON = False
        _FAIL_ROUNDS = 0

    for key in ("pushed", "pushed_l1", "pushed_l2"):
        # 修复：9 个品种各约 300 个历史缺口，500 条上限会把先扫的品种(BTC/ETH…)归档键挤掉，
        # 切换后它们的旧缺口会被当成新信号重推。放宽到 20000 条。
        st[key] = st[key][-20000:]
    save_state(st)
    return new


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "loop"

    if mode == "test":
        if not WEBHOOK:
            print("!! 还没配置企业微信 Webhook，消息发不出去。")
            print("   任选一种：")
            print('   1) 环境变量：setx FVG_WEBHOOK "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=你的key"')
            print(f'   2) 在 {ROOT} 建 .env 文件，写一行：FVG_WEBHOOK=https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=你的key')
            sys.exit(1)
        names = " · ".join(s.replace("USDT", "") for s in CFG["symbols"])
        ok = push(f"### ✅ FVG 信号监控 v6.2\n> 4H 缺口(≥近1年均值+统一+0.2%) + L2回踩缺口一半(中点) + 仅推缺口确认后新形成L3 + L2后15m连续{CFG['consec_bars']}根收盘确认 + 止损L1→首次L2区间极值外0.2% + 趋势SMA200同向 + 多空双向 + 杠杆4~10x + 1:{CFG['rr']:g}\n> {names}")
        sys.exit(0 if ok else 1)

    if mode == "init":
        init_state(CFG)
        sys.exit(0)

    if mode == "once":
        st = load_state(); n = scan_once(CFG, st)
        log(f"单次扫描完成，新信号 {n} 个"); sys.exit(0)

    if mode == "loop":
        lock = acquire_single_instance()
        if lock is None:
            log("已有实例在运行，本次退出"); sys.exit(0)
        log("="*60); log(f"FVG 信号监控 v6.2 启动（4H缺口≥近1年均值+统一+0.2% + L2回踩缺口一半中点 + 仅推缺口确认后新形成L3 + L2后15m连续{CFG['consec_bars']}根收盘确认 + 止损L1→首次L2区间极值外0.2% + 趋势SMA200同向 + 多空双向 + 杠杆4~10x + 1:{CFG['rr']:g}，5分钟一轮）")
        log(f"推送开关：总开关={CFG['notify_enabled']}　一级={CFG['notify_l1']}　二级={CFG['notify_l2']}　三级={CFG['notify_l3']}")
        if not WEBHOOK:
            log("!! 警告：没有配置 FVG_WEBHOOK，信号只会写日志、不会推送。"
                "配置方法见 SKILL.md 或 references/operations.md")
        st = load_state()
        if st.get("version") != STATE_VERSION:
            log(f"state 版本={st.get('version') or '未知'}，与脚本 {STATE_VERSION} 不一致 -> 自动重新归档历史缺口")
            st = init_state(CFG)
        while True:
            try:
                n = scan_once(CFG, st)
                if n: log(f"本轮推送 {n} 条")
            except Exception as e:
                log(f"扫描异常 {e}")
            time.sleep(CFG["scan_interval"])
