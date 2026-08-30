# Robinhood Chain Profitable Wallet Scanner V1 / V1.1

一个极简、只读的 Robinhood Chain 热门 Token 盈利钱包交叉筛选器。它每轮读取热门榜 Top 30，为新 Token 读取按 realized PNL 排序的 Top 100 地址，并在首次发现后的 30 分钟和 120 分钟各复查一次。不同 Token 中重复盈利的钱包按以下顺序排序：

1. `profitable_tokens` 降序
2. `total_realized_pnl` 降序
3. `average_pnl_per_token` 降序

V1 没有前端、交易、签名、私钥、Telegram、机器人过滤、复杂评分、数据库或第三方数据源。

V1.1 在不重新扫描热门 Token 的前提下，只读取现有 `profitable_tokens >= 3` 候选，通过 OKX Address Analysis API 补充 7 天画像并进行简单分层。

## OKX 官方接口

- 热门 Token：`GET https://web3.okx.com/api/v6/dex/market/token/hot-token`
  - `rankingType=4`（Trending）
  - `chainIndex=4663`
  - `rankingTimeFrame=1`（5 分钟）
  - `riskFilter=false`（不因风险标签过滤）
  - `limit=30`（取配置值，最大 100）
- 盈利地址：`GET https://web3.okx.com/api/v6/dex/market/token/top-trader`
  - 不传 `tagFilter`，因此不排除 sniper、insider、bot 等标签
  - 官方说明默认按 realized income 倒序，`limit=100`

官方文档：

- https://web3.okx.com/onchainos/dev-docs/market/market-token-hot-token
- https://web3.okx.com/onchainos/dev-docs/market/market-token-top-trader
- https://web3.okx.com/onchainos/dev-docs/home/supported-chain
- https://web3.okx.com/onchainos/dev-docs/home/api-access-and-usage

截至 2026-08-31，OKX 的 Supported Networks 页面仍将 Robinhood 列为 Open API Market 支持网络，`chainIndex=4663`。最终是否支持某个具体 endpoint 仍以真实 API 响应为准；返回 `50038`、`81004` 或 `Unsupported chain` 时，本工具记录 `UNSUPPORTED`，不会伪造数据。

## 环境要求

- Python 3.10+
- OKX OnchainOS/Open API 的 API Key、Secret Key、Passphrase
- 无第三方 Python 依赖

在 OKX Developer Portal 创建 API 项目后：

```powershell
Copy-Item .env.example .env
notepad .env
```

填写：

```dotenv
OKX_API_KEY=your_api_key
OKX_SECRET_KEY=your_secret_key
OKX_PASSPHRASE=your_passphrase
```

`.env` 已加入 `.gitignore`。不要把凭据贴到终端日志、报告或 Git 中。

## 配置

所有扫描参数都在 `config.yaml`：

```yaml
chain_index: 4663
scan_interval_minutes: 5
hot_token_limit: 30
top_trader_limit: 100
min_profitable_tokens: 3
rescan_delays_minutes:
  - 30
  - 120
```

## 运行

一次性扫描：

```powershell
python main.py --once
```

持续扫描（每 5 分钟；按配置值）：

```powershell
python main.py --watch
```

对现有 V1 候选运行 V1.1 钱包画像：

```powershell
python v1_1.py
```

按 `Ctrl+C` 安全停止。程序只调用两个 GET 接口，不包含任何签名交易、授权、swap 或广播代码。

`--once` 会处理本轮新 Token，也会补做已经到期但尚未成功的 30/120 分钟复查。要准时完成延迟复查，请保持 `--watch` 运行，或每 5 分钟外部调用一次 `--once`。若程序停机太久，导致同一 Token 的多个窗口已经同时过期，V1 只请求最新窗口并把较早窗口记录为 `MISSED`；它不会用背靠背请求伪装两个不同时间的快照。

## 输出

- `data/tokens.json`：Token 的首次/最后发现时间、出现次数、市值、流动性和三次扫描状态。
- `data/token_wallets.json`：每个 Token 的钱包并集以及扫描记录。同一个 wallet-token 在三次快照中只计一次；再次出现时用较新的 realized PNL 覆盖，不能跨快照相加。
- `reports/top100_wallets.csv`：达到 `min_profitable_tokens` 的前 100 个钱包。
- `reports/latest.md`：同一候选集的前 20 个钱包。
- `data/v1_1_profiles.json`：V1.1 的规范化钱包画像、接口状态和错误记录。
- `reports/v1_1_wallets.csv`：全部 V1.1 候选，按 tier、热门币命中数、7D 胜率、仓位匹配和 7D PNL 排序。
- `reports/v1_1_top20.md`：V1.1 前 20。

若当前没有钱包在至少 3 个热门 Token 中重复出现，CSV 仍会包含表头，Markdown 会明确写出空结果；工具不会注入样例数据。

## 当前字段限制

`top-trader` 官方响应直接提供：钱包、`realizedPnlUsd`、`boughtAmount`、`soldAmount`。它当前没有返回以下要求字段，因此 V1 按约定保存为 `null`：

- `roi`
- `buyCount`
- `sellCount`

`boughtAmount` 和 `soldAmount` 是 Token 数量，不是美元金额。V1 不做推导，避免引入不可靠计算。

V1.1 只新增以下只读 GET：

- `/api/v6/dex/market/portfolio/supported/chain`
- `/api/v6/dex/market/portfolio/overview`（`timeFrame=3`，7 天）
- `/api/v6/dex/market/portfolio/recent-pnl`（`limit=1`，最近活跃时间）

V1.1 不修改 `reports/top100_wallets.csv` 或 `reports/latest.md`。字段缺失时保留为空，不使用第三方数据源补齐。
`buyTxVolume` / `sellTxVolume` 的官方字段说明没有明确币种，因此 V1.1 不把它们猜测为 USD，`7d_buy_volume_usd` / `7d_sell_volume_usd` 保持为空。

OKX Market API 当前有免费月额度；超额时可能返回 HTTP 402。工具会记录 `PAYMENT_REQUIRED` 并停止，不会执行 x402 支付或任何钱包签名。401、402、429 和明确的 unsupported-chain 响应分别记录为 `AUTH_REQUIRED`、`PAYMENT_REQUIRED`、`RATE_LIMITED`、`UNSUPPORTED`，不会当成空数据。

## 本地验证

不访问网络的确定性测试：

```powershell
python -m unittest discover -s tests -v
```

该测试只验证持久化、首次扫描去重、30/120 分钟复查、wallet-token 去重、交叉聚合、排序和报告生成；它不替代真实 OKX API 验收。
