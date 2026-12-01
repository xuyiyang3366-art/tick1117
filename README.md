# fbt — 期货 Tick 回测框架 (第一阶段, 纯 Python, 本地运行)

## 你的数据 (snap_*.csv / .xlsx / .parquet) 直接可用
从仓库根目录运行以下命令，使用随项目提供的 FG605 期货样本：
```bash
python -m pip install pandas numpy openpyxl
python examples/run_demo.py data/snap_FG605_2026-03-02_2026-03-02.xlsx
```
- 自动识别 snap 格式 (time / exchange_t / a_p1 / b_v1 / last_p / v ...), 时间转成北京时间, 以 exchange_t 为准。
- CSV 只读需要的列(45列->28列), 8万行约 0.3 秒。
- 自动清洗: 买卖盘全空的垃圾行、买一>=卖一、集合竞价快照(08:55-09:00, 20:55-21:00); 丢弃行数记在 summary.csv 的 rows_dropped_in_file。
- 夜盘自动归属下一交易日(未处理法定节假日), 日盘/夜盘分别独立回测; 一个文件含多合约/多天也会自动切开。
- 大文件建议先转 parquet: `python tools/convert_to_parquet.py 原目录 新目录` (需 `pip install pyarrow`)。

## 股票快照与逐笔验证

`data/` 同时包含 300750 的盘口快照 CSV 和逐笔事件 Excel。在仓库根目录运行：

```bash
python tools/validate_stock.py --snapshots data/hq-szl2-300750-1-20261123103814723.csv --trades data/hq-szl2-300750-1-20261123103814723-1.xlsx --out results/stock_validation.csv
```

脚本核对逐笔与快照区间的笔数、成交量和成交额，再为核对通过的区间输出各价位成交量和分配误差。

## 成交均价分配与新增参数 (第二版)
用 `成交额增量/(成交量增量*乘数)` 反推两个 tick 之间的成交均价, 再按均价落在盘口的位置(恰好一档 / 买一卖一之间 / 一二档之间 / 更深 / 超出深度)分配成交价位,
并结合 last price 细分; 另有排队推进、订单中途到达、隐含单等参数。**全部参数含义见《参数说明文档》**, 配置入口是 `fbt/core.py` 的 `SimConfig`。
`python tests_allocator.py`、`python tests_merge.py`、`python tests_v3.py` 为对应单元测试; `python examples/run_sweep.py` 做参数敏感性对比(定性比较)。

## v2.1 合并更新
- `match_mode`: `alloc`(默认, 成交均价分配) / `legacy`(第一版旧逻辑, 原样保留) / `auto`(该 tick 有成交额用 alloc, 否则用 legacy)。
- `queue_pos_mode`: `ratio`(用 queue_ratio) / `tail` / `head` / `mid` / `random`(每笔订单在 [queue_random_low, queue_random_high] 内随机, 用 `queue_seed` 保证可复现)。
- 交易所级隐含单: `ExchangeRule.implied_mode / implied_depth_ratio / implied_trade_ratio`(默认全关), 同时作用于排队量、主动单可吃量、成交量。
  用法: `run_backtest(..., rule_overrides={"CZCE": dataclasses.replace(RULES["CZCE"], implied_mode="discount", implied_depth_ratio=0.3)})`。
  比例必须向交易员确认后再填。

- `queue_insert_ratio`(v2.2): T1->T2 盘口某价位显示量净增加时, 假设多大比例的新单排到我方前面(默认0=严格时间优先); 与 `cancel_model`/`cancel_ahead_ratio`(撤单前移)共同描述队列变化。

## v3 更新
- 多档分配支持先验权重 `alloc_beta`(u=q^β, 指数倾斜求解, 保证有唯一解); 整数手取整 `alloc_round`; 方向一致性校验 `direction_check`;
  越界处理新增 `extend/last/mid/sweep/depth_weighted` 与降级标记 `degraded`; `frame_delay`(保守口径, 多等一帧); 固定位移 `queue_cancel_rate`(δ)/`queue_insert_lots`(ξ);
  诊断指标(分配误差、主动买卖占比、降级/方向矛盾计数)写入 summary.csv; `diag_all_ticks` 可在无挂单时也统计整个市场。
- 相对最原始版本, `SimConfig` 新增 29 个参数, `ExchangeRule` 新增 3 个。完整清单、公式与取舍见《v3 演进说明文档》。

## v4 更新：50ms 子盘口重建（诉求2，探索性）
- `SimConfig.intra_tick_ms`: 0=关闭(默认, 走原快照节奏); >0=把每个快照区间切成该毫秒数的子盘口(如 50)。
  引擎在数据层展开 tick, 订单到达/timer/策略行情都按子节奏推进, 不改变撮合器。
- `SimConfig.intra_book_mode`: `event_rebuild`(逐笔给成交时间/价位形状 + QueueModel 给插撤单动态) /
  `uniform_split`(量额均分 + 盘口线性插值, 基线对照); `intra_max_sub` 限制单区间最多子盘口数。
- 固定函数 `fbt.intra_book.build_intra_books(prev, nxt, trades, spec, cfg, qm)` 返回 k 个子盘口:
  **端点硬约束**——最后一个子盘口严格等于终点快照(价/量/last/volume/turnover 全一致), 中间子盘口是回测用假设盘口。
- 有同标的逐笔时走 event_rebuild; 没有逐笔时自动回退到均分形状(source=uniform_fallback), 与基线一致。
- A/B 对照: `python tools/compare_intra_modes.py`; 专项测试: `python tests_intra_50ms.py`。
  FG605 样本上 300 根快照展开为 1496 根 50ms tick(5x), 撮合结果确有变化, 证明细分非纯插值空转。

## 快速开始 (合成数据)
```bash
pip install pandas numpy              # Python >= 3.10
python tests_matching.py              # 撮合规则单元测试
cd examples
python gen_data.py /tmp/syn 4         # 生成合成数据(仅验证流程)
python run_demo.py /tmp/syn               # 并行回测, 结果在 out/summary.csv 与 out/trades/
```

## 目录
| 文件 | 作用 |
|---|---|
| fbt/strategy.py | **交易员模板**: 继承 `Strategy`, 重写 on_tick / on_timer / on_order / on_trade, 用 buy/sell/cancel_order |
| fbt/allocator.py | **成交均价 -> 成交价位分配**(本版新增) |
| fbt/sweep.py | 参数扫描对比(单组敏感性, 定性) |
| fbt/matrix.py | 两阶段参数矩阵 + 按日分片并行 + 稳健性聚合(本版新增) |
| fbt/matching.py | Tick 撮合模拟: 盘口插值、排队、延迟后成交、FOK/FAK/市价单 |
| fbt/engine.py | 事件驱动引擎 (单合约单日), 延迟用事件堆实现 |
| fbt/runner.py | 并行调度: 一个行情文件(一个交易日)=一个任务, ProcessPoolExecutor |
| fbt/contracts.py | 合约乘数/最小变动价位 + 各交易所下单规则 (**需核对**) |
| fbt/data.py | 读 csv/xlsx/parquet + snap 格式适配 + 数据清洗, 列名映射(colmap), 清洗空档(DBL_MAX) |
| examples/simple_mm.py | 示例做市策略 |

## 接入真实数据
一个文件 = 一个交易日(可含多个合约), 列名不同就传 `colmap={"ts": "你的时间列", "last_price": "...", ...}`,
标准列名见 fbt/data.py 文件头注释。`SimConfig` 里调延迟、队首/队尾(queue_ratio)、撤单模型、手续费。

## 需要和交易员确认的点
1. contracts.py 里的乘数/最小变动价位/各所是否支持市价单、单笔上限, 都按我的理解填的默认值, 请对照撮合规则表改。
2. 成交只用 `volume` 差分 + `last_price` 推断, 同一 tick 内价格来回穿越会被忽略。
3. 各交易日独立回测, 日初仓位 0、日末撤单并按最后中间价估值。
4. 未实现: 自成交限制、开平/平今区分、保证金、集合竞价。

## v5 更新：参数矩阵与并行批量框架
- `fbt/matrix.py`: 两阶段参数矩阵。粗扫用单参数敏感性(OAT), 细扫只在影响最大的 top-k 参数邻域做小规模组合, 设 `max_combos` 硬上限, **不铺满笛卡尔积**(14 个参数实测: 粗扫 44 + 细扫 18 = 62 组合)。
- `prepare_shards()`: 按 (交易日, 合约) 把大行情切成小分片; 每个分片 × 每个参数组合 = 一个任务, 一个进程池统一调度。
- 结果含稳健性指标(均值/波动/最差日/胜日率/类 Sharpe), 防止挑到单日暴利的参数; `meta.json` 记 config hash, 支持断点续跑。
- 用法: `python tools/run_matrix.py --data 原始行情 --shards 分片目录 --preset examples/matrix_preset.json --out results/matrix --workers 8`
- 测试: `python tests_matrix.py`(含单进程/多进程/断点续跑/CLI 验证)。

## C++ 撮合核（并列项目）
C++ 版本已作为**独立并列项目**放在同级目录 `futures-bt-cpp/`, 可单独推一个 GitHub 仓库。
按最后会议口径, C++ 侧**只做撮合核**(allocator / queue / matching / cancel rules), 不移植策略、数据层、事件堆、参数矩阵和 50ms。
编译与对译关系见 `futures-bt-cpp/README.md`。Python 侧保留完整回测能力, 两边用 `docs/撮合规则与回测规则说明.md` 对齐规则。
