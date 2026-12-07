# 脱毒马铃薯种薯多路召回与晚疫病禁运联动 设计文档

## 1. 项目定位与核心目标
- 应用领域：AI/ML - 搜索与推荐
- 工程定位：面向马铃薯主产区种薯调运场景的多路检索与植保禁运联动引擎，基于 SQLite WAL 版本持久化与 `config_hash` 级联失效机制，将异构召回分数校准融合与高优先级疫区拦截合二为一。
- 目标场景：省级植保检疫站与马铃薯种植合作社供需对接平台，用于常规用种匹配、晚疫病/霜冻突发封控发布与历史规则回滚后的实时重算。

## 2. 系统模块划分与调用入口
| 子系统模块 | 核心职责 | 对外入口 | 核心实现 | 测试套件 |
|---|---|---|---|---|
| `tuber_query_prep` | 合作社用种请求校验、50kg 袋数与吨位换算、农艺特征向量化 | `CLI recall` / `POST /api/tuber/recall` | `src/seed_potato_recall/tuber_query_prep/query_parser.py` | `tests/test_tuber_query_prep.py` |
| `base_multi_hit` | 农艺倒排、海拔气候向量、冷库邻近度三路召回与分位数/RRF 融合 | `CLI demo` / `POST /api/tuber/recall` | `src/seed_potato_recall/base_multi_hit/hybrid_retriever.py` | `tests/test_base_multi_hit.py` |
| `blight_ban_gate` | 晚疫病/霜冻/病毒率优先级裁决与左闭右开 UTC 窗口拦截 | `CLI recall` / `POST /api/tuber/recall` | `src/seed_potato_recall/blight_ban_gate/embargo_arbiter.py` | `tests/test_blight_ban_gate.py` |
| `tuber_ips_cal` | 截断 IPS 位置纠偏、平移稳定 Softmax 校准与 Helmholtz 自由能 OOD 拒识 | `CLI degraded` / `POST /api/tuber/recall` | `src/seed_potato_recall/tuber_ips_cal/ips_energy_calibrator.py` | `tests/test_tuber_ips_cal.py` |
| `lot_quota_split` | 容量受限注水与 Hamilton 最大余额法整数袋及吨位守恒拆分 | `CLI recall` / `POST /api/tuber/recall` | `src/seed_potato_recall/lot_quota_split/hamilton_allocator.py` | `tests/test_lot_quota_split.py` |
| `quarantine_vault` | SQLite WAL 乐观锁发布与回滚、规则覆盖环检测与 `config_hash` 广播 | `CLI publish` `rollback` / `POST /api/tuber/quarantine/*` | `src/seed_potato_recall/quarantine_vault/vault_manager.py` | `tests/test_quarantine_vault.py` |
| `tuber_audit_log` | `config_hash` 绑定档案落盘、缓存视图查询与原子 JSON 导出 | `CLI audit` / `GET /api/tuber/audit` | `src/seed_potato_recall/tuber_audit_log/audit_archiver.py` | `tests/test_tuber_audit_log.py` |
| `order_dispatch` | 已拆袋待发运配货单台账、版本绑定发运结论、停发范围裁定（整单/行级+对账分组）、回滚后复核闸门与并发幂等重试 | `CLI dispatch-*` / `POST|GET /api/tuber/dispatch/*` / `dispatch-scenario` | `src/seed_potato_recall/order_dispatch/{service,scope_arbiter,scenario}.py` | `tests/test_order_dispatch.py` |

## 3. 关键边界条件与防错设计
| 边界场景 | 潜在风险 | 本项目设计策略 | 代码实现 | 验证测试 |
|---|---|---|---|---|
| 异构三路原始分数尺度相差数十倍 | BM25 分数垄断余弦与距离打分，单路缩放导致排序翻盘 | 先对每路独立做均值/方差 Welford 统计与分位数/RRF 秩映射再加权融合 | `src/seed_potato_recall/base_multi_hit/hybrid_retriever.py` | `tests/test_base_multi_hit.py::TestBaseMultiHit::test_scale_invariance_under_extreme_single_path_multiplier` |
| 候选池为空、全零库存或零正样本评估 | `NDVI/NDCG/MRR` 或归一化发生 `0/0` 除零异常 | 显式划分 `EMPTY_CANDIDATE_POOL`、`NO_AVAILABLE_STOCK` 与 `ZERO_MATCH_RECALL` 状态 | `src/seed_potato_recall/base_multi_hit/hybrid_retriever.py` | `tests/test_base_multi_hit.py::TestBaseMultiHit::test_evaluate_zero_positive_labels_without_zero_division` |
| 多条检疫规则同时命中同一基地且输入顺序不定 | 后写覆盖先写导致霜冻或常规规则反超晚疫病禁令 | 固化 `late_blight_ban > frost_embargo > virus_threshold > default` 显式优先级并输出被遮蔽规则清单 | `src/seed_potato_recall/blight_ban_gate/embargo_arbiter.py` | `tests/test_blight_ban_gate.py::TestBlightBanGate::test_rule_order_invariance_when_shuffled` |
| 跨时区时间戳与禁运失效临界点 | `Z` 与 `+08:00` 落入不同窗口，失效瞬间重复或漏拦截 | 全部转换 UTC 并严格按左闭右开 `[effective_from, effective_to)` 判定 | `src/seed_potato_recall/core/tuber_wal_store.py` | `tests/test_blight_ban_gate.py::TestBlightBanGate::test_half_open_utc_boundary_start_included_end_excluded` |
| 极端 Logits 指数溢出与尾部倾向分过小 | `±500` 产生 `NaN/Inf`，极小倾向分 `1/1e-9` 放大噪声 | 平移 `LogSumExp/Softmax`、`Decimal` 单纯形配平及下界截断 IPS 权重上限 | `src/seed_potato_recall/tuber_ips_cal/ips_energy_calibrator.py` | `tests/test_tuber_ips_cal.py::TestTuberIpsCal::test_shifted_logsumexp_and_softmax_extreme_logits_no_nan_inf` |
| 非马铃薯种薯域外请求传入召回链路 | 未校准模型给出高置信度错误基地推荐 | 计算 Helmholtz 自由能并联合领域词汇重叠度触发 `OOD_REJECTED` | `src/seed_potato_recall/tuber_ips_cal/ips_energy_calibrator.py` | `tests/test_tuber_ips_cal.py::TestTuberIpsCal::test_helmholtz_free_energy_rejects_ood_non_tuber_query` |
| 整数袋配额舍入尾差与局部库存上限冲突 | 各基地四舍五入后总袋数不等于目标袋数 | 容量封顶注水迭代与 `Decimal` Hamilton 最大余额法逐袋配平 | `src/seed_potato_recall/lot_quota_split/hamilton_allocator.py` | `tests/test_lot_quota_split.py::TestLotQuotaSplit::test_capacity_capped_spillover_redistribution` |
| 并发发布或回滚导致旧规则覆盖新快照与陈旧缓存复用 | 过期版本号覆盖生效规则，下游沿用旧 `config_hash` 缓存 | `BEGIN IMMEDIATE` 校验单调版本号并级联清除三模块缓存；只读路径提供受控诊断降级 | `src/seed_potato_recall/core/tuber_wal_store.py` | `tests/test_quarantine_vault.py::TestQuarantineVault::test_publish_invalidates_three_downstream_module_caches` |
| 新版晚疫病禁运命中已拆袋配货单：整单停发误伤前排合规基地、仅停行又无法与原单对账；回滚后自动放行；并发复核重试产生重复结论 | 停发范围两难、回滚即恢复绕过复核、重试刷出多条结论、有效结论与生效版本错位 | 系统裁定 `LINE_PARTIAL` 行级停发+原单清单守恒对账分组（`ORDER_SEALED`/全命中才整单）；回滚后 `HELD_PENDING_REVIEW` 须 `APPROVE`；结论确定性 ID + 复核 `dedup_key` 唯一约束 + 事务有效指针翻转；查询返回 `version_consistent` | `src/seed_potato_recall/order_dispatch/{service,scope_arbiter}.py` | `tests/test_order_dispatch.py::TestScopeAdjudicationAndReview::test_rollback_requires_review_and_concurrent_retries_are_idempotent` |

## 4. 核心一致性与工程不变式
- **版本单调与传播一致性**：`quarantine_snapshots.version` 严格单调递增，每次 `publish` 或 `rollback` 均在 `BEGIN IMMEDIATE` 事务中核验 `expected_version == active_version` 并生成规范化 `config_hash`，随即通过 `ConfigCacheRegistry` 使 `blight_ban_gate`、`tuber_ips_cal` 与 `tuber_audit_log` 失效重算。
- **概率与配额守恒**：`tuber_ips_cal` 输出的 `Decimal` 概率向量严格满足 `sum(decimal_prob) == 1.000000`；`lot_quota_split` 严格满足 `total_allocated_bags + unfulfilled_bags == target_bags` 与 `total_allocated_tonnes == total_allocated_bags * 0.050`。
- **幂等与确定性重放**：同一规则集无论 JSON 数组顺序如何排列，生成的 `config_hash` 与仲裁决策完全一致；历史档案均携带当时生效的 `config_hash` 以支持精确审计回溯。
- **配货结论版本一致与复核闸门**：配货单结论以确定性 `conclusion_id`（订单+状态指纹）append-only 落账，有效指针唯一且绑定当时 `(version, config_hash)`；同单复核以去重键串行化，并发/重试只回放同一结论。规则回滚使禁运消失后，已停发行进入 `HELD_PENDING_REVIEW` 而非自动放行；只有绑定当前版本的 `APPROVE` 复核可恢复，而现行硬禁运命中时复核批准被 `ERR_REVIEW_BAN_ACTIVE` 拒绝。停发范围默认 `LINE_PARTIAL` 并输出守恒对账分组，既不整单压住排名靠前的合规基地，也保证仓库能按原单行↔分组勾稽对账。

## 5. 当前范围与运行边界
- 纯 Python 3.11 标准库离线自足运行，不依赖第三方科学计算库、外部向量数据库或联网模型权重。
- 已知非目标范围：不包含实时气象传感器物联网采集协议与省际电子植检证书外部签章网关调用。
