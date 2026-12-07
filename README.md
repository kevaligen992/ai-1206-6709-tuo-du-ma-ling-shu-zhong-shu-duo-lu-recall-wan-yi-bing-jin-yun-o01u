> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 脱毒马铃薯种薯多路召回与晚疫病禁运联动系统 (`seed_potato_recall`)

基于 Python 3.11 纯标准库实现的脱毒马铃薯原种多路检索、检疫禁运裁决、位置偏置纠偏校准、整数配额分配与版本化审计引擎。

## 核心能力

- **合作社用种请求解析 (`tuber_query_prep`)**：校验品种、代数（`G0`/`G1`/`G2`）、耐寒阈值、种植海拔、50kg 袋数与精确 `Decimal` 吨位换算，以及带时区偏移的 UTC 时间戳。
- **异构三路召回与校准融合 (`base_multi_hit`)**：融合农艺性状倒排检索、海拔气候向量余弦相似度与冷库冷链衰减距离三路分数，采用分位数秩与 RRF 校准融合，并对空候选池与零命中场景提供零除保护。
- **植保检疫与霜冻禁运裁决 (`blight_ban_gate`)**：按 `late_blight_ban > frost_embargo > virus_threshold > default` 显式优先级与左闭右开 `[effective_from, effective_to)` UTC 窗口裁决，输出冲突阴影规则记录与疫区拦截单。
- **IPS 纠偏与 OOD 能量拒识 (`tuber_ips_cal`)**：采用截断倾向分下界抑制尾部曝光放大，结合平移稳定 `LogSumExp`/`Softmax` 与 `Decimal` 单纯形守恒校准；利用 Helmholtz 自由能与领域词表重叠度识别并拒绝非种薯域外请求。
- **最大余额法整数配额拆分 (`lot_quota_split`)**：以容量封顶注水与 Hamilton 最大余额法完成 50kg 整数袋与 `Decimal` 吨位分配，保证发运总量守恒。
- **版本化检疫规则库 (`quarantine_vault`)**：基于 SQLite WAL 与 `BEGIN IMMEDIATE` 乐观锁实现规则发布、回滚、非递归环检测，以及向 `blight_ban_gate`、`tuber_ips_cal` 与 `tuber_audit_log` 广播 `config_hash` 缓存失效。
- **配货单发运裁定与复核台账 (`order_dispatch`)**：把已拆袋、待发运的配货单固化为不可变行清单（行序绑定多路召回校准排名），按生效规则逐行裁决并由系统裁定停发范围（`LINE_PARTIAL` 行级停发+守恒对账分组 / `WHOLE_ORDER` 整单停发）；新版晚疫病禁运命中立即停发，规则回滚后已停发行须经 `APPROVE` 复核才恢复；结论与复核均为版本绑定、确定性 ID 与去重键，同单复核/裁定重试不新增结论，台账有效结论始终与生效 `(version, config_hash)` 一致。
- **版本绑定审计与原子导出 (`tuber_audit_log`)**：持久化每次召回池、拦截单与配额台账，支持 `NamedTemporaryFile + os.replace` 原子 JSON 导出与只读降级诊断。

## 目录结构

- `configs/`：召回校准策略与基线植保检疫规则配置。
- `sample_data/`：脱毒种薯基地台账、合作社正常及退化/边界检索请求、无序植保禁运台账样例。
- `src/seed_potato_recall/`：核心存储原语、8 个独立业务子包、CLI 与 `ThreadingHTTPServer` 服务。
- `docs/`：`DESIGN.md`（工程设计文档）与 `SPEC.md`（数据契约与算法规格说明）。
- `tests/`：7 个子包独立单元测试与端到端集成测试套件。

## 快速运行

### 运行全部单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### CLI 运行模式

```bash
PYTHONPATH=src python3 -m seed_potato_recall.cli demo
PYTHONPATH=src python3 -m seed_potato_recall.cli degraded
PYTHONPATH=src python3 -m seed_potato_recall.cli audit --active-only

# 配货单发运裁定全链路演练（建单→并发发布新版晚疫病禁运→行级停发裁定→回滚→复核幂等重试）
PYTHONPATH=src python3 -m seed_potato_recall.cli dispatch-scenario --reset \
  --report-file data/dispatch_scenario_report.json
PYTHONPATH=src python3 -m seed_potato_recall.cli dispatch-list
PYTHONPATH=src python3 -m seed_potato_recall.cli dispatch-show --order-id PD-2026-SPRING-042
PYTHONPATH=src python3 -m seed_potato_recall.cli dispatch-review \
  --order-id PD-2026-SPRING-042 --reviewer inspector --decision APPROVE \
  --idempotency-key REV-PD042-L3-001
```

### 启动 HTTP 服务与 Docker 部署

```bash
PYTHONPATH=src SPR_HOST=127.0.0.1 SPR_PORT=19209 python3 -m seed_potato_recall.server
```

或使用 Docker Compose 一键启动（宿主机端口 `19209` 映射至容器 `8000`）：

```bash
docker compose up --build -d
curl -s http://127.0.0.1:19209/healthz
```

### HTTP 接口清单

| 方法 | 路径 | 用途 |
|---|---|---|
| `GET` | `/healthz` | 服务健康状态、WAL 模式与当前生效 `config_hash` |
| `GET` | `/routes` | 查询已注册接口列表 |
| `POST` | `/api/tuber/recall` | 执行多路召回、禁运拦截、IPS 校准与配额分配 |
| `POST` | `/api/tuber/quarantine/publish` | 乐观锁发布新版检疫禁运规则并触发缓存失效 |
| `POST` | `/api/tuber/quarantine/rollback` | 乐观锁回滚至历史规则快照版本 |
| `GET` | `/api/tuber/audit` | 查询绑定 `config_hash` 的召回档案与拦截单记录 |
| `GET` | `/api/tuber/dispatch/orders` | 列出配货单及其当前有效发运结论 |
| `POST` | `/api/tuber/dispatch/orders` | 登记一张已拆袋、待发运配货单的不可变行清单 |
| `GET` | `/api/tuber/dispatch/orders/{order_id}` | 查询单张配货单的有效结论、结论历史与复核记录（默认按生效版本补裁定） |
| `POST` | `/api/tuber/dispatch/orders/{order_id}/adjudicate` | 按当前生效规则重新裁定停发范围 |
| `POST` | `/api/tuber/dispatch/orders/{order_id}/reviews` | 提交复核（`APPROVE`/`REJECT`，支持幂等键与并发重试） |
| `GET` | `/api/tuber/dispatch/orders/{order_id}/conclusions` | 查询配货单 append-only 发运结论历史 |
