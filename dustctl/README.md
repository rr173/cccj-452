# 共享木工教室集尘管网调度服务（本地模拟）

一个纯标准库的本地 Python HTTP 服务：登记固定抽风管网后，既能为风门换位签发
逐步指令，也能判断换位期间哪些工位可以开工。全部通过 HTTP 模拟现场操作，
不接任何真实设备。

```
dustctl/
├── core.py      # 领域逻辑：最大流可行性、换位规划、指令状态机、持久化
├── server.py    # HTTP 服务（路由、JSON 收发、全局锁串行化）
├── client.py    # 测试/演示共用的微型客户端与服务器夹具
├── samples.py   # 三套示例管网
├── tests.py     # 可运行测试（12 个用例）
└── demo.py      # 叙事演示（两个关键场景）
```

## 运行

```bash
cd dustctl
python3 server.py --host 127.0.0.1 --port 8080 --state-file dustctl-state.json
```

- 每次状态变更（登记、开工、关停、申请换位、领取、回报、终止）都会把完整
  状态原子写入 `--state-file`；**服务重启后从该文件恢复原流程**（包括已领取
  未回报的未决指令）。
- 所有请求在全局锁下串行处理：换位、回报与工单操作无论怎样并发交错，都
  对应一个完整的先后顺序。

## 测试与演示

```bash
python3 tests.py    # 或 python3 -m unittest tests -v
python3 demo.py     # 自起服务，叙事演示两个关键场景
```

## 核心语义

**供风可行性（最大流）。** 把「所有开工工单同时取得各自所需风量」建模为单源
单汇最大流：超级源向每个有工单的工位节点连一条容量 = 该工位需求之和的边；
每条在当前风门位置下连通的管段按容量连边（有向）；每台集尘机节点向超级汇
连一条容量 = 其总容量的边。风量可在多段间任意分流，中间节点守流量守恒，
因此「最大流 == 总需求」与逐工单可行性等价。

**换位规划（BFS）。** 值班员给出全部风门的完整目标位置。服务在风门位置构成
的超立方体上 BFS：从现场确认位置出发，每次只拨动一只风门，只经过「当前开工
工单可保障」的状态，找出到达目标的有限步序；**允许临时拨动最终无需改动的
风门**。两端各自可供风但可行状态在拨动图里不连通时，拒绝（`reason=no_path`）；
目标本身不可供风时同样拒绝（`reason=target_infeasible`）。同一时间只办理
一套换位。

**工单准入。** 新工单必须在「当前确认状态 + 该步序所有尚可能经过的位置组合」
下都能与既有工单同时得到保障。现场刚领了指令还没回执时，「已拨 / 未拨」两种
结果都已包含在这组状态里，因此满足条件的工单**可以立即开工**。关停一笔工单
只释放该工单的用量。

**指令生命周期。** 现场按顺序逐条领取；同一时刻至多一条已领取、结果未定的
指令；指令编号稳定（`会话号:序号`），重复领取未决指令返回同一条。回报
`flipped`（已拨到指定位置）确认新位置并允许领取下一条；回报 `not_flipped`
（未拨动）结束本次换位、保留最后确认位置。回报可能延迟或重送：**同一指令
同一回报取回原结果**；冲突回报、或尚未领取的指令的回报，一律拒绝（409）。
无未决指令时可终止当前换位，再从已确认状态申请新目标；有未决指令须先等回报。

## 接口用法

统一 JSON 收发；错误响应为 `{"error": "...", ...细节}`。

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/network` | 登记固定管网（有开工工单或换位进行中时 409） |
| GET | `/network` | 查看已登记管网 |
| POST | `/reset` | 清空全部状态 |
| GET | `/state` | 总览：已确认位置 / 未决指令 / 开工工单 / 回执历史 |
| POST | `/feasibility` | 试算某组风门位置下当前工单是否可供风 |
| POST | `/orders` | 开工申请 |
| POST | `/orders/{id}/close` 或 DELETE `/orders/{id}` | 关停工单、释放风量 |
| POST | `/sessions` | 申请换位（完整目标位置） |
| GET | `/sessions/current` | 查询当前换位的步序与进度 |
| POST | `/sessions/current/fetch` | 领取下一条指令（幂等） |
| POST | `/sessions/current/reports` | 回报指令结果（幂等 / 冲突拒绝） |
| POST | `/sessions/current/terminate` | 终止当前换位（须无未决指令） |

### 1. 登记管网

```bash
curl -X POST localhost:8080/network -d '{
  "dampers":  {"D1": {"position": 0}},
  "workstations": {"WS": "W"},
  "collectors":   {"VAC": {"node": "C", "capacity": 10}},
  "segments": [
    {"id": "s1", "from": "W", "to": "C", "capacity": 10,
     "gate": {"damper": "D1", "position": 0}},
    {"id": "s2", "from": "W", "to": "C", "capacity": 10,
     "gate": {"damper": "D1", "position": 1}}
  ]
}'
```

- 管段为有向边，`capacity` 为正整数；`gate` 可选，表示该段只在某只风门处于
  指定位置时连通。
- 限制：至多 12 只风门、60 个节点、150 条管段；每只风门登记当前位置（0/1）；
  集尘机各有总容量。

### 2. 开工 / 关停

```bash
curl -X POST localhost:8080/orders -d '{"order_id":"J1","workstation":"WS","demand":6}'
# 201 → {"order": {...}, "verified_states": [所有被校核的位置组合]}
# 409 → {"error": "...", "infeasible_states": [...]}  （某些组合下保障不了）

curl -X POST localhost:8080/orders/J1/close      # 或 curl -X DELETE localhost:8080/orders/J1
```

### 3. 申请换位并查询步序

```bash
curl -X POST localhost:8080/sessions -d '{"target":{"D1":1}}'
# 201 → {"status":"active","instructions":[{"seq":0,"id":"1:0","damper":"D1","position":1}], ...}
# 409 → {"reason":"no_path"|"target_infeasible", ...}

curl localhost:8080/sessions/current   # 步序、cursor/total 进度、回执历史、剩余可能状态
```

### 4. 领取与回报

```bash
curl -X POST localhost:8080/sessions/current/fetch
# → {"instruction": {"id":"1:0","damper":"D1","position":1}, "progress":"0/1", ...}
# 未决时重复领取返回同一条。

curl -X POST localhost:8080/sessions/current/reports \
     -d '{"instruction_id":"1:0","result":"flipped"}'
# flipped     → 确认新位置，可领下一条；最后一条确认后会话 completed
# not_flipped → 本次换位结束（aborted），保留最后确认位置
# 重送同一回报 → 200 且 "duplicate": true（取回原结果）
# 冲突 / 尚未领取 → 409
```

### 5. 终止与重新申请

```bash
curl -X POST localhost:8080/sessions/current/terminate   # 有未决指令时 409
curl -X POST localhost:8080/sessions -d '{"target":{...}}'  # 从已确认状态重新规划
```

### 6. 查询

```bash
curl localhost:8080/state
# {
#   "confirmed_positions": {...},        # 已确认位置
#   "pending_instruction": {...}|null,   # 未决动作
#   "orders": [...],                     # 开工工单
#   "session": {"status","instructions","cursor","history", ...},
#   "archived_sessions": [...]           # 历史回执
# }
```

## 两个演示场景（`python3 demo.py` / 对应测试用例）

**场景一：两端都可供风，换位仍遭拒。** 两条串联支路：支路一要求 `D1=0 且
D2=0`，支路二要求 `D1=1 且 D2=1`。开工一笔 10 风量工单后，`/feasibility`
显示 `(0,0)` 与 `(1,1)` 都可供风，但 `(1,0)`、`(0,1)` 完全断流。一次只许
拨一只风门，从 `(0,0)` 出发的任何单步都会落到断流组合，故
`POST /sessions {"target":{"D1":1,"D2":1}}` 返回 409 `no_path`。
（测试：`test_reposition_rejected_though_both_ends_feasible`）

**场景二：回包延迟期间接纳可保障的开工申请。** 单风门双通路管网（任一位置
都可供 10 风量）。J1=6 开工后申请换位 `D1→1`，现场领取指令但回执延迟。
此时申请 J2=4：服务校核所有仍可能经过的位置组合 `{D1:0}`、`{D1:1}`
（分别对应「还没拨」和「已经拨了」），两者 6+4 ≤ 10，于是 201 接纳；
而 J3=1 会使总需求 11 > 10，409 拒绝。延迟的回执最终到达，确认 `D1=1`，
换位完成。（测试：`test_order_accepted_while_report_pending`）

## 说明与限制

- 仅标准库（`http.server` / `json` / `threading`），Python ≥ 3.7。
- 工单号在开工工单中唯一；关停后可复用。
- 重新登记管网会丢弃既有换位会话，因此有开工工单或换位进行中时拒绝登记。
- 这是现场操作的模拟器：不校验真实设备状态，一切以回报与确认状态为准。
