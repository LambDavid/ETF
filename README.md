# ETF 跟踪器 · 今日国家队上班了吗

一个**纯静态**的 ETF 资金动向看板：打开页面即可看到「今天有没有大资金借道 ETF 进场」的判断，
以及每只 ETF 的成交额强度、份额申赎、日内成交节奏。

- 前端：一个 `index.html`（内联 CSS/JS，零构建、零依赖）
- 数据：`data/snapshot.js` 每日快照 + 前端直连行情接口做盘中实时刷新
- 更新：`scripts/update_data.py` 收盘后跑一次，重建快照

## 本地预览

```bash
python -m http.server 8080
# 浏览器打开 http://localhost:8080
```

> 直接双击 `index.html` 会因为 `file://` 协议取不到 `data/snapshot.js`，必须走本地服务器。

## 目录结构

```
.
├── index.html                  # 单文件页面：样式、图表、判断逻辑全在内联脚本里
├── data/
│   └── snapshot.js             # 每日快照（window.SNAPSHOT = {...}），页面动态加载
├── config/
│   └── etf_list.json           # 24 只标的的静态元数据：代码、跟踪指数、分组、汇金持仓
├── scripts/
│   └── update_data.py          # 重建快照的抓取脚本（仅用标准库，无需 pip install）
└── .github/workflows/
    ├── pages.yml               # push 到 main 自动发布到 GitHub Pages
    └── update-data.yml         # 每个交易日 15:30 自动更新快照并发布
```

`config/etf_list.json` 里的 `group` 决定页面「核心池」统计口径（`core` 共 20 只），
`huijin_yi` 是 Wind 2025 年报前十大持有人口径的汇金持仓，属于**静态不可更新**字段。

## 每日更新

收盘后（15:00 之后）执行：

```bash
python scripts/update_data.py
```

常用参数：

| 参数 | 作用 |
| --- | --- |
| `--dry-run` | 结果写到 `data/snapshot.preview.js`，不碰正式快照，方便先对比 |
| `--verify` | 用最后一个完整交易日回归校验各指标口径，不写文件 |
| `--symbols 510300,159915` | 只更新指定标的，调试用 |
| `--force` | 未收盘也强制覆盖正式快照（正常不要用） |

脚本自带保护：**盘中或盘前运行不会覆盖正式快照**，只会写 `snapshot.preview.js`，
避免把半天的成交额当成全天写进页面。

## 自动更新（已配置）

`.github/workflows/update-data.yml` 每个交易日北京时间 **15:30** 自动执行：

1. 跑 `scripts/update_data.py` 重建快照
2. 校验结构（24 只标的、交易日、份额历史非空）
3. 快照有变化 → 提交推送，并顺带发布 Pages
4. 数据没变（周末、节假日、接口还没更新）→ 跳过提交和发布

时间写在 `cron: "30 7 * * 1-5"`（UTC，等于北京时间 15:30 + 周一到周五），要改时间改这一行即可。

两个细节：

- `GITHUB_TOKEN` 推送的提交**不会**触发 `on: push` 工作流（GitHub 防递归），
  所以发布步骤内嵌在 `update-data.yml` 里，不依赖 `pages.yml`
- 脚本会把「数据完全相同」的情况识别出来并沿用上次的 `generated_at`，
  否则节假日每次重跑都会因为刷新时间戳而产生一个空提交

也可以在 **Actions → 每日快照更新 → Run workflow** 手动触发一次。

## 数据来源

| 数据 | 接口 | 用途 |
| --- | --- | --- |
| 实时行情 | 腾讯 `qt.gtimg.cn` | 现价、涨跌幅、成交额、换手率、总市值、总份额、外盘/内盘 |
| 5 分钟 K 线 | 新浪 `quotes.sina.cn` | 日内累计成交额分布、全天成交额、尾盘 30 分钟占比 |
| 日 K 线 | 腾讯 `web.ifzq.gtimg.cn` | 补足 5 分钟数据覆盖不到的早期交易日（成交量×均价估算成交额） |

## 指标口径

| 字段 | 定义 |
| --- | --- |
| `amount_yi` | 当日成交额（亿元） |
| `avg20_yi` | **前** 20 个完整交易日全天成交额均值，不含当日 |
| `shape[i]` | 前 20 个完整交易日，第 i 根 5 分钟 bar 的累计成交额占全天比例的均值，48 个点 |
| `tail_ratio` | 当日最后 30 分钟成交额占全天比例 |
| `tail_ratio_base` | 前 20 个完整交易日 `tail_ratio` 的均值 |
| `subscr_net_yi` | (今日总份额 − 上一快照日总份额) × 现价 / 1e8，即估算净申赎 |

盘中「今天成交额是 20 日均额的几倍」不能直接相除——半天成交额对上全天均额必然偏低。
页面用 `shape` 查出「这个时点历史平均已走完全天的百分之几」，把分母同比例缩小，分子分母才可比。
`update_data.py --verify` 会重算上表所有字段并与快照逐项比对，正常应达到 23/24 只逐字段完全一致。

## 发布到 GitHub Pages

仓库已带 `.github/workflows/pages.yml`：推到 `main` 后自动发布。

首次使用需要在仓库 **Settings → Pages → Build and deployment → Source** 选择 **GitHub Actions**。
之后页面地址为 `https://<你的用户名>.github.io/<仓库名>/`。

## 来源与免责声明

页面版式与分析口径来自原项目 [star123-creator/etf-tracker](https://github.com/star123-creator/etf-tracker)，
本仓库在其公开的页面与快照基础上重建了数据更新管线（原仓库未公开生成脚本，也未附开源许可证，
如需二次分发请自行确认授权）。

「国家队 / 汪汪队」为市场俗称，非官方表述。页面结论基于公开行情的量价特征**推测**，
不能证明任何机构当日是否交易。ETF 定期报告停止披露前十大持有人，正是为了减少把平准类资金
进出解读为「救市/利好」的噪音交易——本页所做的事与该导向相悖，**仅适合内部研究，不构成投资建议**。
数据来自第三方公开接口，可能存在延迟、缺失或口径差异，请以基金公司公告与交易所披露为准。
