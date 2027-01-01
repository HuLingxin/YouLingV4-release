# 有灵选股 V5.0.11

A 股智能选股系统 — PyQt5 + Fusion 风格，三列布局，多数据源可插拔。

## 仓库说明（开发仓库 / 发布仓库）

- `HuLingxin/YouLingV4` — **开发仓库**：日常开发与所有推送都走这里，包含完整源码、测试、脚本与计划文档（`master` 为开发主线）。
- 在另一台电脑上跑 / 改 / 测这份代码：见 [`docs/new-machine-setup.md`](docs/new-machine-setup.md)，或登录开发仓后直接跑 `python scripts/dev_bootstrap.py`。
- `HuLingxin/YouLingV4.1` — **发布仓库**：仅在发版时同步“已发布版本”的干净快照与 `v4.1.x` 标签；当前所在目录即对应某个发布版本，版本号见 `config.py` 与 `CHANGELOG.md`。

## 特性

- **贯穿式分割线布局** — 左栏(控制) / 中栏(结果) / 右栏(K线)，底部状态区+日志区，分割比例永久保存
- **多数据源支持** — TDX 本地 / Mootdx / PyTdx / MiniQMT，设置中一键切换
- **三层策略架构** — prefilter(L1粗筛) → evaluate(L2评估) → confirm(L3盘中确认)
- **策略管理弹窗** — 新建/删除/重命名策略，模板自动复制
- **定时调度** — 数据下载 → 盘后预筛选 → 盘中扫描 → 盘中推送，全自动流水线
- **按区间补历史** — 数据页设置区间后，一键维护按区间补日线（分页回溯）与分钟线，可中断续跑
- **贪恐指数** — 广度/动能/极端杀跌三维度，盘中/盘后双模式
- **PushPlus 推送** — 多 Token 支持，含实时涨跌幅
- **深浅色主题** — 设置中一键切换
- **K 线图** — 十字光标、MA 均线、MP 中点连线，信号日标记

## 目录结构

```
YouLingV4.1/
├── main.py                      # 入口 (python main.py ui)
├── config.py                    # 全局配置
├── requirements.txt             # 依赖（已锁定精确版本）
├── 一键安装.bat                  # Windows 启动脚本（自动建 venv / 装依赖）
│
├── domain/                      # 领域模型 (纯 Python)
│   ├── stock.py                 # Signal / Candle 数据结构
│   ├── strategy.py              # Strategy 抽象基类
│   └── calendar.py              # 交易日历 (2024-2026)
│
├── engine/                      # 核心引擎
│   ├── scanner.py               # 唯一扫描管道
│   ├── backtester.py            # 回测引擎
│   ├── scheduler.py             # 定时调度器
│   ├── fear_greed.py            # 贪恐指数
│   ├── push_engine.py           # PushPlus 推送
│   ├── updater.py               # 一键更新（检查/下载/校验/应用）
│
├── data/                        # 数据层 (可插拔)
│   ├── provider.py              # DataProvider 抽象接口
│   ├── tdx_provider.py          # TDX 本地 .day 文件
│   ├── mootdx_provider.py       # mootdx 实时行情
│   ├── pytdx_provider.py        # pytdx 实时+历史
│   └── miniqmt_provider.py      # MiniQMT xtdata
│
├── strategies/                  # 策略文件
│   ├── example_strategy.py      # 上影冲高反弹 V5
│   └── my_strategy_template.py  # 新建策略模板
│
├── ui/                          # PyQt5 界面
│   ├── main_window.py           # 主窗口 + 设置弹窗
│   ├── kline_widget.py          # K 线图表组件
│   ├── strategy_manager_dialog.py  # 策略管理弹窗
│   └── task_config_dialog.py    # 定时任务配置弹窗
│
├── assets/                      # 图标等静态资源
│
├── updates/                     # 一键更新：放本地更新包（说明见 说明.txt）
├── market_data/                 # 数据目录 (gitignore)
├── data/settings.ini            # 用户设置（首次运行生成，含明文 token）
└── logs/                        # 运行日志（按启动分文件：logs/YYYY/MM/DD/YYYYMMDD_N.log）
                                 # 另有 logs/push.log：每次推送一行耗时明细（贪恐行/发送/配图），永不轮转
```

## 快速开始
> **运行环境**：Windows 10/11 64 位 + Python 3.10–3.12（请用 python.org 安装包，**不要用微软商店版**），安装时勾选 `Add Python to PATH`。


```bash
# 安装依赖（运行时）
pip install -r requirements.txt

# 开发/跑测试（可选）
pip install -r requirements-dev.txt

# 启动界面
python main.py ui

```

> 可选数据源：MiniQMT 需安装迅投 QMT 客户端并登录，`xtdata` 优先自动发现客户端自带的那份
> （找不到时才需要 `pip install xtquant`），行情服务端口同样自动发现，无需手工配置；
> 数据源指示灯的失败原因可在悬停提示与日志里看到。
> 名称表（ST/摘帽判定）：联网引擎自动在线刷新；纯本地 TDX 引擎在本地没有名称表时，
> 也会用一次在线源补齐名称并写回 `market_data/stock_info_cache.csv`（只取名称，不动行情数据）。
> tdxrs 为预留槽位，暂未启用。

## 部署说明

- 推荐把程序放在用户可写目录，例如 `D:\有灵系统\YouLingV4.1`，不要放在 `C:\Program Files` 等需要管理员权限的目录。
- 首次运行双击 `一键安装.bat`，脚本会自动创建虚拟环境并安装依赖。
- 发布 zip 时排除 `venv/`、`__pycache__/`、`.pytest_cache/`、`logs/`、`market_data/`、`data_analysis/` 和各类临时文件。
- `venv` 不可跨电脑直接复制，请在新电脑上重新运行 `一键安装.bat` 生成。
- 程序目录不要放在 OneDrive/坚果云等同步盘：行情数据是大量小文件，同步会冲突或反复上传。
- 用户设置（含明文 token）位于 `data/settings.ini`，迁移时随目录一起拷贝即可；分享给他人前请删除该文件。

## 卸载 / 迁移

- 本软件不写注册表、不装服务、不加开机自启，所有内容都在程序目录内：**卸载 = 退出软件后删除该目录**。
- 只想重装依赖环境（例如换了 Python 版本）：运行 `一键卸载.bat`，它只删 `venv/`、`logs/`、`data_analysis/`、各类缓存和 `data/settings.ini`，默认**保留**行情数据 `market_data/`；`一键卸载.bat /yes` 跳过询问（仍保留数据），`一键卸载.bat /all` 连行情数据一起删。
- 若把行情目录设到了程序目录之外（设置里的「行情目录」，即 `data/settings.ini` 的 `data_storage/work_dir`），那份数据不在程序目录内，需要按该路径单独删除；`一键卸载.bat` 会先把该路径打印出来。
- `data/settings.ini` 含明文 token，卸载或转手前请先删除；`一键安装` 的 pip 安装日志在 `logs\pip_install.log`（排查装不上依赖时先看它）。
- 迁移到新电脑：整目录拷贝（不含 `venv/`）+ 重跑 `一键安装.bat`。

## 更新

- 程序内一键更新：**设置 → 更新 →「一键更新」**，自动检查 GitHub 上的最新发布版并下载替换，完成后自动重启；`market_data/`、`logs/`、`data/settings.ini`、`venv/` 都会保留。托盘菜单也有「一键更新」入口。
- 离线更新：把新版本 zip **原样**（不要解压、不要改名）放进程序目录的 `updates/`，再点「从本地更新包安装」；详细步骤见 `updates/说明.txt`。
- 自动更新需要一个只读、仅授权发布仓的 GitHub 令牌，填在「设置 → 更新 → 更新令牌」，保存在 `data/settings.ini`（明文，不要外传）；留空则只能用本地更新包方式。
- 更新前会把被替换的文件备份到 `temp/update/backup/`，失败自动还原，并在下次启动时提示；日志见 `temp/update/apply.log`。

## 按区间补历史（数据页）

- **默认不变**：不改日期框时，「一键维护」仍是智能增量（扫描本地 → 只补缺的股票），行为与旧版一致。
- **主动设置过日期即进入区间模式，且日线与分钟线区间互相独立**：在「数据 → 日线数据」或「分钟线数据」里改日期框，只让**那一侧**进入区间模式（另一侧不受影响），概览页按钮会变成「一键维护（日线 …；分钟 …）」，未进入区间模式的一侧显示「默认」：
  - 日线：按 800 根/页向历史翻页，直到区间起点或数据源尽头（上证指数可回溯到 1990-12-19，个股到上市日）；
  - 分钟线：走区间 fill 路径，受数据源深度限制，**1 分钟约 4~5 个月、15 分钟约 2 年**，超出部分自然截止（不报错）。
- **规则**：两侧起止日期各自按交易日对齐；起始日期下限 **1991-01-01**（休市日表已覆盖 1991~2027，再往前会被完整性审查误判为缺失日）；起始晚于终止会在下载前拦下，并提示是哪一侧。
- **区间会被记住**：两侧各自记忆（`data/backfill/daily/*`、`data/backfill/minute/*`，V4.2.0 的共用键启动时自动迁移）；重启仍保持，按钮旁「恢复默认」一次清掉两侧并回到默认填充。
- **可中断、可续跑**：随时点「停止」或关掉程序都安全，重跑只算剩余缺口（以本地 `.day` 文件为准）；补失败的代码记在 `data/download_manifest.json` 的 `backfill_failed`，补齐后自动清掉。
- **不会重复翻页**：起点早于个股上市日（或早于数据源尽头）时，该股首次跑完会把「已到源端尽头」记进 `data/download_manifest.json` 的 `backfill_exhausted`；此后同一或更晚的起点直接跳过、零请求，把起点改得更早则记录自动失效、重探一次。
- **耗时提示**：区间越早、待补股票越多耗时越长（约 100 ms/页，单只 7 页≈1 s）。建议先用小范围试（例如先设 2024-01-01），确认无误再拉全市场长区间；补历史期间可正常使用其它功能。

## 架构

```
┌─────────────────────────────────┐
│  UI 层 (PyQt5)                   │
│  三列布局 + 状态/日志             │
└────────────┬────────────────────┘
             │ Scanner.run()
┌────────────▼────────────────────┐
│  引擎层                           │
│  Scanner → Scheduler → Push      │
└──────┬──────────────┬───────────┘
       │              │
┌──────▼──────┐ ┌─────▼──────────┐
│ 策略层       │ │ 数据层          │
│ Strategy    │ │ DataProvider   │
│ prefilter() │ │ TDX/Mootdx/    │
│ evaluate()  │ │ PyTdx/MiniQmt  │
│ confirm()   │ │                │
└─────────────┘ └────────────────┘
```

## 切数据源

设置 → 数据源 → 数据引擎下拉选择，保存即生效。

## 数据源状态灯

左栏「信号源」里 mootdx / pytdx / miniqmt 各一盏灯：灰 = 未检测，绿 = 已连接（悬停看延迟 ms），红 = 失败。

- **自动检测**：启动后约 2.5 秒测一次；此后交易时段（8:00~18:00）每小时一次，其余时段降频到每 3 小时一次。不用手点，灯也会亮。
- **睡眠时零请求**：整机休眠/挂起期间进程被挂起、定时器不触发，不会发检测请求；唤醒后立刻补测一次。
- **任意两次检测至少间隔 120 秒**，用于合并「唤醒补测」与「定时触发」撞车；手动点「检测」不受此限制。
- **日志只在状态变化时写**：首次检测、连接→失败（标「断连」）、失败→连接各写一条；状态没变不刷屏。
- miniqmt 未安装时会一直红灯（视为该源不可用），不影响其它源与下载。

## 安全说明

- PushPlus token 明文保存在程序目录 `data/settings.ini`（旧版本从注册表自动迁移），请勿外传或放在共享账户 / 不可信环境。
- 策略目录中的 Python 文件会在本地执行；不要导入来源不明的策略文件。

## License

MIT
