# 脱毒马铃薯种薯多路召回与晚疫病禁运联动 规格契约 (`SPEC`)

## 1. 数据结构与单位精度契约

### 1.1 合作社请求 (`NormalizedTuberQuery`)
| 字段 | 类型 / 精度 | 约束与边界 |
|---|---|---|
| `request_id` / `cooperative_id` | `str` | 非空字符串 |
| `variety` | `str` | 非空品种名或代号 |
| `generation` | `str` | 仅允许 `G0`、`G1`、`G2` |
| `cold_tolerance_min_c` | `float` (finite) | `[-20.0, 15.0]` 摄氏度 |
| `planting_altitude_m` | `float` (finite) | `[-200.0, 5500.0]` 米 |
| `target_bags` | `int` | `[1, 200000]` 袋（每袋固定 `50 kg`） |
| `target_tonnage` | `Decimal("0.001")` | `Decimal(target_bags) * Decimal("0.050")` |
| `latitude` / `longitude` | `float` (finite) | 纬度 `[15.0, 55.0]`，经度 `[70.0, 136.0]` |
| `requested_at_utc` | UTC ISO-8601 `str` | 必须显式携带时区或 `Z`，统一归一至 UTC |
| `climate_vector` | `tuple[float, float, float, float]` | `[altitude_norm, cold_norm, maturity_norm, starch_norm]` |

### 1.2 检疫规则时间区间与优先级契约
- **半开区间**：所有规则有效期统一按 UTC 左闭右开 `[effective_from, effective_to)` 判定，要求 `effective_to > effective_from`。
- **优先级权重**：`late_blight_ban = 400`、`frost_embargo = 300`、`virus_threshold = 200`、`default = 100`，同优先级按 `rule_id` 字典序升序裁决。
- **规范化配置指纹**：`config_hash = SHA256(canonical_json({"rules": sorted_rules_by_priority_and_id}))`。

## 2. 核心数学公式与数值容限

1. **三路分数融合 (`base_multi_hit`)**
   - Welford 单趟方差稳定化：$\mu_k = \mu_{k-1} + \frac{x_k - \mu_{k-1}}{k}$，$\sigma = \sqrt{\frac{M_2}{N} + \epsilon}$（$\epsilon = 10^{-9}$）。
   - 分位数映射：$q_i = \frac{N - 1 - r_i}{N - 1}$（$N=1$ 时 $q_i = 1.0$），结合秩倒数融合 $rrf_i = \frac{1}{k_{rrf} + r_i + 1}$。
   - 混合评分：$S_{fused} = \alpha \sum_p w_p q_{p,i} + (1 - \alpha) \sum_p w_p \frac{rrf_{p,i}}{rrf_{max}}$。对任一单路原始分数施加常数正倍乘，融合排序与 `fused_score` 绝对误差 $< 10^{-9}$。

2. **截断 IPS 纠偏与稳定 Softmax (`tuber_ips_cal`)**
   - 截断倾向权重：$p_i^{\text{clip}} = \max(p_i, p_{\text{floor}})$，$w_i^{\text{IPS}} = \min\left(\frac{1}{p_i^{\text{clip}}}, w_{\max}\right)$。
   - 平移对数和指数：$\text{LSE}(z) = m + \ln \sum_i \exp(z_i - m)$，其中 $m = \max_i z_i$；在 `±500` 极端 Logits 下与移位参考基线误差 $< 10^{-6}$。
   - Helmholtz 自由能：$E(x) = -T \cdot \text{LSE}(z / T)$；当 $E(x) > \tau_{\text{ood}}$ 或领域词表重叠率低于下限时触发 `OOD_REJECTED`。
   - `Decimal` 单纯形守恒：量化至 `0.000001` 并经余数调整后严格满足 $\sum_i p_i^{\text{dec}} = \text{Decimal}("1.000000")$。

3. **Hamilton 最大余额配额拆分 (`lot_quota_split`)**
   - 设可分配总额 $B_{\text{avail}} = \min(B_{\text{target}}, \sum_i C_i)$。通过库存上限注水循环锁定触顶基地，对其余未触顶基地计算精确配额 $Q_i = R \cdot \frac{w_i}{\sum_j w_j}$，先取 $\lfloor Q_i \rfloor$，剩余袋数按 `(Q_i - floor(Q_i) DESC, w_i DESC, base_id ASC)` 逐袋分配。

## 3. 版本传播与错误码表

### 3.1 跨模块 `config_hash` 传播
`quarantine_vault` 在 SQLite `BEGIN IMMEDIATE` 事务内提交新快照并更新 `active_hash` 后，`ConfigCacheRegistry.invalidate_on_hash_change(new_hash)` 同步清空 `blight_ban_gate`、`tuber_ips_cal` 与 `tuber_audit_log` 的缓存条目。

### 3.2 退化状态与错误码表
| 状态 / 错误码 | 触发条件 | 处理策略 |
|---|---|---|
| `EMPTY_CANDIDATE_POOL` | 输入基地集合为空 | 返回空命中集与零安全指标 |
| `NO_AVAILABLE_STOCK` | 候选基地 `available_bags` 全为 0 | 返回空命中集，跳过禁运与配额拆分 |
| `ZERO_MATCH_RECALL` | 严格品种匹配无命中 | 返回零命中集，NDCG/MRR 安全置 `0.0` |
| `OOD_REJECTED` | Helmholtz 自由能高于门限或非种薯请求 | 中止配额分配并记录拒识原因码 |
| `ERR_INVALID_QUANTITY` / `ERR_NON_INTEGRAL_BAGS` | 非法袋数或非 50kg 整数倍吨位 | HTTP 400 结构化拒绝 |
| `ERR_INVALID_GENERATION` / `ERR_NAIVE_TIMESTAMP` | 非法代数或缺少时区偏移时间戳 | HTTP 400 结构化拒绝 |
| `ERR_STALE_VERSION` | `expected_version != current_version` | HTTP 409 拒绝陈旧发布或回滚 |
| `ERR_DEPENDENCY_CYCLE` | 规则 `supersedes` 存在有向环 | HTTP 400 返回精确环路径 |
| `ERR_STORAGE_READONLY` | SQLite 或 JSON 导出目标不可写 | 内存回退或原子写返回只读诊断状态 |

## 4. 配货单发运裁定与复核台账契约 (`order_dispatch`)

### 4.1 配货单与行清单
- 配货单 `dispatch_orders` 以 `order_id` 为主键，登记时固化不可变 `manifest_json`：每行携带 `line_id`、`rank_position`（多路召回/校准排名，1 起）、`base_id` 及基地快照、`allocated_bags`（正整数，每袋 50kg）与 `allocated_tonnes = bags * 0.050`（`Decimal("0.001")` 量化，不一致报 `ERR_ORDER_TONNAGE_MISMATCH`）。
- 订单业务裁定时刻 `check_at_utc` 必须为带时区 UTC ISO-8601；检疫窗口按该业务时刻（而非台账写入墙钟）裁决，保证历史可重放。行级裁决按**基地/origin 分区**匹配 `target_zones`（`match_destination=False`）；请求级召回链路仍保留 base-zone OR destination 的既有语义。
- `reconciliation_mode`：`LINE_MANIFEST`（默认，可按行拆发并逐行对账）或 `ORDER_SEALED`（整单封签不可拆分）。

### 4.2 行状态机与发运结论
- 行状态 `LineState`：`SHIP_READY`、`HELD_BAN`（当前生效规则命中，立即停发）、`HELD_PENDING_REVIEW`（规则版本变更/回滚后当前不再命中，但历史上有 `HELD_BAN` 且未通过复核）、`HELD_REVIEW_REJECTED`、`REVIEW_RELEASED`。
- 结论类型 `ConclusionKind`：`READY_TO_SHIP` / `PARTIAL_HOLD` / `FULL_HOLD` / `REVIEW_PENDING` / `RELEASED_AFTER_REVIEW`；停发范围 `StopScope`：`NONE` / `LINE_PARTIAL` / `WHOLE_ORDER`。
- 范围裁定确定性规则：
  1. 无不可发行 → `READY_TO_SHIP`（有复核恢复行则 `RELEASED_AFTER_REVIEW`），`scope=NONE`；
  2. 全部行不可发，或 `reconciliation_mode=ORDER_SEALED` → `FULL_HOLD`/`REVIEW_PENDING` + `WHOLE_ORDER`；
  3. 部分行不可发且为 `LINE_MANIFEST` → `PARTIAL_HOLD`（存在 `HELD_BAN`）或 `REVIEW_PENDING`（仅待复核/驳回）+ `LINE_PARTIAL`。
- 对账清单 `reconciliation` 保留 `original_manifest` 全量原行，并生成 `SHIP_NOW_SPLIT` / `HOLD_QUARANTINE_BAN` / `HOLD_PENDING_REVIEW` 分组；每组携带 `reconciles_to_order_id`、`line_ids` 与守恒袋数，`group_total_bags == manifest_total_bags`（`conservation_verified=true`）。

### 4.3 版本绑定与幂等
- 每条 `dispatch_conclusions` 绑定当时生效的 `snapshot_version` 与规范化 `config_hash`；`conclusion_id = DC-<sha12(order_id:state_fingerprint)>`，`state_fingerprint` 覆盖版本哈希、逐行状态/命中规则/复核引用与全部 `review_id`。同一状态的重复裁定返回既有有效结论并标记 `idempotent_replay=true`，不新增行；插入采用确定性主键去重 + 事务内有效指针翻转。
- 复核 `dispatch_reviews` 以 `dedup_key` 唯一：显式 `idempotency_key` 优先（`idem:<key>`），否则为 `fp:<order>|<version>|<hash>|<reviewer>|<decision>|<note>|<line_ids>`。并发同键复核仅一条 review、仅可能触发一条新结论；重试全部回放同一 `conclusion_id`。
- 复核批准硬门：若目标行在当前生效快照下仍为 `HELD_BAN`，`APPROVE` 一律拒绝（`ERR_REVIEW_BAN_ACTIVE`，HTTP 409，列出命中规则），人工复核不能解除现行硬禁运。复核记录绑定提交时的 `(version, config_hash)`，仅对同版本裁定生效；版本再变更后按状态机重新裁定。
- 台账查询视图 `GET .../orders/{order_id}` 返回 `version_consistent = (effective.config_hash == active.config_hash 且 version 相同)`；`dispatch-scenario` 端到端演练断言最终有效结论与回滚后生效版本一致。

### 4.4 新增错误码
| 错误码 | 触发条件 | HTTP |
|---|---|---|
| `ERR_ORDER_NOT_FOUND` | 配货单不存在 | 404 |
| `ERR_ORDER_CONFLICT` | 同 `order_id` 以不同清单重复登记 | 409 |
| `ERR_ORDER_LINE_BAGS_INVALID` / `ERR_ORDER_TONNAGE_MISMATCH` / `ERR_ORDER_LINE_BASE_UNKNOWN` | 行袋数/吨位/基地引用非法 | 400 |
| `ERR_REVIEW_BAN_ACTIVE` | 现行禁运仍命中时请求 APPROVE | 409 |
| `ERR_REVIEW_INVALID_DECISION` / `ERR_REVIEW_REVIEWER_REQUIRED` / `ERR_REVIEW_LINE_UNKNOWN` | 复核载荷非法 | 400 |
