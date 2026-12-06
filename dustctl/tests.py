#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""可运行测试：python3 tests.py   （或 python3 -m unittest tests -v）

覆盖：
- 场景一：两端都可供风的换位仍遭拒（no_path）；
- 场景二：回包延迟期间接纳一笔可保障的开工申请；
- 指令领取/回报的幂等与冲突、未拨动中止、终止与重新申请；
- 工单准入与释放、登记校验、并发串行化、重启续跑、临时拨动规划；
- 电费结算：开账/抄表校验、最大余数分摊、公用账户、历史读数补录后的
  班组间费用转移、二次更正在下一期结清、关账幂等、重启续账、旧状态文件兼容；
- 故障处置：降容登记终止换位、按两种可能位置留用/暂停工单、报验复工、
  容量变更重选、预约到期与关单触发重选、请求号幂等、解除校验、
  暂停时段不计入电费权重、重启后继续同一次处置。
"""

import json
import os
import tempfile
import threading
import unittest

import core
from client import RunningServer, call
from samples import (chain_network, derate_network, flip_network,
                     split_network, twin_network, xor_network)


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


class ReservationTest(unittest.TestCase):
    """预约、到场、改派、未来预约与结算：独立服务 + 可推进假时钟。"""

    T0 = 2_000_000

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_file = os.path.join(self.tmp.name, "state.json")
        self.now = [self.T0]
        self.server = RunningServer(self.state_file, now_fn=lambda: self.now[0])
        self.base = self.server.base
        call(self.base, "POST", "/reset")

    def tearDown(self):
        self.server.stop()
        self.tmp.cleanup()

    def tick(self, seconds):
        self.now[0] += seconds
        return self.now[0]

    def reserve(self, rid, demand, workstations, start, end, team="A"):
        return call(self.base, "POST", "/reservations",
                    {"reservation_id": rid, "team_id": team, "demand": demand,
                     "workstations": workstations, "start": start, "end": end})

    def checkin(self, rid, request_id, workstation, order_id):
        return call(self.base, "POST", "/reservations/%s/checkin" % rid,
                    {"request_id": request_id, "workstation": workstation,
                     "order_id": order_id})

    def restart(self):
        self.server.stop()
        self.server = RunningServer(self.state_file, now_fn=lambda: self.now[0])
        self.base = self.server.base

    # ---------- 受理校验 ----------

    def test_reservation_validation(self):
        call(self.base, "POST", "/network", split_network())
        t = self.T0
        bad = [
            {"reservation_id": "R1", "team_id": "A", "demand": 0,
             "workstations": ["WS1"], "start": t, "end": t + 10},
            {"reservation_id": "R1", "team_id": "", "demand": 5,
             "workstations": ["WS1"], "start": t, "end": t + 10},
            {"reservation_id": "R1", "team_id": "A", "demand": 5,
             "workstations": [], "start": t, "end": t + 10},
            {"reservation_id": "R1", "team_id": "A", "demand": 5,
             "workstations": ["WS1", "WS2", "WS1"], "start": t, "end": t + 10},
            {"reservation_id": "R1", "team_id": "A", "demand": 5,
             "workstations": ["WS1", "WS1"], "start": t, "end": t + 10},
            {"reservation_id": "R1", "team_id": "A", "demand": 5,
             "workstations": ["NOPE"], "start": t, "end": t + 10},
            {"reservation_id": "R1", "team_id": "A", "demand": 5,
             "workstations": ["WS1"], "start": t - 1, "end": t + 10},
            {"reservation_id": "R1", "team_id": "A", "demand": 5,
             "workstations": ["WS1"], "start": t, "end": t},
            {"reservation_id": "R1", "team_id": "A", "demand": 5,
             "workstations": ["WS1"], "start": t, "end": t - 5},
        ]
        for body in bad:
            code, _ = call(self.base, "POST", "/reservations", body)
            self.assertEqual(code, 400, body)
        code, _ = self.reserve("R1", 5, ["WS1"], t, t + 10)
        self.assertEqual(code, 201)

    def test_reservation_idempotent_replay_and_conflict(self):
        call(self.base, "POST", "/network", split_network())
        t = self.T0
        code, first = self.reserve("R1", 4, ["WS2", "WS1"], t, t + 30)
        self.assertEqual(code, 201)
        # 工位列表顺序不算内容变化
        code, again = self.reserve("R1", 4, ["WS1", "WS2"], t, t + 30)
        self.assertEqual(code, 201)
        self.assertTrue(again["duplicate"])
        self.assertEqual(again["reservation_id"], "R1")
        # 异内容报冲突
        code, _ = self.reserve("R1", 5, ["WS1", "WS2"], t, t + 30)
        self.assertEqual(code, 409)

    # ---------- 共同保障：共用工位、时段互不占用 ----------

    def test_shared_supply_and_time_separation(self):
        call(self.base, "POST", "/network", twin_network())  # 两工位共用 10 风量
        t = self.T0
        code, _ = self.reserve("R1", 6, ["WS1"], t, t + 30)
        self.assertEqual(code, 201)
        # 同一时段共用工位：6 + 4 = 10 可行
        code, r = self.reserve("R2", 4, ["WS1"], t, t + 30)
        self.assertEqual(code, 201)
        self.assertIn("R2", r["chosen_assignment"])
        # 再加 1 就超载 → 拒绝
        code, _ = self.reserve("R3", 1, ["WS1"], t, t + 30)
        self.assertEqual(code, 409)
        # 相邻时段不互占：R3 从 R1/R2 结束处开始
        code, _ = self.reserve("R3", 10, ["WS1"], t + 30, t + 60)
        self.assertEqual(code, 201)
        # 两笔不同预约同一时段共用工位时，合计不得超过管网能力
        code, _ = self.reserve("R4", 3, ["WS2"], t + 30, t + 60)
        self.assertEqual(code, 409)   # 10 + 3 > 10

    # ---------- 改派腾出名额 ----------

    def test_reassignment_frees_the_other_workstation(self):
        call(self.base, "POST", "/network", split_network())  # 两台独立集尘机
        t = self.T0
        # 预留两工位（都可用）：预约改派到 WS1 后腾出 WS2 给临时工单
        code, _ = self.reserve("R1", 10, ["WS1", "WS2"], t, t + 30)
        self.assertEqual(code, 201)
        code, _ = call(self.base, "POST", "/orders",
                       {"order_id": "T1", "workstation": "WS2", "demand": 10,
                        "team_id": "B"})
        self.assertEqual(code, 201)
        # 两台集尘机各已满
        code, _ = call(self.base, "POST", "/orders",
                       {"order_id": "T2", "workstation": "WS1", "demand": 1,
                        "team_id": "B"})
        self.assertEqual(code, 409)
        call(self.base, "POST", "/orders/T1/close")
        # 有有效预约时拒绝重登管网
        code, _ = call(self.base, "POST", "/network", split_network())
        self.assertEqual(code, 409)
        # 取消预约（已在用工单已关停）后释放承诺，才可重登
        code, _ = call(self.base, "POST", "/reservations/R1/cancel")
        self.assertEqual(code, 200)
        code, _ = call(self.base, "POST", "/network", split_network())
        self.assertEqual(code, 201)
        # 对照：预约只留 WS1（不再有改派余地），WS1 的临时工单仍被拒
        code, _ = self.reserve("R2", 10, ["WS1"], t, t + 30)
        self.assertEqual(code, 201)
        code, _ = call(self.base, "POST", "/orders",
                       {"order_id": "T3", "workstation": "WS1", "demand": 1,
                        "team_id": "B"})
        self.assertEqual(code, 409)
        code, _ = call(self.base, "POST", "/orders",
                       {"order_id": "T4", "workstation": "WS2", "demand": 10,
                        "team_id": "B"})
        self.assertEqual(code, 201)

    # ---------- 未来预约让现场操作被拒 ----------

    def test_future_reservation_blocks_indefinite_order(self):
        call(self.base, "POST", "/network", split_network())
        t = self.T0
        # 未来时段的预约（尚未开始）
        code, _ = self.reserve("RF", 10, ["WS1"], t + 100, t + 200)
        self.assertEqual(code, 201)
        # 没有预定结束时间的临时工单覆盖所有未来时段 → 与未来预约冲突
        code, r = call(self.base, "POST", "/orders",
                       {"order_id": "T1", "workstation": "WS1", "demand": 5,
                        "team_id": "B"})
        self.assertEqual(code, 409)
        self.assertIn("预约", r["error"])
        # 另一台独立集尘机上的工单不受影响
        code, _ = call(self.base, "POST", "/orders",
                       {"order_id": "T2", "workstation": "WS2", "demand": 10,
                        "team_id": "B"})
        self.assertEqual(code, 201)
        call(self.base, "POST", "/orders/T2/close")
        # 取消未来预约后即可开工
        code, _ = call(self.base, "POST", "/reservations/RF/cancel")
        self.assertEqual(code, 200)
        code, _ = call(self.base, "POST", "/orders",
                       {"order_id": "T3", "workstation": "WS1", "demand": 5,
                        "team_id": "B"})
        self.assertEqual(code, 201)

    # ---------- 到场、锁定工位、再次开工 ----------

    def test_checkin_locks_workstation_and_allows_reopen(self):
        call(self.base, "POST", "/network", split_network())
        t = self.T0
        code, _ = self.reserve("R1", 6, ["WS1", "WS2"], t + 10, t + 60)
        self.assertEqual(code, 201)
        # 尚未开始 → 不能到场
        code, _ = self.checkin("R1", "C0", "WS1", "O0")
        self.assertEqual(code, 409)
        self.tick(10)
        # 不在允许工位 → 拒绝
        code, _ = self.checkin("R1", "C1", "WS3", "O1")
        self.assertEqual(code, 409)
        # 正常到场开工
        code, r = self.checkin("R1", "C2", "WS1", "O2")
        self.assertEqual(code, 201)
        self.assertEqual(r["order"]["reservation_id"], "R1")
        self.assertEqual(r["order"]["demand"], 6)
        self.assertEqual(r["order"]["opened_at"], t + 10)
        _, st = call(self.base, "GET", "/reservations/R1")
        self.assertEqual(st["status"], "checked_in")
        self.assertEqual(st["locked_workstation"], "WS1")
        self.assertEqual(st["active_order"]["order_id"], "O2")
        # 同一预约同一时间最多一笔在用工单
        code, _ = self.checkin("R1", "C3", "WS1", "O3")
        self.assertEqual(code, 409)
        # 首次到场后锁定实际工位：换到 WS2 开新单被拒；WS1 可再次开工
        call(self.base, "POST", "/orders/O2/close")
        code, _ = self.checkin("R1", "C4", "WS2", "O4")
        self.assertEqual(code, 409)
        code, r = self.checkin("R1", "C5", "WS1", "O5")
        self.assertEqual(code, 201)
        self.assertEqual(r["reservation"]["locked_workstation"], "WS1")
        # 到场请求幂等：同号同内容取回首结果，异内容冲突
        code, r2 = self.checkin("R1", "C5", "WS1", "O5")
        self.assertEqual(code, 201)
        self.assertTrue(r2["duplicate"])
        code, _ = self.checkin("R1", "C5", "WS1", "O6")
        self.assertEqual(code, 409)

    def test_checkin_rejected_if_other_commitments_break(self):
        call(self.base, "POST", "/network", split_network())
        t = self.T0
        # R1 两工位都可用；R2 只能用 WS1
        code, _ = self.reserve("R1", 6, ["WS1", "WS2"], t, t + 60)
        self.assertEqual(code, 201)
        code, _ = self.reserve("R2", 6, ["WS1"], t, t + 60, team="B")
        self.assertEqual(code, 201)   # R1 改派到 WS2 后可行
        # R1 一旦到场锁到 WS1 就冲突 → 拒绝
        code, r = self.checkin("R1", "C1", "WS1", "O1")
        self.assertEqual(code, 409)
        self.assertIn("无法同时满足", r["error"])
        # 锁到 WS2 则可行
        code, r = self.checkin("R1", "C3", "WS2", "O3")
        self.assertEqual(code, 201)
        self.assertEqual(r["chosen_assignment"], {"R1": "WS2", "R2": "WS1"})

    # ---------- 上限：最多十笔 ----------

    def test_at_most_ten_outstanding_reservations(self):
        call(self.base, "POST", "/network", twin_network())  # 共用 10 风量
        t = self.T0
        # 每笔 1 风量、相邻时段互不占用：十笔恰好可行
        for i in range(10):
            code, _ = self.reserve("R%d" % i, 1, ["WS1"],
                                  t + 10 * i, t + 10 * i + 10)
            self.assertEqual(code, 201, i)
        # 第十一笔被上限拒绝（哪怕时段不冲突）
        code, r = self.reserve("R10", 1, ["WS1"], t + 200, t + 210)
        self.assertEqual(code, 409)
        self.assertIn("上限", r["error"])
        # 取消一笔后名额腾出
        code, _ = call(self.base, "POST", "/reservations/R0/cancel")
        self.assertEqual(code, 200)
        code, _ = self.reserve("R10", 1, ["WS1"], t + 200, t + 210)
        self.assertEqual(code, 201)
        # 已到期末的预约自动结束、不再占名额
        self.tick(55)   # 现在 = t+55：R1..R4 已到期末，R5 仍在区间内
        code, _ = self.reserve("R11", 1, ["WS1"], t + 300, t + 310)
        self.assertEqual(code, 201)
        rv = call(self.base, "GET", "/reservations")[1]["reservations"]
        self.assertEqual([r["reservation_id"] for r in rv
                          if r["status"] in ("reserved", "checked_in")],
                         ["R10", "R11", "R5", "R6", "R7", "R8", "R9"])

    # ---------- 到期自动结束、计费口径 ----------

    def test_expiry_auto_close_and_billing_window(self):
        call(self.base, "POST", "/network", split_network())
        code, _ = call(self.base, "POST", "/billing/open",
                       {"initial_reading": 0, "price": 10})
        self.assertEqual(code, 201)
        t = self.T0
        # 预约 [t+10, t+40)；未到场的保留时间不计费，只计实际开工到期末
        code, _ = self.reserve("R1", 2, ["WS1"], t + 10, t + 40)
        self.assertEqual(code, 201)
        self.tick(10)
        code, _ = self.checkin("R1", "C1", "WS1", "O1")
        self.assertEqual(code, 201)
        self.assertEqual(call(self.base, "GET", "/state")[1]["orders"][0]["opened_at"],
                         t + 10)
        # 现场不主动关停；时间越过期末后读表并关账
        self.tick(50)                       # 现在 = t+60，已过期末 t+40
        code, _ = call(self.base, "POST", "/billing/readings",
                       {"time": t + 60, "value": 3})
        self.assertEqual(code, 201)
        code, bill = call(self.base, "POST", "/billing/close", {"end": t + 60})
        self.assertEqual(code, 201)
        # 只计 [t+10, t+40) 的 30 秒：2 风量 × 30 秒为唯一权重
        self.assertEqual(bill["team_shares"], {"A": 30})
        self.assertEqual(bill["common_share"], 0)
        # 预约已自动结束，在用工单也已按期末关停
        rv = call(self.base, "GET", "/reservations/R1")[1]
        self.assertEqual(rv["status"], "completed")
        self.assertIsNone(rv["active_order"])
        self.assertEqual(call(self.base, "GET", "/state")[1]["orders"], [])
        # 迟到的关停请求取回同一笔（实际关停时刻仍是预约期末）
        code, r = call(self.base, "POST", "/orders/O1/close")
        self.assertEqual(code, 200)
        self.assertTrue(r.get("duplicate"))
        self.assertEqual(r["released"]["closed_at"], t + 40)

    def test_cancel_requires_no_active_order(self):
        call(self.base, "POST", "/network", split_network())
        t = self.T0
        code, _ = self.reserve("R1", 5, ["WS1"], t, t + 60)
        self.assertEqual(code, 201)
        code, _ = self.checkin("R1", "C1", "WS1", "O1")
        self.assertEqual(code, 201)
        # 有在用工单时不能取消
        code, _ = call(self.base, "POST", "/reservations/R1/cancel")
        self.assertEqual(code, 409)
        # 关停后可取消，余下承诺释放
        call(self.base, "POST", "/orders/O1/close")
        code, _ = call(self.base, "POST", "/reservations/R1/cancel")
        self.assertEqual(code, 200)
        code, _ = call(self.base, "POST", "/reservations/R1/checkin",
                       {"request_id": "C2", "workstation": "WS1", "order_id": "O2"})
        self.assertEqual(code, 409)   # 已取消
        # 取消可重试（幂等）
        code, r = call(self.base, "POST", "/reservations/R1/cancel")
        self.assertEqual(code, 200)
        self.assertTrue(r.get("duplicate"))

    # ---------- 重启后续跑、重置保护 ----------

    def test_restart_keeps_reservations_and_receipts(self):
        with tempfile.TemporaryDirectory() as d:
            sf = os.path.join(d, "state.json")
            now = [self.T0]
            s1 = RunningServer(sf, now_fn=lambda: now[0])
            try:
                call(s1.base, "POST", "/network", split_network())
                code, _ = call(s1.base, "POST", "/reservations",
                               {"reservation_id": "R1", "team_id": "A",
                                "demand": 6, "workstations": ["WS1", "WS2"],
                                "start": now[0], "end": now[0] + 60})
                self.assertEqual(code, 201)
                code, first = call(s1.base, "POST", "/reservations/R1/checkin",
                                   {"request_id": "C1", "workstation": "WS1",
                                    "order_id": "O1"})
                self.assertEqual(code, 201)
            finally:
                s1.stop()
            # 重启：同一批承诺继续兑现
            s2 = RunningServer(sf, now_fn=lambda: now[0])
            try:
                code, st = call(s2.base, "GET", "/state")
                self.assertEqual(code, 200)
                r = st["reservations"][0]
                self.assertEqual(r["status"], "checked_in")
                self.assertEqual(r["locked_workstation"], "WS1")
                self.assertEqual(r["active_order"]["order_id"], "O1")
                # 同号同内容到场重送取回首次结果
                code, again = call(s2.base, "POST", "/reservations/R1/checkin",
                                   {"request_id": "C1", "workstation": "WS1",
                                    "order_id": "O1"})
                self.assertEqual(code, 201)
                self.assertTrue(again["duplicate"])
                # 预约仍在：重置被拒绝
                code, _ = call(s2.base, "POST", "/reset")
                self.assertEqual(code, 409)
                # 重登管网同样被拒绝
                code, _ = call(s2.base, "POST", "/network", split_network())
                self.assertEqual(code, 409)
            finally:
                s2.stop()

    # ---------- 换位：同一分配贯穿步序、含已领未回的两侧 ----------

    def _phase_network(self):
        """D1=0 时 WS1 只能走 VAC1、WS2 只能走 VAC2；D1=1 时两台都要经过 VAC1。

        于是预约在 D1=0 下必须分开占两台（各 10），在 D1=1 下总需求只能是 10。
        """
        return {
            "dampers": {"D1": {"position": 0}},
            "workstations": {"WS1": "W1", "WS2": "W2"},
            "collectors": {"VAC1": {"node": "C1", "capacity": 10},
                           "VAC2": {"node": "C2", "capacity": 10}},
            "segments": [
                {"id": "s1", "from": "W1", "to": "C1", "capacity": 10,
                 "gate": {"damper": "D1", "position": 0}},
                {"id": "s2", "from": "W2", "to": "C2", "capacity": 10,
                 "gate": {"damper": "D1", "position": 0}},
                {"id": "s3", "from": "W1", "to": "C1", "capacity": 10,
                 "gate": {"damper": "D1", "position": 1}},
                {"id": "s4", "from": "W2", "to": "C1", "capacity": 10,
                 "gate": {"damper": "D1", "position": 1}},
            ],
        }

    def test_reposition_requires_shared_assignment_across_steps(self):
        call(self.base, "POST", "/network", self._phase_network())
        t = self.T0
        code, _ = self.reserve("R1", 10, ["WS1"], t, t + 60)
        self.assertEqual(code, 201)
        code, _ = self.reserve("R2", 10, ["WS2"], t, t + 60, team="B")
        self.assertEqual(code, 201)   # D1=0 下各走一台，恰好可行
        # D1=1 时两台都汇到 VAC1，20 > 10：目标不可行
        code, r = call(self.base, "POST", "/sessions", {"target": {"D1": 1}})
        self.assertEqual(code, 409)
        self.assertEqual(r.get("reason"), "target_infeasible")
        # 目标 D1=0（原地）不需要步序
        code, sess = call(self.base, "POST", "/sessions", {"target": {"D1": 0}})
        self.assertEqual(code, 201)
        self.assertEqual(sess["status"], "completed")

    def test_reposition_shared_assignment_and_pending_side(self):
        call(self.base, "POST", "/network", self._phase_network())
        t = self.T0
        # 一笔 10 风量的预约留在 WS2；WS1 空着 → 两种位置下都可行
        code, _ = self.reserve("R1", 9, ["WS2"], t, t + 60)
        self.assertEqual(code, 201)
        # 领取指令后不回报：已拨（D1=1）与未拨（D1=0）两侧都要保障
        code, sess = call(self.base, "POST", "/sessions", {"target": {"D1": 1}})
        self.assertEqual(code, 201)
        self.assertEqual(sess["shared_assignment"], {"R1": "WS2"})
        code, r = call(self.base, "POST", "/sessions/current/fetch")
        self.assertEqual(code, 200)
        instr = r["instruction"]
        # 回包延迟期间，临时工单 WS1=1 仍可行（两侧都满足：9 与 1 分走/合流均为 10）
        code, _ = call(self.base, "POST", "/orders",
                       {"order_id": "T1", "workstation": "WS1", "demand": 1,
                        "team_id": "B"})
        self.assertEqual(code, 201)
        # T2=2：D1=1 时合流 9+2 > 10 → 未来可能经过的位置保障不了 → 拒绝
        code, r = call(self.base, "POST", "/orders",
                       {"order_id": "T2", "workstation": "WS1", "demand": 2,
                        "team_id": "B"})
        self.assertEqual(code, 409)
        # 临时工单 WS2 与 R1 同工位冲突（两侧都不行）
        code, _ = call(self.base, "POST", "/orders",
                       {"order_id": "T3", "workstation": "WS2", "demand": 1,
                        "team_id": "B"})
        self.assertEqual(code, 409)
        code, r = call(self.base, "POST", "/sessions/current/reports",
                       {"instruction_id": instr["id"], "result": "flipped"})
        self.assertEqual(code, 200)

    # ---------- 并发：同时到达的预约得到某个完整先后顺序 ----------

    def test_concurrent_reservations_serialized(self):
        call(self.base, "POST", "/network", twin_network())  # 共用 10 风量
        t = self.T0
        barrier = threading.Barrier(5)
        results, lock = [], threading.Lock()

        def worker(i):
            barrier.wait()
            code, _ = self.reserve("K%d" % i, 3, ["WS1"], t, t + 30)
            with lock:
                results.append(code)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(5)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        self.assertEqual(sorted(results), [201, 201, 201, 409, 409])
        rv = call(self.base, "GET", "/reservations")[1]["reservations"]
        self.assertEqual(len(rv), 3)

    def test_reposition_requires_one_assignment_through_whole_sequence(self):
        """每一步各自都有分配，但没有一份分配能贯穿整条步序 → 拒绝。"""
        # D1=0 时只有 WS1 的支路连通（20 风量）；D1=1 时只有 WS2 的支路连通。
        call(self.base, "POST", "/network", {
            "dampers": {"D1": {"position": 0}},
            "workstations": {"WS1": "W1", "WS2": "W2"},
            "collectors": {"VAC": {"node": "C", "capacity": 20}},
            "segments": [
                {"id": "s1", "from": "W1", "to": "C", "capacity": 20,
                 "gate": {"damper": "D1", "position": 0}},
                {"id": "s2", "from": "W2", "to": "C", "capacity": 20,
                 "gate": {"damper": "D1", "position": 1}},
            ],
        })
        t = self.T0
        # 两笔预约都可在任一工位兑现，各 10 风量。
        code, _ = self.reserve("R1", 10, ["WS1", "WS2"], t, t + 60)
        self.assertEqual(code, 201)
        code, _ = self.reserve("R2", 10, ["WS1", "WS2"], t, t + 60, team="B")
        self.assertEqual(code, 201)
        # 两个端点各自都有可行的工位分配（两笔都放到当时连通的那个工位）
        for pos in ({"D1": 0}, {"D1": 1}):
            code, r = call(self.base, "POST", "/feasibility", {"positions": pos})
            self.assertTrue(r["feasible"], pos)
        # 但没有一份分配能从 D1=0 贯穿到 D1=1：起点只能都在 WS1，终点只能都在 WS2
        code, r = call(self.base, "POST", "/sessions", {"target": {"D1": 1}})
        self.assertEqual(code, 409)
        self.assertEqual(r.get("reason"), "no_shared_assignment")


class FaultTest(unittest.TestCase):
    """故障处置：降容登记、留用/暂停/复工、报验、解除与计费权重。

    每个用例一套独立服务 + 可推进的假时钟（整数秒）。
    """

    T0 = 3_000_000

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_file = os.path.join(self.tmp.name, "state.json")
        self.now = [self.T0]
        self.server = RunningServer(self.state_file, now_fn=lambda: self.now[0])
        self.base = self.server.base
        code, _ = call(self.base, "POST", "/network", derate_network())
        self.assertEqual(code, 201)

    def tearDown(self):
        self.server.stop()
        self.tmp.cleanup()

    # ---------- 辅助 ----------

    def tick(self, seconds):
        self.now[0] += seconds
        return self.now[0]

    def restart(self):
        self.server.stop()
        self.server = RunningServer(self.state_file, now_fn=lambda: self.now[0])
        self.base = self.server.base

    def order(self, order_id, team, demand, ws):
        return call(self.base, "POST", "/orders",
                    {"order_id": order_id, "workstation": ws,
                     "demand": demand, "team_id": team})

    def register_fault(self, fid, caps, req):
        return call(self.base, "POST", "/faults",
                    {"fault_id": fid, "capacities": caps, "request_id": req})

    def update_caps(self, fid, caps, req):
        return call(self.base, "POST", "/faults/current/capacities",
                    {"fault_id": fid, "capacities": caps, "request_id": req})

    def verify(self, fid, positions, req):
        return call(self.base, "POST", "/faults/current/verify",
                    {"fault_id": fid, "positions": positions, "request_id": req})

    def resolve(self, fid, req):
        return call(self.base, "POST", "/faults/current/resolve",
                    {"fault_id": fid, "request_id": req})

    def fault(self):
        return call(self.base, "GET", "/faults/current")

    # ---------- 主场景：指令未决时有继续有暂停，报验后复工，核对账单权重 ----------

    def test_pending_instruction_selects_then_verify_resumes_and_billing(self):
        t0 = self.T0
        code, _ = call(self.base, "POST", "/billing/open",
                       {"initial_reading": 0, "price": 10})
        self.assertEqual(code, 201)
        code, _ = self.order("J1", "A", 6, "WS1")     # J1 先开工
        self.assertEqual(code, 201)
        self.tick(10)
        code, _ = self.order("J2", "B", 4, "WS2")     # J2 后开工
        self.assertEqual(code, 201)

        # 换位 D1→1，现场领取指令但回执未归
        code, sess = call(self.base, "POST", "/sessions",
                          {"target": {"D1": 1, "D2": 0}})
        self.assertEqual(code, 201)
        code, r = call(self.base, "POST", "/sessions/current/fetch")
        self.assertEqual(code, 200)
        instr = r["instruction"]

        # VAC1 降容到 6：登记故障。换位被终止；J1 继续、J2 暂停。
        self.tick(10)                                  # t0+20
        code, r = self.register_fault("F1", {"VAC1": 6, "VAC2": 10}, "Q1")
        self.assertEqual(code, 201)
        self.assertTrue(r["needs_verification"])
        self.assertEqual(r["terminated_session"], sess["id"])
        self.assertEqual(r["positions_pending"],
                         [{"D1": 0, "D2": 0}, {"D1": 1, "D2": 0}])
        self.assertIsNone(r["confirmed_position"])
        self.assertEqual(r["capacities"], {"VAC1": 6, "VAC2": 10})
        self.assertEqual(r["rated_capacities"], {"VAC1": 10, "VAC2": 10})
        self.assertEqual([o["order_id"] for o in r["continuing_orders"]], ["J1"])
        self.assertEqual([o["order_id"] for o in r["suspended_orders"]], ["J2"])
        self.assertEqual(r["suspended_orders"][0]["suspended_at"], t0 + 20)

        # 禁止再领取原计划的指令；旧未决指令的回报不得替代报验
        code, _ = call(self.base, "POST", "/sessions/current/fetch")
        self.assertEqual(code, 409)
        code, _ = call(self.base, "POST", "/sessions/current/reports",
                       {"instruction_id": instr["id"], "result": "flipped"})
        self.assertEqual(code, 409)
        code, f = self.fault()
        self.assertEqual(code, 200)
        self.assertTrue(f["needs_verification"])       # 处置状态未被改变

        # 处置期间暂停受理：临时开工 / 新预约 / 到场 / 新换位 / 重置 / 重登管网
        code, _ = self.order("J3", "C", 1, "WS1")
        self.assertEqual(code, 409)
        code, _ = call(self.base, "POST", "/reservations",
                       {"reservation_id": "RX", "team_id": "C", "demand": 1,
                        "workstations": ["WS1"], "start": t0, "end": t0 + 100})
        self.assertEqual(code, 409)
        code, _ = call(self.base, "POST", "/sessions",
                       {"target": {"D1": 0, "D2": 0}})
        self.assertEqual(code, 409)
        code, _ = call(self.base, "POST", "/reset")
        self.assertEqual(code, 409)
        code, _ = call(self.base, "POST", "/network", derate_network())
        self.assertEqual(code, 409)

        # 报验只能确认两种位置之一：{D1:0,D2:1} 不在其中
        code, r = self.verify("F1", {"D1": 0, "D2": 1}, "Q9")
        self.assertEqual(code, 409)
        self.assertEqual(len(r["positions_pending"]), 2)

        # 报验：实际未拨动，仍是 D1=0 → J2 回到 VAC2，立即复工
        self.tick(30)                                  # t0+50
        code, r = self.verify("F1", {"D1": 0, "D2": 0}, "Q2")
        self.assertEqual(code, 200)
        self.assertEqual(r["confirmed_position"], {"D1": 0, "D2": 0})
        self.assertFalse(r["needs_verification"])
        self.assertEqual(sorted(o["order_id"] for o in r["continuing_orders"]),
                         ["J1", "J2"])
        self.assertEqual(r["suspended_orders"], [])
        j2 = [o for o in r["continuing_orders"] if o["order_id"] == "J2"][0]
        self.assertEqual(j2["pauses"], [[t0 + 20, t0 + 50]])  # 暂停 30 秒
        self.assertEqual(j2["team_id"], "B")           # 原班组、工位、编号复工
        self.assertEqual(j2["workstation"], "WS2")

        # 恢复全部额定容量后解除故障
        code, r = self.update_caps("F1", {"VAC1": 10, "VAC2": 10}, "Q3")
        self.assertEqual(code, 200)
        self.tick(10)                                  # t0+60
        code, r = self.resolve("F1", "Q4")
        self.assertEqual(code, 200)
        self.assertTrue(r["resolved"])
        self.assertEqual(r["confirmed_position"], {"D1": 0, "D2": 0})
        code, _ = self.fault()
        self.assertEqual(code, 404)                    # 故障已解除
        code, fv = call(self.base, "GET", "/faults")
        self.assertEqual([g["fault_id"] for g in fv["archive"]], ["F1"])

        # 恢复正常受理：新换位可申请；旧登记请求重送只取回首次结果
        code, _ = call(self.base, "POST", "/sessions",
                       {"target": {"D1": 1, "D2": 0}})
        self.assertEqual(code, 201)
        call(self.base, "POST", "/sessions/current/terminate")
        code, r = self.register_fault("F1", {"VAC1": 6, "VAC2": 10}, "Q1")
        self.assertEqual(code, 201)
        self.assertTrue(r["duplicate"])                # 首次结果（容量仍是 6/10）
        self.assertEqual(r["capacities"], {"VAC1": 6, "VAC2": 10})
        code, _ = self.fault()
        self.assertEqual(code, 404)                    # 并没有重新登记故障

        # 关单、抄表、关账：J2 暂停的 30 秒不计入权重
        call(self.base, "POST", "/orders/J1/close")
        call(self.base, "POST", "/orders/J2/close")
        code, _ = call(self.base, "POST", "/billing/readings",
                       {"time": t0 + 60, "value": 12})
        self.assertEqual(code, 201)
        code, bill = call(self.base, "POST", "/billing/close", {"end": t0 + 60})
        self.assertEqual(code, 201)
        # J1: 6 风量 × 60 秒 = 360；J2: 4 风量 × (10 + 10) 秒 = 80（暂停 30 秒除外）
        self.assertEqual(bill["segments"][0]["weights"], {"A": 360, "B": 80})
        self.assertEqual(bill["team_shares"], {"A": 98, "B": 22})
        self.assertEqual(bill["total_amount"], 120)

    # ---------- 登记校验 ----------

    def test_fault_registration_validation(self):
        # 未登记管网时
        call(self.base, "POST", "/reset")
        code, _ = self.register_fault("F0", {"VAC1": 1}, "Q0")
        self.assertEqual(code, 409)
        call(self.base, "POST", "/network", derate_network())

        code, _ = self.register_fault("F1", {"VAC1": 6}, "Q1")        # 缺 VAC2
        self.assertEqual(code, 400)
        code, _ = self.register_fault(
            "F1", {"VAC1": 6, "VAC2": 10, "VAC9": 1}, "Q1")           # 多出台
        self.assertEqual(code, 400)
        code, _ = self.register_fault("F1", {"VAC1": 11, "VAC2": 10}, "Q1")
        self.assertEqual(code, 400)                                   # 超额定
        code, _ = self.register_fault("F1", {"VAC1": -1, "VAC2": 10}, "Q1")
        self.assertEqual(code, 400)                                   # 负值
        code, _ = self.register_fault("F1", {"VAC1": "6", "VAC2": 10}, "Q1")
        self.assertEqual(code, 400)                                   # 非整数
        code, r = self.register_fault("F1", {"VAC1": 10, "VAC2": 10}, "Q1")
        self.assertEqual(code, 400)                                   # 无人降容
        self.assertIn("低于额定", r["error"])
        code, _ = call(self.base, "POST", "/faults",
                       {"fault_id": "", "capacities": {"VAC1": 1, "VAC2": 1},
                        "request_id": "Q1"})
        self.assertEqual(code, 400)                                   # 故障号为空
        code, _ = call(self.base, "POST", "/faults",
                       {"fault_id": "F1",
                        "capacities": {"VAC1": 1, "VAC2": 1}})
        self.assertEqual(code, 400)                                   # 缺请求号

        # 失败的尝试不占用请求号：修正后可用同一请求号登记成功
        code, r = self.register_fault("F1", {"VAC1": 6, "VAC2": 10}, "Q1")
        self.assertEqual(code, 201)
        # 同一时间只处置一起故障
        code, r = self.register_fault("F2", {"VAC1": 6, "VAC2": 10}, "Q2")
        self.assertEqual(code, 409)
        self.assertEqual(r["current_fault"], "F1")
        # 故障号与当前处置不符
        code, _ = self.update_caps("F2", {"VAC1": 6, "VAC2": 10}, "Q3")
        self.assertEqual(code, 409)
        code, _ = self.verify("F2", {"D1": 0, "D2": 0}, "Q3")
        self.assertEqual(code, 409)
        code, _ = self.resolve("F2", "Q3")
        self.assertEqual(code, 409)

        # 解除后故障号退役：每起故障须用独立故障号
        code, _ = self.update_caps("F1", {"VAC1": 10, "VAC2": 10}, "Q4")
        self.assertEqual(code, 200)
        code, _ = self.resolve("F1", "Q5")
        self.assertEqual(code, 200)
        code, _ = self.register_fault("F1", {"VAC1": 6, "VAC2": 10}, "Q6")
        self.assertEqual(code, 409)
        code, _ = self.register_fault("F2", {"VAC1": 6, "VAC2": 10}, "Q6")
        self.assertEqual(code, 201)                                   # 新故障号可以
        code, _ = self.update_caps("F2", {"VAC1": 10, "VAC2": 10}, "Q7")
        code, _ = self.resolve("F2", "Q8")
        self.assertEqual(code, 200)
        code, fv = call(self.base, "GET", "/faults")
        self.assertEqual([g["fault_id"] for g in fv["archive"]], ["F1", "F2"])
        self.assertIsNone(fv["current"])

    # ---------- 请求号幂等：同号同内容取回首次结果，异内容拒绝，旧请求不影响后来状态 ----------

    def test_fault_request_idempotency(self):
        code, first = self.register_fault("F1", {"VAC1": 6, "VAC2": 10}, "Q1")
        self.assertEqual(code, 201)
        code, _ = self.update_caps("F1", {"VAC1": 8, "VAC2": 10}, "Q2")
        self.assertEqual(code, 200)

        # 旧的登记请求重送：取回首次结果（容量 6/10），后来状态（8/10）不受影响
        code, r = self.register_fault("F1", {"VAC1": 6, "VAC2": 10}, "Q1")
        self.assertEqual(code, 201)
        self.assertTrue(r["duplicate"])
        self.assertEqual(r["capacities"], {"VAC1": 6, "VAC2": 10})
        code, cur = self.fault()
        self.assertEqual(cur["capacities"], {"VAC1": 8, "VAC2": 10})
        # 同号异内容 → 拒绝
        code, _ = self.register_fault("F1", {"VAC1": 5, "VAC2": 10}, "Q1")
        self.assertEqual(code, 409)
        code, r = self.update_caps("F1", {"VAC1": 8, "VAC2": 10}, "Q2")
        self.assertEqual(code, 200)
        self.assertTrue(r["duplicate"])
        code, _ = self.update_caps("F1", {"VAC1": 9, "VAC2": 10}, "Q2")
        self.assertEqual(code, 409)

        # 无未决指令：无需报验；容量未恢复额定前不能解除
        code, _ = self.verify("F1", {"D1": 0, "D2": 0}, "Q3")
        self.assertEqual(code, 409)
        code, r = self.resolve("F1", "Q4")
        self.assertEqual(code, 409)
        self.assertEqual(r["deficit"], {"VAC1": 2})
        code, _ = self.update_caps("F1", {"VAC1": 10, "VAC2": 10}, "Q5")
        self.assertEqual(code, 200)
        code, r = self.resolve("F1", "Q4")
        self.assertEqual(code, 200)
        self.assertTrue(r["resolved"])
        # 解除请求重送取回首次结果；旧容量报告重送不影响已解除的状态
        code, r = self.resolve("F1", "Q4")
        self.assertEqual(code, 200)
        self.assertTrue(r["duplicate"])
        code, r = self.update_caps("F1", {"VAC1": 8, "VAC2": 10}, "Q2")
        self.assertEqual(code, 200)
        self.assertTrue(r["duplicate"])
        code, _ = self.fault()
        self.assertEqual(code, 404)
        # 新请求号但无故障在处置
        code, _ = self.resolve("F1", "Q6")
        self.assertEqual(code, 404)

    # ---------- 处置期间暂停受理，但原受理/到场回执可照常重取 ----------

    def test_fault_blocks_operations_but_receipts_refetchable(self):
        t0 = self.T0
        call(self.base, "POST", "/billing/open",
             {"initial_reading": 0, "price": 10})
        code, _ = call(self.base, "POST", "/reservations",
                       {"reservation_id": "R1", "team_id": "A", "demand": 4,
                        "workstations": ["WS1"], "start": t0, "end": t0 + 200})
        self.assertEqual(code, 201)
        code, _ = call(self.base, "POST", "/reservations",
                       {"reservation_id": "R0", "team_id": "B", "demand": 4,
                        "workstations": ["WS2"], "start": t0, "end": t0 + 200})
        self.assertEqual(code, 201)
        code, _ = call(self.base, "POST", "/reservations/R1/checkin",
                       {"request_id": "C1", "workstation": "WS1",
                        "order_id": "O1"})
        self.assertEqual(code, 201)

        code, _ = self.register_fault("F1", {"VAC1": 6, "VAC2": 10}, "Q1")
        self.assertEqual(code, 201)
        # 新预约 / 到场 / 临时开工 / 新换位 / 重置 / 重登管网 一律暂停
        code, _ = call(self.base, "POST", "/reservations",
                       {"reservation_id": "R2", "team_id": "C", "demand": 1,
                        "workstations": ["WS1"], "start": t0, "end": t0 + 100})
        self.assertEqual(code, 409)
        code, _ = call(self.base, "POST", "/reservations/R0/checkin",
                       {"request_id": "C2", "workstation": "WS2",
                        "order_id": "O2"})
        self.assertEqual(code, 409)
        code, _ = self.order("T1", "C", 1, "WS2")
        self.assertEqual(code, 409)
        code, _ = call(self.base, "POST", "/sessions",
                       {"target": {"D1": 1, "D2": 0}})
        self.assertEqual(code, 409)
        code, _ = call(self.base, "POST", "/reset")
        self.assertEqual(code, 409)
        code, _ = call(self.base, "POST", "/network", derate_network())
        self.assertEqual(code, 409)

        # 原受理与到场回执照常重取（同号同内容）
        code, r = call(self.base, "POST", "/reservations",
                       {"reservation_id": "R1", "team_id": "A", "demand": 4,
                        "workstations": ["WS1"], "start": t0, "end": t0 + 200})
        self.assertEqual(code, 201)
        self.assertTrue(r["duplicate"])
        code, r = call(self.base, "POST", "/reservations/R1/checkin",
                       {"request_id": "C1", "workstation": "WS1",
                        "order_id": "O1"})
        self.assertEqual(code, 201)
        self.assertTrue(r["duplicate"])

        # 关单、取消预约、抄表照常
        code, _ = call(self.base, "POST", "/orders/O1/close")
        self.assertEqual(code, 200)
        code, _ = call(self.base, "POST", "/reservations/R0/cancel")
        self.assertEqual(code, 200)
        self.tick(10)
        code, _ = call(self.base, "POST", "/billing/readings",
                       {"time": t0 + 10, "value": 1})
        self.assertEqual(code, 201)

        # 解除后恢复正常受理
        code, _ = self.update_caps("F1", {"VAC1": 10, "VAC2": 10}, "Q2")
        code, _ = self.resolve("F1", "Q3")
        self.assertEqual(code, 200)
        code, _ = call(self.base, "POST", "/reservations",
                       {"reservation_id": "R2", "team_id": "C", "demand": 1,
                        "workstations": ["WS1"], "start": t0 + 10,
                        "end": t0 + 100})
        self.assertEqual(code, 201)

    # ---------- 没有未决指令时沿用原确认位置，无需报验 ----------

    def test_fault_without_pending_instruction(self):
        code, _ = self.order("J1", "A", 6, "WS1")
        self.assertEqual(code, 201)
        code, r = self.register_fault("F1", {"VAC1": 6, "VAC2": 10}, "Q1")
        self.assertEqual(code, 201)
        self.assertFalse(r["needs_verification"])
        self.assertEqual(r["positions_pending"], [{"D1": 0, "D2": 0}])
        self.assertEqual(r["confirmed_position"], {"D1": 0, "D2": 0})
        self.assertIsNone(r["terminated_session"])
        code, _ = self.verify("F1", {"D1": 0, "D2": 0}, "Q2")
        self.assertEqual(code, 409)                    # 无需报验
        code, _ = self.update_caps("F1", {"VAC1": 10, "VAC2": 10}, "Q3")
        code, r = self.resolve("F1", "Q4")
        self.assertEqual(code, 200)
        self.assertEqual(r["resumed_orders"], [])

    # ---------- 旧未决指令的回报不得替代报验；已保存的回执仍可查 ----------

    def test_old_instruction_report_does_not_substitute_verification(self):
        code, _ = self.order("J1", "A", 6, "WS1")
        self.assertEqual(code, 201)
        code, sess = call(self.base, "POST", "/sessions",
                          {"target": {"D1": 1, "D2": 1}})
        self.assertEqual(code, 201)
        self.assertEqual(len(sess["instructions"]), 2)
        call(self.base, "POST", "/sessions/current/fetch")
        code, r = call(self.base, "POST", "/sessions/current/reports",
                       {"instruction_id": "1:0", "result": "flipped"})
        self.assertEqual(code, 200)                    # 第一条回报已保存
        code, r = call(self.base, "POST", "/sessions/current/fetch")
        instr2 = r["instruction"]                      # 第二条已领未回

        code, r = self.register_fault("F1", {"VAC1": 6, "VAC2": 10}, "Q1")
        self.assertEqual(code, 201)
        self.assertEqual(r["positions_pending"],
                         [{"D1": 1, "D2": 0}, {"D1": 1, "D2": 1}])

        # 已保存的回执仍可查（重送取回原结果）
        code, r = call(self.base, "POST", "/sessions/current/reports",
                       {"instruction_id": "1:0", "result": "flipped"})
        self.assertEqual(code, 200)
        self.assertTrue(r["duplicate"])
        # 旧未决指令的回报被拒绝，且不能替代报验、不改变处置状态
        code, _ = call(self.base, "POST", "/sessions/current/reports",
                       {"instruction_id": instr2["id"], "result": "flipped"})
        self.assertEqual(code, 409)
        code, _ = call(self.base, "POST", "/sessions/current/reports",
                       {"instruction_id": instr2["id"], "result": "not_flipped"})
        self.assertEqual(code, 409)
        code, f = self.fault()
        self.assertTrue(f["needs_verification"])
        code, s = call(self.base, "GET", "/sessions/current")
        self.assertEqual(s["status"], "terminated")
        self.assertEqual(s["terminated_by"], "fault")
        self.assertEqual(len(s["history"]), 1)         # 只有第一条的回执

        # 报验确认「已拨」一侧，解除后确认位置随之更新
        code, r = self.verify("F1", {"D1": 1, "D2": 1}, "Q2")
        self.assertEqual(code, 200)
        code, _ = self.update_caps("F1", {"VAC1": 10, "VAC2": 10}, "Q3")
        code, _ = self.resolve("F1", "Q4")
        self.assertEqual(code, 200)
        code, st = call(self.base, "GET", "/state")
        self.assertEqual(st["confirmed_positions"], {"D1": 1, "D2": 1})

    # ---------- 容量变更每次都重选：可降级暂停、升级复工，报验前也行 ----------

    def test_capacity_updates_reselect_each_time(self):
        t0 = self.T0
        self.order("J1", "A", 6, "WS1")
        self.tick(10)
        self.order("J2", "B", 6, "WS2")
        self.tick(10)                                  # t0+20，无换位、单位置
        code, r = self.register_fault("F1", {"VAC1": 6, "VAC2": 4}, "Q1")
        self.assertEqual([o["order_id"] for o in r["continuing_orders"]], ["J1"])
        self.assertEqual([o["order_id"] for o in r["suspended_orders"]], ["J2"])
        # 扩容 → J2 复工
        code, r = self.update_caps("F1", {"VAC1": 6, "VAC2": 6}, "Q2")
        self.assertEqual(sorted(o["order_id"] for o in r["continuing_orders"]),
                         ["J1", "J2"])
        # 再降容 → J1 也不合格被跳过，J2 仍留用（跳过不合格者继续考察）
        code, r = self.update_caps("F1", {"VAC1": 3, "VAC2": 8}, "Q3")
        self.assertEqual([o["order_id"] for o in r["continuing_orders"]], ["J2"])
        self.assertEqual([o["order_id"] for o in r["suspended_orders"]], ["J1"])
        # 两台都不足 → 全部暂停
        code, r = self.update_caps("F1", {"VAC1": 3, "VAC2": 2}, "Q4")
        self.assertEqual(r["continuing_orders"], [])
        self.assertEqual(sorted(o["order_id"] for o in r["suspended_orders"]),
                         ["J1", "J2"])
        # 恢复额定 → 全部复工并可解除
        code, r = self.update_caps("F1", {"VAC1": 10, "VAC2": 10}, "Q5")
        self.assertEqual(sorted(o["order_id"] for o in r["continuing_orders"]),
                         ["J1", "J2"])
        code, r = self.resolve("F1", "Q6")
        self.assertEqual(code, 200)
        self.assertEqual(r["resumed_orders"], [])      # 此前已全部复工

    def test_capacity_update_before_verify_can_resume(self):
        t0 = self.T0
        self.order("J1", "A", 6, "WS1")
        self.tick(10)
        self.order("J2", "B", 4, "WS2")
        call(self.base, "POST", "/sessions", {"target": {"D1": 1, "D2": 0}})
        call(self.base, "POST", "/sessions/current/fetch")
        self.tick(10)                                  # t0+20
        code, r = self.register_fault("F1", {"VAC1": 6, "VAC2": 10}, "Q1")
        self.assertEqual([o["order_id"] for o in r["suspended_orders"]], ["J2"])
        # 报验前先把容量报满：两种可能位置下 J1+J2 都可供风 → J2 复工
        self.tick(10)
        code, r = self.update_caps("F1", {"VAC1": 10, "VAC2": 10}, "Q2")
        self.assertEqual(sorted(o["order_id"] for o in r["continuing_orders"]),
                         ["J1", "J2"])
        j2 = [o for o in r["continuing_orders"] if o["order_id"] == "J2"][0]
        self.assertEqual(j2["pauses"], [[t0 + 20, t0 + 30]])
        # 报验确认「已拨」一侧；解除后确认位置更新为 D1=1
        code, _ = self.verify("F1", {"D1": 1, "D2": 0}, "Q3")
        self.assertEqual(code, 200)
        code, _ = self.resolve("F1", "Q4")
        self.assertEqual(code, 200)
        code, st = call(self.base, "GET", "/state")
        self.assertEqual(st["confirmed_positions"], {"D1": 1, "D2": 0})

    # ---------- 预约工单优先；暂停占用工单号与预约名额；手动关单不得再恢复 ----------

    def test_reservation_priority_and_manual_close_is_final(self):
        call(self.base, "POST", "/network", twin_network())   # 共用一台 10 风量
        t0 = self.T0
        code, _ = self.order("T1", "B", 2, "WS1")      # 临时工单最先开工
        self.assertEqual(code, 201)
        code, _ = call(self.base, "POST", "/reservations",
                       {"reservation_id": "R1", "team_id": "A", "demand": 4,
                        "workstations": ["WS1"], "start": t0, "end": t0 + 300})
        self.assertEqual(code, 201)
        code, _ = call(self.base, "POST", "/reservations",
                       {"reservation_id": "R2", "team_id": "C", "demand": 4,
                        "workstations": ["WS2"], "start": t0, "end": t0 + 300})
        self.assertEqual(code, 201)
        self.tick(10)
        code, _ = call(self.base, "POST", "/reservations/R1/checkin",
                       {"request_id": "C1", "workstation": "WS1",
                        "order_id": "O1"})
        self.assertEqual(code, 201)
        self.tick(10)
        code, _ = call(self.base, "POST", "/reservations/R2/checkin",
                       {"request_id": "C2", "workstation": "WS2",
                        "order_id": "O2"})
        self.assertEqual(code, 201)

        # 降容到 4：预约工单优先（哪怕临时工单开工更早），O1 留用，O2、T1 暂停
        self.tick(10)                                  # t0+30
        code, r = self.register_fault("F1", {"VAC": 4}, "Q1")
        self.assertEqual(code, 201)
        self.assertEqual([o["order_id"] for o in r["continuing_orders"]], ["O1"])
        self.assertEqual(sorted(o["order_id"] for o in r["suspended_orders"]),
                         ["O2", "T1"])
        # 暂停仍占用工单号与预约的在用名额
        code, rv = call(self.base, "GET", "/reservations/R2")
        self.assertEqual(rv["active_order"]["order_id"], "O2")
        code, st = call(self.base, "GET", "/state")
        self.assertEqual(sorted(o["order_id"] for o in st["orders"]),
                         ["O1", "O2", "T1"])

        # 手动关停暂停中的 O2：释放的名额让 T1 仍不够（4+2>4），O2 不得再恢复
        code, _ = call(self.base, "POST", "/orders/O2/close")
        self.assertEqual(code, 200)
        code, r = self.fault()
        self.assertEqual(sorted(o["order_id"] for o in r["suspended_orders"]),
                         ["T1"])
        # 扩容到 6 → T1 复工；再降回 4 → T1 再次暂停；手动关停 T1
        code, _ = self.update_caps("F1", {"VAC": 6}, "Q2")
        code, r = self.fault()
        self.assertEqual(sorted(o["order_id"] for o in r["continuing_orders"]),
                         ["O1", "T1"])
        code, _ = self.update_caps("F1", {"VAC": 4}, "Q3")
        code, _ = call(self.base, "POST", "/orders/T1/close")
        self.assertEqual(code, 200)
        # 恢复额定容量：被手动关停的 O2、T1 都不会回来
        code, r = self.update_caps("F1", {"VAC": 10}, "Q4")
        self.assertEqual([o["order_id"] for o in r["continuing_orders"]], ["O1"])
        code, r = self.resolve("F1", "Q5")
        self.assertEqual(code, 200)
        code, st = call(self.base, "GET", "/state")
        self.assertEqual([o["order_id"] for o in st["orders"]], ["O1"])

    # ---------- 预约到期触发重选；停机期间不追补复工时间；过期工单不能复工 ----------

    def test_reservation_expiry_reselects_no_revival_after_downtime(self):
        call(self.base, "POST", "/network", twin_network())
        t0 = self.T0
        code, _ = call(self.base, "POST", "/reservations",
                       {"reservation_id": "R1", "team_id": "A", "demand": 4,
                        "workstations": ["WS1"], "start": t0, "end": t0 + 30})
        self.assertEqual(code, 201)
        code, _ = call(self.base, "POST", "/reservations/R1/checkin",
                       {"request_id": "C1", "workstation": "WS1",
                        "order_id": "O1"})
        self.assertEqual(code, 201)
        self.tick(5)
        code, _ = self.order("T1", "B", 4, "WS2")
        self.assertEqual(code, 201)
        self.tick(5)                                   # t0+10
        code, r = self.register_fault("F1", {"VAC": 4}, "Q1")
        self.assertEqual([o["order_id"] for o in r["continuing_orders"]], ["O1"])
        self.assertEqual([o["order_id"] for o in r["suspended_orders"]], ["T1"])

        # 服务停机，期间预约到期（t0+30）；t0+50 重启后才办理：
        # O1 按预约期末（t0+30）关单，T1 按实际办理秒（t0+50）复工，不追补
        self.server.stop()
        self.now[0] = t0 + 50
        self.restart()
        code, st = call(self.base, "GET", "/state")
        self.assertEqual(code, 200)
        self.assertEqual([o["order_id"] for o in st["orders"]], ["T1"])
        t1 = st["orders"][0]
        self.assertIsNone(t1["suspended_at"])
        self.assertEqual(t1["pauses"], [[t0 + 10, t0 + 50]])
        code, rv = call(self.base, "GET", "/reservations/R1")
        self.assertEqual(rv["status"], "completed")
        self.assertIsNone(rv["active_order"])
        # 过期的预约工单不能复工；迟到的关停取回按期末记账的同一笔
        code, r = call(self.base, "POST", "/orders/O1/close")
        self.assertEqual(code, 200)
        self.assertTrue(r["duplicate"])
        self.assertEqual(r["released"]["closed_at"], t0 + 30)

        code, _ = self.update_caps("F1", {"VAC": 10}, "Q2")
        code, _ = self.resolve("F1", "Q3")
        self.assertEqual(code, 200)

    # ---------- 重启后继续同一次处置 ----------

    def test_restart_continues_same_fault_handling(self):
        t0 = self.T0
        self.order("J1", "A", 6, "WS1")
        self.tick(10)
        self.order("J2", "B", 4, "WS2")
        call(self.base, "POST", "/sessions", {"target": {"D1": 1, "D2": 0}})
        call(self.base, "POST", "/sessions/current/fetch")
        self.tick(10)                                  # t0+20
        code, r = self.register_fault("F1", {"VAC1": 6, "VAC2": 10}, "Q1")
        self.assertEqual([o["order_id"] for o in r["suspended_orders"]], ["J2"])

        self.restart()                                 # 重启：同一次处置继续
        code, f = self.fault()
        self.assertEqual(code, 200)
        self.assertEqual(f["fault_id"], "F1")
        self.assertTrue(f["needs_verification"])
        self.assertEqual(f["positions_pending"],
                         [{"D1": 0, "D2": 0}, {"D1": 1, "D2": 0}])
        self.assertEqual([o["order_id"] for o in f["suspended_orders"]], ["J2"])
        self.assertEqual(f["suspended_orders"][0]["suspended_at"], t0 + 20)
        code, _ = call(self.base, "POST", "/sessions/current/fetch")
        self.assertEqual(code, 409)                    # 原计划指令仍禁止领取

        self.tick(30)                                  # t0+50
        code, r = self.verify("F1", {"D1": 0, "D2": 0}, "Q2")
        self.assertEqual(code, 200)
        j2 = [o for o in r["continuing_orders"] if o["order_id"] == "J2"][0]
        self.assertEqual(j2["pauses"], [[t0 + 20, t0 + 50]])
        code, _ = self.update_caps("F1", {"VAC1": 10, "VAC2": 10}, "Q3")
        code, r = self.resolve("F1", "Q4")
        self.assertEqual(code, 200)
        code, fv = call(self.base, "GET", "/faults")
        self.assertEqual([g["fault_id"] for g in fv["archive"]], ["F1"])

    # ---------- 并发：故障处置与工单、关账交错时对应完整先后顺序 ----------

    def test_concurrent_fault_operations_serialized(self):
        self.order("J1", "A", 4, "WS1")
        code, _ = self.register_fault("F1", {"VAC1": 6, "VAC2": 10}, "Q0")
        self.assertEqual(code, 201)
        code, _ = self.update_caps("F1", {"VAC1": 10, "VAC2": 10}, "Q00")
        self.assertEqual(code, 200)
        barrier = threading.Barrier(3)
        results, lock = [], threading.Lock()

        def do_resolve(req):
            barrier.wait()
            code, r = self.resolve("F1", req)
            with lock:
                results.append((req, code, bool(r.get("duplicate"))))

        threads = [threading.Thread(target=do_resolve, args=(req,))
                   for req in ("R1", "R2", "R2")]      # R2 重送一次
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        codes = sorted(c for _, c, _ in results)
        # 三个解除请求抢同一故障：恰好一个真正解除，其余要么 404 要么幂等重放
        self.assertIn(codes, ([200, 404, 404], [200, 200, 404]))
        code, fv = call(self.base, "GET", "/faults")
        self.assertEqual(len(fv["archive"]), 1)        # 只解除过一次
        self.assertIsNone(fv["current"])

    # ---------- 故障期间抄表关账：暂停时段不计入权重 ----------

    def test_billing_weights_exclude_paused_time(self):
        t0 = self.T0
        call(self.base, "POST", "/billing/open",
             {"initial_reading": 0, "price": 10})
        self.order("J1", "A", 6, "WS1")
        self.tick(10)
        self.order("J2", "B", 6, "WS2")
        self.tick(10)                                  # t0+20
        code, r = self.register_fault("F1", {"VAC1": 6, "VAC2": 4}, "Q1")
        self.assertEqual([o["order_id"] for o in r["suspended_orders"]], ["J2"])

        # 故障期间抄表、关第一期：J2 只计 [t0+10, t0+20) 的 10 秒
        self.tick(20)                                  # t0+40
        call(self.base, "POST", "/billing/readings", {"time": t0 + 40, "value": 6})
        code, bill = call(self.base, "POST", "/billing/close", {"end": t0 + 40})
        self.assertEqual(code, 201)
        self.assertEqual(bill["segments"][0]["weights"], {"A": 240, "B": 60})
        self.assertEqual(bill["team_shares"], {"A": 48, "B": 12})

        # 扩容复工、恢复额定、解除；第二期只计 J2 复工后的 10 秒
        self.tick(10)                                  # t0+50
        code, _ = self.update_caps("F1", {"VAC1": 10, "VAC2": 10}, "Q2")
        code, r = self.fault()
        self.assertEqual(sorted(o["order_id"] for o in r["continuing_orders"]),
                         ["J1", "J2"])
        code, _ = self.resolve("F1", "Q3")
        self.assertEqual(code, 200)
        self.tick(10)                                  # t0+60
        call(self.base, "POST", "/orders/J1/close")
        call(self.base, "POST", "/orders/J2/close")
        call(self.base, "POST", "/billing/readings", {"time": t0 + 60, "value": 8})
        code, bill2 = call(self.base, "POST", "/billing/close", {"end": t0 + 60})
        self.assertEqual(code, 201)
        self.assertEqual(bill2["segments"][0]["weights"], {"A": 120, "B": 60})
        self.assertEqual(bill2["team_shares"], {"A": 13, "B": 7})
        # 原账单及其计费依据一直可查
        code, view = call(self.base, "GET", "/billing/periods/1")
        self.assertEqual(view["bill"]["segments"][0]["weights"],
                         {"A": 240, "B": 60})


if __name__ == "__main__":
    unittest.main(verbosity=2)
