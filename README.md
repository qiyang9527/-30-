# FVG 三级信号盯盘提醒系统

基于 **4H Fair Value Gap（FVG）+ 15m 连续收盘确认** 的加密永续合约信号提醒器。
规则满足时通过**企业微信机器人**推一条消息，告诉你在哪个价位挂限价单、止损放哪、用几倍杠杆。

**它不下单，也不接交易所密钥。** 收到消息后由你自己核对、自己挂单。这一点是设计前提，不是限制。

> 风险提示：本项目是基于历史数据的规则系统，不构成投资建议。回测里出现过亏损年份（2023 年组合 −2.0%），单笔风险 5% + 最高 20 倍杠杆意味着连续亏损会很快。请用你亏得起的钱。

---

## ⚠️ 第一步必须先做：配置你自己的企业微信 Webhook

**没有 Webhook，程序能跑，但你收不到任何消息**（只会在 `logs/fvg_v4.log` 里留记录）。
所以别人的 key 对你没用，你必须建自己的群机器人：

1. 企业微信（或个人微信也支持的「群机器人」）里建一个群，人数可以是自己一个人
2. 群设置 → 群机器人 → 添加机器人 → 复制 **Webhook 地址**
3. 形如 `https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=xxxxxxxx-xxxx-xxxx`

然后二选一：

```bash
# 方式 A：环境变量（推荐，不会被误提交到 git）
# Windows
setx FVG_WEBHOOK "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=你的key"
# Linux / macOS
export FVG_WEBHOOK="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=你的key"
```

```bash
# 方式 B：项目根目录建 .env 文件（本仓库已 .gitignore 掉）
cp .env.example .env
# 编辑 .env，把 FVG_WEBHOOK 填上
```

验证：

```bash
python fvg_l3.py test      # 手机上应该收到一条「✅ FVG 信号监控 v5.6」
```

没配置时程序会直接告诉你缺什么：

```
!! 还没配置企业微信 Webhook，消息发不出去。
```

---

## 快速开始

依赖只有三个库：`requests`、`pandas`、`numpy`。

```bash
git clone <本仓库地址> fvg-l3
cd fvg-l3
python -m venv .venv
# Windows
.venv\Scripts\python.exe -m pip install -r requirements.txt
# Linux / macOS
.venv/bin/python -m pip install -r requirements.txt
```

三个模式跑一遍：

```bash
python fvg_l3.py test     # 推送自检
python fvg_l3.py init     # 把当前所有有效缺口归档，之后只推新发生的（重要，别跳过）
python fvg_l3.py once     # 单轮扫描，只看日志不推送历史信号
```

常驻（每 5 分钟扫描一轮）：

```bash
python fvg_l3.py loop
```

Windows 后台 + 计划任务看门狗：

```bat
start "" /b powershell -NoProfile -ExecutionPolicy Bypass -File install_watchdog_task.ps1
```

Linux 用 `nohup` 或 systemd，cron 每 5 分钟跑一个等价看门狗（判断逻辑照抄 `watchdog_fvg.ps1`：进程在不在、状态文件新鲜度、内存、源码时间戳）。

---

## 策略规则（一句话版）

1. **找缺口**：三根连续 4H K 线，第 1 根与第 3 根之间留下未成交区间；**最小宽度 = 该品种近 365 天（1 年）4H FVG 宽度平均值 + 加点**（自动按币种算：虚拟币等 +1.0%，股票类永续 SKHYNIX/SPCX +0.5%）
2. **判有效**：只有 4H **实体收盘**穿透远端才算失效，影线刺穿不算；缺口最多跟踪 90 根 4H（15 天）
3. **等回踩**：价格先回到缺口区间（L1，不推），再走到缺口远端 2% 以内 → 二级信号（只报时点）
4. **等确认**：**二级信号之后**，15m 连续 **4 根**收盘同向 → 第 4 根收盘时出三级信号（给三个数）
5. **挂单不追**：挂单价 = 第 4 根 15m 的低点（多）/ 高点（空），8 小时内不成交就作废
6. **止损（v5.5）**：L1（15m 首次回区）→ 首次 L2（首次贴远端）之间的 15m 极值影线（多=最低 low，空=最高 high）外扩 0.2%；L1 后无 L2、或 L2 后无 L3 都弃单
7. **杠杆**：`5% ÷ 止损距离`，取整，1~20 倍封顶（只由止损距离决定，与盈亏比无关）
8. **止盈**：固定 **1:2.5**（v5.8），不移动止损、不分批、不保本

推送样例（三级）：

```
🟢 FVG 三级信号 · ETHUSDT
方向：做多
挂单价：1,372.40（第 4 根 15m 低点，等回踩成交）
止损价：1,349.66（回踩缺口最贴近远端的那根 15m 下影线外 0.2%，距挂单 1.66%）
建议杠杆：3 倍（5% ÷ 1.66%）
名义 ≈ 3,000 U　打到止损亏 ≈ 50 U（本金 5.0%）
1:3 止盈参考：1,395.14
```

更多口径与设计取舍见 `SKILL.md`，历年回测与已否决路线见 `references/backtest-history.md`，部署运维与故障排查见 `references/operations.md`。

---

## 常用参数（`fvg_l3.py` 顶部 `CFG`）

| 参数 | 默认 | 含义 |
|---|---|---|
| `symbols` | 9 个币安永续（v5.8：BTC/ETH/SOL/XRP/BNB/XAU/XAG/SKHYNIX/SPCX） | 盯哪些合约 |
| `blacklist` | `DOGEUSDT` | 永久黑名单，每月更新 symbols 时自动剔除 |
| `avg_days` | `365` | 最小缺口宽度 = 该品种近 N 天 4H FVG 宽度平均值 |
| `avg_add_pct` | `0.2` | v6.2：所有品种平均值上浮 0.2 个百分点（原 +0.5%） |
| `stock_add_pct` | `0.5` | 股票类永续平均值上浮 0.5 个百分点 |
| `stock_symbols` | `SKHYNIXUSDT, SPCXUSDT` | 股票类永续名单（v6.2 起所有品种统一 +0.2%） |
| `fvg_hist_bars` | `2400` | 每轮拉多少根 4H 历史（1 年 2190 根 + 余量）算上面的均值 |
| `min_gap_pct` | `0.02` | 近 365 天无 FVG 样本时才用的回退宽度（2%） |
| `near_far_pct` | `0.02` | 距缺口远端多少算二级 |
| `consec_bars` | `4` | 三级要求连续几根 15m 同向收盘（须在 L2 之后） |
| `stop_buffer` | `0.002` | L1→首次L2 区间极值影线外扩 0.2% |
| `rr` | `3.0` | 止盈 1:3（v6.0 用户选定；回测可 `--rr 1.5/2/2.5/3` 对照） |
| `risk_pct` | `0.05` | 单笔风险占本金比例 |
| `max_leverage` | `20` | 杠杆上限（v6.0 再用 `lev_min=4, lev_max=10` 过滤信号） |
| `trend_filter` / `trend_ma` | `True` / `200` | v6.0：4H SMA200 趋势同向过滤（做多要求收盘价 > SMA200，做空要求 < SMA200） |
| `long_only` | `False` | v6.1：多空双向都做（设为 `True` 可切回只做多） |
| `lev_min` / `lev_max` | `4` / `10` | v6.0：只保留杠杆 4~10x 的信号 |
| `capital` | `1000.0` | 本金（U），只用于算建议仓位 |
| `notify_l1/l2/l3` | 关/开/开 | 各级信号是否推送 |
| `scan_interval` | `300` | 扫描间隔秒 |

改 `symbols` 后记得再跑一次 `init`，否则新品类里的老缺口会被当成新信号推出来。

---

## 回测

`backtest.py` 与实盘同口径（**v6.1 默认**：动态最小缺口 近 365 天 4H FVG 均值 + 统一 0.5%、有效缺口时点判断、先回区再到中点 L2、L2 后 4 连确认、限价挂单等回踩、**L1→首次L2 区间极值止损**、**4H SMA200 趋势同向 + 多空双向 + 杠杆 4~10x 过滤**、**RR 1:3**、5% 风险反推杠杆、动态权益、maker 费率 + 滑点 + 资金费）。

```bash
python backtest.py                                  # 最近 365 天
python backtest.py --days 730                       # 两年
python backtest.py --symbols BTCUSDT,ETHUSDT
python backtest.py --k 3 --min-gap 0.02             # 参数敏感性（--min-gap 现在是近365天无样本时的回退值）
python backtest.py --days 1825 --symbols BTCUSDT,ETHUSDT,SOLUSDT,XRPUSDT,BNBUSDT   # v6.0 默认参数（精华组合），5 年 5 币
```

数据自动下载缓存到 `data/bt_cache/`，可随时删。

> **当前 v6.1（2026-12-19 已上线实盘，`backtest.py` 默认同步）**：v6.0 精华版基础上去掉只做多限制，多空双向（做空要求 4H 收盘 < SMA200）。回测：5 年 5 加密币 **+45.87%**（2/5 正，206 笔；BTC +6.2%、SOL +274.9%、ETH −49.0%、XRP −2.3%、BNB −0.5%）；近 1 年 9 品种 **−2.78%**（3/9 正）。对照 v6.0 只做多：5 年 +55.29%（5/5 正，92 笔）、近 1 年 +3.86%（21 笔，4/9 正）。做空再加 SMA200 斜率向下过滤的对照：5 年 +62.58%（4/5 正）、近 1 年 −0.50%。明细见 `references/backtest-history.md` 第二十节。

> 注意：`SKILL.md` 第 4 节的回测数字是 **v4 旧口径**（2% 门槛 / 缺口极值止损 / 1:3）的结果，只作历史参照。
> 2026-12-17 当前口径 **v5.5**（近 365 天均值+虚拟币 1.0%/股票类 0.5% / L2 后 4 连 / **L1→首次L2 区间极值止损** / **1:1.5**）：近 1 年 6 品种等分 **1000U → 1,232U（+23.20%）**（3/6 正：BTC +54.51%、ETH +84.14%、SK海力士 +40.41%；黄金 −8.52%、白银 −19.95%、SpaceX −11.40%）；近 5 年组合 **+18.74%**（BTC +107.82%、ETH +4.05%）。RR 扫描：1 年 1:1.5 +23.20% / 1:2 +16.26% / 1:3 +12.52%，5 年 1:1.5 +18.74% / 1:2 +11.86% / 1:3 −9.94%。均为样本内，明细见 `references/backtest-history.md` 第十四节。
> **v5.6 执行修正版（2026-12-19，策略参数不变）**：修复回测 / 实盘未来数据与执行层（信号确认 born+4h、同品种串行、资金费时区、盯市回撤、均值滚动窗口、L3 负索引），实盘已热重载。v5.6 引擎重跑：近 1 年组合 **+20.30%**、近 3 年累计 **+42.34%**、近 5 年累计 **+24.47%**（等权算术口径、含短窗口品种，与下方 v5.5 旧引擎数字不可直接比）；明细见 `references/backtest-history.md` 第十五节。
> 上一版 v5.4（贴近远端影线止损 / 1:3）1 年 +39.43%、5 年 +37.63%，已被 v5.5 取代，仅作历史对照；前版 v5.3 已作废。

---

## 目录结构

```
fvg_l3.py                    主程序：test / init / once / loop
backtest.py                  回测引擎
watchdog_fvg.ps1             Windows 看门狗（进程缺失/卡死/内存/热重载）
install_watchdog_task.ps1    注册 5 分钟计划任务
SKILL.md                     策略口径、参数、回测结论、踩坑清单
references/operations.md     从零部署、运维、故障排查
references/backtest-history.md  历年回测底稿与已否决路线
.env.example                 Webhook 配置模板
requirements.txt
```

运行时生成（不入库）：`signals_v4_state.json`、`logs/`、`data/`、`.env`。

---

## 几个必须知道的坑

- **同一台机器只能跑一套**：用本地端口 59991 做单实例锁。并行跑两套要同时改 `LOCK_PORT` 和 `watchdog_fvg.ps1` 里的 `$lockPort`。
- **改完代码别 `Stop-Process`**：Windows 上服务常跑在计划任务会话，普通权限会「拒绝访问」。改文件后触发看门狗即可热重载。
- **回测必须动态权益**：固定本金会算出 −127% 这种假回撤。
- **别删状态文件**：删了等于把所有现存缺口重推一遍。
- **黄金白银周末几乎不动**：贵金属休市，属正常。
- **需要代理才能连币安的地区**：程序会自动按「直连 → 代理」的顺序试，也能读 Windows 系统代理。手动指定用环境变量 `FVG_PROXY=http://127.0.0.1:7897`（或 `.env` 里写一行同名项）；`requests` 也会自动使用 `HTTP_PROXY`/`HTTPS_PROXY`。路线有粘性：首选路连挂 3 次才换，不会每轮来回抖。代理失效时不会静默：会退到 Gate.io 备用源并写日志，满 1 小时再试探币安一次。
- **状态文件会自动瘦身**：`pushed_l2` 里超过 3 天的事件记录在启动时清掉（缺口级标记保留）。删的都是远超新鲜窗口的老记录，不会补推。

---

## License

MIT