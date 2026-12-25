# Project Spec: Williamson County (North Austin) Housing Market Monitor

> **给 AI 开发助手（Antigravity）的启动指令：**
> 请阅读本文件，按 **Phase 1 (MVP)** 的要求初始化项目结构、编写代码并配置 GitHub Actions 工作流。代码需注重内存效率、容错处理和零成本运行。完成 Phase 1 并通过本地测试后，再按需推进 Phase 2（趋势看板）、Phase 3 和 Phase 4。

## 1. 项目背景与目标

构建一个**零运行成本、零运维、抗反爬失效**的自动化房产市场监控工具，专门追踪德州北奥斯汀 **Williamson County（涵盖 Round Rock ISD / Leander ISD 10 分小学学区）** 的独栋屋（Single Family Residential）市场拐点。

项目包含两大核心能力：
1. **每周自动预警简报**：定时拉取最新数据，触发买房/租房决策阈值时发送邮件提醒。
2. **可视化趋势看板（Trend Dashboard）**：将每次监控的历史快照持久化，并通过免费的静态网页展示核心指标的长期走势，方便持续跟踪市场拐点。

### 核心监控指标

1. **待售库存月数（Months of Inventory / `months_of_supply`）**：判断买方市场是否收窄的核心指标。
2. **待成交合同（Pending Contracts / `pending_sales`）**：衡量真实买方需求回暖速度。
3. **库存周转天数（Median Days on Market / `median_dom`）**：衡量房屋去化效率。
4. **辅助参考指标**：在售总库存（`inventory`）、中位成交价（`median_sale_price`）、美国 30 年固定房贷利率（`MORTGAGE30US`）。

## 2. 技术栈与架构设计

* **运行环境**：GitHub Actions（Private/Public Repo，免费额度，每周定时运行 + 支持手动触发 `workflow_dispatch`）。
* **开发语言**：Python 3.11+
* **核心依赖**：`pandas`, `requests`（Phase 4 可选引入 `homeharvest`）。
* **通知渠道**：Phase 1 使用 Gmail SMTP（通过 GitHub Secrets 注入 App Password）；后续可扩展至 Discord / Slack / Telegram Webhook。
* **趋势看板与托管（零成本方案）**：
  * **数据持久化**：每次 GitHub Actions 运行结束后，将最新数据追加/更新至仓库内的 `docs/data/history.json`，并通过 Actions 自动 `git commit & push`。
  * **静态前端**：单文件 `docs/index.html`（通过 CDN 引入 **Tailwind CSS + Chart.js**，无需 Node.js 构建流程），直接读取同目录下的 `data/history.json` 渲染交互式图表。
  * **免费托管**：开启 **GitHub Pages**（Source 选择 `main` 分支的 `/docs` 目录），即可拥有一个专属的在线趋势看板网址。

## 3. 数据源规范（免 API Key、官方直连）

为避免网页爬虫被封禁，所有宏观数据均采用官方公开结构化直链：

### 3.1 Redfin 公开 S3 数据集（主力数据源）

* **County 级直链**：
  `https://redfin-public-data.s3.us-west-2.amazonaws.com/redfin_market_tracker/county_market_tracker.tsv000.gz`
* **ZIP 级直链（Phase 3 使用）**：
  `https://redfin-public-data.s3.us-west-2.amazonaws.com/redfin_market_tracker/zip_code_market_tracker.tsv000.gz`
* **过滤条件**：
  * `region == "Williamson County, TX"`（County 级）
  * `property_type == "Single Family Residential"`
* **工程注意事项**：
  * 原始 `.tsv000.gz` 文件较大，**必须使用 `pandas.read_csv(..., chunksize=100_000, usecols=...)` 分块流式读取**，避免在 GitHub Actions Runner 中发生 OOM（内存溢出）。
  * 列名统一转小写后再处理，防止官方大小写微调导致报错。

### 3.2 FRED 公开 CSV 接口（房贷利率）

* **30 年固定房贷利率直链**：
  `https://fred.stlouisfed.org/graph/fredgraph.csv?id=MORTGAGE30US`
* **处理逻辑**：按周更新，过滤掉空值或 `.` 字符，提取最新一期与上一期做环比对比；同时可拉取近 24 个月数据用于看板趋势图初始化。

## 4. 决策预警规则引擎（Decision Engine）

脚本需自动计算核心指标的**最新值、环比上期（MoM）、同比去年同期（YoY）**，并根据以下阈值触发状态标签（阈值应抽离至 `config.py`，方便后续调整）：

| 触发条件 | 预警级别 | 业务含义 |
| :--- | :--- | :--- |
| `months_of_supply < 4.5` | 🔴 **库存收紧预警** | 买方议价空间和 Seller Credit / 2-1 Buydown 补贴可能收窄 |
| `median_dom < 55` | 🟡 **去化加速信号** | 房屋周转明显变快，市场活跃度回升 |
| `MORTGAGE30US < 6.0` | 🟡 **利率拐点信号** | 买房盈亏平衡点大幅前移，观望买家可能集中入场 |
| 以上均未触发 | 🟢 **买方占优 / 维持观望** | 库存与周转仍偏向买家，可继续按原计划租房观察或从容议价 |

## 5. 趋势看板（Dashboard）设计规范

看板以极简、直观、手机和桌面端均可流畅查看为原则：

### 5.1 数据文件结构（`docs/data/history.json`）
* **冷启动优化**：首次运行时，直接从 Redfin 和 FRED 提取**过去 24 个月的历史基线数据**写入 JSON，避免看板初期只有 1 个数据点。
* **增量更新**：后续每周运行时，按日期去重合并最新记录，并记录 `last_updated` 时间戳与当前预警状态。

### 5.2 页面布局（`docs/index.html`）
1. **顶部状态栏**：显示最后更新时间、综合决策状态徽章（红/黄/绿灯）及触发的预警说明。
2. **核心 KPI 卡片区（4 张）**：最新 MOI、Pending Contracts、Median DOM、30 年房贷利率，每张卡片附带环比（MoM）和同比（YoY）涨跌幅。
3. **趋势图表区（Chart.js）**：
   * **图 1：买房窗口核心趋势** — 待售库存月数（MOI）走势，并在 `4.5` 个月处绘制红色虚线警戒线。
   * **图 2：供需关系趋势** — 在售总库存（Active）vs 待成交合同（Pending）双折线图。
   * **图 3：去化速度与价格** — 库存周转天数（DOM，带 `55` 天警戒线）与中位成交价双轴图。
   * **图 4：宏观利率走势** — 美国 30 年固定房贷利率走势（带 `6.0%` 警戒线）。

## 6. 仓库目录结构

```text
williamson-housing-monitor/
├── PROJECT_SPEC.md               # 本项目开发规范
├── README.md                     # 部署、Secrets 与 GitHub Pages 开启说明
├── requirements.txt              # Python 依赖
├── config.py                     # 监控区域、ZIP 清单、预警阈值配置
├── monitor.py                    # 主程序入口（拉取、计算、更新 JSON、发送邮件）
├── docs/                         # GitHub Pages 静态看板目录
│   ├── index.html                # 单文件响应式 Dashboard（Tailwind + Chart.js）
│   └── data/
│       └── history.json          # 自动持久化并增量更新的历史趋势数据
└── .github/
    └── workflows/
        └── weekly_monitor.yml    # GitHub Actions 定时任务（拉取 + 发信 + 自动提交 JSON）
```

### 环境变量 / GitHub Secrets & 权限

* `SMTP_USER`：发件人 Gmail 地址
* `SMTP_PASS`：Gmail 16 位应用专用密码（App Password）
* `TO_EMAIL`：收件人邮箱地址
* `DRY_RUN`（可选，默认 `false`）：本地开发测试时设为 `true`，仅在控制台打印报告并更新本地 JSON，不发送邮件。
* **Actions 权限要求**：`weekly_monitor.yml` 需配置 `permissions: contents: write`，以允许工作流自动将更新后的 `docs/data/history.json` 提交回仓库。

## 7. 分阶段开发路线图（Roadmap）

### Phase 1: MVP 核心闭环（优先实现）
- [ ] 初始化项目结构、`config.py` 与 `requirements.txt`。
- [ ] 实现 `fetch_williamson_data()`：分块读取 Redfin County S3 数据并提取最近 24 个月记录。
- [ ] 实现 `fetch_mortgage_rate()`：拉取 FRED 近 24 个月 30 年房贷利率。
- [ ] 实现预警判断与纯文本周报生成逻辑，接入 Gmail SMTP（支持 `DRY_RUN=true`）。
- [ ] 编写 `.github/workflows/weekly_monitor.yml`（`cron: '0 14 * * 1'` + `workflow_dispatch`）。

### Phase 2: 数据持久化与趋势看板（GitHub Pages Dashboard）
- [ ] 在 `monitor.py` 中增加 JSON 导出与增量合并逻辑，自动维护 `docs/data/history.json`。
- [ ] 在 `weekly_monitor.yml` 中增加自动 `git commit & push` 步骤（仅当 `docs/data/history.json` 有变化时提交）。
- [ ] 开发单文件响应式前端 `docs/index.html`（Tailwind CSS + Chart.js），实现 KPI 卡片与 4 组带预警线的交互式趋势图。
- [ ] 在周报邮件末尾附上 GitHub Pages 看板链接，方便一键查看走势。

### Phase 3: 10 分学区 ZIP 细粒度监控
- [ ] 接入 Redfin ZIP 级 S3 数据源，新增重点学区 ZIP 监控：`78717` (Avery Ranch / Brushy Creek)、`78681` (West Round Rock)、`78613` (Cedar Park)、`78641` (Leander)。
- [ ] 在周报中增加“核心学区 ZIP 横向对比表”，并在 Dashboard 中增加区域下拉选择器，支持切换查看不同 ZIP 的历史趋势。

### Phase 4: 微观房源追踪与多渠道推送（可选）
- [ ] 集成开源库 `HomeHarvest`，每周抓取目标 ZIP 内符合条件的独栋屋新盘或降价盘（条件：`3+ Beds`, `2000+ Sqft`, `$480k - $600k`）。
- [ ] 增加 Discord / Slack / Telegram Webhook 推送适配器，支持多渠道通知。