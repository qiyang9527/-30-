# 运维与复现手册

本文件是 `fvg-l3-strategy` 的施工图。目标是：一个从没见过这套系统的 AI 或人，照做一遍就能得到同样功能的盯盘推送服务。

---

## 一、零基础重建（从空机器开始）

### 1. 环境

Windows 10/11，装 Python 3.12（`D:\Dev\Python312` 或任意路径，装的时候勾 Add to PATH）。

```powershell
cd D:\Projects
python -m venv .venv
& .\.venv\Scripts\python.exe -m pip install -U pip
& .\.venv\Scripts\python.exe -m pip install requests pandas numpy
```

Linux / macOS 同理，`python3 -m venv .venv`，解释器路径换成 `.venv/bin/python`，看门狗换 cron + 自写脚本（本技能只提供 PowerShell 版）。

### 2. 放文件

建一个项目根，例如 `D:\Projects\quant\`，把本技能的 `scripts/` 内容拷进去：

```
D:\Projects\quant\
  fvg_l3.py              主程序（盯盘 + 推送）
  backtest.py            回测引擎
  watchdog_fvg.ps1       看门狗（Windows 计划任务用）
  install_watchdog_task.ps1
  logs\                  自动创建
  signals_v4_state.json  自动生成
```

所有路径都相对脚本自身解析，不用改代码里的盘符；也可以用环境变量覆盖：

| 变量 | 作用 | 默认 |
|---|---|---|
| `FVG_ROOT` | 项目根（状态文件、logs 落在这） | 脚本所在目录 |
| `FVG_WEBHOOK` | 企业微信机器人地址 | 空（只写日志不推送） |

### 3. 配置

打开 `fvg_l3.py` 顶部 `CFG`，只改三样就够：`symbols`（盯哪些合约）、`capital`（本金 U）、`risk_pct`（单笔风险）。

企业微信机器人：群设置 → 群机器人 → 添加 → 复制 Webhook 地址，形如
`https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=xxxxxxxx`。

不要把它写死在代码里分发。用环境变量：

```powershell
setx FVG_WEBHOOK "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=你的key"
```

（`setx` 写用户级环境变量，重开终端生效。）

也可以不走环境变量，直接在项目根放一个 `.env`，一行一个 KEY=VALUE（环境变量优先）：

```
FVG_WEBHOOK=https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=你的key
FVG_PROXY=http://127.0.0.1:7897
```

**连不上币安的地区要配代理。** 程序取数的顺序是「直连 → 代理」，代理地址来自 `FVG_PROXY`，没配就自动读 Windows 系统代理（Clash 等在 `Internet Settings\ProxyServer` 里）。`requests` 也会自动使用 `HTTP_PROXY`/`HTTPS_PROXY`，所以 `setx HTTPS_PROXY http://127.0.0.1:7897` 同样有效，且对计划任务里启动的进程生效（重开任务后）。两条路都失败才会退到 Gate.io，并写日志；退过去的满 1 小时自动回切试探币安一次。

验证代理是否真的在用：

```powershell
# 直连应该超时、走代理应该 1~2 秒
python -c "import requests,time;t=time.time();print(requests.get('https://fapi.binance.com/fapi/v1/ping',timeout=8).status_code, round(time.time()-t,2),'s')"
```

### 4. 三步验证

```powershell
$py = "D:\Projects\quant\.venv\Scripts\python.exe"

# ① 通道通不通：手机上应收到一条自检
& $py D:\Projects\quant\fvg_l3.py test

# ② 归档历史缺口：把当前所有有效缺口记入状态，之后只推新发生的
& $py D:\Projects\quant\fvg_l3.py init

# ③ 单轮扫描：看日志，不推历史信号
& $py D:\Projects\quant\fvg_l3.py once
```

`once` 输出里出现 `数据拉取失败` 就查网络；出现 `Binance 合约接口不可达，已切换到 Gate.io` 说明主源被墙、已自动降级，交易对名称会自动从 `BTCUSDT` 转成 `BTC_USDT`。

### 5. 常驻

```powershell
Start-Process -FilePath "D:\Projects\quant\.venv\Scripts\python.exe" `
  -ArgumentList "D:\Projects\quant\fvg_l3.py","loop" -WindowStyle Hidden `
  -RedirectStandardOutput "D:\Projects\quant\logs\fvg_v4_out.log" `
  -RedirectStandardError  "D:\Projects\quant\logs\fvg_v4_err.log"
```

程序内有单实例锁（本地端口 59991），重复启动会自己退出并写 `已有实例在运行`。

### 6. 看门狗（必做，否则进程死了没人知道）

```powershell
# 注册：每 5 分钟跑一次，S4U 不提权、不弹窗
schtasks /Create /TN "FVG_L3_Watchdog" /SC MINUTE /MO 5 /F /TR ^
 "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File D:\Projects\quant\watchdog_fvg.ps1"
```

或直接跑 `install_watchdog_task.ps1`（带参数，见文件头）。

完成定义（必须逐条验）：

1. 服务在跑，`signals_v4_state.json` 的修改时间一直是新的（每 5 分钟一轮）。
2. 改一下 `fvg_l3.py` 的时间戳（加个空格保存即可），5 分钟内 `logs\watchdog.log` 出现 `restart: source updated`，随后 `restart ok, new pid ...`。
3. `watchdog_fvg.ps1 -DryRun -StaleMin 0` 输出 `restart: stalled, state silent 0 min`（验证卡死分支）。
4. `watchdog_fvg.ps1 -DryRun -MemLimitMB 1` 输出 `restart: memory ... over 1 MB`（验证内存分支）。
5. `watchdog_fvg.ps1 -DryRun` 在健康时退出码 0、不写任何日志（静默）。

---

## 二、日常运维（已经跑起来的情况）

### 查活

```powershell
# 进程（会出现父子两个 PID，venv 的 python.exe 是转发壳，正常）
Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
  Select-Object ProcessId, CreationDate, CommandLine

# 状态文件多久没更新（超过 15 分钟就有问题）
(Get-Date) - (Get-Item D:\Projects\quant\signals_v4_state.json).LastWriteTime

# 锁端口谁占着（跨会话查 CommandLine 会是空的，端口更可靠）
Get-NetTCPConnection -LocalPort 59991 -State Listen | Select-Object OwningProcess

# 最近日志
Get-Content D:\Projects\quant\logs\fvg_v4.log -Tail 30
Get-Content D:\Projects\quant\logs\watchdog.log -Tail 20
```

### 改代码怎么生效

服务跑在计划任务的会话 0，普通权限 `Stop-Process` 会「拒绝访问」，别硬杀。走热重载：

```powershell
Start-ScheduledTask -TaskName 'FVG_L3_Watchdog'   # 立刻触发一轮
```

改了 `fvg_l3.py` 后，看门狗发现源码比进程新就会自动重启，5 分钟内生效。之后必须确认：新 PID ≠ 旧 PID 且状态文件变新。

### 换品种 / 换参数

只改 `CFG`。换品种后建议跑一次 `init` 重新归档（否则新品类里已有的老缺口会被当成新信号推出来）。

最小缺口宽度不用手配：每轮扫描按该品种「近 365 天（1 年）4H FVG 宽度平均值 + 加点」自动算（`avg_days`；虚拟币等 `avg_add_pct=1.0`，股票类永续 `stock_symbols` 名单走 `stock_add_pct=0.5`；4H 历史用 `fetch_hist` 翻页拉 `fvg_hist_bars=2400` 根），日志在阈值变化时写一行；`min_gap_pct` 只是近 365 天无 FVG 样本时的回退值。

### 暂停推送但继续盯盘

`CFG["notify_enabled"] = False`。消息不发，日志照写。

### 状态文件结构

```json
{
  "pushed":    ["BTCUSDT|bullish|2026-12-03T04:00:00+08:00", ...],
  "pushed_l1": ["...|L1"],
  "pushed_l2": ["...|L2|2026-12-15T06:45:00+08:00"]
}
```

键格式 `品种|缺口方向|缺口诞生时间`，三级信号用裸键，一级加 `|L1`，二级再拼上到达时间。每个列表只留最近 500 条。**删状态文件 = 第二天把所有现存缺口重推一遍**，不要随手删。

---

## 三、故障排查

| 现象 | 先看哪里 | 常见原因 |
|---|---|---|
| 长时间没信号 | 日志有没有 `L1/L2/L3 触发` 行 | 没触发不是挂了：L3 要求 15m 连续 4 根同向收盘，差一根就不推，很常见 |
| 一条消息都没收到 | `logs\fvg_v4.log` 里 `推送成功/推送失败` | webhook key 失效、机器人被移出群、手机免打扰 |
| 手机收到「数据源中断」 | 网络、代理、路由器 | 币安与 Gate 同时不通；恢复后会自动再推一条「已恢复」 |
| 日志出现 `切换到 Gate.io` | 属降级不是故障 | 币安被墙或限流；本进程内不自动切回，重启才重试主源 |
| 状态文件 15 分钟没动 | 看门狗有没有在重启 | 若在反复重启，看 `logs\fvg_v4_err.log` 报错栈 |
| 看门狗日志刷 `process missing` 但进程明明在 | 进程识别 | 跨会话 `CommandLine` 为空，必须同时用锁端口识别；PS 5.1 单对象 `.Count` 为空，取数组要 `@()` 包 |
| 推送里中文乱码 | 脚本编码 | PowerShell 脚本必须存 UTF-8 **带 BOM**；Python 侧设 `PYTHONIOENCODING=utf-8` |
| 黄金白银周末几乎不动 | 正常 | 贵金属休市，成交量极低；工作日还这样才是问题 |

### 静默失效的几个已知盲区（已处理）

1. **进程死掉** → 看门狗拉起并推失败告警。
2. **循环卡死**（网络挂起、死循环）→ 状态文件 15 分钟不新鲜即重启。
3. **内存泄漏** → 私有内存超 800MB 重启（实测正常占用约 550MB，阈值留了余量）。
4. **数据源全断** → 连续 3 轮（约 15 分钟）全部品种取不到 K 线，推「数据源中断」，恢复推「已恢复」。
5. **单品种取不到**（合约下线、改名）→ 只写日志，不推送，避免噪音。
6. **路线来回抖**（直连/代理交替成功）→ 已改为粘性：首选路连挂 3 次才换路，日志不再每轮刷「走代理/直连」。代价是换路后第一次要多吃一个超时。
7. **状态文件越跑越大** → `pushed_l2` 里「发生太久只记录不补推」的事件会累积；启动时自动清掉 3 天前的带时间戳记录（缺口级标记不动），实测 13.5KB→5.0KB。清理只在启动发生，也就是热重载后才瘦身。

### 同一台机器只能跑一套

主程序用本地端口 59991 做单实例锁，看门狗也靠这个端口识别进程。**在同一台机器上再铺第二套（另一个项目根）会互相抢锁、互相误判**：第二套启动时看见 59991 被占，会直接 `已有实例在运行` 退出；看门狗则会把第一套的进程当成自己那个「源码已更新」而反复重启它。

要并行跑多套，必须同时改两处：`fvg_l3.py` 的 `LOCK_PORT`，和 `watchdog_fvg.ps1` 的 `$lockPort`，一套一个端口。

---

## 四、回测怎么做

```powershell
$py = "D:\Projects\quant\.venv\Scripts\python.exe"
& $py D:\Projects\quant\backtest.py                        # 一年、默认品种
& $py D:\Projects\quant\backtest.py --days 730             # 两年
& $py D:\Projects\quant\backtest.py --symbols BTCUSDT,ETHUSDT
& $py D:\Projects\quant\backtest.py --k 3                  # 敏感性：K=3 vs K=4
```

口径必须和实盘一致，否则结论不可用：

- 用**动态权益**（每笔风险 = 当前权益 × 5%）。固定 1000U 本金会算出 −127% 这种假回撤，账早就爆了还在算收益。
- 费率按 **maker**（挂单进、限价出），止损那笔才按 taker + 滑点。
- 必须计**资金费率**（`/fapi/v1/fundingRate`），否则持有 480 根 15m（5 天）的成本被忽略。
- 缺口失效用 `expire_time`（只看信号发生时缺口死没死），不要用 `is_valid` 做全期过滤，那是未来函数。
- 缺口最小宽度按币种动态算：取缺口出生时点往前 365 天的 4H FVG 宽度平均值 + 加点（虚拟币 1.0% / 股票类 SKHYNIX·SPCX 0.5%），不能用全期数据算（未来函数）。
- 缺口最长只跟踪 90 根 4H（15 天），回测同一上限；三级必须在二级之后；**L2（v5.7）= 15m 至少回踩缺口一半（中点 mid=(bot+top)/2，`--retrace` 默认 0.5；多头 low≤mid、空头 high≥mid），替代原「远端 2% 以内」**；止损（v5.5）= L1（15m 首次回区）→ 首次 L2（首次回踩中点）之间的 15m 极值影线（多=区间最低 low，空=最高 high）外 0.2%，L1 后无 L2 / L2 后无 L3 均弃单；止盈 1:1.5（`backtest.py --rr` 可切 2/3，`--stop-mode farwick` 可切回 v5.4 止损口径）。
- **v5.6 执行层未来数据红线（2026-12-19）**：信号必须在缺口右侧 4H 收盘后（`born+4h`）才确认，成交从确认后下一根 15m 起；同品种持仓串行不重叠（`busy_until`）；缺口均值只取出生时点往前 365 天（禁止全期均值）；资金费按持仓区间、时区转 Asia/Shanghai；L3 四连判断首根 `s=0` 用 `x0=max(s,1)`，禁止 `c[-1]` 回取最新根。实盘取数 `iloc[:-1]` 丢弃未收盘根，`is_valid` 只用于实时作废当前缺口、不得做回测全期过滤。改 `fvg_l3.py` 后走看门狗热重载（见第五节），不要手动 `Stop-Process`。
- **v5.7 信号时序与 L2 收紧（2026-12-19，当前实盘口径）**：① L2 门槛由「远端 2% 以内」改为「至少回踩缺口一半（中点）」，实盘 `CFG["l2_retrace_ratio"]=0.5`、回测 `--retrace`；② L2/L3 的 15m 扫描窗口从缺口右根 4H 收盘确认时刻（`born+4h`）起算，**只推送确认之后新形成的 L3，确认前已形成的旧 L3 不回溯补推**（实盘 `check_levels` 用 `sub = df15[df15.index >= confirm_time]`，与回测 `find_signal` 的 `start=searchsorted(T, confirm)` 对齐）。改 `fvg_l3.py` 后走看门狗热重载（见第五节），不要手动 `Stop-Process`。

---

## 五、跨机器搬运

- 代码只依赖 `requests / pandas / numpy`，无数据库、无第三方行情 SDK。
- 数据靠接口现拉，不依赖本地缓存；`data/bt_cache/` 可随时删。
- 状态文件可以拷走继续用（换了品种建议重新 `init`）。
- 想上 Linux：把 `fvg_l3.py` 挂 systemd 或 `nohup`，用 cron 每 5 分钟跑一个等价看门狗（判断逻辑照抄 `watchdog_fvg.ps1`：进程在不在、状态文件新鲜度、内存、源码时间戳）。