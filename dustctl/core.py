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
- 故障处置：登记各台集尘机的可用容量（至少一台低于额定）即终止进行中的换位；
  有已领未回指令时按已拨/未拨两种位置都能供风来留用工单，报验确认其一；
  按「预约工单优先、首次开工时间、工单号」顺序贪心留用，未选中的暂停、
  重新选中的按原编号/班组/工位复工；暂停时段不计入电费权重；确认位置并
  恢复全部额定容量且原保障成立后才解除。
- 持久化：每次状态变更后把完整状态原子写入 JSON 文件，服务重启后原流程继续。
"""

import bisect
import copy
import itertools
import json
import os
import tempfile
import threading
import time
from collections import deque

MAX_DAMPERS = 12
MAX_NODES = 60
MAX_SEGMENTS = 150
MAX_RESERVATIONS = 10   # 同时保留的未结束且未取消的预约上限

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
        self.reservations = {}     # 预约号 -> 预约（见 create_reservation）
        self.res_responses = {}    # 预约号 -> 首次受理应答（幂等重放）
        self.checkins = {}         # 到场请求号 -> {fingerprint, response}
        self.fault = None          # 处置中的故障（见 register_fault）
        self.fault_requests = {}   # 故障请求号 -> {fingerprint, response}（幂等重放）
        self.faults_archive = []   # 已解除的故障（含解除时刻与复工清单）
        self._feas_cache = {}      # (位置, 负载) -> 可行性（派生，不落盘）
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
            "reservations": self.reservations,
            "res_responses": self.res_responses,
            "checkins": self.checkins,
            "fault": self.fault,
            "fault_requests": self.fault_requests,
            "faults_archive": self.faults_archive,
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
        self.reservations = data.get("reservations", {})
        self.res_responses = data.get("res_responses", {})
        self.checkins = data.get("checkins", {})
        self.fault = data.get("fault")  # 旧状态文件没有故障字段，照常使用
        self.fault_requests = data.get("fault_requests", {})
        self.faults_archive = data.get("faults_archive", [])
        if self.network:
            self._node_index = self._build_node_index(self.network)

    def reset(self):
        """清空全部状态（管网、工单、换位、历史）。已开账时拒绝：重置会清除结算记录。

        有有效预约时同样拒绝：重置不能抹掉预约或到场回执。
        """
        _require(self.billing is None, 409, "已开账：重置会清除结算记录，被拒绝")
        _require(not self._reservations_active(self._now()), 409,
                 "仍有有效预约：重置不能抹掉预约或到场回执，被拒绝")
        _require(self.fault is None, 409, "故障处置期间不允许重置")
        self.network = None
        self._node_index = {}
        self.positions = {}
        self.orders = {}
        self.order_history = []
        self.session = None
        self.archive = []
        self.session_seq = 0
        self.reservations = {}
        self.res_responses = {}
        self.checkins = {}
        self.fault = None
        self.fault_requests = {}
        self.faults_archive = []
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
        self.sweep()
        _require(isinstance(spec, dict), 400, "管网登记内容必须是 JSON 对象")
        _require(self.fault is None, 409, "故障处置期间不允许重登管网")
        _require(not self.orders, 409, "仍有开工工单，不能重新登记管网（可先 /reset）")
        if self.session and self.session["status"] == "active":
            raise ApiError(409, "换位进行中，不能重新登记管网（可先终止或 /reset）")
        _require(not self._reservations_active(self._now()), 409,
                 "仍有有效预约，不能重新登记管网（可先取消预约）")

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
        self._feas_cache = {}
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

    def _feasible(self, positions, orders, capacities=None):
        """positions: {风门: 0|1}；orders: [{workstation, demand}]。

        capacities: 可选的 {集尘机名: 可用容量}（故障降容时用），缺省按额定容量。
        """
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
        for cname, c in net["collectors"].items():
            cap = c["capacity"] if capacities is None else capacities[cname]
            din.add_edge(idx[c["node"]], sink, cap)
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

    # ---------------- 预约：共同保障与预约工单 ----------------

    def _reservations_active(self, now=None):
        """尚未结束且未取消的预约（含未来时段与进行中时段）。"""
        now = self._now() if now is None else now
        return [r for r in self.reservations.values()
                if r["status"] in ("reserved", "checked_in") and r["end"] > now]

    def _temp_orders(self):
        """临时工单（不属于任何预约）；预约工单的需求由预约本身代表。"""
        return [o for o in self.orders.values() if not o.get("reservation_id")]

    def sweep(self):
        """把已到期末的预约自动结束；预约工单按预约期末作为实际关停时刻。

        有延迟或重启时也一样：迟到的请求先触发这一步。
        """
        now = self._now()
        changed = False
        for r in self.reservations.values():
            if r["status"] in ("reserved", "checked_in") and now >= r["end"]:
                oid = r.get("active_order")
                order = self.orders.get(oid) if oid is not None else None
                if order is not None and order.get("reservation_id") == r["id"]:
                    record = dict(order)
                    record["closed_at"] = r["end"]   # 不以迟到请求的时刻计费
                    record["auto_closed"] = True
                    self.order_history.append(record)
                    del self.orders[oid]
                r["active_order"] = None
                r["status"] = "completed"
                r["ended_at"] = r["end"]
                changed = True
        if changed:
            if self.fault is not None:
                # 预约到期也是留用规则的落实时机：到期的预约工单已关单，
                # 释放的风量可能让暂停的工单在此刻复工（以实际办理秒生效）。
                self._reselect_orders(now)
            self._save()

    @staticmethod
    def _assignments(reservations):
        """枚举工位分配：已到场者锁定实际工位，未到场者可用其允许的任一工位。"""
        options = []
        for r in reservations:
            if r["status"] == "checked_in":
                options.append([r["actual"]])
            else:
                options.append(sorted(set(r["workstations"])))
        for combo in itertools.product(*options):
            yield {r["id"]: combo[i] for i, r in enumerate(reservations)}

    def _segment_commitments(self, reservations, orders, assignment, now):
        """把全部剩余承诺切成时段，返回每个时段内各工位的需求（以工位归并）。

        预约的剩余窗口为 [max(now, start), end)；临时工单从 now 起，有预定结束
        时间的到该时刻为止，没有的覆盖全部未来（关停前一直算）。
        """
        windows = []
        for r in reservations:
            lo = max(now, r["start"])
            if r["end"] > lo:
                windows.append((lo, r["end"], assignment[r["id"]], r["demand"]))
        for o in orders:
            planned_end = o.get("planned_end")
            hi = planned_end if (planned_end is not None and planned_end > now) else None
            windows.append((now, hi, o["workstation"], o["demand"]))
        if not windows:
            return []

        points = {now}
        for lo, hi, _station, _demand in windows:
            points.add(lo)
            if hi is not None:
                points.add(hi)
        ordered = sorted(points)
        loads_seen, segments = set(), []
        for i, lo in enumerate(ordered):
            hi = ordered[i + 1] if i + 1 < len(ordered) else None
            if hi is None and not any(w[1] is None for w in windows):
                continue
            loads = {}
            for wlo, whi, station, demand in windows:
                if wlo > lo:
                    continue
                if hi is None:
                    if whi is not None:
                        continue
                elif whi is not None and whi < hi:
                    continue
                loads[station] = loads.get(station, 0) + demand
            key = tuple(sorted(loads.items()))
            if key not in loads_seen:
                loads_seen.add(key)
                segments.append(dict(loads))
        return segments

    def _loads_feasible(self, positions, loads):
        """某组风门位置下，按工位归并的需求是否都能取得风量（带缓存）。"""
        orders = [{"workstation": w, "demand": d}
                  for w, d in sorted(loads.items()) if d > 0]
        if not orders:
            return True
        key = (tuple(sorted(positions.items())), tuple(sorted(loads.items())))
        cache = self._feas_cache
        if key not in cache:
            if len(cache) > 50000:
                cache.clear()
            cache[key] = self._feasible(positions, orders)
        return cache[key]

    def _assignment_ok(self, states, reservations, orders, assignment, now):
        segments = self._segment_commitments(reservations, orders, assignment, now)
        for state in states:
            for loads in segments:
                if not self._loads_feasible(state, loads):
                    return False
        return True

    def _commitments_ok(self, states, reservations=None, orders=None, now=None,
                        force=None):
        """同一条保障：存在一份工位分配，使每个剩余时段、每个可能位置上，
        全部预约风量与临时工单同时得到供应。

        force: {预约号: 工位}，用于到场时把该预约锁定到指定工位。
        返回 (是否可行, 采用的分配)。
        """
        now = self._now() if now is None else now
        if reservations is None:
            reservations = self._reservations_active(now)
        if orders is None:
            orders = self._temp_orders()
        forced = []
        for r in reservations:
            if force and r["id"] in force:
                r = dict(r)
                r["status"] = "checked_in"
                r["actual"] = force[r["id"]]
            forced.append(r)
        if not forced and not orders:
            return True, {}
        for assignment in self._assignments(forced):
            if self._assignment_ok(states, forced, orders, assignment, now):
                return True, assignment
        return False, None

    # ---------------- 预约受理 / 查询 / 取消 ----------------

    @staticmethod
    def _reservation_fingerprint(team_id, demand, workstations, start, end):
        return {"team_id": team_id, "demand": demand,
                "workstations": sorted(workstations), "start": start, "end": end}

    def create_reservation(self, reservation_id, team_id, demand, workstations,
                           start, end):
        self.sweep()
        _require(self.network is not None, 409, "尚未登记管网")
        _require(isinstance(reservation_id, str) and reservation_id, 400,
                 "需要预约号 reservation_id（非空字符串）")
        fingerprint = self._reservation_fingerprint(
            team_id, demand, workstations, start, end)
        previous = self.res_responses.get(reservation_id)
        if previous is not None:
            _require(previous["fingerprint"] == fingerprint, 409,
                     "预约号已有不同内容的受理记录",
                     recorded=previous["fingerprint"])
            out = copy.deepcopy(previous["response"])
            out["duplicate"] = True
            return out

        _require(self.fault is None, 409, "故障处置期间暂停受理新预约")
        _require(isinstance(team_id, str) and team_id, 400,
                 "班组编号 team_id 必须是非空字符串")
        _require(_is_int(demand) and demand > 0, 400, "所需风量 demand 必须是正整数")
        _require(isinstance(workstations, list) and 1 <= len(workstations) <= 2,
                 400, "workstations 必须是一个或两个已登记工位")
        _require(all(isinstance(w, str) and w in self.network["workstations"]
                     for w in workstations), 400, "未知工位",
                 workstations=workstations)
        _require(len(set(workstations)) == len(workstations), 400,
                 "预约的两个工位必须不同")
        _require(_is_int(start) and _is_int(end), 400, "开始与结束时间必须是整数秒")
        now = self._now()
        _require(start >= now, 400, "开始时间不得早于服务现在", now=now)
        _require(end > start, 400, "结束时间必须晚于开始时间")

        active = self._reservations_active(now)
        _require(len(active) < MAX_RESERVATIONS, 409,
                 "同时保留的未结束且未取消预约已达上限 %d 笔" % MAX_RESERVATIONS,
                 limit=MAX_RESERVATIONS)

        candidate = {
            "id": reservation_id, "team_id": team_id, "demand": demand,
            "workstations": sorted(set(workstations)), "start": start,
            "end": end, "status": "reserved", "actual": None,
            "active_order": None, "orders": [], "created_at": now,
            "ended_at": None,
        }
        states = self._remaining_states()
        ok, assignment = self._commitments_ok(
            states, active + [candidate], self._temp_orders(), now)
        _require(ok, 409,
                 "所有有效预约无法同时兑现：不存在贯穿全部剩余时段的工位分配",
                 checked_states=states)

        self.reservations[reservation_id] = candidate
        response = self._reservation_view(candidate, now)
        response["accepted"] = True
        response["chosen_assignment"] = dict(assignment)
        response["checked_states"] = states
        self.res_responses[reservation_id] = {
            "fingerprint": fingerprint, "response": copy.deepcopy(response)}
        self._save()
        return response

    def _reservation_view(self, r, now=None):
        now = self._now() if now is None else now
        order = self.orders.get(r.get("active_order")) \
            if r.get("active_order") is not None else None
        return {
            "reservation_id": r["id"],
            "team_id": r["team_id"],
            "demand": r["demand"],
            "workstations": list(r["workstations"]),
            "start": r["start"],
            "end": r["end"],
            "status": r["status"],
            "locked_workstation": r["actual"],
            "active_order": dict(order) if order is not None else None,
            "orders": list(r["orders"]),
            "remaining": [max(now, r["start"]), r["end"]]
            if r["status"] in ("reserved", "checked_in") and r["end"] > now else [],
        }

    def reservations_view(self):
        self.sweep()
        now = self._now()
        return {"reservations": [self._reservation_view(r, now)
                                 for r in sorted(self.reservations.values(),
                                                 key=lambda x: x["id"])],
                "limit": MAX_RESERVATIONS}

    def reservation_view(self, reservation_id):
        self.sweep()
        r = self.reservations.get(reservation_id)
        _require(r is not None, 404, "预约不存在: %s" % reservation_id)
        return self._reservation_view(r)

    def check_in_reservation(self, reservation_id, request_id, workstation,
                             order_id):
        """到场开工：在预约区间内指定允许的工位与工单号，开出一笔预约工单。"""
        self.sweep()
        _require(isinstance(request_id, str) and request_id, 400,
                 "到场请求需要 request_id（非空字符串）")
        _require(isinstance(workstation, str) and workstation, 400,
                 "需要 workstation")
        _require(isinstance(order_id, str) and order_id, 400,
                 "需要 order_id（工单号，非空字符串）")
        r = self.reservations.get(reservation_id)
        _require(r is not None, 404, "预约不存在: %s" % reservation_id)

        fingerprint = {"reservation_id": reservation_id,
                       "workstation": workstation, "order_id": order_id}
        previous = self.checkins.get(request_id)
        if previous is not None:
            _require(previous["fingerprint"] == fingerprint, 409,
                     "到场请求号已有不同内容的受理记录",
                     recorded=previous["fingerprint"])
            out = copy.deepcopy(previous["response"])
            out["duplicate"] = True
            return out

        _require(self.fault is None, 409, "故障处置期间暂停受理到场开工")
        now = self._now()
        _require(r["status"] in ("reserved", "checked_in"), 409,
                 "预约已结束或已取消，不能到场开工", reservation_status=r["status"])
        _require(now >= r["start"], 409, "预约尚未开始，不能到场",
                 start=r["start"], now=now)
        _require(now < r["end"], 409, "预约已到期末，不能到场", end=r["end"], now=now)
        _require(workstation in r["workstations"], 409,
                 "该工位不在本预约允许的工位内", allowed=r["workstations"])
        if r["status"] == "checked_in":
            _require(r["active_order"] is None, 409,
                     "本预约已有实际在用的工单；同一时间最多一笔",
                     active_order=r["active_order"])
            _require(workstation == r["actual"], 409,
                     "首次到场后实际工位已锁定，只能在原工位再次开工",
                     locked_workstation=r["actual"])
        _require(order_id not in self.orders, 409,
                 "工单号已在用: %s" % order_id)

        states = self._remaining_states()
        active = self._reservations_active(now)
        ok, assignment = self._commitments_ok(
            states, active, self._temp_orders(), now,
            force={reservation_id: workstation})
        _require(ok, 409,
                 "以该工位兑现本预约后，其他承诺无法同时满足",
                 checked_states=states)

        order = {
            "order_id": order_id, "workstation": workstation,
            "demand": r["demand"], "team_id": r["team_id"],
            "opened_at": now, "reservation_id": reservation_id,
            "suspended_at": None, "pauses": [],
        }
        self.orders[order_id] = order
        r["status"] = "checked_in"
        r["actual"] = workstation
        r["active_order"] = order_id
        if order_id not in r["orders"]:
            r["orders"].append(order_id)

        response = {
            "accepted": True,
            "reservation": self._reservation_view(r, now),
            "order": dict(order),
            "chosen_assignment": dict(assignment),
            "checked_states": states,
        }
        self.checkins[request_id] = {
            "fingerprint": fingerprint, "response": copy.deepcopy(response)}
        self._save()
        return response

    def cancel_reservation(self, reservation_id):
        """没有在用预约工单时取消预约，释放余下承诺。"""
        self.sweep()
        r = self.reservations.get(reservation_id)
        _require(r is not None, 404, "预约不存在: %s" % reservation_id)
        if r["status"] == "cancelled":
            view = self._reservation_view(r)
            view["duplicate"] = True
            return view
        _require(r["status"] != "completed", 409, "预约已结束，不能取消",
                 reservation_status=r["status"])
        _require(r["active_order"] is None, 409,
                 "仍有实际在用的预约工单，不能取消（请先关停工单）",
                 active_order=r["active_order"])
        r["status"] = "cancelled"
        r["cancelled_at"] = self._now()
        self._save()
        return self._reservation_view(r)

    # ---------------- 工单 ----------------

    def add_order(self, order_id, workstation, demand, team_id=None):
        self.sweep()
        _require(self.network is not None, 409, "尚未登记管网")
        _require(self.fault is None, 409, "故障处置期间暂停受理临时开工")
        _require(isinstance(order_id, str) and order_id, 400,
                 "需要唯一工单号 order_id（非空字符串）")
        _require(order_id not in self.orders, 409, "工单号已存在: %s" % order_id)
        _require(isinstance(workstation, str)
                 and workstation in self.network["workstations"], 400,
                 "未知工位: %r" % (workstation,))
        _require(_is_int(demand) and demand >= 1, 400, "所需风量 demand 必须是正整数")
        if self.billing is not None:
            _require(isinstance(team_id, str) and team_id, 400,
                     "已开账：开工申请必须带班组编号 team_id（非空字符串）")
        elif team_id is not None:
            _require(isinstance(team_id, str) and team_id, 400,
                     "team_id 必须是非空字符串")
        candidate = {"order_id": order_id, "workstation": workstation,
                     "demand": demand}
        reservations = self._reservations_active(self._now())
        states = self._remaining_states()
        if reservations:
            ok, assignment = self._commitments_ok(
                states, reservations, self._temp_orders() + [candidate])
            _require(ok, 409,
                     "供风不可行：在某些仍可能经过的风门位置组合下，"
                     "临时工单无法与已预约风量同时得到保障",
                     checked_states=states)
        else:
            bad = [st for st in states
                   if not self._feasible(st, list(self.orders.values()) + [candidate])]
            _require(not bad, 409,
                     "供风不可行：在某些仍可能经过的风门位置组合下无法同时保障新旧工单",
                     infeasible_states=bad, checked_states=states)
        order = {"order_id": order_id, "workstation": workstation, "demand": demand,
                 "team_id": team_id, "opened_at": self._now(),
                 "suspended_at": None, "pauses": []}
        self.orders[order_id] = order
        self._save()
        return {"order": order, "verified_states": states}

    def close_order(self, order_id):
        order = self.orders.pop(order_id, None)
        if order is None:
            for rec in reversed(self.order_history):
                if rec.get("order_id") == order_id \
                        and rec.get("reservation_id") \
                        and rec.get("auto_closed"):
                    # 迟到或重启后的关停请求：预约期末已按实际关停时刻记账
                    return {"closed": order_id, "released": rec, "duplicate": True}
            _require(order is not None, 404, "工单不存在或已关停: %s" % (order_id,))
        record = dict(order)
        record["closed_at"] = self._now()
        self.order_history.append(record)  # 关停后仍须可用于结算；复用工单号即另一次作业
        rid = order.get("reservation_id")
        if rid:
            r = self.reservations.get(rid)
            if r is not None and r["active_order"] == order_id:
                r["active_order"] = None  # 余下预约仍有效，可在原工位再次开工
        if self.fault is not None:
            # 关单也是留用规则的落实时机：释放的风量可能让暂停工单复工；
            # 被手动关停的暂停工单就此移出候选，不得再恢复。
            self._reselect_orders(self._now())
        self._save()
        return {"closed": order_id, "released": order}

    # ---------------- 换位规划 ----------------

    def _state_ok(self, state, reservations, orders):
        """一组风门位置下，全部承诺是否仍有可行的工位分配。"""
        if reservations:
            return self._commitments_ok([state], reservations, orders,
                                        force=None)[0]
        return self._feasible(state, orders)

    def _plan_path(self, target):
        """BFS 找一条从确认位置到目标位置、每步前后都可保障当前工单的拨动序列。

        有有效预约时，须存在一份工位分配贯穿整个步序（每步、每个位置都可行）；
        满足合同的任一步序均可。没有预约时沿用逐位置最大流（旧语义不变）。
        """
        dampers = sorted(self.network["dampers"])
        start = tuple(self.positions[d] for d in dampers)
        goal = tuple(target[d] for d in dampers)
        orders = self._temp_orders()
        reservations = self._reservations_active()
        now = self._now()
        cache = {}
        candidates = list(self._assignments(reservations)) if reservations else []

        # 没有预约时沿用逐位置最大流（旧语义不变）；有预约时在
        # (位置组合, 工位分配) 联合空间上 BFS，同一份分配贯穿整个步序。
        def ok(state):
            if state not in cache:
                pos = dict(zip(dampers, state))
                if not reservations:
                    cache[state] = self._feasible(pos, orders)
                else:
                    cache[state] = any(
                        self._assignment_ok([pos], reservations, orders, a, now)
                        for a in candidates)
            return cache[state]

        _require(ok(start), 409, "当前确认位置已无法保障开工工单与预约，不能开始换位")
        _require(ok(goal), 409, "目标风门位置无法保障当前全部开工工单与预约",
                 reason="target_infeasible", target=target)

        if reservations:
            # 在 (位置组合, 工位分配) 联合空间上 BFS：每一步都保持同一份分配，
            # 得到的路径天然贯穿一个分配；任一满足合同的步序即可。
            assign_cache = {}

            def ok_assign(state, a):
                key = (state, tuple(sorted(a.items()))
                       if isinstance(a, dict) else a)
                if key not in assign_cache:
                    assign_cache[key] = self._assignment_ok(
                        [dict(zip(dampers, state))], reservations, orders, a, now)
                return assign_cache[key]

            start_nodes = [(start, ai) for ai, a in enumerate(candidates)
                           if ok_assign(start, a)]
            goal_nodes = [(goal, ai) for ai, a in enumerate(candidates)
                          if ok_assign(goal, a)]
            prev = {}
            q = deque()
            for node in start_nodes:
                prev[node] = None
                q.append(node)
            found = None
            while q and found is None:
                state, ai = q.popleft()
                if state == goal:
                    found = (state, ai)
                    break
                a = candidates[ai]
                for i in range(len(dampers)):
                    ns = state[:i] + (1 - state[i],) + state[i + 1:]
                    node = (ns, ai)
                    if node not in prev and ok_assign(ns, a):
                        prev[node] = (state, ai)
                        q.append(node)
            _require(found is not None, 409,
                     "两端都可供风，但没有步序能由同一份工位分配贯穿保障",
                     reason="no_shared_assignment" if goal_nodes else "no_path",
                     start=dict(zip(dampers, start)), target=target)
            path, shared = [], dict(candidates[found[1]])
            node = found
            while node is not None:
                path.append(node[0])
                node = prev[node]
            path.reverse()
            instructions = []
            for k in range(1, len(path)):
                i = next(i for i in range(len(dampers))
                         if path[k - 1][i] != path[k][i])
                instructions.append({"damper": dampers[i], "position": path[k][i]})
            states = [dict(zip(dampers, s)) for s in path]
            return instructions, states, shared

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
        shared = {}
        if reservations:
            # 同一条分配须贯穿整个步序；选一份满足全部步序状态的分配。
            selected = None
            for a in candidates:
                if all(self._assignment_ok([dict(zip(dampers, s))], reservations,
                                           orders, a, now) for s in path):
                    selected = a
                    break
            _require(selected is not None, 409,
                     "找不到能贯穿整个换位步序的工位分配", reason="no_shared_assignment",
                     target=target)
            shared = dict(selected)
        instructions = []
        for k in range(1, len(path)):
            i = prev[path[k]][1]
            instructions.append({"damper": dampers[i], "position": path[k][i]})
        states = [dict(zip(dampers, s)) for s in path]
        return instructions, states, shared

    def create_session(self, target):
        self.sweep()
        _require(self.network is not None, 409, "尚未登记管网")
        _require(self.fault is None, 409, "故障处置期间暂停受理新换位")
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

        instructions, states, shared = self._plan_path(target)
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
            "shared_assignment": shared,  # 贯穿整个步序的预约工位分配（无预约时 {}）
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

    # ---------------- 故障处置：降容登记 / 留用选择 / 报验 / 解除 ----------------

    @staticmethod
    def _selection_priority(order):
        """留用优先级：预约工单优先；同类按首次开工时间从早到晚；同时间按工单号字典序。"""
        return (0 if order.get("reservation_id") else 1,
                order.get("opened_at") or 0,
                order["order_id"])

    def _reselect_orders(self, now):
        """按当前可用容量与可能位置重选继续作业的工单（故障处置的核心规则）。

        从未关单的工单中按优先顺序逐笔考察：仅当它与已选工单能在每个可能位置
        同时取得各自所需风量时才选入，跳过不合格者继续考察。未选中的暂停
        （仍占用工单号与预约在用名额），重新选中的按原编号、班组、工位复工。
        暂停与复工以 now（服务实际办理的整数秒）生效；停机期间不追补。
        """
        f = self.fault
        if f is None:
            return
        positions = f["positions_pending"]
        caps = f["capacities"]
        chosen, trial = set(), []
        for o in sorted(self.orders.values(), key=self._selection_priority):
            cand = trial + [{"workstation": o["workstation"], "demand": o["demand"]}]
            if all(self._feasible(pos, cand, caps) for pos in positions):
                trial = cand
                chosen.add(o["order_id"])
        for o in self.orders.values():
            if o["order_id"] in chosen:
                if o.get("suspended_at") is not None:
                    o.setdefault("pauses", []).append([o["suspended_at"], now])
                    o["suspended_at"] = None   # 复工：原编号、班组、工位不变
            else:
                if o.get("suspended_at") is None:
                    o.setdefault("pauses", [])
                    o["suspended_at"] = now    # 暂停：工单号与预约名额仍被占用

    def _fault_request_replay(self, request_id, fingerprint):
        """故障请求号幂等：同号同内容取回首次结果（不影响后来状态）；异内容拒绝。"""
        _require(isinstance(request_id, str) and request_id, 400,
                 "故障处置请求需要 request_id（非空字符串）")
        prev = self.fault_requests.get(request_id)
        if prev is None:
            return None
        _require(prev["fingerprint"] == fingerprint, 409,
                 "请求号已有不同内容的受理记录", recorded=prev["fingerprint"])
        out = copy.deepcopy(prev["response"])
        out["duplicate"] = True
        return out

    def _fault_request_store(self, request_id, fingerprint, response):
        self.fault_requests[request_id] = {
            "fingerprint": fingerprint, "response": copy.deepcopy(response)}

    def _validate_capacities(self, capacities, require_derate):
        """校验 {集尘机名: 可用容量}：恰好覆盖每台集尘机、0..额定的整数。"""
        rated = {name: c["capacity"]
                 for name, c in self.network["collectors"].items()}
        _require(isinstance(capacities, dict), 400,
                 "capacities 必须是 {集尘机名: 可用容量}")
        unknown = sorted(set(capacities) - set(rated))
        missing = sorted(set(rated) - set(capacities))
        _require(not unknown and not missing, 400,
                 "必须恰好给出每台已登记集尘机的可用容量",
                 unknown=unknown, missing=missing)
        for name, cap in capacities.items():
            _require(_is_int(cap) and 0 <= cap <= rated[name], 400,
                     "集尘机 %s 的可用容量必须是 0..%d 的整数" % (name, rated[name]))
        if require_derate:
            _require(any(capacities[n] < rated[n] for n in rated), 400,
                     "至少一台集尘机的可用容量低于额定容量才构成故障")
        return {n: capacities[n] for n in sorted(rated)}

    def register_fault(self, fault_id, capacities, request_id):
        """登记故障：各台集尘机的可用容量（至少一台低于额定）。同一时间只处置一起。

        登记使正在进行的换位终止、禁止再领取原计划指令。若当时有一条已领未回的
        指令，值班员须先在现场停止执行它，再经报验确认实际位置；报验前按该指令
        已拨/未拨两种位置都能供风来决定留用工单。没有未决指令时沿用原确认位置。
        """
        self.sweep()
        _require(self.network is not None, 409, "尚未登记管网")
        _require(isinstance(fault_id, str) and fault_id, 400,
                 "需要故障号 fault_id（非空字符串）")
        fingerprint = {"op": "register", "fault_id": fault_id,
                       "capacities": capacities}
        replay = self._fault_request_replay(request_id, fingerprint)
        if replay is not None:
            return replay
        if self.fault is not None:
            raise ApiError(409, "已有处置中的故障，同一时间只处置一起",
                           current_fault=self.fault["fault_id"])
        _require(all(g["fault_id"] != fault_id for g in self.faults_archive), 409,
                 "故障号已使用过：每起故障须用独立故障号", fault_id=fault_id)
        caps = self._validate_capacities(capacities, require_derate=True)
        rated = {n: c["capacity"]
                 for n, c in sorted(self.network["collectors"].items())}

        now = self._now()
        terminated, pending_positions = None, None
        s = self.session
        if s is not None and s["status"] == "active":
            s["status"] = "terminated"     # 禁止再领取原计划的指令
            s["terminated_by"] = "fault"
            terminated = s["id"]
            if s["pending"]:
                # 已领未回的指令：已拨（states[cursor+1]）与未拨（states[cursor]）
                # 两种位置都尚待确认，报验只能确认其中之一。
                pending_positions = [dict(s["states"][s["cursor"]]),
                                     dict(s["states"][s["cursor"] + 1])]
        if pending_positions is None:
            confirmed = dict(self.positions)   # 没有未决指令：沿用原确认位置
            positions_pending = [dict(confirmed)]
            needs_verification = False
        else:
            confirmed = None
            positions_pending = pending_positions
            needs_verification = True

        self.fault = {
            "fault_id": fault_id,
            "registered_at": now,
            "capacities": caps,
            "rated": rated,
            "positions_pending": positions_pending,  # 尚待确认的位置（报验后收敛为一）
            "confirmed_position": confirmed,
            "needs_verification": needs_verification,
            "terminated_session": terminated,
            "events": [{"time": now, "event": "registered",
                        "capacities": dict(caps)}],
        }
        self._reselect_orders(now)
        response = self._fault_view(self.fault)
        response["accepted"] = True
        self._fault_request_store(request_id, fingerprint, response)
        self._save()
        return response

    def update_fault_capacities(self, fault_id, capacities, request_id):
        """用同一故障号报告新的可用容量；每次变更都重选留用/暂停工单。"""
        self.sweep()
        _require(self.network is not None, 409, "尚未登记管网")
        _require(isinstance(fault_id, str) and fault_id, 400,
                 "需要故障号 fault_id（非空字符串）")
        fingerprint = {"op": "capacities", "fault_id": fault_id,
                       "capacities": capacities}
        replay = self._fault_request_replay(request_id, fingerprint)
        if replay is not None:
            return replay
        f = self.fault
        _require(f is not None, 404, "当前没有处置中的故障")
        _require(fault_id == f["fault_id"], 409, "故障号与当前处置不符",
                 current_fault=f["fault_id"])
        caps = self._validate_capacities(capacities, require_derate=False)
        now = self._now()
        f["capacities"] = caps
        f["events"].append({"time": now, "event": "capacities",
                            "capacities": dict(caps)})
        self._reselect_orders(now)
        response = self._fault_view(f)
        response["updated"] = True
        self._fault_request_store(request_id, fingerprint, response)
        self._save()
        return response

    def verify_fault_position(self, fault_id, positions, request_id):
        """报验：现场确认实际风门位置，只能确认未决指令已拨/未拨两种位置之一。"""
        self.sweep()
        _require(self.network is not None, 409, "尚未登记管网")
        _require(isinstance(fault_id, str) and fault_id, 400,
                 "需要故障号 fault_id（非空字符串）")
        fingerprint = {"op": "verify", "fault_id": fault_id, "positions": positions}
        replay = self._fault_request_replay(request_id, fingerprint)
        if replay is not None:
            return replay
        f = self.fault
        _require(f is not None, 404, "当前没有处置中的故障")
        _require(fault_id == f["fault_id"], 409, "故障号与当前处置不符",
                 current_fault=f["fault_id"])
        _require(f["needs_verification"] and f["confirmed_position"] is None, 409,
                 "本次故障无需报验或位置已确认",
                 confirmed_position=f["confirmed_position"])
        dampers = self.network["dampers"]
        _require(isinstance(positions, dict) and set(positions) == set(dampers)
                 and all(v in (0, 1) for v in positions.values()), 400,
                 "positions 必须恰好给出全部风门的 0/1 位置")
        positions = {d: positions[d] for d in sorted(dampers)}
        _require(any(positions == p for p in f["positions_pending"]), 409,
                 "报验只能确认未决指令已拨/未拨两种位置之一",
                 positions_pending=f["positions_pending"])
        now = self._now()
        f["confirmed_position"] = positions
        f["positions_pending"] = [dict(positions)]
        f["events"].append({"time": now, "event": "verified",
                            "positions": dict(positions)})
        self._reselect_orders(now)
        response = self._fault_view(f)
        response["verified"] = True
        self._fault_request_store(request_id, fingerprint, response)
        self._save()
        return response

    def resolve_fault(self, fault_id, request_id):
        """解除故障：须已确认风门位置、全部容量恢复额定，且现有工单与剩余预约
        都能按原规则得到保障。解除后暂停工单全部复工、恢复正常受理。"""
        self.sweep()
        _require(self.network is not None, 409, "尚未登记管网")
        _require(isinstance(fault_id, str) and fault_id, 400,
                 "需要故障号 fault_id（非空字符串）")
        fingerprint = {"op": "resolve", "fault_id": fault_id}
        replay = self._fault_request_replay(request_id, fingerprint)
        if replay is not None:
            return replay
        f = self.fault
        _require(f is not None, 404, "当前没有处置中的故障")
        _require(fault_id == f["fault_id"], 409, "故障号与当前处置不符",
                 current_fault=f["fault_id"])
        _require(f["confirmed_position"] is not None, 409,
                 "尚待确认风门位置：请先报验实际位置",
                 positions_pending=f["positions_pending"])
        deficit = {n: f["rated"][n] - f["capacities"][n] for n in f["rated"]
                   if f["capacities"][n] < f["rated"][n]}
        _require(not deficit, 409, "尚未恢复全部额定容量", deficit=deficit)
        now = self._now()
        states = [f["confirmed_position"]]
        ok, assignment = self._commitments_ok(
            states, self._reservations_active(now), self._temp_orders(), now)
        _require(ok, 409,
                 "按原规则无法保障现有工单与剩余预约，暂不能解除故障",
                 checked_states=states)
        resumed = []
        for o in self.orders.values():
            if o.get("suspended_at") is not None:
                o.setdefault("pauses", []).append([o["suspended_at"], now])
                o["suspended_at"] = None
                resumed.append(o["order_id"])
        self.positions = dict(f["confirmed_position"])
        f["events"].append({"time": now, "event": "resolved"})
        record = dict(f)
        record["resolved_at"] = now
        record["resumed_orders"] = sorted(resumed)
        self.faults_archive.append(record)
        self.fault = None
        response = {
            "resolved": True,
            "fault_id": fault_id,
            "resolved_at": now,
            "confirmed_position": dict(self.positions),
            "resumed_orders": sorted(resumed),
            "continuing_orders": [dict(o) for o in self.orders.values()],
            "chosen_assignment": dict(assignment),
        }
        self._fault_request_store(request_id, fingerprint, response)
        self._save()
        return response

    def _fault_view(self, f):
        """故障查询：状态、可用容量、尚待确认的位置、继续作业与暂停待恢复的工单。"""
        continuing, suspended = [], []
        for o in sorted(self.orders.values(), key=lambda x: x["order_id"]):
            if o.get("suspended_at") is not None:
                suspended.append(dict(o))
            else:
                continuing.append(dict(o))
        return {
            "fault_id": f["fault_id"],
            "status": "active",
            "registered_at": f["registered_at"],
            "capacities": dict(f["capacities"]),
            "rated_capacities": dict(f["rated"]),
            "positions_pending": [dict(p) for p in f["positions_pending"]],
            "confirmed_position": (dict(f["confirmed_position"])
                                   if f["confirmed_position"] else None),
            "needs_verification": bool(f["needs_verification"]
                                       and f["confirmed_position"] is None),
            "terminated_session": f["terminated_session"],
            "continuing_orders": continuing,
            "suspended_orders": suspended,
        }

    def fault_view(self):
        _require(self.fault is not None, 404, "当前没有处置中的故障")
        return self._fault_view(self.fault)

    def faults_view(self):
        return {
            "current": self._fault_view(self.fault) if self.fault else None,
            "archive": [
                {"fault_id": g["fault_id"], "registered_at": g["registered_at"],
                 "resolved_at": g["resolved_at"],
                 "confirmed_position": g["confirmed_position"],
                 "resumed_orders": g["resumed_orders"],
                 "events": g["events"]}
                for g in self.faults_archive
            ],
        }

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

        预约工单的实际关停时刻由预约期末决定（见 sweep）：迟到关停或重启时，
        历史记录里记的仍是预约期末，因此未到场与关停后的保留时间都不计费。
        """
        jobs = []
        for o in self.order_history:
            if o.get("opened_at") is not None and o.get("team_id"):
                jobs.append(o)
        for o in self.orders.values():
            if o.get("opened_at") is not None and o.get("team_id"):
                jobs.append(o)
        return jobs

    def _effective_end(self, job, default):
        """作业的计费终止：已关停时刻；在用工单计至 default。
        预约工单再以预约期末为硬上限（迟到关停或重启时亦然）。"""
        end = job.get("closed_at")
        rid = job.get("reservation_id")
        if rid is not None:
            r = self.reservations.get(rid)
            if r is not None:
                cap = r["end"]
                end = cap if end is None else min(end, cap)
        return default if end is None else min(end, default)

    def _working_overlap(self, job, t0, t1):
        """作业在 [t0, t1) 内真正作业的秒数：扣除故障处置期间的暂停区间。

        暂停与复工按服务实际办理的整数秒生效；仍在暂停中的工单，其暂停区间
        计至本次计费终止。暂停期间不计入分摊权重。
        """
        end = self._effective_end(job, t1)
        start = max(job["opened_at"], t0)
        if end <= start:
            return 0
        busy = end - start
        pauses = list(job.get("pauses") or [])
        if job.get("suspended_at") is not None:
            pauses.append([job["suspended_at"], end])
        for ps, pe in pauses:
            lo, hi = max(ps, start), min(pe, end)
            if hi > lo:
                busy -= hi - lo
        return busy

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
                overlap = self._working_overlap(o, t0, t1)  # 暂停时段不计入权重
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
            "terminated_by": s.get("terminated_by"),
            "current_instruction": (
                s["instructions"][s["cursor"]]
                if s["status"] == "active" and s["cursor"] < len(s["instructions"])
                else None),
            "history": s["history"],
            "shared_assignment": s.get("shared_assignment") or {},
            "remaining_states": s["states"][s["cursor"]:] if s["status"] == "active" else [],
        }

    def current_session_view(self):
        _require(self.session is not None, 404, "当前没有换位会话")
        return self._session_view(self.session)

    def state_view(self):
        self.sweep()
        return {
            "network_registered": self.network is not None,
            "confirmed_positions": dict(self.positions),
            "orders": list(self.orders.values()),
            "reservations": [self._reservation_view(r) for r in
                             sorted(self.reservations.values(),
                                    key=lambda x: x["id"])],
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
            "fault": self._fault_view(self.fault) if self.fault else None,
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
        self.sweep()
        _require(self.network is not None, 409, "尚未登记管网")
        dampers = self.network["dampers"]
        _require(isinstance(positions, dict) and set(positions) == set(dampers)
                 and all(v in (0, 1) for v in positions.values()), 400,
                 "positions 必须恰好给出全部风门的 0/1 位置")
        orders = self._temp_orders()
        reservations = self._reservations_active()
        return {
            "positions": positions,
            "feasible": self._state_ok(positions, reservations, orders),
            "orders": list(self.orders.values()),
            "reservations": [self._reservation_view(r) for r in reservations],
            "total_demand": sum(o["demand"] for o in orders)
                            + sum(r["demand"] for r in reservations),
        }
