#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""可运行测试：python3 tests.py   （或 python3 -m unittest tests -v）

覆盖：
- 场景一：两端都可供风的换位仍遭拒（no_path）；
- 场景二：回包延迟期间接纳一笔可保障的开工申请；
- 指令领取/回报的幂等与冲突、未拨动中止、终止与重新申请；
- 工单准入与释放、登记校验、并发串行化、重启续跑、临时拨动规划；
- 电费结算：开账/抄表校验、最大余数分摊、公用账户、历史读数补录后的
  班组间费用转移、二次更正在下一期结清、关账幂等、重启续账、旧状态文件兼容。
"""

import json
import os
import tempfile
import threading
import unittest

import core
from client import RunningServer, call
from samples import chain_network, flip_network, xor_network


class DustCtlHttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.server = RunningServer(os.path.join(cls.tmp.name, "state.json"))
        cls.base = cls.server.base

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()
        cls.tmp.cleanup()

    def setUp(self):
        code, _ = call(self.base, "POST", "/reset")
        self.assertEqual(code, 200)

    # ---------- 场景一：两端都可供风，换位仍遭拒 ----------

    def test_reposition_rejected_though_both_ends_feasible(self):
        """(0,0) 与 (1,1) 各自可供风，但任何单步拨动都落到断流状态 → 拒绝。"""
        code, _ = call(self.base, "POST", "/network", xor_network())
        self.assertEqual(code, 201)
        code, _ = call(self.base, "POST", "/orders",
                       {"order_id": "J1", "workstation": "WS", "demand": 10})
        self.assertEqual(code, 201)

        # 两端各自都可供风
        for pos in ({"D1": 0, "D2": 0}, {"D1": 1, "D2": 1}):
            code, r = call(self.base, "POST", "/feasibility", {"positions": pos})
            self.assertEqual(code, 200)
            self.assertTrue(r["feasible"], pos)
        # 而两种中间组合都断流
        for pos in ({"D1": 1, "D2": 0}, {"D1": 0, "D2": 1}):
            code, r = call(self.base, "POST", "/feasibility", {"positions": pos})
            self.assertEqual(code, 200)
            self.assertFalse(r["feasible"], pos)

        # 因此换位申请被拒：不存在逐步路径
        code, r = call(self.base, "POST", "/sessions",
                       {"target": {"D1": 1, "D2": 1}})
        self.assertEqual(code, 409)
        self.assertEqual(r.get("reason"), "no_path")

        # 目标本身不可供风时则是另一种拒绝原因
        code, r = call(self.base, "POST", "/sessions",
                       {"target": {"D1": 0, "D2": 1}})
        self.assertEqual(code, 409)
        self.assertEqual(r.get("reason"), "target_infeasible")

    # ---------- 场景二：回包延迟期间接纳可保障的开工申请 ----------

    def test_order_accepted_while_report_pending(self):
        """指令已领取、回执未归；新工单在两种可能位置下都可保障 → 接纳。"""
        call(self.base, "POST", "/network", flip_network())
        code, _ = call(self.base, "POST", "/orders",
                       {"order_id": "J1", "workstation": "WS", "demand": 6})
        self.assertEqual(code, 201)
        code, sess = call(self.base, "POST", "/sessions", {"target": {"D1": 1}})
        self.assertEqual(code, 201)
        self.assertEqual([i["damper"] for i in sess["instructions"]], ["D1"])

        # 现场领取指令，但回执延迟（一直未回报）
        code, r = call(self.base, "POST", "/sessions/current/fetch")
        self.assertEqual(code, 200)
        instr = r["instruction"]
        code, st = call(self.base, "GET", "/state")
        self.assertEqual(st["pending_instruction"]["id"], instr["id"])

        # 新工单 J2：{D1:0} 与 {D1:1} 两种仍可能经过的组合下 6+4 ≤ 10 → 接纳
        code, r = call(self.base, "POST", "/orders",
                       {"order_id": "J2", "workstation": "WS", "demand": 4})
        self.assertEqual(code, 201)
        self.assertEqual(len(r["verified_states"]), 2)

        # J3 会使总需求 11 > 10（两种组合下都不行）→ 拒绝
        code, r = call(self.base, "POST", "/orders",
                       {"order_id": "J3", "workstation": "WS", "demand": 1})
        self.assertEqual(code, 409)
        self.assertEqual(len(r["infeasible_states"]), 2)

        # 延迟的回执终于到达：确认新位置，换位完成
        code, r = call(self.base, "POST", "/sessions/current/reports",
                       {"instruction_id": instr["id"], "result": "flipped"})
        self.assertEqual(code, 200)
        self.assertEqual(r["session_status"], "completed")
        self.assertEqual(r["confirmed_positions"], {"D1": 1})
        code, st = call(self.base, "GET", "/state")
        self.assertEqual(sorted(o["order_id"] for o in st["orders"]), ["J1", "J2"])

    # ---------- 指令生命周期：幂等、冲突、未领取 ----------

    def test_instruction_lifecycle_idempotency(self):
        call(self.base, "POST", "/network", flip_network())
        call(self.base, "POST", "/orders",
             {"order_id": "J1", "workstation": "WS", "demand": 6})
        call(self.base, "POST", "/sessions", {"target": {"D1": 1}})

        # 尚未领取就回报 → 拒绝
        code, _ = call(self.base, "POST", "/sessions/current/reports",
                       {"instruction_id": "1:0", "result": "flipped"})
        self.assertEqual(code, 409)

        # 领取；重复领取返回同一条
        code, r1 = call(self.base, "POST", "/sessions/current/fetch")
        self.assertEqual(code, 200)
        code, r2 = call(self.base, "POST", "/sessions/current/fetch")
        self.assertEqual(code, 200)
        self.assertEqual(r1["instruction"], r2["instruction"])

        # 不存在的指令 → 拒绝
        code, _ = call(self.base, "POST", "/sessions/current/reports",
                       {"instruction_id": "1:7", "result": "flipped"})
        self.assertEqual(code, 409)

        # 正常回报「已拨到指定位置」
        code, r = call(self.base, "POST", "/sessions/current/reports",
                       {"instruction_id": "1:0", "result": "flipped"})
        self.assertEqual(code, 200)
        self.assertEqual(r["session_status"], "completed")
        self.assertEqual(r["confirmed_positions"], {"D1": 1})

        # 重送同一回报 → 取回原结果
        code, r2 = call(self.base, "POST", "/sessions/current/reports",
                        {"instruction_id": "1:0", "result": "flipped"})
        self.assertEqual(code, 200)
        self.assertTrue(r2["duplicate"])
        self.assertEqual(r2["confirmed_positions"], {"D1": 1})

        # 冲突回报 → 拒绝
        code, _ = call(self.base, "POST", "/sessions/current/reports",
                       {"instruction_id": "1:0", "result": "not_flipped"})
        self.assertEqual(code, 409)

        # 查询：已确认位置、无未决动作、回执历史
        code, st = call(self.base, "GET", "/state")
        self.assertEqual(st["confirmed_positions"], {"D1": 1})
        self.assertIsNone(st["pending_instruction"])
        self.assertEqual(st["session"]["history"],
                         [{"instruction_id": "1:0", "damper": "D1",
                           "position": 1, "result": "flipped"}])

    # ---------- 「未拨动」中止换位 ----------

    def test_not_flipped_aborts_and_keeps_confirmed(self):
        call(self.base, "POST", "/network", chain_network())
        call(self.base, "POST", "/orders",
             {"order_id": "J1", "workstation": "WS", "demand": 10})
        code, sess = call(self.base, "POST", "/sessions",
                          {"target": {"D1": 1, "D2": 1}})
        self.assertEqual(code, 201)
        self.assertEqual([i["damper"] for i in sess["instructions"]], ["D1", "D2"])

        code, r = call(self.base, "POST", "/sessions/current/fetch")
        i0 = r["instruction"]
        self.assertEqual(i0["damper"], "D1")

        # 现场回报「未拨动」→ 本次换位结束，保留最后确认位置
        code, r = call(self.base, "POST", "/sessions/current/reports",
                       {"instruction_id": i0["id"], "result": "not_flipped"})
        self.assertEqual(code, 200)
        self.assertEqual(r["session_status"], "aborted")
        self.assertEqual(r["confirmed_positions"], {"D1": 0, "D2": 0})

        # 重送同一回报 → 原结果；冲突 → 拒绝；后续指令从未领取 → 拒绝
        code, r = call(self.base, "POST", "/sessions/current/reports",
                       {"instruction_id": i0["id"], "result": "not_flipped"})
        self.assertEqual(code, 200)
        self.assertTrue(r["duplicate"])
        code, _ = call(self.base, "POST", "/sessions/current/reports",
                       {"instruction_id": i0["id"], "result": "flipped"})
        self.assertEqual(code, 409)
        code, _ = call(self.base, "POST", "/sessions/current/reports",
                       {"instruction_id": "1:1", "result": "flipped"})
        self.assertEqual(code, 409)

        # 从已确认状态申请新目标；旧会话进入历史
        code, sess = call(self.base, "POST", "/sessions",
                          {"target": {"D1": 1, "D2": 0}})
        self.assertEqual(code, 201)
        self.assertEqual(len(sess["instructions"]), 1)
        code, st = call(self.base, "GET", "/state")
        self.assertEqual(len(st["archived_sessions"]), 1)
        self.assertEqual(st["archived_sessions"][0]["status"], "aborted")

    # ---------- 终止与重新申请 ----------

    def test_terminate_requires_no_pending_then_replan(self):
        call(self.base, "POST", "/network", chain_network())
        call(self.base, "POST", "/orders",
             {"order_id": "J1", "workstation": "WS", "demand": 10})
        call(self.base, "POST", "/sessions", {"target": {"D1": 1, "D2": 1}})
        call(self.base, "POST", "/sessions/current/fetch")

        # 有未决指令 → 不能终止，须先等回报
        code, _ = call(self.base, "POST", "/sessions/current/terminate")
        self.assertEqual(code, 409)

        code, r = call(self.base, "POST", "/sessions/current/reports",
                       {"instruction_id": "1:0", "result": "flipped"})
        self.assertEqual(r["confirmed_positions"], {"D1": 1, "D2": 0})

        # 无未决 → 可终止（第二条指令不再执行）
        code, r = call(self.base, "POST", "/sessions/current/terminate")
        self.assertEqual(code, 200)
        self.assertEqual(r["confirmed_positions"], {"D1": 1, "D2": 0})
        code, _ = call(self.base, "POST", "/sessions/current/fetch")
        self.assertEqual(code, 409)  # 已终止，无可领取

        # 从已确认状态申请新目标
        code, sess = call(self.base, "POST", "/sessions",
                          {"target": {"D1": 1, "D2": 1}})
        self.assertEqual(code, 201)
        self.assertEqual([i["damper"] for i in sess["instructions"]], ["D2"])
        code, r = call(self.base, "POST", "/sessions/current/fetch")
        self.assertEqual(r["instruction"]["id"], "2:0")
        code, r = call(self.base, "POST", "/sessions/current/reports",
                       {"instruction_id": "2:0", "result": "flipped"})
        self.assertEqual(r["session_status"], "completed")
        self.assertEqual(r["confirmed_positions"], {"D1": 1, "D2": 1})

    # ---------- 工单准入与释放 ----------

    def test_order_admission(self):
        call(self.base, "POST", "/network", flip_network())
        for body in ({"order_id": "A", "workstation": "WS", "demand": 0},
                     {"order_id": "A", "workstation": "WS", "demand": -3},
                     {"order_id": "A", "workstation": "WS", "demand": "5"},
                     {"order_id": "A", "workstation": "NOWHERE", "demand": 5}):
            code, _ = call(self.base, "POST", "/orders", body)
            self.assertEqual(code, 400, body)

        code, _ = call(self.base, "POST", "/orders",
                       {"order_id": "J1", "workstation": "WS", "demand": 10})
        self.assertEqual(code, 201)
        # 工单号唯一
        code, _ = call(self.base, "POST", "/orders",
                       {"order_id": "J1", "workstation": "WS", "demand": 1})
        self.assertEqual(code, 409)
        # 超出集尘机总容量
        code, _ = call(self.base, "POST", "/orders",
                       {"order_id": "J2", "workstation": "WS", "demand": 1})
        self.assertEqual(code, 409)
        # 关停释放；重复关停 404；释放后可再开
        code, _ = call(self.base, "POST", "/orders/J1/close")
        self.assertEqual(code, 200)
        code, _ = call(self.base, "POST", "/orders/J1/close")
        self.assertEqual(code, 404)
        code, _ = call(self.base, "POST", "/orders",
                       {"order_id": "J2", "workstation": "WS", "demand": 10})
        self.assertEqual(code, 201)
        code, _ = call(self.base, "DELETE", "/orders/J2")
        self.assertEqual(code, 200)

    # ---------- 管网登记校验 ----------

    def test_network_registration_validation(self):
        code, _ = call(self.base, "POST", "/network",
                       {"dampers": {"D%d" % i: {"position": 0} for i in range(13)}})
        self.assertEqual(code, 400)  # 风门超 12
        code, _ = call(self.base, "POST", "/network",
                       {"dampers": {"D1": {"position": 2}}})
        self.assertEqual(code, 400)  # 位置非法
        bad_gate = flip_network()
        bad_gate["segments"][0]["gate"] = {"damper": "GHOST", "position": 0}
        code, _ = call(self.base, "POST", "/network", bad_gate)
        self.assertEqual(code, 400)  # gate 指向未登记风门
        dup = flip_network()
        dup["segments"].append(dict(dup["segments"][0]))
        code, _ = call(self.base, "POST", "/network", dup)
        self.assertEqual(code, 400)  # 管段 id 重复
        zero_cap = flip_network()
        zero_cap["segments"][0]["capacity"] = 0
        code, _ = call(self.base, "POST", "/network", zero_cap)
        self.assertEqual(code, 400)  # 容量非正

        code, _ = call(self.base, "POST", "/network", flip_network())
        self.assertEqual(code, 201)
        # 有开工工单时不能重新登记
        call(self.base, "POST", "/orders",
             {"order_id": "J1", "workstation": "WS", "demand": 5})
        code, _ = call(self.base, "POST", "/network", flip_network())
        self.assertEqual(code, 409)

    # ---------- 换位互斥 ----------

    def test_second_session_rejected_while_active(self):
        call(self.base, "POST", "/network", flip_network())
        code, _ = call(self.base, "POST", "/sessions", {"target": {"D1": 1}})
        self.assertEqual(code, 201)
        code, _ = call(self.base, "POST", "/sessions", {"target": {"D1": 0}})
        self.assertEqual(code, 409)

    # ---------- 并发串行化 ----------

    def test_concurrent_orders_are_serialized(self):
        """5 笔各需 3 风量的申请并发到达，容量 10 → 恰好 3 笔成功。"""
        call(self.base, "POST", "/network", flip_network())
        barrier = threading.Barrier(5)
        results, lock = [], threading.Lock()

        def worker(i):
            barrier.wait()
            code, _ = call(self.base, "POST", "/orders",
                           {"order_id": "K%d" % i, "workstation": "WS", "demand": 3})
            with lock:
                results.append(code)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(results), [201, 201, 201, 409, 409])

    # ---------- 重启续跑 ----------

    def test_persistence_across_restart(self):
        with tempfile.TemporaryDirectory() as d:
            sf = os.path.join(d, "state.json")
            s1 = RunningServer(sf)
            try:
                call(s1.base, "POST", "/network", flip_network())
                call(s1.base, "POST", "/orders",
                     {"order_id": "J1", "workstation": "WS", "demand": 6})
                call(s1.base, "POST", "/sessions", {"target": {"D1": 1}})
                code, r = call(s1.base, "POST", "/sessions/current/fetch")
                self.assertEqual(r["instruction"]["id"], "1:0")
            finally:
                s1.stop()

            # 模拟服务重启：同一状态文件，原流程继续
            s2 = RunningServer(sf)
            try:
                code, st = call(s2.base, "GET", "/state")
                self.assertEqual(st["pending_instruction"]["id"], "1:0")
                self.assertEqual([o["order_id"] for o in st["orders"]], ["J1"])
                code, r = call(s2.base, "POST", "/sessions/current/fetch")
                self.assertEqual(r["instruction"]["id"], "1:0")  # 同一条未决指令
                code, r = call(s2.base, "POST", "/sessions/current/reports",
                               {"instruction_id": "1:0", "result": "flipped"})
                self.assertEqual(r["session_status"], "completed")
                self.assertEqual(r["confirmed_positions"], {"D1": 1})
            finally:
                s2.stop()

    # ---------- 杂项路由 ----------

    def test_misc_routes(self):
        code, r = call(self.base, "GET", "/")
        self.assertEqual(code, 200)
        self.assertIn("endpoints", r)
        code, _ = call(self.base, "GET", "/nope")
        self.assertEqual(code, 404)
        code, _ = call(self.base, "GET", "/sessions/current")
        self.assertEqual(code, 404)
        code, _ = call(self.base, "GET", "/network")
        self.assertEqual(code, 404)


class PlannerTest(unittest.TestCase):
    """直接针对规划器的单元测试（不走 HTTP）。"""

    def test_planner_may_flip_unrelated_damper_temporarily(self):
        """目标 (1,1,0)：唯一通路需要把最终无需改动的 D3 临时拨过去再拨回来。"""
        store = core.Store()
        store.register_network({
            "dampers": {"D1": {"position": 0}, "D2": {"position": 0},
                        "D3": {"position": 0}},
            "workstations": {"WS": "W"},
            "collectors": {"VAC": {"node": "C", "capacity": 10}},
            "segments": [{"id": "s1", "from": "W", "to": "C", "capacity": 10}],
        })
        allowed = {(0, 0, 0), (0, 0, 1), (0, 1, 1), (1, 1, 1), (1, 1, 0)}
        store._feasible = lambda positions, orders: \
            tuple(positions[d] for d in ("D1", "D2", "D3")) in allowed
        sess = store.create_session({"D1": 1, "D2": 1, "D3": 0})
        self.assertEqual([i["damper"] for i in sess["instructions"]],
                         ["D3", "D2", "D1", "D3"])


class BillingTest(unittest.TestCase):
    """电费结算：每个用例一套独立服务 + 可推进的假时钟（整数秒）。"""

    T0 = 1_000_000

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_file = os.path.join(self.tmp.name, "state.json")
        self.now = [self.T0]
        self.server = RunningServer(self.state_file, now_fn=lambda: self.now[0])
        self.base = self.server.base
        code, _ = call(self.base, "POST", "/network", flip_network())
        self.assertEqual(code, 201)

    def tearDown(self):
        self.server.stop()
        self.tmp.cleanup()

    # ---------- 辅助 ----------

    def tick(self, seconds):
        self.now[0] += seconds
        return self.now[0]

    def open_billing(self, initial=0, price=10):
        return call(self.base, "POST", "/billing/open",
                    {"initial_reading": initial, "price": price})

    def order(self, order_id, team, demand):
        return call(self.base, "POST", "/orders",
                    {"order_id": order_id, "workstation": "WS",
                     "demand": demand, "team_id": team})

    def close_order(self, order_id):
        return call(self.base, "POST", "/orders/%s/close" % order_id)

    def read(self, ts, value):
        return call(self.base, "POST", "/billing/readings",
                    {"time": ts, "value": value})

    def close_period(self, end):
        return call(self.base, "POST", "/billing/close", {"end": end})

    def period(self, seq):
        return call(self.base, "GET", "/billing/periods/%d" % seq)

    def restart(self):
        self.server.stop()
        self.server = RunningServer(self.state_file, now_fn=lambda: self.now[0])
        self.base = self.server.base

    # ---------- 开账规则 ----------

    def test_open_rules_and_reset_rejected(self):
        code, _ = call(self.base, "POST", "/orders",
                       {"order_id": "J1", "workstation": "WS", "demand": 5})
        self.assertEqual(code, 201)
        code, _ = self.open_billing()  # 仍有开工工单 → 不能开账
        self.assertEqual(code, 409)
        code, _ = self.close_order("J1")
        self.assertEqual(code, 200)

        code, r = self.open_billing(initial=100, price=10)
        self.assertEqual(code, 201)
        self.assertEqual(r["opened_at"], self.T0)
        self.assertEqual(r["readings"], [[self.T0, 100]])
        code, _ = self.open_billing()  # 重复开账
        self.assertEqual(code, 409)

        code, r = call(self.base, "POST", "/reset")  # 开账后拒绝重置
        self.assertEqual(code, 409)
        code, st = call(self.base, "GET", "/state")
        self.assertTrue(st["billing"]["open"])

        # 开账后开工申请须带班组编号
        code, _ = call(self.base, "POST", "/orders",
                       {"order_id": "J2", "workstation": "WS", "demand": 2})
        self.assertEqual(code, 400)
        code, r = self.order("J2", "A", 2)
        self.assertEqual(code, 201)
        self.assertEqual(r["order"]["team_id"], "A")
        self.assertEqual(r["order"]["opened_at"], self.T0)

    # ---------- 抄表规则 ----------

    def test_reading_rules(self):
        self.open_billing(initial=100, price=10)
        t0 = self.T0
        code, _ = self.read(t0 - 1, 0)          # 早于开账时刻
        self.assertEqual(code, 400)
        code, _ = self.read(t0 + 5, 0)          # 晚于服务现在
        self.assertEqual(code, 400)
        code, _ = self.read(t0, -1)             # 负读数
        self.assertEqual(code, 400)
        code, _ = self.read(t0, "x")            # 非整数
        self.assertEqual(code, 400)

        t1 = self.tick(60)
        code, r = self.read(t1, 110)
        self.assertEqual(code, 201)
        self.assertFalse(r["replaced"])
        t2 = self.tick(60)
        code, _ = self.read(t2, 105)            # 低于前一时刻 → 下降
        self.assertEqual(code, 409)
        code, r = self.read(t0, 101)            # 覆盖（改正）开账读数
        self.assertEqual(code, 201)
        self.assertTrue(r["replaced"])
        code, _ = self.read(t0, 120)            # 高于后一时刻 110 → 仍属下降序列
        self.assertEqual(code, 409)
        code, r = call(self.base, "GET", "/billing/readings")
        self.assertEqual(r["readings"], [[t0, 101], [t1, 110]])

    # ---------- 基本分摊：最大余数法 + 公用账户 ----------

    def test_allocation_largest_remainder_and_common_account(self):
        self.open_billing(initial=0, price=10)
        t0 = self.T0
        self.order("J1", "A", 1)
        self.order("J2", "B", 2)
        t1 = self.tick(60)
        self.close_order("J1")
        self.close_order("J2")
        self.read(t1, 1)                        # 第 1 段用 1 格 = 10 分
        t2 = self.tick(60)                      # 第 2 段没有任何作业
        self.read(t2, 2)                        # 又用 1 格 = 10 分 → 公用账户

        code, bill = self.close_period(t2)
        self.assertEqual(code, 201)
        self.assertEqual(bill["seq"], 1)
        self.assertEqual(bill["start"], t0)
        self.assertEqual(bill["end"], t2)
        # 10 分按 60:120 分：3.33/6.67 → 先取整 3/6，余 1 分给余数大的 B
        self.assertEqual(bill["team_shares"], {"A": 3, "B": 7})
        self.assertEqual(bill["common_share"], 10)   # 无作业段由教室公用账户承担
        self.assertEqual(bill["total_amount"], 20)
        self.assertEqual(bill["adjustments"], [])
        seg0, seg1 = bill["segments"]
        self.assertEqual(seg0["weights"], {"A": 60, "B": 120})
        self.assertEqual(seg0["shares"], {"A": 3, "B": 7})
        self.assertEqual(seg1["common_share"], 10)
        self.assertEqual(bill["readings_used"], [[t0, 0], [t1, 1], [t2, 2]])

    # ---------- 复用工单号 / 半开区间 / 在用工单计至期末 ----------

    def test_order_reuse_half_open_and_running_order(self):
        self.open_billing(initial=0, price=10)
        t0 = self.T0
        self.order("J1", "A", 1)                # A 的第一次作业 [t0, t0+30)
        self.tick(30)
        self.close_order("J1")
        self.order("J1", "B", 1)                # 复用工单号 = 另一次作业，一直开着
        t1 = self.tick(30)
        self.read(t1, 6)                        # 6 格 = 60 分
        code, bill = self.close_period(t1)
        self.assertEqual(code, 201)
        # 半开区间：A 占 [t0,t0+30) 权重 30；B 在用工单计至期末，权重 30
        self.assertEqual(bill["team_shares"], {"A": 30, "B": 30})
        self.assertEqual(bill["segments"][0]["weights"], {"A": 30, "B": 30})

    # ---------- 开账前的作业不参与分摊 ----------

    def test_jobs_before_open_billing_are_excluded(self):
        code, _ = call(self.base, "POST", "/orders",
                       {"order_id": "J0", "workstation": "WS", "demand": 5})
        self.assertEqual(code, 201)             # 开账前的作业（无班组）
        self.tick(60)
        self.close_order("J0")
        self.open_billing(initial=0, price=10)
        t1 = self.tick(60)
        self.read(t1, 6)                        # 期内 6 格 = 60 分，没有任何开账后作业
        code, bill = self.close_period(t1)
        self.assertEqual(code, 201)
        self.assertEqual(bill["team_shares"], {})
        self.assertEqual(bill["common_share"], 60)

    # ---------- 历史读数补录 → 两班组之间的费用转移 ----------

    def test_fee_transfer_after_late_reading(self):
        self.open_billing(initial=0, price=10)
        t0 = self.T0
        self.order("J-A", "A", 2)               # A: 2 风量 × 30 秒
        t_mid = self.tick(30)
        self.close_order("J-A")
        self.order("J-B", "B", 3)               # B: 3 风量 × 30 秒
        t1 = self.tick(30)
        self.close_order("J-B")
        self.read(t1, 10)                       # 共 10 格 = 100 分

        code, bill = self.close_period(t1)      # 第一期：一段权重 60:90
        self.assertEqual(code, 201)
        self.assertEqual(bill["team_shares"], {"A": 40, "B": 60})

        # 抄表员补录期内的中间读数：t_mid 时刻其实已用 5 格
        code, r = self.read(t_mid, 5)
        self.assertEqual(code, 201)

        # 查账：第一期最新应收变成 A50/B50（前半段 50 分全归 A，后半段全归 B），
        # 已列账仍 A40/B60 → A 待补扣 10，B 待退回 10
        code, view = self.period(1)
        self.assertEqual(code, 200)
        self.assertEqual(view["bill"]["team_shares"], {"A": 40, "B": 60})  # 原账单不变
        self.assertEqual(view["latest_due"]["teams"], {"A": 50, "B": 50})
        self.assertEqual(view["billed"]["teams"], {"A": 40, "B": 60})
        self.assertEqual(view["outstanding"]["teams"], {"A": 10, "B": -10})

        # 第二期：无作业，2 格 = 20 分由公用账户承担；同时结清第一期差额
        t2 = self.tick(60)
        self.read(t2, 12)
        code, bill2 = self.close_period(t2)
        self.assertEqual(code, 201)
        self.assertEqual(bill2["team_shares"], {})
        self.assertEqual(bill2["common_share"], 20)
        self.assertEqual(bill2["adjustments"], [
            {"period_seq": 1, "team": "A", "delta": 10},   # A 补扣
            {"period_seq": 1, "team": "B", "delta": -10},  # B 退回
        ])

        # 差额出账后：第一期累计已列账 = 最新应收，仍待补退归零
        code, view = self.period(1)
        self.assertEqual(view["billed"]["teams"], {"A": 50, "B": 50})
        self.assertEqual(view["outstanding"]["teams"], {"A": 0, "B": 0})
        self.assertEqual(view["outstanding"]["total"], 0)

    # ---------- 出过一次差额后再更正：下一期结清；共享边界两侧各自重新核定 ----------

    def test_second_correction_settles_in_next_period(self):
        self.open_billing(initial=0, price=10)
        t0 = self.T0
        self.order("J-A", "A", 2)
        t_mid = self.tick(30)
        self.close_order("J-A")
        self.order("J-B", "B", 3)
        t1 = self.tick(30)
        self.close_order("J-B")
        self.read(t1, 10)
        self.close_period(t1)                   # 期 1：A40 / B60
        self.read(t_mid, 5)                     # 补录中间读数
        t2 = self.tick(60)
        self.read(t2, 12)
        code, bill2 = self.close_period(t2)     # 期 2：公用 20；差额 A+10 / B-10
        self.assertEqual(bill2["common_share"], 20)
        self.assertEqual(bill2["adjustments"], [
            {"period_seq": 1, "team": "A", "delta": 10},
            {"period_seq": 1, "team": "B", "delta": -10},
        ])

        # 抄表员再更正共享边界读数（期 1 期末 = 期 2 期初）：10 → 11
        code, _ = self.read(t1, 11)
        self.assertEqual(code, 201)

        # 边界两侧各自重新核定：
        # 期 1 后半段变成 6 格 = 60 分全归 B → B 还应再补 10（A 已结平）
        code, v1 = self.period(1)
        self.assertEqual(v1["latest_due"]["teams"], {"A": 50, "B": 60})
        self.assertEqual(v1["billed"]["teams"], {"A": 50, "B": 50})
        self.assertEqual(v1["outstanding"]["teams"], {"A": 0, "B": 10})
        # 期 2 只剩 1 格 = 10 分 → 公用账户多列了 10，待退回
        code, v2 = self.period(2)
        self.assertEqual(v2["latest_due"]["common"], 10)
        self.assertEqual(v2["billed"]["common"], 20)
        self.assertEqual(v2["outstanding"]["common"], -10)

        # 第三期：读数没动（0 格），账单只承担结清
        t3 = self.tick(60)
        self.read(t3, 12)
        code, bill3 = self.close_period(t3)
        self.assertEqual(code, 201)
        self.assertEqual(bill3["total_amount"], 0)
        self.assertEqual(bill3["adjustments"], [
            {"period_seq": 1, "team": "B", "delta": 10},          # 向 B 再补扣
            {"period_seq": 2, "team": "SHARED", "delta": -10},    # 退回公用账户
        ])
        code, v1 = self.period(1)
        self.assertEqual(v1["outstanding"]["teams"], {"A": 0, "B": 0})
        code, v2 = self.period(2)
        self.assertEqual(v2["outstanding"]["common"], 0)

    # ---------- 关账幂等 + 重启续账 ----------

    def test_close_idempotent_and_restart_keeps_books(self):
        self.open_billing(initial=0, price=10)
        t0 = self.T0
        self.order("J1", "A", 1)
        t1 = self.tick(60)
        self.close_order("J1")
        self.read(t1, 6)
        code, bill = self.close_period(t1)
        self.assertEqual(code, 201)
        self.assertEqual(bill["team_shares"], {"A": 60})

        # 同一期末重试：取回已出具的账单
        code, again = self.close_period(t1)
        self.assertEqual(code, 200)
        self.assertTrue(again["duplicate"])
        self.assertEqual({k: v for k, v in again.items() if k != "duplicate"}, bill)

        # 即使之后补录了读数，重试仍取回原账单（差额只在下一期结清）
        self.read(t0 + 30, 3)
        code, again = self.close_period(t1)
        self.assertEqual(code, 200)
        self.assertEqual(again["team_shares"], {"A": 60})
        self.assertEqual(again["readings_used"], [[t0, 0], [t1, 6]])

        # 期末不晚于期初 / 期末无读数
        code, _ = self.close_period(t1 - 1)
        self.assertEqual(code, 409)
        t2 = self.tick(60)
        code, _ = self.close_period(t2)         # 尚未抄 t2 的表
        self.assertEqual(code, 409)

        # 重启后延续同一套账
        self.restart()
        code, overview = call(self.base, "GET", "/billing")
        self.assertEqual(code, 200)
        self.assertEqual([p["seq"] for p in overview["periods"]], [1])
        code, view = self.period(1)
        self.assertEqual(view["bill"]["team_shares"], {"A": 60})
        self.assertEqual(view["latest_due"]["teams"], {"A": 60})

        # 重启后继续抄表、关第二期
        self.read(t2, 8)
        code, bill2 = self.close_period(t2)
        self.assertEqual(code, 201)
        self.assertEqual(bill2["seq"], 2)
        self.assertEqual(bill2["start"], t1)
        self.assertEqual(bill2["common_share"], 20)  # 期内无作业

    # ---------- 并发：关账 / 抄表 / 开关工单交错，账单对应完整状态 ----------

    def test_concurrent_close_and_readings_are_serialized(self):
        self.open_billing(initial=0, price=10)
        t0 = self.T0
        self.tick(100)
        self.read(t0 + 100, 5)                  # 期末读数先就位：5 格 = 50 分
        barrier = threading.Barrier(7)
        closes, results = [], []
        lock = threading.Lock()

        def do_close():
            barrier.wait()
            code, bill = self.close_period(t0 + 100)
            with lock:
                closes.append((code, bill))

        def do_read(i):
            barrier.wait()
            code, r = self.read(t0 + 20 * i, i)  # 补录中间读数（1..4 格，单调）
            with lock:
                results.append(code)

        threads = ([threading.Thread(target=do_close) for _ in range(3)] +
                   [threading.Thread(target=do_read, args=(i,)) for i in range(1, 5)])
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(sorted(results), [201, 201, 201, 201])
        # 三次关账只有第一次真正出账，其余取回同一份账单
        self.assertEqual(sorted(c for c, _ in closes), [200, 200, 201])
        for _, bill in closes:
            self.assertEqual(bill["seq"], 1)
            self.assertEqual(bill["total_amount"], 50)   # 无作业，全归公用账户
            self.assertEqual(bill["common_share"], 50)
        code, overview = call(self.base, "GET", "/billing")
        self.assertEqual(len(overview["periods"]), 1)

    # ---------- 旧状态文件（无结算字段）继续可用 ----------

    def test_legacy_state_file_still_loads(self):
        self.server.stop()
        legacy = {"network": flip_network(), "positions": {"D1": 0},
                  "orders": {}, "session": None, "archive": [], "session_seq": 0}
        with open(self.state_file, "w", encoding="utf-8") as f:
            json.dump(legacy, f)
        self.server = RunningServer(self.state_file, now_fn=lambda: self.now[0])
        self.base = self.server.base
        code, st = call(self.base, "GET", "/state")
        self.assertEqual(code, 200)
        self.assertIsNone(st["billing"])
        code, _ = self.open_billing(initial=0, price=10)
        self.assertEqual(code, 201)
        # 旧文件里的换位/工单功能照常
        code, r = call(self.base, "POST", "/sessions", {"target": {"D1": 1}})
        self.assertEqual(code, 201)


if __name__ == "__main__":
    unittest.main(verbosity=2)
