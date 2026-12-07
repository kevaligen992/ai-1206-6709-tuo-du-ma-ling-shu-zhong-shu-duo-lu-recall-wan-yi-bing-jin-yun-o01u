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
