# Williamson County (North Austin) Housing Market Monitor

自动化、零成本的德州北奥斯汀 **Williamson County** 独栋屋（Single Family Residential）房产市场监控工具，通过 GitHub Actions 每周定时拉取官方公开数据、判断买房/租房拐点阈值，并发送预警周报。

完整需求与分阶段规划见 [williamson_county.md](./williamson_county.md)。

## 当前进度：Phase 4 + 全美交互式搜索 Web App 已完成

### Phase 1: MVP 核心闭环
- [x] 项目结构初始化、`config.py` 与 `requirements.txt`
- [x] `fetch_williamson_data()`：分块流式读取 Redfin 官方 S3 County 数据并提取近 24 个月记录
- [x] `fetch_mortgage_rate()`：拉取 FRED 近 24 个月 30 年固定房贷利率（`MORTGAGE30US`）
- [x] 决策预警引擎与纯文本周报生成（MoM / YoY 对比 + 6 个月趋势快照）
- [x] Gmail SMTP 邮件推送（支持 `DRY_RUN=true` 本地调试）
- [x] GitHub Actions 每周定时任务（`cron: '0 14 * * 1'`）与手动触发（`workflow_dispatch`）

### Phase 2: 数据持久化与趋势看板（GitHub Pages Dashboard）
- [x] `monitor.py` 新增 JSON 导出、24 个月冷启动与按日期增量去重合并（`docs/data/history.json`）
- [x] `weekly_monitor.yml` 新增自动 `git commit & push`（仅在 `docs/data/history.json` 有变化时提交）
- [x] 单文件响应式前端 `docs/index.html`（Tailwind CSS + Chart.js + 预警线 + `12M` / `24M` / `全部` 切换）
- [x] 周报邮件末尾自动附上 GitHub Pages 看板链接（优先读取 `DASHBOARD_URL`，否则自动按 `GITHUB_REPOSITORY` 推导）

### Phase 3: 10 分学区 ZIP 细粒度监控
- [x] 接入 Redfin ZIP 级 S3 数据源（`zips_in_top_50_metros.csv`，备用 `all_zips.csv`），单次流式过滤 4 个重点学区 ZIP：`78717` (Avery Ranch / Brushy Creek)、`78681` (West Round Rock)、`78613` (Cedar Park)、`78641` (Leander)
- [x] 周报新增“核心 10 分学区 ZIP 横向对比表”及学区局部预警提示
- [x] `docs/data/history.json` 升级至 `schema_version: 2`，支持各 ZIP 历史数据增量合并与容错保留
- [x] `docs/index.html` 新增顶部区域下拉选择器与可点击的学区横向对比表（支持一键切换 KPI 与 4 组趋势图）

### Phase 4: 微观房源追踪与多渠道推送
- [x] `listings.py`：集成 `HomeHarvest`（Python `>= 3.11` 环境自动安装），追踪目标 ZIP 内符合条件的独栋屋（默认 `3+ Beds`, `2,000+ Sqft`, `$480k - $600k`，支持可选 `LISTING_YEAR_BUILT_MIN`）
- [x] 通过 `docs/data/listings.json` 持久化 `price_tracker`，自动识别 **新盘** 与 **降价盘**（并同步展示于周报【六】与 `docs/index.html` 精选房源区块）
- [x] `notifiers.py`：新增 **Discord / Slack / Telegram Webhook** 多渠道通知适配器，支持独立容错与 `DRY_RUN=true` 调试

## 数据源说明（免 API Key、官方直连）

1. **Redfin Data Center (AWS S3)**
   - 主链接：`https://redfin-public-data.s3.us-west-2.amazonaws.com/redfin_data_center/property_types/monthly/counties_in_top_50_metros.csv`
   - 备用链接：`https://redfin-public-data.s3.us-west-2.amazonaws.com/redfin_data_center/property_types/monthly/all_counties.csv`
   - 过滤条件：`REGION NAME == "Williamson County, TX"`、`PROPERTY TYPE == "Single Family Residential"`、`IS SEASONALLY ADJUSTED == False`
   - 内存优化：流式请求 + `pandas.read_csv(..., chunksize=100_000, usecols=...)`，避免 Runner 内存溢出。
   - *注：Redfin 旧版 `redfin_market_tracker/*.tsv000.gz` 路径已返回 `403 AccessDenied`，本项目已同步切换至 Redfin 官方新版 `redfin_data_center/property_types/monthly/` 公开 CSV。*
2. **Redfin ZIP 级数据（Phase 3）**
   - 主链接：`https://redfin-public-data.s3.us-west-2.amazonaws.com/redfin_data_center/property_types/monthly/zips_in_top_50_metros.csv`（约 1.44 GB，单次流式筛选耗时约 75–85 秒）
   - 备用链接：`https://redfin-public-data.s3.us-west-2.amazonaws.com/redfin_data_center/property_types/monthly/all_zips.csv`
   - 重点监控 ZIP：`78717` (Avery Ranch / Brushy Creek)、`78681` (West Round Rock)、`78613` (Cedar Park)、`78641` (Leander)
   - *统计口径说明：Redfin 官方 ZIP 级数据采用 **3 个月滚动窗口**（例如 `2026-09-01 ~ 2026-11-30`），而 County 级数据为单月统计。看板和周报均会标注周期范围；本地快速调试时可设置 `SKIP_ZIPS=true` 跳过 ZIP 下载。*
3. **FRED（美联储圣路易斯分行）**
   - 直链：`https://fred.stlouisfed.org/graph/fredgraph.csv?id=MORTGAGE30US`

## 预警阈值（可在看板 UI、`config.py` 或环境变量中调整）

在看板顶部可直接修改三个预警阈值并即时查看各指标的定义、状态灯、KPI 徽章、趋势图虚线及学区对比表变化：
- **实时 Web App 模式**：自动持久化至本地 SQLite（`GET/POST/DELETE /api/thresholds`），`/api/market` 也支持通过 `moi_below`、`dom_below`、`rate_below` 参数临时覆盖。
- **静态 GitHub Pages 模式**：自动保存在浏览器 `localStorage` 中。
- **GitHub Actions 周报邮件**：可在仓库 **Settings → Secrets and variables → Actions → Variables** 中设置 `ALERT_MOI_BELOW`（默认 `4.5`）、`ALERT_DOM_BELOW`（默认 `55`）、`ALERT_RATE_BELOW`（默认 `6.0`）。

| 触发条件 | 预警级别 | 业务含义 |
| :--- | :--- | :--- |
| `months_of_supply < 4.5` | 🔴 **库存收紧预警** | 买方议价空间和 Seller Credit / 2-1 Buydown 补贴可能收窄 |
| `break_even_years < 5.0` | 🔴 **盈亏平衡出手信号** | 按本周 30 年利率和中位房价，买房持有不到 5 年即可跑赢租房 |
| `median_dom < 55` | 🟡 **去化加速信号** | 房屋周转明显变快，市场活跃度回升 |
| `MORTGAGE30US < 6.0` | 🟡 **利率拐点信号** | 买房盈亏平衡点大幅前移，观望买家可能集中入场 |
| `pending_to_active_ratio > 30%` | 🟡 **吸收速度回暖信号** | `Pending / Active Listings` 升高，往往领先成交价反弹 1–2 个月 |
| 以上均未触发 | 🟢 **买方占优 / 维持观望** | 库存与周转仍偏向买家，可继续租房观察或从容议价 |

### 动态盈亏平衡模型说明（可在环境变量中微调）

默认采用德州 / 北奥斯汀自住（Homestead）参数：首付 `20%`、30 年贷款、房产税 `1.9%`、保险 `0.45%`、维护 `0.8%`、HOA `$600/年`、买卖交易费 `3% / 6%`、年化房价涨幅 `3.8%`、年化租金涨幅 `3.2%`、机会成本收益 `4.8%`、基准月租价租比 `0.58%`（以区域 24 个月均价锚定租金，或直接设置 `RENT_MONTHLY` 指定你的实际月租）。

可选环境变量：`ALERT_BREAK_EVEN_BELOW`、`ALERT_ABSORPTION_ABOVE`、`RENT_MONTHLY`、`RVB_PROPERTY_TAX_RATE`、`RVB_DOWN_PAYMENT_PCT`、`RVB_APPRECIATION_RATE` 等（见 `config.py`）。

## 本地开发与测试

```bash
# 1. 创建虚拟环境并安装依赖
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 2. 运行离线单元测试
python -m unittest discover -s tests -v

# 3. 本地试运行（拉取真实 County + ZIP 数据、更新 docs/data/history.json 并打印周报，不发送邮件）
DRY_RUN=true python monitor.py

# （可选）本地快速调试，跳过 1.44 GB 的 ZIP 级 CSV 下载（会保留已有 ZIP 数据）
DRY_RUN=true SKIP_ZIPS=true python monitor.py

# （可选）跳过 Phase 4 微观房源抓取
DRY_RUN=true SKIP_LISTINGS=true python monitor.py

# 4. 本地预览趋势看板（请勿直接双击 HTML，以免浏览器拦截 fetch）
python3 -m http.server -d docs 8000
# 浏览器打开 http://localhost:8000
```

## GitHub Pages 趋势看板配置

1. 打开仓库 **Settings → Pages**。
2. 在 **Build and deployment** 下，Source 选择 **Deploy from a branch**。
3. Branch 选择 `main`，目录选择 **`/docs`**，点击 **Save**。
4. 等待约 1 分钟后即可访问 `https://<username>.github.io/<repo>/`。
5. （可选）如果你使用自定义域名，可在 **Settings → Secrets and variables → Actions → Variables** 中新增 Repository Variable `DASHBOARD_URL`；未设置时，工作流会自动根据 `GITHUB_REPOSITORY` 生成默认 GitHub Pages 链接并附加到每周邮件末尾。

## GitHub Actions 部署与 Secrets 配置

1. 将本仓库推送至 GitHub（Public 或 Private 均可，在免费额度内运行）。
2. 打开仓库的 **Settings → Secrets and variables → Actions → New repository secret**，添加以下通知 Secrets（Gmail SMTP 与任意 Webhook 可单独使用或同时启用）：
   - Gmail SMTP：`SMTP_USER`、`SMTP_PASS`（16 位 App Password）、`TO_EMAIL`（支持逗号分隔多个收件人）
   - Discord Webhook（可选）：`DISCORD_WEBHOOK_URL`
   - Slack Webhook（可选）：`SLACK_WEBHOOK_URL`
   - Telegram Bot（可选）：`TELEGRAM_BOT_TOKEN`、`TELEGRAM_CHAT_ID`
3. （可选）在 **Variables** 中自定义 Phase 4 微观房源筛选条件或开关：
   - `LISTING_YEAR_BUILT_MIN`（例如 `2010`，不填则不限建年）
   - `SKIP_LISTINGS`（设为 `true` 可临时关闭 HomeHarvest 房源抓取）
   - `DASHBOARD_URL`（仅使用自定义域名时设置）
4. 进入仓库 **Actions → Weekly Williamson County Housing Monitor → Run workflow** 可立即手动测试（勾选 `dry_run` 可仅在日志中预览报告）。
5. 自动运行时间：每周一 `14:00 UTC`（奥斯汀时间冬令时 8:00 AM / 夏令时 9:00 AM）。

## 交互式全美搜索 Web App（FastAPI）

除了每周自动运行的 GitHub Actions + 静态 GitHub Pages 模式外，本项目还提供支持**全美任意 ZIP、County、School District** 实时搜索的 FastAPI Web 应用：

```bash
# 安装依赖后启动本地 Web App
python app.py
# 或使用开发热重载
uvicorn app:app --reload
# 浏览器打开 http://localhost:8000
```

- **支持查询类型**：
  - 5 位 ZIP 邮编：`78717`、`95014`、`10001` 等
  - 县（County）：`Williamson County, TX`、`Travis County, TX`、`Santa Clara County, CA` 等
  - 学区（School District）：`Round Rock ISD`、`Leander ISD`、`Cupertino Union, CA`、`Palo Alto USD` 等（通过免费免 Key 的 **U.S. Census TIGERweb API** 解析学区边界并匹配下属全部 ZIP，再单次流式拉取 Redfin 数据进行聚合与横向对比）
- **本地 SQLite 缓存（`.cache/market_cache.sqlite`）**：启动时自动从 `docs/data/history.json` 预热 Williamson County 及 4 个重点学区 ZIP；首次查询新区域后会缓存 7 天（FRED 利率 6 小时、学区边界 30 天），再次查询秒开。
- **动态房源筛选**：在 Web App 模式下可实时调整卧室数、面积、价格区间和最早建年并查询在售房源（需 Python `>= 3.11` 环境以启用 `homeharvest`）。
- **静态兼容**：部署在 GitHub Pages 上时，前端自动检测无 `/api/health` 后端并无缝回退到静态 `docs/data/history.json` 模式。

## 可选环境变量说明（Phase 4 房源筛选）

- `LISTING_BEDS_MIN`（默认 `3`）
- `LISTING_SQFT_MIN`（默认 `2000`）
- `LISTING_PRICE_MIN`（默认 `480000`）
- `LISTING_PRICE_MAX`（默认 `600000`）
- `LISTING_YEAR_BUILT_MIN`（默认不限）
- `LISTING_NEW_DAYS`（默认 `7`，上市天数 `<= 7` 天标记为新盘）
- *注：`homeharvest` v2.x 要求 Python `>= 3.11`。GitHub Actions 运行在 Python 3.11 上会自动安装并执行房源抓取；若本地 Python 版本 `< 3.11`，程序会自动跳过房源抓取而保持宏观监控正常运行。*
