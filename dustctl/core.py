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

import json
import os
import tempfile
import threading
from collections import deque

MAX_DAMPERS = 12
MAX_NODES = 60
MAX_SEGMENTS = 150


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

    def __init__(self, path=None):
        self.lock = threading.RLock()
        self.path = path
        self.network = None        # 已登记管网（不含派生索引）
        self._node_index = {}      # 节点名 -> 整数下标（派生，不落盘）
        self.positions = {}        # 现场确认的风门位置
        self.orders = {}           # order_id -> {order_id, workstation, demand}
        self.session = None        # 当前换位会话
        self.archive = []          # 已结束会话（供历史回执查询）
        self.session_seq = 0       # 会话编号自增
        if path and os.path.exists(path):
            self._load()

    # ---------------- 持久化 ----------------

    def _snapshot(self):
        return {
            "network": self.network,
            "positions": self.positions,
            "orders": self.orders,
            "session": self.session,
            "archive": self.archive,
            "session_seq": self.session_seq,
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
        self.session = data.get("session")
        self.archive = data.get("archive", [])
        self.session_seq = data.get("session_seq", 0)
        if self.network:
            self._node_index = self._build_node_index(self.network)

    def reset(self):
        """清空全部状态（管网、工单、换位、历史）。"""
        self.network = None
        self._node_index = {}
        self.positions = {}
        self.orders = {}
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

    def add_order(self, order_id, workstation, demand):
        _require(self.network is not None, 409, "尚未登记管网")
        _require(isinstance(order_id, str) and order_id, 400,
                 "需要唯一工单号 order_id（非空字符串）")
        _require(order_id not in self.orders, 409, "工单号已存在: %s" % order_id)
        _require(isinstance(workstation, str)
                 and workstation in self.network["workstations"], 400,
                 "未知工位: %r" % (workstation,))
        _require(_is_int(demand) and demand > 0, 400, "所需风量 demand 必须是正整数")
        candidate = list(self.orders.values()) + [
            {"workstation": workstation, "demand": demand}]
        states = self._remaining_states()
        bad = [st for st in states if not self._feasible(st, candidate)]
        _require(not bad, 409,
                 "供风不可行：在某些仍可能经过的风门位置组合下无法同时保障新旧工单",
                 infeasible_states=bad, checked_states=states)
        order = {"order_id": order_id, "workstation": workstation, "demand": demand}
        self.orders[order_id] = order
        self._save()
        return {"order": order, "verified_states": states}

    def close_order(self, order_id):
        order = self.orders.pop(order_id, None)
        _require(order is not None, 404, "工单不存在或已关停: %s" % (order_id,))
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
