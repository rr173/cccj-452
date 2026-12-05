#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""可运行测试：python3 tests.py   （或 python3 -m unittest tests -v）

覆盖：
- 场景一：两端都可供风的换位仍遭拒（no_path）；
- 场景二：回包延迟期间接纳一笔可保障的开工申请；
- 指令领取/回报的幂等与冲突、未拨动中止、终止与重新申请；
- 工单准入与释放、登记校验、并发串行化、重启续跑、临时拨动规划。
"""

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


if __name__ == "__main__":
    unittest.main(verbosity=2)
