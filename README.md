# 堤粒 · 地理沙盘岸线垫粒用量与补填

梅浦少年地理教室的四名值班员在沙盘复原岸段时需留每档粒料作对照。过去凭估计发料易领走对照份，发出去的整袋也常被当作全部消耗，补填前后没有统一读数。本 API 按三点深度和断面宽预估正值用量，发料时锁定分档库存，补填后按退料核算净耗并保存三点实测。场景用于地理教具的合成数据。

## 启动

```sh
cp .env.example .env
docker compose up -d --build --wait
docker compose exec -T backend python -m scripts.seed_demo
curl -fsS http://127.0.0.1:18506/health
curl -fsS http://127.0.0.1:18506/openapi.json
```

本机网关、后端与 PostgreSQL 使用 18506、19506、18006。Worker 后台拟合，Redis 保存心跳。环境文件设置端口、口令、JWT 和 seed。后端领域代码在 backend/domain，约束在 backend/migrations。宿主可配置 DATABASE_URL、REDIS_URL、JWT_SECRET、PROJECT_ID 后启动 uvicorn main:app 和 python -m core.queue_worker。重复 seed 保留库存余额与账。许可见 LICENSE。

| 账号 | 密码 | 职责 |
|---|---|---|
| admin | admin-hexin-demo | 审查发料和完成后独立见证 |
| operator | operator-hexin-demo | 记录岸槽、发拟合、补填后退料 |
| viewer | viewer-hexin-demo | 看预测、存量和用料台账 |

POST /auth/login 返回 Bearer 凭证。角色见 core/access.py 和迁移 001，粒档在 domain/training.py 和迁移 010/020，运动与完成状态见 domain/movements.py、finishes.py 和迁移 030，跨仓凑档、逐仓发退与领料幂等见迁移 040。

## 教具补填剧本

1. 13:00 GET /banks/BANK-M07 查看断面宽 230 mm，GET /stores/STORE-FINE 细粒 1,000 g，其中留 220 g 对照（可发 780 g）；GET /stores 可一次看全各仓可凑量。
2. 13:10 向 POST /rounds 提交 ref、bank_code、store_code、before_left_mm、before_center_mm、before_right_mm。三点为 6、8、7 mm。
3. 13:15 POST /rounds/{ref}/estimate，查询 GET /jobs/{id}，获得本次细档用量与三个粒档对照估计（同一拟合一次性给出 fine/medium/coarse，本例约 676/718/757 g）。
4. 13:20 管理员 POST /rounds/{ref}/issue（请求体可空；也可带 quantity_g 指定本次凑足克数，或带 idempotency_key / `Idempotency-Key` 头）。服务端按出账时的存量逐档核算“可发量 = 各仓 available_g − control_reserve_g 之和”：只在同一种粒档内凑料、绝不混档；在估量足以凑齐的档中选估量最小的一档，再按仓号（store_code）升序从各仓凑足该档估量，每仓扣后不得低于对照份，所有扣库与台账在同一事务内一起出账。本例细档可凑 780 g ≥ 676，粗档 1100 g ≥ 757 但估量更大，故选细档并由 STORE-FINE 一次发 676 g（余 324 g，对照 220 g 仍在）。若所有档都凑不齐，返回 409 且一克不发；两单并发领料时行锁串行化，后一单按提交时存量重新选档。同一补填单重复重试返回首次出账结果（200 且 `replayed:true`），不重复扣库。
5. 13:40 POST /rounds/{ref}/finish 提交 after_left_mm、after_center_mm、after_right_mm 与退料。单仓时用 `returned_g` 总数即可，余料按袋退回原仓；多仓发料时用 `returns`（或 `return_lines`）逐仓给出 `{store_code, returned_g, bag_no?}`，每仓退回不得超过该仓实发。补填后为 1.1、1.4、1.2 mm，退回 45 g 到 STORE-FINE，净耗用 = 总实发 − 总实退 = 676 − 45 = 631 g，料账按实扣除。
6. 13:50 管理员 POST /rounds/{ref}/witness。GET /rounds/{ref} 可核对填前、填后、发放与退回：`selected_grade`/`estimate_g` 对上所选粒档的同次拟合估量，`store_ledger`（别名 `store_movements`/`stores`）与 `movements` 给出各仓 issued_g/returned_g/net_used_g 及逐笔发退行；未达平整门槛的轮次不能见证。

管理员可用 POST /stores 增开粒料仓（code、grain_grade、available_g、control_reserve_g），供同档多仓凑料；viewer 可只读 GET /stores 与 GET /stores/{code}。

## 分档凑仓规则（验收口径）

- 一次拟合产出三档估量，选档与凑量都以 `fill_projections.alternative_grades` 为准，不重新拟合、不跨档混料。
- 每仓最多动用 `available_g - control_reserve_g`，对照份始终保留在仓；同档多仓按仓号升序依次凑，凑足即止。
- 候选档 = 该档各仓可凑总量 ≥ 该档估量（显式 quantity_g 时为 ≥ 请求克数）；候选中取估量最小者（估量相同按 fine→medium→coarse 确定性兜底）。
- 选档、锁仓、扣库、写 `granule_movements`（按 round_ref+kind+store_code 唯一）与 `round_issue_orders` 同事务完成；凑不齐整体回滚。
- 并发两单按出账锁内最新存量选档；同单重试幂等回放；退料逐仓回原仓，净耗用为总实发减总实退。

## 模型

使用带对数链接的 Gamma 广义线性回归，以缩放的断面宽度、平均槽深和两列粒档指示变量训练 75 条合成正值样本，正则系数 0.01。输出向上取整为克数，保留三个粒档的预测与输入训练摘要。发料、退库和对照余量以台账与实物批次分别约束。
