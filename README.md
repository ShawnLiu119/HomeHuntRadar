# Home Hunt Radar

开源、零成本、免 API Key 的**全美独栋屋（Single Family Residential）房产市场监控与交互式趋势看板**。支持按**全美任意 5 位 ZIP 邮编、县（County）或学区（School District）**实时检索宏观指标、动态计算租买盈亏平衡年限、自定义预警阈值，并通过 GitHub Actions 每周自动推送周报邮件 / Webhook。

## 核心能力

- **全美交互式搜索 Web App（`app.py`）**：基于 FastAPI + 本地 SQLite 缓存 + 免 Key 的 **U.S. Census TIGERweb API**，输入任意美国 ZIP、County 或 School District 即可实时拉取并缓存数据，自动将学区边界转换为所含全部 ZIP 并做加权聚合与横向对比。
- **每周自动监控与预警推送（`monitor.py`）**：通过 GitHub Actions（`Weekly Housing Monitor`）每周定时运行，计算核心指标的环比/同比、市场拐点信号与动态盈亏平衡年限，支持 **Gmail SMTP** 及 **Discord / Slack / Telegram Webhook** 多渠道推送。
- **双模式响应式看板（`docs/index.html`）**：单文件 Tailwind CSS + Chart.js 看板（无需 Node.js 构建），包含 **6 张核心 KPI 卡片**、**6 组带警戒线的交互式趋势图**、**5 项可实时编辑的预警阈值与指标定义**、以及可点击的区域/ZIP 横向对比表。
  - **实时模式（FastAPI）**：启用顶部全美搜索框、自动补全、SQLite 阈值持久化与动态在售房源筛选。
  - **静态模式（GitHub Pages）**：无后端时自动无缝回退至仓库内的 `docs/data/history.json` 与 `docs/data/listings.json`。
- **可选微观房源追踪（`listings.py`）**：集成 `HomeHarvest`（Python `>= 3.11`），按卧室数、面积、价格区间及可选最早建年筛选目标 ZIP 在售独栋屋，并通过 `docs/data/listings.json` 自动识别**新盘**与**降价盘**。

## 数据源说明（免 API Key、官方公开直连）

1. **Redfin Data Center (AWS S3 公开 CSV)**
   - County 级：`counties_in_top_50_metros.csv`（快速路径）→ 自动回退至全美 `all_counties.csv`
   - ZIP 级：`zips_in_top_50_metros.csv`（快速路径，约 1.44 GB）→ 自动回退至全美 `all_zips.csv`
   - 过滤口径：`PROPERTY TYPE == "Single Family Residential"`、`IS SEASONALLY ADJUSTED == False`
   - 内存优化：流式请求 + `pandas.read_csv(..., chunksize=..., usecols=...)`，避免低配 Runner 内存溢出。
   - *说明：Redfin 官方 ZIP 级数据采用 **3 个月滚动窗口**，而 County 级数据为单月统计；看板与周报均会明确标注周期范围。Redfin 旧版 `redfin_market_tracker/*.tsv000.gz` 已返回 `403 AccessDenied`，本项目已使用新版 `redfin_data_center/property_types/monthly/` 公开 CSV。*
2. **FRED（美联储圣路易斯分行）**
   - 30 年固定房贷利率周度直链：`https://fred.stlouisfed.org/graph/fredgraph.csv?id=MORTGAGE30US`
3. **U.S. Census TIGERweb ArcGIS REST API**
   - 全美 Unified / Elementary / Secondary 学区边界检索与 2020 ZCTA5（ZIP）空间相交匹配，零 API Key。
4. **HomeHarvest（可选，Python `>= 3.11`）**
   - 仅在启用微观在售房源筛选时按需调用；若本地 Python `< 3.11`，宏观监控与看板仍正常运行。

## 预警阈值与指标定义

在看板顶部「预警触发阈值设置与指标说明」面板中可直接修改以下 5 项阈值并即时重算状态灯、KPI 徽章、趋势图虚线及对比表：

| 指标 | 默认触发条件 | 预警级别 | 业务含义 |
| :--- | :--- | :--- | :--- |
| **待售库存月数 (MOI)** | `< 4.5` 个月 | 🔴 **库存收紧预警** | 按当前成交速度消化库存所需月数；越低说明房源越紧缺，买方议价空间可能收窄 |
| **动态盈亏平衡年限** | `< 5.0` 年 | 🔴 **盈亏平衡出手信号** | 代入最新 30 年利率与区域中位房价的租买净值模型，持有低于阈值年限即可跑赢租房 |
| **库存周转天数 (Median DOM)** | `< 55` 天 | 🟡 **去化加速信号** | 从挂牌到成交的中位耗时；越短说明周转越快、市场活跃度回升 |
| **30 年固定房贷利率** | `< 6.0%` | 🟡 **利率拐点信号** | FRED `MORTGAGE30US` 周均利率；下行会降低月供并吸引观望买家入场 |
| **市场吸收速度 (Pending/Active)** | `> 30%` | 🟡 **吸收速度回暖信号** | `Pending Sales / Active Listings`，对需求回暖最敏感，通常领先成交价反弹 1–2 个月 |
| 以上均未触发 | — | 🟢 **买方占优 / 维持观望** | 库存与周转仍偏向买家，可继续租房观察或从容议价 |

### 阈值持久化方式
- **实时 Web App 模式**：自动保存至本地 SQLite（`GET / POST / DELETE /api/thresholds`），`/api/market` 也支持通过 `moi_below`、`dom_below`、`rate_below`、`break_even_below`、`absorption_above` 查询参数临时覆盖。
- **静态 GitHub Pages 模式**：自动保存在浏览器 `localStorage` 中。
- **GitHub Actions 周报**：可在仓库 **Settings → Secrets and variables → Actions → Variables** 中配置 `ALERT_MOI_BELOW`、`ALERT_DOM_BELOW`、`ALERT_RATE_BELOW`、`ALERT_BREAK_EVEN_BELOW`、`ALERT_ABSORPTION_ABOVE`。

### 动态盈亏平衡模型参数

模型对比「买房 vs. 租房并将首付及每月差额投入市场」的月度净值曲线，默认参数如下（均可按目标州税率与个人情况通过环境变量覆盖）：

- 首付 `RVB_DOWN_PAYMENT_PCT`（默认 `0.20`） / 贷款年限 `RVB_LOAN_TERM_YEARS`（默认 `30`）
- 房产税率 `RVB_PROPERTY_TAX_RATE`（默认 `0.019`） / 房屋保险 `RVB_INSURANCE_RATE`（默认 `0.0045`） / 维护成本 `RVB_MAINTENANCE_RATE`（默认 `0.008`） / HOA `RVB_HOA_ANNUAL`（默认 `600` 美元/年）
- 买入交易费 `RVB_BUY_CLOSING_PCT`（默认 `0.03`） / 卖出交易费 `RVB_SELL_CLOSING_PCT`（默认 `0.06`）
- 年化房价涨幅 `RVB_APPRECIATION_RATE`（默认 `0.038`） / 年化租金涨幅 `RVB_RENT_GROWTH_RATE`（默认 `0.032`） / 投资机会成本 `RVB_INVESTMENT_RETURN_RATE`（默认 `0.048`）
- 月租锚定方式：默认按区域 24 个月均价 × `RVB_RENT_TO_PRICE_RATIO`（`0.0058`）估算；也可直接设置 `RENT_MONTHLY` 指定你的实际月租。

## 快速开始：全美交互式搜索 Web App（FastAPI）

```bash
# 1. 创建虚拟环境并安装依赖
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 2. 启动本地 Web App（推荐加上 --reload 方便调试）
uvicorn app:app --host 0.0.0.0 --port 8000 --reload
# 浏览器打开 http://localhost:8000（若 8000 端口被占用，可改为 --port 8001）
```

- **搜索示例**：
  - 5 位 ZIP 邮编：`95014`、`78717`、`10001`、`98052`
  - 县（County）：`King County, WA`、`Santa Clara County, CA`、`Travis County, TX`
  - 学区（School District）：`Cupertino Union, CA`、`Palo Alto USD`、`Round Rock ISD`（自动展开 `ISD` / `CISD` / `USD` 等常见缩写）
- **缓存机制**：SQLite 缓存位于 `.cache/market_cache.sqlite`（已加入 `.gitignore`）。首次查询未缓存的新区域时需流式筛选 Redfin 公开 CSV（County 约 5–15 秒，ZIP/学区约 60–90 秒），缓存后 7 天内秒开（FRED 利率 6 小时，学区边界 30 天）。若仓库内已存在 `docs/data/history.json`，启动时会自动预热缓存。

## 本地 CLI 测试与静态预览

```bash
# 运行离线单元测试
python -m unittest discover -s tests -v

# 本地试运行监控脚本（拉取数据、更新 docs/data/history.json 并在终端打印报告，不发送邮件）
DRY_RUN=true python monitor.py

# 本地快速调试开关
DRY_RUN=true SKIP_ZIPS=true python monitor.py       # 跳过 ZIP 级大文件下载（保留已有 ZIP 历史）
DRY_RUN=true SKIP_LISTINGS=true python monitor.py   # 跳过 HomeHarvest 在售房源抓取

# 静态预览 docs/ 目录（请勿直接双击 HTML，以免浏览器拦截 fetch）
python3 -m http.server -d docs 8000
```

## Fork 与部署到 GitHub（每周自动监控 + 免费看板）

> **安全说明**：所有邮箱密码与 Webhook 密钥均保存在你自己的 GitHub Repository Secrets 中，**不会**写入 Git 仓库，其他人 Fork 或 Clone 时无法获取你的任何凭据。

1. **Fork 本仓库**到你自己的 GitHub 账号。
2. **自定义监控区域**（可选）：编辑 `config.py` 中的 `TARGET_REGION`（如 `"King County, WA"`）与 `TARGET_ZIPS`（你关注的 ZIP 字典）。
3. **配置通知 Secrets**：打开你的仓库 **Settings → Secrets and variables → Actions → Secrets → New repository secret**，逐条添加所需渠道（至少配置一种）：
   - **Gmail SMTP**（需要开启 Google 两步验证并生成 16 位 [App Password](https://myaccount.google.com/apppasswords)，**不要**填登录密码）：
     - `SMTP_USER`：发件 Gmail 地址
     - `SMTP_PASS`：16 位 Google App Password（无空格）
     - `TO_EMAIL`：收件邮箱（支持英文逗号分隔多个邮箱）
   - **Discord Webhook**（可选）：`DISCORD_WEBHOOK_URL`
   - **Slack Webhook**（可选）：`SLACK_WEBHOOK_URL`
   - **Telegram Bot**（可选）：`TELEGRAM_BOT_TOKEN`、`TELEGRAM_CHAT_ID`
4. **配置可选 Variables**（**Settings → Secrets and variables → Actions → Variables**）：
   - 预警阈值：`ALERT_MOI_BELOW`、`ALERT_DOM_BELOW`、`ALERT_RATE_BELOW`、`ALERT_BREAK_EVEN_BELOW`、`ALERT_ABSORPTION_ABOVE`
   - 租买模型：`RENT_MONTHLY` 及上述 `RVB_*` 参数
   - 在售房源筛选：`LISTING_BEDS_MIN`（默认 `3`）、`LISTING_SQFT_MIN`（默认 `2000`）、`LISTING_PRICE_MIN`（默认 `480000`）、`LISTING_PRICE_MAX`（默认 `600000`）、`LISTING_YEAR_BUILT_MIN`（默认不限）、`LISTING_NEW_DAYS`（默认 `7`）、`SKIP_LISTINGS`（设为 `true` 可关闭抓取）
   - 自定义看板域名：`DASHBOARD_URL`（未设置时自动按 `GITHUB_REPOSITORY` 推导 GitHub Pages 链接）
5. **开启 GitHub Pages**（可选）：打开 **Settings → Pages** → **Build and deployment** → Source 选择 `Deploy from a branch`，Branch 选择 `main`，目录选择 **`/docs`**，点击 **Save**。
6. **手动测试与自动运行**：进入 **Actions → Weekly Housing Monitor → Run workflow** 可立即测试（勾选 `dry_run` 可仅在日志中预览）。之后每周一 `14:00 UTC`（美东 9:00/10:00 AM · 美中 8:00/9:00 AM · 美西 6:00/7:00 AM）会自动执行并提交更新后的 `docs/data/`。
