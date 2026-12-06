#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""叙事演示：自起本地服务（随机端口），走完几个关键场景。

    python3 demo.py

场景一：一套两端都可供风的换位为何仍可能遭拒；
场景二：回包延迟期间如何接纳一笔可保障的开工申请；
场景三：历史读数补录后，两个班组之间的电费如何转移；
场景四：出过一次差额后再更正，下一期如何结清。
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


def scenario_fee_transfer(base, now):
    print()
    print("=" * 76)
    print("场景三：抄表员补录历史读数，两个班组之间的电费在下一期转移")
    print("=" * 76)
    print("开账：初始读数 0、单价 10 分/格。班组 A（2 风量）先用 30 秒，")
    print("班组 B（3 风量）接着用 30 秒；期末抄表 10 格，电费 100 分。\n")
    t0 = now[0]
    call(base, "POST", "/network", flip_network())
    show("开账", call(base, "POST", "/billing/open",
                      {"initial_reading": 0, "price": 10})[1])
    call(base, "POST", "/orders",
         {"order_id": "J-A", "workstation": "WS", "demand": 2, "team_id": "A"})
    now[0] += 30
    t_mid = now[0]
    call(base, "POST", "/orders/J-A/close")
    call(base, "POST", "/orders",
         {"order_id": "J-B", "workstation": "WS", "demand": 3, "team_id": "B"})
    now[0] += 30
    t1 = now[0]
    call(base, "POST", "/orders/J-B/close")
    call(base, "POST", "/billing/readings", {"time": t1, "value": 10})

    _, bill1 = call(base, "POST", "/billing/close", {"end": t1})
    print("第一期 [%d, %d)：一段 10 格 = 100 分，权重 A=2×30=60、B=3×30=90："
          % (t0, t1))
    show("  班组分摊", bill1["team_shares"])

    print("\n抄表员补录：中间时刻 %d 其实已走 5 格。" % t_mid)
    show("补录", call(base, "POST", "/billing/readings",
                     {"time": t_mid, "value": 5})[1]["recorded"])
    _, view = call(base, "GET", "/billing/periods/1")
    print("重新核定第一期：前半段 5 格全归 A、后半段 5 格全归 B → 各 50 分。")
    show("  原账单（不变）", view["bill"]["team_shares"])
    show("  最新应收", view["latest_due"]["teams"])
    show("  累计已列账", view["billed"]["teams"])
    show("  仍待补退", view["outstanding"]["teams"])

    print("\n第二期 [%d, %d) 没有作业，走表 2 格 = 20 分由教室公用账户承担；" % (t1, t1 + 60))
    print("关账时一并结清第一期差额：")
    now[0] += 60
    t2 = now[0]
    call(base, "POST", "/billing/readings", {"time": t2, "value": 12})
    _, bill2 = call(base, "POST", "/billing/close", {"end": t2})
    show("  本期公用账户", bill2["common_share"])
    show("  往期差额", bill2["adjustments"])
    _, view = call(base, "GET", "/billing/periods/1")
    show("  结清后第一期仍待补退", view["outstanding"]["teams"])
    return t1, t2


def scenario_second_correction(base, now, t1, t2):
    print()
    print("=" * 76)
    print("场景四：出过一次差额后再更正共享边界读数，下一期如何结清")
    print("=" * 76)
    print("把第一、二期共享的边界读数（%d 时刻）从 10 改正为 11：" % t1)
    show("改正", call(base, "POST", "/billing/readings",
                     {"time": t1, "value": 11})[1]["recorded"])

    _, v1 = call(base, "GET", "/billing/periods/1")
    _, v2 = call(base, "GET", "/billing/periods/2")
    print("\n边界两侧各自重新核定：")
    print("  第一期后半段变成 6 格 = 60 分全归 B：")
    show("    最新应收", v1["latest_due"]["teams"])
    show("    累计已列账（含上次差额）", v1["billed"]["teams"])
    show("    仍待补退", v1["outstanding"]["teams"])
    print("  第二期只剩 1 格 = 10 分（原列 20）：")
    show("    公用账户最新应收", v2["latest_due"]["common"])
    show("    公用账户仍待补退", v2["outstanding"]["common"])

    print("\n第三期 [%d, %d) 读数没动（0 格），账单只承担结清：" % (t2, t2 + 60))
    now[0] += 60
    t3 = now[0]
    call(base, "POST", "/billing/readings", {"time": t3, "value": 12})
    _, bill3 = call(base, "POST", "/billing/close", {"end": t3})
    show("  本期分摊", bill3["team_shares"])
    show("  往期差额", bill3["adjustments"])
    _, v1 = call(base, "GET", "/billing/periods/1")
    _, v2 = call(base, "GET", "/billing/periods/2")
    show("  结清后第一期仍待补退", v1["outstanding"]["teams"])
    show("  结清后第二期公用账户仍待补退", v2["outstanding"]["common"])


def main():
    with tempfile.TemporaryDirectory() as d:
        now = [1_000_000]  # 演示用假时钟（整数秒），结算场景靠它推进时间
        server = RunningServer(os.path.join(d, "demo-state.json"),
                               now_fn=lambda: now[0])
        try:
            call(server.base, "POST", "/reset")
            scenario_reject(server.base)
            call(server.base, "POST", "/reset")
            scenario_pending(server.base)
            call(server.base, "POST", "/reset")
            t1, t2 = scenario_fee_transfer(server.base, now)
            scenario_second_correction(server.base, now, t1, t2)
        finally:
            server.stop()


if __name__ == "__main__":
    main()
