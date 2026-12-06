# -*- coding: utf-8 -*-
"""共享木工教室集尘管网 —— 核心领域逻辑（纯标准库，不接真实设备）。

- 供风可行性：把「所有开工工单同时取得各自所需风量」建模为单源单汇最大流。
  超级源向每个有工单的工位节点连一条容量=该工位需求之和的边；每条在当前风门
  位置下连通的管段按容量连边；每台集尘机节点向超级汇连一条容量=其总容量的边。
  风量可在多段间任意分流，因此「最大流 == 总需求」与逐工单可行性等价。
- 换位规划：在风门位置构成的超立方体上 BFS，只经过「当前开工工单可保障」的
  状态，找出从现场确认位置到目标位置的有限单步拨动序列；允许临时拨动最终
  无需改动的风门。两端各自可供风但可行状态不连通时拒绝。
- 工单准入：新工单必须在「当前确认状态 + 该步序所有尚可能经过的位置组合」
  下都能与既有工单同时得到保障；即使现场刚领了指令还没回执也不例外（未决
  指令的两种结果都已包含在剩余可能状态中）。
- 指令状态机：顺序领取（未决时重复领取返回同一条）、回报（同一指令同一回报
  取回原结果，冲突或尚未领取的回报拒绝）、「未拨动」即中止并保留最后确认
  位置、无未决指令时可终止。
- 持久化：每次状态变更后把完整状态原子写入 JSON 文件，服务重启后原流程继续。
"""

import bisect
import json
import os
import tempfile
import threading
import time
from collections import deque

MAX_DAMPERS = 12
MAX_NODES = 60
MAX_SEGMENTS = 150

# 教室公用账户：某读数段内没有任何作业时，该段电费由它承担
COMMON_ACCOUNT = "SHARED"


class ApiError(Exception):
    """带 HTTP 状态码与结构化细节的领域错误。"""

    def __init__(self, status, message, **details):
        super().__init__(message)
        self.status = status
        self.message = message
        self.details = details


def _is_int(x):
    return isinstance(x, int) and not isinstance(x, bool)


def _require(cond, status, message, **details):
    if not cond:
        raise ApiError(status, message, **details)


class Dinic:
    """标准 Dinic 最大流（整数容量）。"""

    def __init__(self, n):
        self.n = n
        self.g = [[] for _ in range(n)]  # 边: [to, cap, 反向边下标]

    def add_edge(self, u, v, c):
        self.g[u].append([v, c, len(self.g[v])])
        self.g[v].append([u, 0, len(self.g[u]) - 1])

    def max_flow(self, s, t):
        flow = 0
        n = self.n
        while True:
            level = [-1] * n
            level[s] = 0
            q = deque([s])
            while q:
                u = q.popleft()
                for to, cap, _rev in self.g[u]:
                    if cap > 0 and level[to] < 0:
                        level[to] = level[u] + 1
                        q.append(to)
            if level[t] < 0:
                return flow
            it = [0] * n
            while True:
                f = self._dfs(s, t, level, it, 1 << 62)
                if f == 0:
                    break
                flow += f

    def _dfs(self, u, t, level, it, f):
        if u == t:
            return f
        gu = self.g[u]
        while it[u] < len(gu):
            to, cap, rev = gu[it[u]]
            if cap > 0 and level[to] == level[u] + 1:
                d = self._dfs(to, t, level, it, f if f < cap else cap)
                if d > 0:
                    gu[it[u]][1] -= d
                    self.g[to][rev][1] += d
                    return d
            it[u] += 1
        return 0


class Store:
    """全部可变状态与状态机。所有公开方法须在 self.lock 下调用。"""

    def __init__(self, path=None, now_fn=None):
        self.lock = threading.RLock()
        self.path = path
        self._now = now_fn or (lambda: int(time.time()))  # 整数秒时钟（可注入，便于测试）
        self.network = None        # 已登记管网（不含派生索引）
        self._node_index = {}      # 节点名 -> 整数下标（派生，不落盘）
        self.positions = {}        # 现场确认的风门位置
        self.orders = {}           # order_id -> {order_id, workstation, demand, team_id, opened_at}
        self.order_history = []    # 已关停工单（含 closed_at），关停后仍用于结算
        self.session = None        # 当前换位会话
        self.archive = []          # 已结束会话（供历史回执查询）
        self.session_seq = 0       # 会话编号自增
        self.billing = None        # 电费结算：{opened_at, price, readings, periods}
        if path and os.path.exists(path):
            self._load()

    # ---------------- 持久化 ----------------

    def _snapshot(self):
        return {
            "network": self.network,
            "positions": self.positions,
            "orders": self.orders,
            "order_history": self.order_history,
            "session": self.session,
            "archive": self.archive,
            "session_seq": self.session_seq,
            "billing": self.billing,
        }

    def _save(self):
        if not self.path:
            return
        directory = os.path.dirname(os.path.abspath(self.path))
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".dustctl-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self._snapshot(), f, ensure_ascii=False)
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _load(self):
        with open(self.path, "r", encoding="utf-8") as f:
            data = json.load(f)
        self.network = data.get("network")
        self.positions = data.get("positions", {})
        self.orders = data.get("orders", {})
        self.order_history = data.get("order_history", [])  # 旧状态文件没有这些键，照常使用
        self.session = data.get("session")
        self.archive = data.get("archive", [])
        self.session_seq = data.get("session_seq", 0)
        self.billing = data.get("billing")
        if self.network:
            self._node_index = self._build_node_index(self.network)

    def reset(self):
        """清空全部状态（管网、工单、换位、历史）。已开账时拒绝：重置会清除结算记录。"""
        _require(self.billing is None, 409, "已开账：重置会清除结算记录，被拒绝")
        self.network = None
        self._node_index = {}
        self.positions = {}
        self.orders = {}
        self.order_history = []
        self.session = None
        self.archive = []
        self.session_seq = 0
        self._save()

    # ---------------- 管网登记 ----------------

    @staticmethod
    def _build_node_index(net):
        names = set(net.get("nodes") or [])
        for seg in net["segments"]:
            names.add(seg["from"])
            names.add(seg["to"])
        for node in net.get("workstations", {}).values():
            names.add(node)
        for c in net.get("collectors", {}).values():
            names.add(c["node"])
        return {name: i for i, name in enumerate(sorted(names))}

    def register_network(self, spec):
        _require(isinstance(spec, dict), 400, "管网登记内容必须是 JSON 对象")
        _require(not self.orders, 409, "仍有开工工单，不能重新登记管网（可先 /reset）")
        if self.session and self.session["status"] == "active":
            raise ApiError(409, "换位进行中，不能重新登记管网（可先终止或 /reset）")

        dampers = spec.get("dampers")
        _require(isinstance(dampers, dict) and dampers, 400,
                 "dampers 必须是非空对象：{风门名: {position: 0|1}}")
        _require(len(dampers) <= MAX_DAMPERS, 400, "风门数量超过上限 %d" % MAX_DAMPERS)
        positions = {}
        for name, d in dampers.items():
            _require(isinstance(name, str) and name, 400, "风门名必须是非空字符串")
            _require(isinstance(d, dict) and d.get("position") in (0, 1), 400,
                     "风门 %s 需要当前位置 position ∈ {0,1}" % name)
            positions[name] = d["position"]

        segments = spec.get("segments", [])
        _require(isinstance(segments, list), 400, "segments 必须是数组")
        _require(len(segments) <= MAX_SEGMENTS, 400, "管段数量超过上限 %d" % MAX_SEGMENTS)
        seen_ids = set()
        for seg in segments:
            _require(isinstance(seg, dict), 400, "每条管段必须是对象")
            sid = seg.get("id")
            _require(isinstance(sid, str) and sid and sid not in seen_ids, 400,
                     "管段 id 缺失或重复: %r" % (sid,))
            seen_ids.add(sid)
            _require(isinstance(seg.get("from"), str) and seg.get("from")
                     and isinstance(seg.get("to"), str) and seg.get("to"), 400,
                     "管段 %s 需要 from/to 节点名" % sid)
            _require(_is_int(seg.get("capacity")) and seg["capacity"] >= 1, 400,
                     "管段 %s 的容量必须是正整数" % sid)
            gate = seg.get("gate")
            if gate is not None:
                _require(isinstance(gate, dict) and gate.get("damper") in dampers
                         and gate.get("position") in (0, 1), 400,
                         "管段 %s 的 gate 需要 {damper: 已登记风门, position: 0|1}" % sid)

        workstations = spec.get("workstations", {})
        _require(isinstance(workstations, dict), 400, "workstations 必须是 {工位名: 节点名}")
        for w, node in workstations.items():
            _require(isinstance(node, str) and node, 400, "工位 %s 的节点名必须是非空字符串" % w)

        collectors = spec.get("collectors", {})
        _require(isinstance(collectors, dict), 400,
                 "collectors 必须是 {集尘机名: {node, capacity}}")
        for cname, c in collectors.items():
            _require(isinstance(c, dict) and isinstance(c.get("node"), str) and c.get("node"),
                     400, "集尘机 %s 需要 node" % cname)
            _require(_is_int(c.get("capacity")) and c["capacity"] >= 1, 400,
                     "集尘机 %s 的总容量必须是正整数" % cname)

        net = {
            "nodes": list(spec.get("nodes") or []),
            "dampers": {k: {"position": v["position"]} for k, v in dampers.items()},
            "segments": [dict(seg) for seg in segments],
            "workstations": dict(workstations),
            "collectors": {k: {"node": c["node"], "capacity": c["capacity"]}
                           for k, c in collectors.items()},
        }
        index = self._build_node_index(net)
        _require(len(index) <= MAX_NODES, 400, "节点数量超过上限 %d" % MAX_NODES)

        self.network = net
        self._node_index = index
        self.positions = positions
        self.session = None
        self.archive = []
        self._save()
        return {
            "registered": True,
            "dampers": sorted(dampers),
            "confirmed_positions": dict(positions),
            "nodes": len(index),
            "segments": len(segments),
            "workstations": sorted(workstations),
            "collectors": sorted(collectors),
        }

    # ---------------- 供风可行性 ----------------

    def _feasible(self, positions, orders):
        """positions: {风门: 0|1}；orders: [{workstation, demand}]。"""
        net = self.network
        demand_by_node = {}
        total = 0
        for o in orders:
            node = net["workstations"][o["workstation"]]
            demand_by_node[node] = demand_by_node.get(node, 0) + o["demand"]
            total += o["demand"]
        if total == 0:
            return True
        idx = self._node_index
        n = len(idx)
        src, sink = n, n + 1
        din = Dinic(n + 2)
        for node, d in demand_by_node.items():
            din.add_edge(src, idx[node], d)
        for seg in net["segments"]:
            gate = seg.get("gate")
            if gate is not None and positions.get(gate["damper"]) != gate["position"]:
                continue  # 该管段在当前风门位置下不连通
            din.add_edge(idx[seg["from"]], idx[seg["to"]], seg["capacity"])
        for c in net["collectors"].values():
            din.add_edge(idx[c["node"]], sink, c["capacity"])
        return din.max_flow(src, sink) == total

    def _remaining_states(self):
        """当前确认状态 + 步序中所有尚可能经过的位置组合。

        有未决指令时，现场可能已拨也可能未拨，两种结果分别是 states[cursor]
        与 states[cursor+1]，都已包含在内。
        """
        s = self.session
        if s and s["status"] == "active":
            return [dict(st) for st in s["states"][s["cursor"]:]]
        return [dict(self.positions)]

    # ---------------- 工单 ----------------

    def add_order(self, order_id, workstation, demand, team_id=None):
        _require(self.network is not None, 409, "尚未登记管网")
        _require(isinstance(order_id, str) and order_id, 400,
                 "需要唯一工单号 order_id（非空字符串）")
        _require(order_id not in self.orders, 409, "工单号已存在: %s" % order_id)
        _require(isinstance(workstation, str)
                 and workstation in self.network["workstations"], 400,
                 "未知工位: %r" % (workstation,))
        _require(_is_int(demand) and demand > 0, 400, "所需风量 demand 必须是正整数")
        if self.billing is not None:
            _require(isinstance(team_id, str) and team_id, 400,
                     "已开账：开工申请必须带班组编号 team_id（非空字符串）")
        elif team_id is not None:
            _require(isinstance(team_id, str) and team_id, 400,
                     "team_id 必须是非空字符串")
        candidate = list(self.orders.values()) + [
            {"workstation": workstation, "demand": demand}]
        states = self._remaining_states()
        bad = [st for st in states if not self._feasible(st, candidate)]
        _require(not bad, 409,
                 "供风不可行：在某些仍可能经过的风门位置组合下无法同时保障新旧工单",
                 infeasible_states=bad, checked_states=states)
        order = {"order_id": order_id, "workstation": workstation, "demand": demand,
                 "team_id": team_id, "opened_at": self._now()}
        self.orders[order_id] = order
        self._save()
        return {"order": order, "verified_states": states}

    def close_order(self, order_id):
        order = self.orders.pop(order_id, None)
        _require(order is not None, 404, "工单不存在或已关停: %s" % (order_id,))
        record = dict(order)
        record["closed_at"] = self._now()
        self.order_history.append(record)  # 关停后仍须可用于结算；复用工单号即另一次作业
        self._save()
        return {"closed": order_id, "released": order}

    # ---------------- 换位规划 ----------------

    def _plan_path(self, target):
        """BFS 找一条从确认位置到目标位置、每步前后都可保障当前工单的拨动序列。"""
        dampers = sorted(self.network["dampers"])
        start = tuple(self.positions[d] for d in dampers)
        goal = tuple(target[d] for d in dampers)
        orders = list(self.orders.values())
        cache = {}

        def ok(state):
            if state not in cache:
                cache[state] = self._feasible(dict(zip(dampers, state)), orders)
            return cache[state]

        _require(ok(start), 409, "当前确认位置已无法保障开工工单，不能开始换位")
        _require(ok(goal), 409, "目标风门位置无法保障当前全部开工工单",
                 reason="target_infeasible", target=target)

        prev = {start: None}
        q = deque([start])
        while q:
            s = q.popleft()
            if s == goal:
                break
            for i in range(len(dampers)):
                ns = s[:i] + (1 - s[i],) + s[i + 1:]
                if ns not in prev and ok(ns):
                    prev[ns] = (s, i)
                    q.append(ns)
        _require(goal in prev, 409,
                 "两端都可供风，但不存在逐步换位路径（任何单步拨动序列都会经过断流状态）",
                 reason="no_path",
                 start=dict(zip(dampers, start)), target=target)

        path = []
        s = goal
        while s is not None:
            path.append(s)
            p = prev[s]
            s = p[0] if p else None
        path.reverse()
        instructions = []
        for k in range(1, len(path)):
            i = prev[path[k]][1]
            instructions.append({"damper": dampers[i], "position": path[k][i]})
        states = [dict(zip(dampers, s)) for s in path]
        return instructions, states

    def create_session(self, target):
        _require(self.network is not None, 409, "尚未登记管网")
        if self.session and self.session["status"] == "active":
            raise ApiError(409, "已有进行中的换位，同一时间只办理一套；请先等待其结束或终止它",
                           session=self._session_view(self.session))
        dampers = self.network["dampers"]
        _require(isinstance(target, dict), 400, "target 必须是 {风门名: 0|1} 的完整目标位置")
        unknown = sorted(set(target) - set(dampers))
        missing = sorted(set(dampers) - set(target))
        _require(not unknown and not missing, 400,
                 "目标必须恰好给出全部已登记风门的位置", unknown=unknown, missing=missing)
        _require(all(v in (0, 1) for v in target.values()), 400, "目标位置只能是 0 或 1")
        target = {d: target[d] for d in sorted(dampers)}

        instructions, states = self._plan_path(target)
        if self.session is not None:
            self.archive.append(self.session)
        self.session_seq += 1
        sid = self.session_seq
        numbered = [
            {"seq": i, "id": "%d:%d" % (sid, i),
             "damper": ins["damper"], "position": ins["position"]}
            for i, ins in enumerate(instructions)
        ]
        self.session = {
            "id": sid,
            "status": "active" if numbered else "completed",
            "target": target,
            "created_from": dict(self.positions),
            "instructions": numbered,
            "states": states,          # states[i] = 第 i 条指令确认前的位置组合
            "cursor": 0,               # 已确认完成的指令数
            "pending": False,          # 是否有已领取而未回报的指令
            "history": [],             # 回执历史（简要）
            "responses": {},           # instruction_id -> 原始应答（幂等重放用）
        }
        self._save()
        return self._session_view(self.session)

    # ---------------- 指令领取 / 回报 / 终止 ----------------

    def fetch_instruction(self):
        s = self.session
        _require(s is not None, 404, "当前没有换位会话")
        _require(s["status"] == "active", 409,
                 "换位已结束（%s），没有可领取的指令" % s["status"],
                 session_status=s["status"])
        s["pending"] = True  # 重复领取未决指令返回同一条
        self._save()
        cur = s["instructions"][s["cursor"]]
        return {
            "session_id": s["id"],
            "instruction": cur,
            "progress": "%d/%d" % (s["cursor"], len(s["instructions"])),
            "note": "同一时刻至多一条未决指令；重复领取返回同一条",
        }

    def report_instruction(self, instruction_id, result):
        _require(isinstance(instruction_id, str) and instruction_id, 400,
                 "需要 instruction_id")
        _require(result in ("flipped", "not_flipped"), 400,
                 "result 必须是 flipped（已拨到指定位置）或 not_flipped（未拨动）")
        s = self.session
        _require(s is not None, 409, "当前没有换位会话")

        prev = s["responses"].get(instruction_id)
        if prev is not None:
            _require(prev["result"] == result, 409,
                     "冲突回报：该指令已有不同的回报结果",
                     recorded={"instruction_id": instruction_id, "result": prev["result"]})
            out = dict(prev["response"])  # 同一指令同一回报：取回原结果
            out["duplicate"] = True
            return out

        _require(s["status"] == "active", 409,
                 "换位已结束，且该指令没有回执记录", session_status=s["status"])
        _require(s["pending"], 409, "该指令尚未领取，不能回报")
        cur = s["instructions"][s["cursor"]]
        _require(cur["id"] == instruction_id, 409, "该指令尚未领取，不能回报",
                 pending_instruction=cur)

        if result == "flipped":
            self.positions[cur["damper"]] = cur["position"]
            s["cursor"] += 1
            s["pending"] = False
            if s["cursor"] == len(s["instructions"]):
                s["status"] = "completed"
            response = {
                "accepted": True,
                "result": "flipped",
                "instruction": cur,
                "confirmed_positions": dict(self.positions),
                "session_status": s["status"],
                "progress": "%d/%d" % (s["cursor"], len(s["instructions"])),
            }
        else:
            s["status"] = "aborted"
            s["pending"] = False
            response = {
                "accepted": True,
                "result": "not_flipped",
                "instruction": cur,
                "confirmed_positions": dict(self.positions),
                "session_status": s["status"],
                "detail": "现场未拨动，本次换位结束，保留最后确认的位置",
            }
        s["history"].append({
            "instruction_id": instruction_id,
            "damper": cur["damper"],
            "position": cur["position"],
            "result": result,
        })
        s["responses"][instruction_id] = {"result": result, "response": response}
        self._save()
        return response

    def terminate_session(self):
        s = self.session
        _require(s is not None, 404, "当前没有换位会话")
        _require(s["status"] == "active", 409,
                 "换位已结束（%s）" % s["status"], session_status=s["status"])
        _require(not s["pending"], 409, "有已领取而未回报的指令，须先等回报")
        s["status"] = "terminated"
        self._save()
        return {"terminated": True, "session_id": s["id"],
                "confirmed_positions": dict(self.positions)}

    # ---------------- 电费结算：开账 / 抄表 / 分摊 / 关账 ----------------

    def _require_billing(self):
        _require(self.billing is not None, 409, "尚未开账")
        return self.billing

    def open_billing(self, initial_reading, price):
        """开账：无开工工单时进行；记下开账时刻、初始累计读数与每格单价（整数分）。"""
        _require(self.billing is None, 409, "已开账，不能重复开账")
        _require(not self.orders, 409, "仍有开工工单，不能开账（须先全部关停）")
        _require(_is_int(initial_reading) and initial_reading >= 0, 400,
                 "初始累计读数 initial_reading 必须是非负整数")
        _require(_is_int(price) and price >= 1, 400,
                 "单价 price 必须是正整数（分/格）")
        now = self._now()
        self.billing = {
            "opened_at": now,
            "price": price,
            "readings": [[now, initial_reading]],  # [[时刻, 累计读数], ...] 按时刻升序
            "periods": [],                          # 已关账期（账单及计费依据）
        }
        self._save()
        return {"opened_at": now, "initial_reading": initial_reading, "price": price,
                "readings": [list(r) for r in self.billing["readings"]]}

    def add_reading(self, ts, value):
        """抄表：按时间录入非负整数累计读数；同一时刻重复录入即覆盖（改正旧读数）。

        时间不得早于开账时刻、不得晚于服务现在；按时间排列的累计值不能下降。
        已关账期内的读数也可补录/改正，差额在下一期结清。
        """
        b = self._require_billing()
        _require(_is_int(ts), 400, "读数时间 time 必须是整数秒")
        _require(ts >= b["opened_at"], 400, "读数时间早于开账时刻",
                 opened_at=b["opened_at"])
        now = self._now()
        _require(ts <= now, 400, "读数时间晚于服务当前时刻", now=now)
        _require(_is_int(value) and value >= 0, 400, "累计读数 value 必须是非负整数")
        readings = b["readings"]
        times = [t for t, _ in readings]
        i = bisect.bisect_left(times, ts)
        replaced = i < len(readings) and readings[i][0] == ts
        prev_v = readings[i - 1][1] if i > 0 else None
        j = i + 1 if replaced else i
        next_v = readings[j][1] if j < len(readings) else None
        if prev_v is not None and prev_v > value:
            raise ApiError(409, "累计读数不能低于前一时刻的读数（按时间排列不许下降）",
                           previous={"time": readings[i - 1][0], "value": prev_v})
        if next_v is not None and value > next_v:
            raise ApiError(409, "累计读数不能高于后一时刻的读数（按时间排列不许下降）",
                           following={"time": readings[j][0], "value": next_v})
        if replaced:
            readings[i][1] = value
        else:
            readings.insert(i, [ts, value])
        self._save()
        return {"recorded": {"time": ts, "value": value}, "replaced": replaced,
                "readings": [list(r) for r in readings]}

    def _jobs(self):
        """全部可用于结算的作业：已关停工单 + 开工中工单。

        每条作业为半开区间 [opened_at, closed_at)；仍在开工的工单没有 closed_at，
        分摊时计至所算区间的末端。开账前的作业（无开工时间或无班组）不参与分摊，
        且其区间本就不与任何账期重叠。
        """
        jobs = []
        for o in self.order_history:
            if o.get("opened_at") is not None and o.get("team_id"):
                jobs.append(o)
        for o in self.orders.values():
            if o.get("opened_at") is not None and o.get("team_id"):
                jobs.append(o)
        return jobs

    @staticmethod
    def _split_amount(amount, weights):
        """最大余数法把 amount（整数分）按权重摊给各班组。

        先取整；剩余分按小数余数从大到小各补 1 分，余数相同按班组编号字典序。
        全部用整数运算（余数比较同分母的分子），不受浮点误差影响。
        """
        total_w = sum(weights.values())
        base, rem_num = {}, {}
        for t, w in weights.items():
            q = amount * w
            base[t] = q // total_w
            rem_num[t] = q - base[t] * total_w
        leftover = amount - sum(base.values())
        for t in sorted(weights, key=lambda x: (-rem_num[x], x))[:leftover]:
            base[t] += 1
        return base

    def _allocate(self, start, end):
        """按当前读数把半开区间 [start, end) 的电费摊到班组。

        相邻两次读数之差乘单价即该段电费；每段按各班组的
        「需求风量 × 与本段重叠的秒数」之和确定权重，再按比例分整数分；
        本段没有作业时由教室公用账户承担。
        返回 (分段明细, 班组费用, 公用账户费用)。
        """
        b = self.billing
        price = b["price"]
        readings = [[t, v] for t, v in b["readings"] if start <= t <= end]
        jobs = self._jobs()
        segments = []
        team_totals, common_total = {}, 0
        for (t0, v0), (t1, v1) in zip(readings, readings[1:]):
            units = v1 - v0
            amount = units * price
            weights = {}
            for o in jobs:
                o_end = o.get("closed_at")
                o_end = t1 if o_end is None else min(o_end, t1)  # 在用工单计至段末
                overlap = o_end - max(o["opened_at"], t0)
                if overlap > 0:
                    weights[o["team_id"]] = \
                        weights.get(o["team_id"], 0) + o["demand"] * overlap
            if weights:
                shares = self._split_amount(amount, weights)
                common = 0
            else:
                shares, common = {}, amount
            for t, a in shares.items():
                team_totals[t] = team_totals.get(t, 0) + a
            common_total += common
            segments.append({
                "start": t0, "end": t1,
                "reading_start": v0, "reading_end": v1,
                "units": units, "amount": amount,
                "weights": weights, "shares": shares, "common_share": common,
            })
        return segments, team_totals, common_total

    def _find_period(self, seq):
        for p in self.billing["periods"]:
            if p["seq"] == seq:
                return p
        raise ApiError(404, "账期不存在: %r" % (seq,))

    def _billed_amounts(self, seq):
        """某已关账期的累计已列账：原分摊额 + 历次账单中针对它的差额。"""
        p = self._find_period(seq)
        teams = dict(p["team_shares"])
        common = p["common_share"]
        for later in self.billing["periods"]:
            for adj in later["adjustments"]:
                if adj["period_seq"] != seq:
                    continue
                if adj["team"] == COMMON_ACCOUNT:
                    common += adj["delta"]
                else:
                    teams[adj["team"]] = teams.get(adj["team"], 0) + adj["delta"]
        return teams, common

    def _period_adjustments(self):
        """按最新读数重新核定每个已关账期，与累计已列账比较得出本次补扣/退回。

        修改共享边界读数时，边界两侧各期在这里各自重新核定。
        """
        adjustments = []
        for p in self.billing["periods"]:
            _, latest_teams, latest_common = self._allocate(p["start"], p["end"])
            billed_teams, billed_common = self._billed_amounts(p["seq"])
            for t in sorted(set(latest_teams) | set(billed_teams)):
                delta = latest_teams.get(t, 0) - billed_teams.get(t, 0)
                if delta:
                    adjustments.append(
                        {"period_seq": p["seq"], "team": t, "delta": delta})
            d = latest_common - billed_common
            if d:
                adjustments.append(
                    {"period_seq": p["seq"], "team": COMMON_ACCOUNT, "delta": d})
        return adjustments

    def close_period(self, end):
        """关账：账期从上次关账期末（第一期从开账时刻）到 end（半开区间）。

        期末必须晚于期初且已有该时刻的读数；同一期末重试取回已出具的账单。
        账单含本期分摊与全部往期补退差额，追加后一次落盘、一起生效。
        """
        b = self._require_billing()
        _require(_is_int(end), 400, "期末时刻 end 必须是整数秒")
        periods = b["periods"]
        start = periods[-1]["end"] if periods else b["opened_at"]
        if periods and periods[-1]["end"] == end:
            bill = dict(periods[-1])  # 同一期末重试：取回已出具的账单，不重新核定
            bill["duplicate"] = True
            return bill
        _require(end > start, 409, "期末必须晚于期初", start=start, end=end)
        _require(any(t == end for t, _ in b["readings"]), 409,
                 "期末时刻尚无读数，无法关账（请先抄表）", end=end)
        segments, team_totals, common_total = self._allocate(start, end)
        bill = {
            "seq": (periods[-1]["seq"] + 1) if periods else 1,
            "start": start, "end": end,
            "price": b["price"],
            "team_shares": team_totals,          # 本期按班组分摊
            "common_share": common_total,        # 本期教室公用账户承担
            "total_amount": sum(team_totals.values()) + common_total,
            "segments": segments,                # 计费依据：各段读数、权重、金额
            "readings_used": [[t, v] for t, v in b["readings"] if start <= t <= end],
            "adjustments": self._period_adjustments(),  # 往期应补扣/退回的差额
            "created_at": self._now(),
        }
        periods.append(bill)
        self._save()  # 账单与已列账差额一次落盘，一起生效
        return bill

    def billing_view(self):
        b = self._require_billing()
        start = b["periods"][-1]["end"] if b["periods"] else b["opened_at"]
        return {
            "open": True,
            "opened_at": b["opened_at"],
            "price": b["price"],
            "common_account": COMMON_ACCOUNT,
            "readings": [list(r) for r in b["readings"]],
            "current_period_start": start,
            "periods": [{"seq": p["seq"], "start": p["start"], "end": p["end"],
                         "total_amount": p["total_amount"]}
                        for p in b["periods"]],
        }

    def readings_view(self):
        b = self._require_billing()
        return {"opened_at": b["opened_at"], "price": b["price"],
                "readings": [list(r) for r in b["readings"]]}

    def period_view(self, seq):
        """查账：原账单（含计费依据）+ 最新应收 + 累计已列账 + 仍待补退。"""
        b = self._require_billing()
        _require(_is_int(seq), 400, "账期号必须是整数")
        p = self._find_period(seq)
        _, latest_teams, latest_common = self._allocate(p["start"], p["end"])
        billed_teams, billed_common = self._billed_amounts(seq)
        teams = sorted(set(latest_teams) | set(billed_teams))
        outstanding = {t: latest_teams.get(t, 0) - billed_teams.get(t, 0)
                       for t in teams}
        return {
            "bill": p,
            "latest_due": {"teams": latest_teams, "common": latest_common,
                           "total": sum(latest_teams.values()) + latest_common},
            "billed": {"teams": billed_teams, "common": billed_common,
                       "total": sum(billed_teams.values()) + billed_common},
            "outstanding": {"teams": outstanding,
                            "common": latest_common - billed_common,
                            "total": (sum(latest_teams.values()) + latest_common)
                                     - (sum(billed_teams.values()) + billed_common)},
        }

    # ---------------- 查询 ----------------

    def _session_view(self, s):
        return {
            "id": s["id"],
            "status": s["status"],
            "target": s["target"],
            "created_from": s["created_from"],
            "instructions": s["instructions"],
            "cursor": s["cursor"],
            "total": len(s["instructions"]),
            "pending": s["pending"],
            "current_instruction": (
                s["instructions"][s["cursor"]]
                if s["status"] == "active" and s["cursor"] < len(s["instructions"])
                else None),
            "history": s["history"],
            "remaining_states": s["states"][s["cursor"]:] if s["status"] == "active" else [],
        }

    def current_session_view(self):
        _require(self.session is not None, 404, "当前没有换位会话")
        return self._session_view(self.session)

    def state_view(self):
        return {
            "network_registered": self.network is not None,
            "confirmed_positions": dict(self.positions),
            "orders": list(self.orders.values()),
            "pending_instruction": (
                self.session["instructions"][self.session["cursor"]]
                if self.session and self.session["status"] == "active"
                and self.session["pending"]
                else None),
            "session": self._session_view(self.session) if self.session else None,
            "archived_sessions": [
                {"id": s["id"], "status": s["status"],
                 "target": s["target"], "history": s["history"]}
                for s in self.archive
            ],
            "billing": (
                {"open": True, "opened_at": self.billing["opened_at"],
                 "price": self.billing["price"],
                 "periods": len(self.billing["periods"])}
                if self.billing else None),
        }

    def network_view(self):
        _require(self.network is not None, 404, "尚未登记管网")
        return self.network

    def check_feasibility(self, positions):
        _require(self.network is not None, 409, "尚未登记管网")
        dampers = self.network["dampers"]
        _require(isinstance(positions, dict) and set(positions) == set(dampers)
                 and all(v in (0, 1) for v in positions.values()), 400,
                 "positions 必须恰好给出全部风门的 0/1 位置")
        orders = list(self.orders.values())
        return {
            "positions": positions,
            "feasible": self._feasible(positions, orders),
            "orders": orders,
            "total_demand": sum(o["demand"] for o in orders),
        }
