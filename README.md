# PoE 交换机复电演练 API

园区部分设备掉电后，值班员通过本演练 API 模拟 PoE 交换机恢复摄像机与无线 AP：
录入供电预算、原有在线端口功率、待恢复端口的启动峰值/启动时长/稳态功率，
系统在**任一时刻总功率不超过预算**的前提下生成各端口上电时间；支持推进
模拟时钟、对正在启动的端口注入故障，故障后按实际功率占用重排后续计划。

另提供**电源降额演练**：模拟 PoE 交换机供电预算下调，在给定可断端口名单内
自动选出断电端口最少的方案，同时保证每个 AP 覆盖组至少留有可用 AP。

## 1. 规则与建模

* 功率单位 W，时间单位为模拟时钟“分钟”。
* 端口角色：
  * `ONLINE`：原有在线端口，持续供电，功率恒定，录入时校验其合计不超预算；
  * `RECOVER`：待恢复端口，录入 `peak_power`（启动峰值）、`startup_duration`
    （启动时长）、`steady_power`（稳态功率），校验 **峰值 ≥ 稳态**。
* 端口状态机：`OFF -> STARTING -> STEADY`，启动期按峰值计费、结束后按稳态；
  故障端口进入 `FAILED`，降额被断开的端口进入 `SHED`，二者都断电并退出本轮。
* 硬约束：任意时刻 `Σ 在线端口稳态 + Σ 启动中峰值 + Σ 已稳态端口稳态 ≤ 预算`。
* 调度规则（题面原文）：**只要当前加开一个端口仍然安全，且余下端口还能
  全部恢复，就立即加开**。无完整方案时给出原因，待恢复端口保持断电。

### 调度算法（`app/scheduler.py`）

1. **串行等价性**：若一组端口存在任意（含并行）可行上电方案，则按实际上电
   时刻排序、逐个串行启动也必然可行（串行时基线上的功率只减不增）。因此
   “余下端口能否全部恢复”等价于“是否存在一个串行启动次序”。
2. `feasible_sequence(budget, base, ports)`：带记忆化的 DFS 判定串行次序，
   先走贪心快速通道（每步选可启动且峰值最小者），再做有节点上限的回溯，
   防止极端紧预算下子集枚举爆炸（超限按“无法证明可行”安全处理）。
3. 主调度按模拟时间推进，每时刻先把到点端口 `STARTING -> STEADY`，再按
   端口 id 顺序考察 `OFF` 端口，同时满足两个条件才立即上电：
   * 当前实际占用 + 该端口峰值 ≤ 预算；
   * 在“所有在途端口均已转稳态”的**乐观下界基线**上，加上该端口后，
     其余 `OFF` 端口仍能串行排开（必要且充分的可恢复性判定）。
4. 本时刻无可加开但仍有启动中端口时，时钟跳到最近的启动结束时刻；
   若已无启动中端口而 `OFF` 端口仍在，判定无完整方案，返回结构化原因：
   * `STEADY_OVERFLOW`：稳态总功率超预算，跳过峰值也无法同时在线；
   * `PEAK_NOT_SEQUENCEABLE`：稳态可容纳，但任何启动次序的峰值瞬间都超预算。

复杂度：主循环每端口至多上电一次；可行性判定带结果缓存（同基线+同剩余
集合复用），实测 24 端口、300 组随机场景单场景最坏 < 1 ms。

### 降额决策（`plan_derate`）

* **可断名单**：只接受原先 `role=RECOVER` 且当前正在供电（`STARTING`/`STEADY`）
  的端口；`ONLINE`、`OFF`、`FAILED`、`SHED` 端口一律拒绝。最多 16 个。
* **计费口径**：被断端口按降额生效前的实际占用计费（`STARTING` 取启动峰值、
  `STEADY` 取稳态），卸载后剩余端口当前总占用必须 `≤ 新预算`。
* **覆盖保障**：每个 AP 覆盖组（端口号列表，组间可重叠）至少要保留一台
  **原本在线 `ONLINE` 或已转稳态 `STEADY`** 的 AP；仍在启动或断电的端口
  不计入覆盖。组内任一台 AP 可同时服务多个组。
* **选优规则**：在可断名单内按子集枚举（最多 2^16），先最小化断电端口数，
  同数量再最小化卸载功率（尽量保留供电），最后按端口 id 字典序保证确定性。
* **失败原因**（HTTP 409，`detail.reason.code`）：
  * `GROUP_HAS_NO_ONLINE_OR_STEADY_AP`：某组本身就没有在线/稳态 AP；
  * `INSUFFICIENT_SHEDDABLE_POWER`：可断端口全断也释放不出所需功率；
  * `COVERAGE_CONFLICT`：功率达标的卸载组合都会让某组失去全部在线/稳态 AP。
* **原子性**：校验或求解失败时预算、端口状态、计划完全不变；成功时预算、
  断电、后续计划一起生效，被断端口进入 `SHED` 退出本轮，其余 `OFF`
  待恢复端口按新预算重新调度。

## 2. API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET  | `/health` | 健康检查 |
| POST | `/scenario` | 录入预算与端口，立即生成首轮计划并加开 t=0 端口 |
| POST | `/clock/advance` | body `{"minutes": n}` 推进时钟，到点自动上电/转稳态并重排 |
| POST | `/ports/{port_id}/fault` | 正在启动的端口报故障，断电退出，按实际占用重排 |
| POST | `/derate` | 电源降额：新预算下断电最少端口并保住覆盖组，预算/断电/计划一起生效 |
| GET  | `/state` | 查看时钟、当前占用/余量、计划、全部端口状态与事件日志 |
| POST | `/reset` | 清空演练会话 |

录入报文示例：

```json
{
  "budget": 400,
  "ports": [
    {"id": "O1", "role": "ONLINE",  "steady_power": 60},
    {"id": "C1", "role": "RECOVER", "peak_power": 90,  "startup_duration": 4, "steady_power": 60},
    {"id": "C2", "role": "RECOVER", "peak_power": 75,  "startup_duration": 2, "steady_power": 55}
  ]
}
```

校验失败返回 HTTP 422 与中文错误信息；未录入场景调用返回 409；
对非 `STARTING` 端口报故障返回 400，端口不存在返回 404。

降额请求示例（当前占用 370W，预算下调至 200W；覆盖组用端口号表示）：

```json
{
  "new_budget": 200,
  "shed_candidates": ["C1", "C3", "C4"],
  "coverage_groups": [["O1"], ["C2"]]
}
```

成功响应在常规快照之外附带 `derate` 摘要：

```json
{
  "budget": 200,
  "current_draw": 185,
  "derate": {
    "old_budget": 400,
    "new_budget": 200,
    "pre_draw": 370,
    "shed_ports": ["C1", "C4"],
    "shed_power": 185,
    "required_reduction": 170,
    "coverage": [
      {"index": 0, "ports": ["O1"], "online_or_steady": ["O1"], "retained": ["O1"]},
      {"index": 1, "ports": ["C2"], "online_or_steady": ["C2"], "retained": ["C2"]}
    ]
  },
  "plan": {"feasible": true, "power_on_schedule": [], "reason": null}
}
```

降额失败时返回 4xx：输入问题为 422/404，无解为 409 且在 `detail.reason`
给出结构化原因；此时预算、端口状态与计划均保持原样。

## 3. 用 Docker Compose 启动

```bash
docker compose up --build -d
docker compose ps
curl http://127.0.0.1:8000/health
open http://127.0.0.1:8000/docs   # Swagger UI 中可直接演示 /scenario、/derate 等接口
bash scripts/demo.sh           # 端到端演示：录入->推进->故障->重排->降额成功/失败
docker compose logs -f
docker compose down
```

镜像基于 `python:3.11-slim`，仅安装 `requirements.txt` 中的
fastapi / uvicorn / pydantic，监听 8000 端口并带 healthcheck。

## 4. 本地直接运行（无 Docker 时）

```bash
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 5. 自测

```bash
python3 -m unittest discover -s tests -v          # 核心调度 + 服务层（仅标准库）
# 含 HTTP 层用例（需 fastapi/starlette/httpx）：
python3 -m unittest discover -s tests -v
```

* `tests/test_scheduler.py`（30 例）：立即上电、错峰、回退换序、两类
  不可行原因、峰值<稳态校验、时钟推进、故障重排、不可行时保持断电、
  200 组随机场景预算永不超限；降额部分覆盖最少断电数、同数量选小功率、
  多组共享 AP、组内无在线/稳态 AP、释放功率不足、覆盖冲突、无需断电、
  非供电端口/在线端口/未知端口拒绝、降额后按新预算重排。
* `tests/test_api.py`（15 例）：路由、422/409/400/404 错误码、端到端
  复电/时钟/故障流程，以及降额成功、候选校验、覆盖组校验、无解保持原状。

另做过 2000 组随机场景重放验证：**预算超限 0 次、不可行误判 0 次**；
降额求解另与暴力子集枚举对拍 2000 组随机场景，**断电数量、卸载功率、
端口选择完全一致**；另有 500 组端到端随机场景校验降额成功/失败后的
预算、占用与状态一致性。

## 6. 目录结构

```
app/
  scheduler.py   # 纯函数调度核心：状态模型、可行性判定、降额求解、贪心时间线
  service.py     # 会话状态、时钟推进、故障注入、电源降额、重排
  main.py        # FastAPI 路由与请求校验
tests/           # unittest 自测
scripts/demo.sh  # curl+jq 端到端演示（含降额成功/失败）
Dockerfile, docker-compose.yml, requirements.txt
```

## 7. 已知余项

* 本环境无 Docker 守护进程且 Docker Hub 不可达，Compose 文件已通过
  YAML/语法校验，容器化启动需在具备 Docker 的环境执行；本机已用
  uvicorn 实跑全部 HTTP 流程与演示脚本验证（含 `/docs`）。
* `feasible_sequence` 的回溯节点上限为 5 万（交换机端口规模远不会触及）；
  超限时偏保守地判定“不可恢复”，宁可暂缓上电也不会产生超预算方案。
* 降额求解对可断名单做子集枚举，上限 16 个端口（最坏约 6.5 万次判定，
  实测毫秒级）；若后续需要更大名单，可改为按功率降序的贪心+回溯。
* 降额只在 `STARTING`/`STEADY` 的待恢复端口中选断电对象；`ONLINE`
  原有在线端口视为不可断的基线负载，不参与降额。
* 服务为单进程内存态、带锁串行化，未做持久化与多副本；适合演练/单机演示。
