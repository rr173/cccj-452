# 共享木工教室集尘管网调度服务（本地模拟）

一个纯标准库的本地 Python HTTP 服务：登记固定抽风管网后，既能为风门换位签发
逐步指令，也能判断换位期间哪些工位可以开工；集尘机共用一块电表，服务同时
为财务提供电费结算：开账、抄表、按班组分摊、逐期出账、差额结清。全部通过
HTTP 模拟现场操作，不接任何真实设备。

```
dustctl/
├── core.py      # 领域逻辑：最大流可行性、预约与工位分配、换位规划、电费结算、持久化
├── server.py    # HTTP 服务（路由、JSON 收发、全局锁串行化）
├── client.py    # 测试/演示共用的微型客户端与服务器夹具
├── samples.py   # 五套示例管网
├── tests.py     # 可运行测试（37 个用例）
└── demo.py      # 叙事演示（换位、预约、结算六个场景）
```

## 运行

```bash
cd dustctl
python3 server.py --host 127.0.0.1 --port 8080 --state-file dustctl-state.json
```

- 每次状态变更（登记、开工、关停、预约、到场、取消、申请换位、领取、回报、
  终止、开账、抄表、关账）都会把完整状态原子写入 `--state-file`；**服务重启后
  从该文件恢复原流程**（包括已领取未回报的未决指令、全部预约、到场回执与整套
  账目）。旧版本的状态文件没有结算
  字段，可以直接继续使用。
- 所有请求在全局锁下串行处理：换位、回报、工单操作与抄表、关账无论怎样并发
  交错，每份账单都对应一个完整的业务状态；关账结果与已列账差额一次落盘、
  一起生效。

## 测试与演示

```bash
python3 tests.py    # 或 python3 -m unittest tests -v
python3 demo.py     # 自起服务，叙事演示六个关键场景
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

**预约共同保障。** 受理预约、到场开工、允许临时工单开工与批准换位时，检验同一
条保障：存在一份工位分配，使每个尚有承诺的时段内，全部已预约风量与仍开着的
临时工单都能得到供应。临时工单没有预定结束时间时视为覆盖所有未来时段；保障
覆盖当前确认的风门位置与已批准步序尚可能经过的全部位置（含已领未回动作两
侧）；换位须有一份分配贯穿整个步序。有有效预约时拒绝重登管网，重置不能抹掉
预约或到场回执；服务重启后继续兑现同一批承诺。

**指令生命周期。** 现场按顺序逐条领取；同一时刻至多一条已领取、结果未定的
指令；指令编号稳定（`会话号:序号`），重复领取未决指令返回同一条。回报
`flipped`（已拨到指定位置）确认新位置并允许领取下一条；回报 `not_flipped`
（未拨动）结束本次换位、保留最后确认位置。回报可能延迟或重送：**同一指令
同一回报取回原结果**；冲突回报、或尚未领取的指令的回报，一律拒绝（409）。
无未决指令时可终止当前换位，再从已确认状态申请新目标；有未决指令须先等回报。

**电费结算。** 集尘机共用一块电表。财务在没有开工工单时**开账**，提供电表
初始累计读数与每格固定单价（整数分）；开账时刻由服务记下。开账后开工申请
必须带班组编号，开工、关停的整数秒时间由服务记录；工单关停后仍参与结算，
复用工单号视为另一次作业；所有作业区间都是半开区间 `[开工, 关停)`，仍在用
的工单计至所算区间的末端。开账前的作业不参与分摊；开账后 `/reset` 被拒绝
（重置会清除结算记录）。

抄表员按时间录入非负整数累计读数，同一时刻重复录入即覆盖（改正旧读数）；
读数时间不得早于开账时刻、不得晚于服务当前时刻，且按时间排列的累计值不能
下降。**相邻两次读数之差乘单价即该段电费**。每段先按各班组在本段的
「需求风量 × 与本段重叠的秒数」之和确定权重，再按比例分配整数分：先取整，
剩余分依小数余数由大到小各补 1 分，余数相同按班组编号字典序（全程整数运算）。
本段没有作业时，该段电费由单独的教室公用账户（`SHARED`）承担。

**关账**时财务指定期末时刻：账期从上次关账的期末开始（第一期从开账时刻
开始），期末必须晚于期初且已有该时刻的读数。账单列出本期按班组分摊的费用，
以及每个来源账期应在本次补扣或退回的差额——往期按**最新读数**重新核定，
与「该期原分摊额 + 已出账的历次差额」比较得出差额；修改共享边界读数时，
边界两侧各期各自重新核定。同一期末重试取回已出具的账单（幂等，不重新核定）。
原账单及其计费依据（当时用的读数、各段分摊权重和金额）一直可查；财务还能
查任一已关账期的最新应收、累计已列账和仍待补退的金额。

## 接口用法

统一 JSON 收发；错误响应为 `{"error": "...", ...细节}`。

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/network` | 登记固定管网（有工单、预约或换位进行中时 409） |
| GET | `/network` | 查看已登记管网 |
| POST | `/reset` | 清空全部状态（已开账或有有效预约时 409） |
| GET | `/state` | 总览：已确认位置 / 未决指令 / 工单 / 预约 / 回执历史 |
| POST | `/feasibility` | 试算某组风门位置下工单与预约是否可供风 |
| POST | `/reservations` | 预约受理（十笔上限、同号幂等、共同保障） |
| GET | `/reservations` | 全部预约、已锁定工位与实际工单状态 |
| GET | `/reservations/{id}` | 单笔预约状态 |
| POST | `/reservations/{id}/checkin` | 到场开工（请求号幂等） |
| POST | `/reservations/{id}/cancel` | 取消预约（须无在用预约工单） |
| POST | `/orders` | 开工申请（开账后须带 `team_id` 班组编号） |
| POST | `/orders/{id}/close` 或 DELETE `/orders/{id}` | 关停工单、释放风量 |
| POST | `/sessions` | 申请换位（完整目标位置） |
| GET | `/sessions/current` | 查询当前换位的步序与进度 |
| POST | `/sessions/current/fetch` | 领取下一条指令（幂等） |
| POST | `/sessions/current/reports` | 回报指令结果（幂等 / 冲突拒绝） |
| POST | `/sessions/current/terminate` | 终止当前换位（须无未决指令） |
| POST | `/billing/open` | 开账：初始读数 + 每格单价（须无开工工单） |
| GET | `/billing` | 结算概览：读数、已关账期、当前期起点 |
| POST | `/billing/readings` | 抄表（同刻覆盖；累计值不许下降） |
| GET | `/billing/readings` | 查看全部读数 |
| POST | `/billing/close` | 关账出账单（同一期末重试取回原账单） |
| GET | `/billing/periods/{seq}` | 查账：原账单 / 最新应收 / 累计已列账 / 仍待补退 |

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
# 已开账时须带班组编号：
curl -X POST localhost:8080/orders \
     -d '{"order_id":"J1","workstation":"WS","demand":6,"team_id":"A"}'
# 201 → {"order": {..., "team_id":"A", "opened_at": 整数秒}, "verified_states": [...]}
# 409 → {"error": "...", "infeasible_states": [...]}  （某些组合下保障不了）

curl -X POST localhost:8080/orders/J1/close      # 或 curl -X DELETE localhost:8080/orders/J1
```

### 3. 预约（班组提前锁定有集尘保障的时段）

班组提交预约号、班组编号、所需风量、一或两个已登记工位、整数秒的开始与结束。
时间区间为半开区间 `[开始, 结束)`；开始不得早于服务现在，结束须晚于开始。

```bash
curl -X POST localhost:8080/reservations -d '{
  "reservation_id": "R1", "team_id": "A", "demand": 6,
  "workstations": ["WS1", "WS2"], "start": 1700000100, "end": 1700000200
}'
# 201 → {"reservation_id":"R1","status":"reserved","locked_workstation":null,
#        "chosen_assignment":{"R1":"WS1"}, "checked_states":[...], ...}
# 409 → 十笔上限、或不存在贯穿全部剩余时段的工位分配
```

- **同时最多十笔**未结束且未取消的预约（到期末自动结束，不占名额）。
- **同号同内容重送**返回原受理结果（`duplicate: true`）；同号异内容 409。
  工位列表顺序不算内容变化（按集合比较）。
- **共同保障**：受理时检验「存在一份工位分配，使每个尚有承诺的时段内全部预约
  风量都得到供应」。已到场者锁定实际工位，未到场者可用其允许的任一工位。
  相邻时段不互占；不同预约可共用工位，只要管网能同时满足各自风量。
  服务**只判断是否存在可行分配**，不会因为某一种分配做不到就拒绝。
- **未到场可改派**到允许的另一工位；首次到场后锁定实际工位直至预约结束。

```bash
curl localhost:8080/reservations          # 全部预约、锁定工位、实际工单
curl localhost:8080/reservations/R1       # 单笔预约

# 到场开工（须在区间内）：指定允许的工位与工单号
curl -X POST localhost:8080/reservations/R1/checkin \
     -d '{"request_id":"C1","workstation":"WS1","order_id":"O1"}'
# 201 → {"order":{"reservation_id":"R1","demand":6,...}, "reservation":{...}}
# 409 → 未到开始/已过期末、工位不允许、同预约已有在用工单、锁定后换工位、
#        或以该工位兑现后其他承诺无法满足
# 到场请求号同号同内容重送取回首次结果；异内容 409

curl -X POST localhost:8080/orders/O1/close   # 提前关停；余下预约仍有效，可在原工位再开工
curl -X POST localhost:8080/reservations/R1/cancel   # 无在用工单时可取消，释放余下承诺
```

- 一次预约同一时间最多一笔实际在用的工单；关停后可在锁定工位再次开工。
- **到达期末自动结束**：即使现场一直开着，预约工单也按**预约期末**作为实际关停
  时刻记账（延迟回执或服务重启后亦然）。
- **电费只计**成功到场开工至关停的实际时段；未到场、以及关停后的保留时间均不计费。

**同一条保障**也在以下时机检验：受理预约、到场开工、允许临时工单开工、批准换位。
临时工单没有预定结束时间时，关停前视为覆盖所有未来时段。保障覆盖当前确认的
风门位置以及已批准步序尚可能经过的全部位置（含已领未回动作两侧）。换位须有
一份工位分配贯穿整个步序；任一满足合同的步序均可。

### 4. 申请换位并查询步序

```bash
curl -X POST localhost:8080/sessions -d '{"target":{"D1":1}}'
# 201 → {"status":"active","instructions":[{"seq":0,"id":"1:0","damper":"D1","position":1}], ...}
# 409 → {"reason":"no_path"|"target_infeasible", ...}

curl localhost:8080/sessions/current   # 步序、cursor/total 进度、回执历史、剩余可能状态
```

### 5. 领取与回报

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

### 6. 终止与重新申请

```bash
curl -X POST localhost:8080/sessions/current/terminate   # 有未决指令时 409
curl -X POST localhost:8080/sessions -d '{"target":{...}}'  # 从已确认状态重新规划
```

### 7. 查询

```bash
curl localhost:8080/state
# {
#   "confirmed_positions": {...},        # 已确认位置
#   "pending_instruction": {...}|null,   # 未决动作
#   "orders": [...],                     # 开工工单
#   "session": {"status","instructions","cursor","history", ...},
#   "archived_sessions": [...],          # 历史回执
#   "billing": {"open", "opened_at", "price", "periods"} | null
# }
```

### 8. 电费结算：开账 → 抄表 → 关账 → 查账

```bash
# 开账（须无开工工单）：初始累计读数 0，每格 10 分；开账时刻由服务记下
curl -X POST localhost:8080/billing/open -d '{"initial_reading":0,"price":10}'
# 201 → {"opened_at": 1700000000, "readings": [[1700000000, 0]], ...}

# 开工（开账后须带班组编号），作业区间即分摊依据
curl -X POST localhost:8080/orders -d '{"order_id":"J1","workstation":"WS","demand":2,"team_id":"A"}'
curl -X POST localhost:8080/orders/J1/close

# 抄表：按时间录入累计读数；同一时刻重复录入即覆盖（改正旧读数）
curl -X POST localhost:8080/billing/readings -d '{"time":1700000060,"value":10}'
# 201 → {"recorded": {...}, "replaced": false, "readings": [[...], ...]}
# 409 → 累计值按时间排列不许下降；400 → 时间早于开账或晚于现在、读数非法

# 关账：账期从上次关账期末（第一期从开账时刻）到 end；end 须已有读数
curl -X POST localhost:8080/billing/close -d '{"end":1700000060}'
# 201 → {"seq":1, "team_shares":{"A":100}, "common_share":0, "total_amount":100,
#        "segments":[{读数、权重、各班组金额}...], "readings_used":[...],
#        "adjustments":[往期补扣/退回], ...}
# 同一期末重试 → 200 且 "duplicate": true，取回已出具的账单（不重新核定）

# 查账：任一已关账期的原账单、最新应收、累计已列账、仍待补退
curl localhost:8080/billing/periods/1
# {"bill": {...原账单及计费依据...},
#  "latest_due":  {"teams": {...}, "common": n, "total": n},   # 按最新读数重新核定
#  "billed":      {"teams": {...}, "common": n, "total": n},   # 原分摊 + 历次差额
#  "outstanding": {"teams": {...}, "common": n, "total": n}}   # 仍待补退

curl localhost:8080/billing           # 概览：读数、已关账期、当前期起点
curl localhost:8080/billing/readings  # 全部读数
```

补录或改正旧读数（包括已关账期内、以及相邻两期共享的边界读数）后，往期按
最新读数重新核定，多交或少交的钱列入**下一期**账单的 `adjustments` 结清；
原账单及当时用的读数、各段权重和金额永远保留在 `bill` 里可查。

## 六个演示场景（`python3 demo.py` / 对应测试用例）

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

**场景三：未来预约拒绝没有预定结束时间的临时工单。** 两台独立集尘机各 10
风量。班组提前预约 WS1 于未来区间 `[t+100, t+200)`，值班员却想开一笔没有预定
结束时间的临时工单到 WS1——关停前它覆盖所有未来时段，必然撞上未来预约，故
409；同一时段另一台集尘机上的 WS2 不受影响。取消该预约后 WS1 立即可用。
（测试：`test_future_reservation_blocks_indefinite_order`）

**场景四：改派腾出名额与共用工位。** 预约允许 WS1 或 WS2 时，服务受理时选中
WS1、腾出 WS2，临时工单便能占另一台独立集尘机；若预约只留 WS1 就失去改派
余地，WS1 上的临时工单被拒。换成一台 10 风量集尘机接两个工位时，两笔预约
（6 + 4）可在同一工位共用以至恰好 10，再加 1 即超载拒绝。
（测试：`test_reassignment_frees_the_other_workstation`、
`test_shared_supply_and_time_separation`）

**场景五：历史读数补录后两班组之间的费用转移。** 单价 10 分/格。班组 A
（2 风量）用 30 秒，班组 B（3 风量）接着用 30 秒；期末抄表 10 格，第一期
按一段权重 60:90 分摊：A 40 分、B 60 分。抄表员随后补录中间时刻读数
（前 30 秒其实已走 5 格），第一期重新核定变为 A、B 各 50 分；第二期关账时
账单列出差额：A 补扣 10 分、B 退回 10 分，当期的 20 分（无作业）由教室公用
账户承担。（测试：`test_fee_transfer_after_late_reading`）

**场景六：出过一次差额后再更正，下一期结清。** 接场景五，抄表员把第一、二
期共享的边界读数从 10 改正为 11：第一期后半段变成 6 格全归 B（B 还应再补
10 分），第二期只剩 1 格（公用账户多列了 10 分待退回）。第三期读数未动、
分摊为 0，账单只承担结清：`B +10`、`SHARED -10`。结清后两期的「仍待补退」
都归零。（测试：`test_second_correction_settles_in_next_period`）

## 说明与限制

- 仅标准库（`http.server` / `json` / `threading`），Python ≥ 3.7。
- 工单号在开工工单中唯一；关停后可复用（结算上视为另一次作业）。
- 重新登记管网会丢弃既有换位会话，因此有开工工单、有效预约或换位进行中时
  拒绝登记；登记不影响已开的账。
- 已开账或有有效预约后 `/reset` 被拒绝（重置会清除结算记录或抹掉预约回执）。
- 预约工单号仍是普通 `order_id`，可在 `/orders/{id}/close` 提前关停。
- 服务时间取整数秒；测试与演示可注入假时钟（`make_httpd(..., now_fn=...)`）。
- 这是现场操作的模拟器：不校验真实设备状态，一切以回报与确认状态为准。
