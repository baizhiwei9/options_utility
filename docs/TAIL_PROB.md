# 期权隐含上下行概率（5/20 交易日）

给「未来多少天跌多少 / 涨多少」一个可复算的答案：用当日期权链隐含的风险中性分布，
算跌 5%/10%/3σ 与涨 5%/10%/3σ 的概率。

## 一、口径

| 项目 | 口径 |
|---|---|
| 标的 | A 股五轨：300ETF(510300)、500ETF(510500)、创业板ETF(159915)、科创50ETF(588000)、中证1000(MO) |
| 数据 | DataHub 出口（`hub_option_api`）：`opt_basic` + `opt_daily` + 基金/指数日线 |
| 期限 | 5 / 20 个交易日，用含未来排期的交易日历映射到真实日期 |
| 分布 | 各到期 IV 微笑按总方差 `w=σ²T` 在 T 上线性插值；不足时常数 IV 外推 |
| 概率 | 由 Black-76 重建看涨价格，一阶导取风险中性 CDF：`P(F_T≤K)=1+dC/dK` |
| 3σ 门槛 | σ 由同一组 OTM 期权价格的 BKM 矩给出，非历史波动 |
| 收益定义 | `R = F_T/F − 1`，远期口径，均值≈0 |

⚠️ 目标日在未来不需要未来行情：概率是用**今天**的期权链算的，最新交易日即可给出 20 日概率。

## 二、库结构（SQLite）

默认库：`outputs/cn/tail_prob.db`（`OPTIONS_CN_DATA_DIR` 可整体换盘）。

```
tail_metrics(
  target, trade_date, horizon,      -- 主键 (target, trade_date, horizon)
  spot, sigma_ann, std_h, skew, kurt,
  p3sig, p5, p10,                   -- 跌 3σ / 5% / 10%
  u3sig, u5, u10,                   -- 涨 3σ / 5% / 10%
  extrap, cover3sig, n_legs, updated_at
)
```

- 只存指标，不存原始链（每标的每日约 800 行，体积大，留在 outputs 缓存）。
- 同一天重复跑是 upsert，不产生重复行。

### 口径配置：`config/tail_prob.json`

窗口、门槛、标的、最小档位数、回看天数、库路径都写在配置文件里，不再散在代码：

```json
{
  "db": "outputs/cn/tail_prob.db",
  "horizons": [5, 20],
  "metrics": {"down_pct": [0.05, 0.10], "up_pct": [0.05, 0.10], "sigma_k": 3.0},
  "risk_free_rate": 0.015,
  "min_legs": 40,
  "lookback_days": 3,
  "targets": {"300ETF": {"exchange": "SSE", "opt_code": "OP510300.SH",
                         "underlying": "510300.SH", "kind": "fund"}}
}
```

每次入库会把配置快照写进库里的 `tail_config` 表（key/value + updated_at），
回算时能确认当时用的是哪套参数；改口径只改文件，历史数据不重算。

### 历史基线：`params/tail_prob_history_<target>.pkl`

历史序列当**参数**存，不用 CSV：

- 冻结基线随代码进仓库：`params/tail_prob_history_300ETF.pkl`（约 350 KB，1685 行，含 5/20 日全部字段）；
- 每日新增只进 SQLite（`tail_metrics`），不改基线；
- 读取时 `merged_series()` 先读基线、再读库，**同日期以库为准**（库更新更晚）；
- 需要重切基线时：

```bash
python cli.py tail-prob --targets 300ETF --export-pkl params/tail_prob_history_300ETF.pkl
```

pickle 里是 `{version, target, created_at, rows, columns, df}`，dtype 原样保留，
不经过 Excel、不会被误改；CSV 只作临时调试，不作为中间产物落库。

## 三、日更

```bash
python cli.py tail-prob --targets 300ETF --days 3     # 增量
python cli.py tail-prob --targets 300ETF --latest     # 只看最新读数
bash run/tail_daily.sh                                # cron 入口
```

建议 crontab（收盘后、日线落库后）：

```
40 16 * * 1-5  cd /path/to/options_utility && bash run/tail_daily.sh --days 3
```

为什么是「回看 3 天」而不是只跑当天：期权结算价偶尔会在次日修正，回看几天可覆盖修正；
真正新增的只有 1 天。

## 四、限制（必须随结果一起说）

1. **5 日窗口多数靠外推**：A 股只有月合约，5 交易日（约 7 日）常落在最近到期之前，
   `extrap=1` 的比例约 75%。绝对值打折看，相对变化与拐点更可靠。
2. **20 日 3σ 覆盖不足**：仅约 69% 的交易日行权价覆盖到 3σ，其余为常数 IV 外推。
3. **风险中性 ≠ 物理**：概率含风险溢价，系统性高于事后频率（20 日跌 5% 隐含约 15%，
   已实现约 13.6%；20 日跌 10% 隐含 3.9%，已实现 1.3%）。
4. **不预测方向**：隐含 p5 与下一期已实现跌幅相关系数约 −0.05，定位是「风险定价贵不贵」。

## 五、扩展

`TARGETS` 里补一个标的（交易所、opt_code、标的代码、fund/index）即可；取数与编排已通用。
新增标的首次需回补历史：

```bash
python cli.py tail-prob --targets 500ETF --start 20191223 --end 20261204
```