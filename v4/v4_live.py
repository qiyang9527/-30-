# -*- coding: utf-8 -*-
"""
FVG V4 三级信号实时监控器（修复版，实盘/研究共用 v4_core 规则）
================================================================
标的：BTC / ETH / SOL / BNB USDT 永续
规则（与 v4_core.py 完全一致）：
  - 4H FVG 宽度固定 >= 2%
  - FVG 右根 4H 收盘 born+4h 后才确认
  - 确认后价格首次回到缺口区 -> L1
  - 回到缺口区后，最近 32 根 15m 内到过缺口远端 2% 以内 -> L2（推送）
  - L2 之后 15m 连续 K=4 根同向收盘确认，第 4 根收盘 -> L3（推送）
  - 挂单价 = 第 4 根 15m 低点(多)/高点(空)
  - 止损 = 确认后→L3 第 4 根的区间极值影线外 0.2%
  - 止盈 = 1:3，单笔风险 5% 权益，杠杆 1~20x
  - 同品种串行，不重复持仓
  - 全程只用已收盘 K 线；缺失/断档/过期不推送
推送 webhook 从环境变量 FVG_WEBHOOK 或 D:\\Projects\\quant\\fvg_webhook.txt 读取（不写进仓库）。
运行：python v4_live.py [test|init|once|loop]
"""
from __future__ import annotations

import json
import os
import socket
import sys
import time
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import requests

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
try:
    from v4_core import (V4Config, build_candidates, find_fvgs, find_v4_signal,
                         gap_expiry, to_cst_naive)
except Exception:
    # 兼容脚本被单独放到 D:\Projects\quant 的情况
    if r"D:\Projects\quant" not in sys.path:
        sys.path.insert(0, r"D:\Projects\quant")
    from v4_core import (V4Config, build_candidates, find_fvgs, find_v4_signal,
                         gap_expiry, to_cst_naive)

API = "https://fapi.binance.com/fapi/v1/klines"
GATE_API = "https://api.gateio.ws/api/v4/futures/usdt/candlesticks"
CST = timezone(timedelta(hours=8))
LOCK_PORT = 59991


def _load_webhook() -> str:
    w = (os.environ.get("FVG_WEBHOOK") or "").strip()
    if w:
        return w
    for fp in (os.path.join(HERE, "fvg_webhook.txt"),
               r"D:\Projects\quant\fvg_webhook.txt"):
        try:
            if os.path.exists(fp):
                return open(fp, encoding="utf-8").read().strip()
        except Exception:
            pass
    return ""


WEBHOOK = _load_webhook()

CFG = dict(
    symbols=["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT"],
    blacklist=["DOGEUSDT"],
    tf_fvg="4h",
    tf_l3="15m",
    min_gap_pct=0.02,          # V4 固定 2%
    near_far_pct=0.02,         # V4 L2：远端 2% 内
    max_age_bars=90,           # V4 缺口最长跟踪 90 根 4H
    consec_bars=4,
    max_wait_15m=32,
    max_signal_age_bars=2,     # L3 只推最近 2 根 15m 内新形成的
    l2_fresh_bars=2,           # L2 只推最近 2 根 15m 内新形成的
    stop_buffer=0.002,
    rr=3.0,
    capital=1000.0,
    risk_pct=0.05,
    max_leverage=20,
    d4_bars=400,
    d15_bars=1800,
    scan_interval=300,
    dry_run=(os.environ.get("FVG_DRY_RUN") == "1"),
    notify_enabled=True,
    notify_l2=True,
    notify_l3=True,
    state_file=os.environ.get("FVG_STATE_FILE", r"D:\Projects\quant\signals_v4_state.json"),
    log_file=os.environ.get("FVG_LOG_FILE", r"D:\Projects\quant\logs\fvg_v4.log"),
)
CFG["symbols"] = [s for s in CFG["symbols"] if s not in set(CFG["blacklist"])]
os.makedirs(os.path.dirname(CFG["log_file"]), exist_ok=True)
os.makedirs(os.path.dirname(CFG["state_file"]), exist_ok=True)


def log(msg: str):
    line = f"[{datetime.now(CST):%Y-%m-%d %H:%M:%S}] {msg}"
    try:
        print(line)
    except Exception:
        pass
    try:
        with open(CFG["log_file"], "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def acquire_single_instance():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", LOCK_PORT))
        s.listen(1)
        return s
    except OSError:
        return None


def _tf_delta(tf: str) -> pd.Timedelta:
    return {"15m": pd.Timedelta(minutes=15), "1h": pd.Timedelta(hours=1),
            "4h": pd.Timedelta(hours=4)}.get(tf, pd.Timedelta(hours=4))


def _closed_only(df: pd.DataFrame, tf: str) -> pd.DataFrame:
    """只保留已经收盘的 K 线（不用系统时间之前未走完的当前 bar）。"""
    if df is None or len(df) == 0:
        return None
    out = df.copy()
    out.index = to_cst_naive(out.index)
    now = pd.Timestamp.now("Asia/Shanghai").tz_localize(None)
    out = out[out.index + _tf_delta(tf) <= now].sort_index()
    out = out[~out.index.duplicated(keep="last")]
    return out if len(out) else None


def _parse_binance(k, tf):
    df = pd.DataFrame(k, columns=["open_time", "open", "high", "low", "close", "volume",
                                  "close_time", "qv", "n", "tb", "tq", "ig"])
    df["dt"] = pd.to_datetime(df["open_time"], unit="ms", utc=True).dt.tz_convert(CST)
    for c in ["open", "high", "low", "close", "volume"]:
        df[c] = df[c].astype(float)
    df = df[["dt", "open", "high", "low", "close", "volume"]].set_index("dt")
    out = _closed_only(df, tf)
    if out is not None:
        out.attrs["source"] = "binance"
    return out


def fetch_binance_page(symbol, tf, limit, end_time=None):
    params = dict(symbol=symbol, interval=tf, limit=min(int(limit), 1500))
    if end_time is not None:
        params["endTime"] = int(end_time)
    try:
        r = requests.get(API, params=params, timeout=12)
        if r.status_code != 200:
            return None
        k = r.json()
        if not k:
            return None
        return _parse_binance(k, tf)
    except Exception:
        return None


def fetch_gate_page(symbol, tf, limit, end_time=None):
    contract = symbol.replace("USDT", "_USDT")
    params = dict(contract=contract, interval=tf, limit=min(int(limit), 1000))
    if end_time is not None:
        params["to"] = int(int(end_time) // 1000)
    for _ in range(2):
        try:
            r = requests.get(GATE_API, params=params, timeout=15)
            if r.status_code != 200:
                time.sleep(1)
                continue
            k = r.json()
            if not k:
                return None
            df = pd.DataFrame(k)
            df["dt"] = pd.to_datetime(df["t"].astype("int64"), unit="s", utc=True).dt.tz_convert(CST)
            df = df.rename(columns={"o": "open", "h": "high", "l": "low", "c": "close", "v": "volume"})
            for c in ["open", "high", "low", "close", "volume"]:
                df[c] = df[c].astype(float)
            out = _closed_only(df.sort_values("dt")[["dt", "open", "high", "low", "close", "volume"]].set_index("dt"), tf)
            if out is not None:
                out.attrs["source"] = "gate"
            return out
        except Exception:
            time.sleep(1)
    return None


def fetch_hist_source(symbol: str, tf: str, limit: int, source: str):
    """同一数据源翻页拉取历史，返回 attrs['source']=source 的连续 DataFrame。"""
    page_fn = fetch_binance_page if source == "binance" else fetch_gate_page
    parts, got, end = [], 0, None
    while got < limit:
        n = min(1000, limit - got)
        d = page_fn(symbol, tf, n, end_time=end)
        if d is None or len(d) == 0:
            break
        parts.append(d)
        got += len(d)
        if len(d) < n - 1:
            break
        end = int(pd.Timestamp(d.index[0]).value // 10**6) - 1
        time.sleep(0.08)
    if not parts:
        return None
    out = pd.concat(parts).sort_index()
    out = out[~out.index.duplicated(keep="last")]
    out.attrs["source"] = source
    return out


BINANCE_OK = True
_BINANCE_DOWN_AT = 0.0


def fetch_bundle(symbol: str):
    """同一轮同一品种的 4H 和 15m 必须来自同一个交易所，不能混源。"""
    global BINANCE_OK, _BINANCE_DOWN_AT
    if not BINANCE_OK and _BINANCE_DOWN_AT and time.time() - _BINANCE_DOWN_AT > 3600:
        BINANCE_OK = True
        _BINANCE_DOWN_AT = 0.0
        log("回切试探 Binance 主源")
    if BINANCE_OK:
        d4 = fetch_hist_source(symbol, CFG["tf_fvg"], CFG["d4_bars"], "binance")
        d15 = fetch_hist_source(symbol, CFG["tf_l3"], CFG["d15_bars"], "binance")
        if d4 is not None and d15 is not None and len(d4) >= 100 and len(d15) >= 500:
            return d4, d15
        BINANCE_OK = False
        _BINANCE_DOWN_AT = time.time()
        log("Binance 取数失败或不完整，整品种切 Gate.io 备用源重取")
    d4 = fetch_hist_source(symbol, CFG["tf_fvg"], CFG["d4_bars"], "gate")
    d15 = fetch_hist_source(symbol, CFG["tf_l3"], CFG["d15_bars"], "gate")
    if d4 is None or d15 is None or len(d4) < 100 or len(d15) < 500:
        return None, None
    return d4, d15


def push(text: str) -> bool:
    if CFG.get("dry_run"):
        log("[dry_run] 不真正推送")
        return True
    if not WEBHOOK:
        log("未配置 FVG_WEBHOOK / fvg_webhook.txt，无法推送")
        return False
    try:
        r = requests.post(WEBHOOK, json={"msgtype": "markdown", "markdown": {"content": text}}, timeout=15)
        j = r.json()
        ok = j.get("errcode") == 0
        log(f"推送{'成功' if ok else '失败'} {j}")
        return ok
    except Exception as e:
        log(f"推送异常 {e}")
        return False


def load_state() -> dict:
    if not os.path.exists(CFG["state_file"]):
        return {"version": "v4_fixed", "pushed": [], "pushed_l1": [], "pushed_l2": []}
    try:
        old = json.load(open(CFG["state_file"], encoding="utf-8"))
        if old.get("version") != "v4_fixed":
            # 旧版本 v6.2 状态不混用
            return {"version": "v4_fixed", "pushed": [], "pushed_l1": [], "pushed_l2": []}
        return {"version": "v4_fixed",
                "pushed": list(old.get("pushed", [])),
                "pushed_l1": list(old.get("pushed_l1", [])),
                "pushed_l2": list(old.get("pushed_l2", []))}
    except Exception:
        return {"version": "v4_fixed", "pushed": [], "pushed_l1": [], "pushed_l2": []}


def save_state(st: dict):
    for k in ("pushed", "pushed_l1", "pushed_l2"):
        st[k] = st.get(k, [])[-800:]
    tmp = CFG["state_file"] + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)
    os.replace(tmp, CFG["state_file"])


def _core_cfg() -> V4Config:
    return V4Config(
        min_gap_pct=CFG["min_gap_pct"], near_far_pct=CFG["near_far_pct"],
        k_consec=CFG["consec_bars"], max_wait_15m=CFG["max_wait_15m"],
        wait_bars_15m=32, max_hold_15m=480, max_age_4h=CFG["max_age_bars"],
        stop_buf=CFG["stop_buffer"], rr=CFG["rr"], risk_pct=CFG["risk_pct"],
        max_leverage=CFG["max_leverage"], capital=CFG["capital"],
    )


def analyze_live_gap(df15: pd.DataFrame, fvg: dict, expire: pd.Timestamp, cfg: V4Config):
    """实时返回该缺口当前的 L1/L2 时点（只用已收盘 15m）。"""
    T = df15.index
    step = pd.Timedelta(minutes=15)
    start = int(np.searchsorted(T.values, np.datetime64(fvg["confirm"]), side="left"))
    end = int(np.searchsorted(T.values, np.datetime64(expire), side="left"))
    while end > start and T[end - 1] + step >= expire:
        end -= 1
    if end <= start:
        return None, None
    L = df15["low"].to_numpy(dtype=float)
    H = df15["high"].to_numpy(dtype=float)
    top, bot, kind = fvg["top"], fvg["bottom"], fvg["kind"]
    sgn = 1 if kind == "bullish" else -1
    zone_rel = (L[start:end] <= top) & (H[start:end] >= bot)
    if not zone_rel.any():
        return None, None
    zone_idx = start + int(np.argmax(zone_rel))
    far_line = bot * (1.0 + cfg.near_far_pct) if sgn > 0 else top * (1.0 - cfg.near_far_pct)
    far = (L[zone_idx:end] <= far_line) if sgn > 0 else (H[zone_idx:end] >= far_line)
    l2_idx = None
    if far.any():
        l2_idx = zone_idx + int(np.argmax(far))
    return zone_idx, l2_idx


def scan_once(st: dict) -> int:
    new = 0
    core_cfg = _core_cfg()
    ok_syms, bad_syms = [], []
    for sym in CFG["symbols"]:
        d4, d15 = fetch_bundle(sym)
        if d4 is None or d15 is None:
            bad_syms.append(sym)
            log(f"{sym} 数据拉取失败")
            continue
        # 数据新鲜度：最近一根已收盘 15m 不能落后超过 45 分钟，否则不推避免旧信号
        now_cst = pd.Timestamp.now("Asia/Shanghai").tz_localize(None)
        last_close = d15.index[-1] + pd.Timedelta(minutes=15)
        if now_cst - last_close > pd.Timedelta(minutes=45):
            bad_syms.append(sym)
            log(f"{sym} 15m 数据过旧，最后收盘 {last_close}，跳过本轮")
            continue
        ok_syms.append(sym)
        src = d4.attrs.get("source", "?")
        d4.index = to_cst_naive(d4.index)
        d15.index = to_cst_naive(d15.index)
        close_step = pd.Timedelta(minutes=15)

        # 当前活缺口 + L1/L2
        for f in find_fvgs(d4, CFG["min_gap_pct"]):
            if f["confirm"] >= d15.index[-1]:
                continue
            expire = gap_expiry(d4, f, core_cfg)
            now_close = d15.index[-1] + close_step
            if expire <= now_close:
                continue  # 已失效或超过 90 根 4H，不再处理
            base = f"{sym}|{f['kind']}|{pd.Timestamp(f['born']).isoformat()}"
            direction = "做多" if f["kind"] == "bullish" else "做空"
            kind_txt = "上涨缺口" if f["kind"] == "bullish" else "下跌缺口"
            sgn = 1 if f["kind"] == "bullish" else -1
            zone_idx, l2_idx = analyze_live_gap(d15, f, expire, core_cfg)

            # L1 只记状态，不推送
            if zone_idx is not None and base not in st["pushed_l1"]:
                st["pushed_l1"].append(base)

            # L2 推送（每个缺口只推第一次进入远端 2% 内）
            if CFG["notify_l2"] and l2_idx is not None and base not in st["pushed_l2"]:
                rows_from_end = len(d15) - 1 - l2_idx
                far_price = f["bottom"] * (1 + CFG["near_far_pct"]) if sgn > 0 else f["top"] * (1 - CFG["near_far_pct"])
                if rows_from_end <= CFG["l2_fresh_bars"]:
                    t_l2 = d15.index[l2_idx]
                    px_l2 = float(d15["close"].iloc[l2_idx])
                    msg = (f"### 🟡 FVG-V4 二级信号 · {sym}\n"
                           f"**{direction}（{kind_txt}）· 已到缺口远端 2% 内**\n"
                           f"> 缺口 `{f['bottom']:,.4f} ~ {f['top']:,.4f}`（宽 {f['width']:.2f}%）\n"
                           f"> 远端触发线 `{far_price:,.4f}`　到达时间 `{t_l2:%m-%d %H:%M}`　当时价 `{px_l2:,.4f}`\n"
                           f"> 接下来等 15m 连续 {CFG['consec_bars']} 根同向收盘，出三级再给挂单价/止损")
                    log(f"{sym} V4-L2 {f['kind']} 缺口 {f['bottom']:.4f}~{f['top']:.4f} 时间 {t_l2}")
                    if CFG["notify_enabled"] and push(msg):
                        st["pushed_l2"].append(base)
                        new += 1
                else:
                    st["pushed_l2"].append(base)  # 太旧只归档，不补推

            # L3 判断（与回测同一 find_v4_signal）
            if not CFG["notify_l3"] or base in st["pushed"]:
                continue
            cand = find_v4_signal(d15, f, expire, core_cfg, symbol=sym)
            if cand is None:
                continue
            rows_from_end = len(d15) - 1 - cand.signal_idx
            if rows_from_end > CFG["max_signal_age_bars"]:
                st["pushed"].append(base)
                continue
            dist_pct = cand.risk_dist
            lev_raw = CFG["risk_pct"] / dist_pct if dist_pct > 0 else CFG["max_leverage"]
            lev = max(1, min(int(round(lev_raw)), CFG["max_leverage"]))
            notional = CFG["capital"] * lev
            loss_at_stop = notional * dist_pct
            arrow = "🟢" if sgn > 0 else "🔴"
            t_sig = d15.index[cand.signal_idx]
            last_px = float(d15["close"].iloc[cand.signal_idx])
            msg = (f"### {arrow} FVG-V4 三级信号 · {sym}\n"
                   f"**方向：{direction}**　缺口 `{f['bottom']:,.4f} ~ {f['top']:,.4f}`（宽 {f['width']:.2f}%）\n"
                   f"> **挂单价：`{cand.limit_price:,.4f}`**（第 {CFG['consec_bars']} 根 15m {'低点' if sgn>0 else '高点'}，等回踩成交）\n"
                   f"> **止损价：`{cand.stop_price:,.4f}`**（确认后→L3区间极值影线外 0.2%，距挂单 {dist_pct*100:.2f}%）\n"
                   f"> **建议杠杆：`{lev} 倍`**（{CFG['risk_pct']*100:g}% ÷ {dist_pct*100:.2f}%）　名义 `≈ {notional:,.0f} U`，打到止损亏 `≈ {loss_at_stop:,.0f} U`\n"
                   f"> **1:{CFG['rr']:g} 止盈：`{cand.tp_price:,.4f}`**\n"
                   f"> 15m 连续 {CFG['consec_bars']} 根{'涨' if sgn>0 else '跌'}确认 · {t_sig:%m-%d %H:%M}　现价 `{last_px:,.4f}`　源 `{src}`")
            log(f"{sym} V4-L3 {f['kind']} 缺口 {f['bottom']:.4f}~{f['top']:.4f} 挂单 {cand.limit_price:.4f} 止损 {cand.stop_price:.4f} {lev}x")
            if CFG["notify_enabled"] and push(msg):
                st["pushed"].append(base)
                new += 1

    if not ok_syms:
        log(f"本轮全部 {len(CFG['symbols'])} 个品种取数失败")
    elif bad_syms:
        log(f"部分品种失败/跳过: {','.join(bad_syms)}")
    save_state(st)
    return new


def cmd_init():
    st = {"version": "v4_fixed", "pushed": [], "pushed_l1": [], "pushed_l2": []}
    n = 0
    core_cfg = _core_cfg()
    for sym in CFG["symbols"]:
        d4, d15 = fetch_bundle(sym)
        if d4 is None:
            log(f"init {sym} 取数失败，跳过")
            continue
        d4.index = to_cst_naive(d4.index)
        for f in find_fvgs(d4, CFG["min_gap_pct"]):
            base = f"{sym}|{f['kind']}|{pd.Timestamp(f['born']).isoformat()}"
            for lst in ("pushed", "pushed_l1", "pushed_l2"):
                st[lst].append(base)
            n += 1
    save_state(st)
    log(f"V4 初始化完成：归档 {n} 个当前历史缺口（之后只推新形成的 L2/L3）")


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "loop"
    if mode == "test":
        push("### ✅ FVG V4 信号监控已切换实盘\n"
             "**4H FVG ≥2% → 确认后回区 → 远端2%内(L2) → 15m连续4根同向(L3) → 1:3**\n"
             "> 标的：BTC / ETH / SOL / BNB　风险 5% 反推杠杆　同品种串行　只用已收盘 K 线")
        sys.exit(0)
    if mode == "init":
        cmd_init()
        sys.exit(0)
    if mode == "once":
        n = scan_once(load_state())
        log(f"单次扫描完成，新信号 {n} 个")
        sys.exit(0)
    if mode == "loop":
        lock = acquire_single_instance()
        if lock is None:
            log("已有实例在运行，本次退出")
            sys.exit(0)
        log("=" * 60)
        log("FVG V4 修复版实盘监控启动（4H FVG≥2% + 确认后回区 + 远端2%内L2 + 15m连续4根同向L3 + 1:3，5分钟一轮）")
        log(f"标的={','.join(CFG['symbols'])} 推送开关：总={CFG['notify_enabled']} L2={CFG['notify_l2']} L3={CFG['notify_l3']} dry_run={CFG['dry_run']}")
        st = load_state()
        while True:
            try:
                n = scan_once(st)
                if n:
                    log(f"本轮推送 {n} 条")
            except Exception as e:
                log(f"扫描异常 {type(e).__name__}: {e}")
            time.sleep(CFG["scan_interval"])