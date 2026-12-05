#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""叙事演示：自起本地服务（随机端口），走完两个关键场景。

    python3 demo.py

场景一：一套两端都可供风的换位为何仍可能遭拒；
场景二：回包延迟期间如何接纳一笔可保障的开工申请。
"""

import json
import os
import tempfile

from client import RunningServer, call
from samples import flip_network, xor_network


def show(title, obj):
    print("  %s: %s" % (title, json.dumps(obj, ensure_ascii=False)))


def scenario_reject(base):
    print("=" * 76)
    print("场景一：起点 (D1=0,D2=0) 与终点 (D1=1,D2=1) 都可供风，但换位仍遭拒")
    print("=" * 76)
    print("管网：支路一 W→A→C 要求 D1=0 且 D2=0；支路二 W→B→C 要求 D1=1 且 D2=1。")
    print("因此中间组合 (1,0)、(0,1) 两条支路都不通，完全断流。\n")
    show("登记管网", call(base, "POST", "/network", xor_network())[1])
    show("开工 J1=10", call(base, "POST", "/orders",
                            {"order_id": "J1", "workstation": "WS", "demand": 10})[1])
    for pos in ({"D1": 0, "D2": 0}, {"D1": 1, "D2": 1},
                {"D1": 1, "D2": 0}, {"D1": 0, "D2": 1}):
        _, r = call(base, "POST", "/feasibility", {"positions": pos})
        show("试算 %s" % pos, r["feasible"])
    print("\n两端各自可供风，但从 (0,0) 出发的任何单步拨动都会落到断流组合：")
    code, r = call(base, "POST", "/sessions", {"target": {"D1": 1, "D2": 1}})
    print("申请换位 → HTTP %d" % code)
    show("拒绝原因", r)


def scenario_pending(base):
    print()
    print("=" * 76)
    print("场景二：指令已领取、回执延迟，期间接纳一笔可保障的开工申请")
    print("=" * 76)
    print("管网：单风门 D1，D1=0 走 s1、D1=1 走 s2，各 10 风量；任何位置都可供风。\n")
    show("登记管网", call(base, "POST", "/network", flip_network())[1])
    show("开工 J1=6", call(base, "POST", "/orders",
                           {"order_id": "J1", "workstation": "WS", "demand": 6})[1])
    _, sess = call(base, "POST", "/sessions", {"target": {"D1": 1}})
    show("换位步序", sess["instructions"])

    _, r = call(base, "POST", "/sessions/current/fetch")
    instr = r["instruction"]
    print("\n现场已领取指令 %s（把 D1 拨到 1），但回执延迟、一直未回报。" % instr["id"])
    _, st = call(base, "GET", "/state")
    show("当前未决动作", st["pending_instruction"])
    show("已确认位置", st["confirmed_positions"])

    print("\n此时申请开工 J2=4：服务会校核所有仍可能经过的位置组合")
    print("（{D1:0} 与 {D1:1}，分别对应“还没拨”和“已经拨了”），两者 6+4 ≤ 10：")
    code, r = call(base, "POST", "/orders",
                   {"order_id": "J2", "workstation": "WS", "demand": 4})
    print("开工 J2 → HTTP %d（被接纳）" % code)
    show("已校核的位置组合", r.get("verified_states"))

    print("\n再申请 J3=1：总需求 11 > 10，两种组合下都保障不了：")
    code, r = call(base, "POST", "/orders",
                   {"order_id": "J3", "workstation": "WS", "demand": 1})
    print("开工 J3 → HTTP %d（被拒绝）" % code)
    show("不可行的位置组合", r.get("infeasible_states"))

    print("\n延迟的回执终于到达：")
    code, r = call(base, "POST", "/sessions/current/reports",
                   {"instruction_id": instr["id"], "result": "flipped"})
    print("回报 flipped → HTTP %d" % code)
    show("应答", r)
    _, st = call(base, "GET", "/state")
    show("最终已确认位置", st["confirmed_positions"])
    show("开工工单", st["orders"])
    show("回执历史", st["session"]["history"])


def main():
    with tempfile.TemporaryDirectory() as d:
        server = RunningServer(os.path.join(d, "demo-state.json"))
        try:
            call(server.base, "POST", "/reset")
            scenario_reject(server.base)
            call(server.base, "POST", "/reset")
            scenario_pending(server.base)
        finally:
            server.stop()


if __name__ == "__main__":
    main()
