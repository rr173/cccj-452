#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""叙事演示：自起本地服务（随机端口），走完几个关键场景。

    python3 demo.py

场景一：一套两端都可供风的换位为何仍可能遭拒；
场景二：回包延迟期间如何接纳一笔可保障的开工申请；
场景三：未来预约为何会拒绝一笔没有预定结束时间的临时工单；
场景四：改派怎样腾出另一个工位、共用工位如何同时兑现；
场景五：历史读数补录后，两个班组之间的电费如何转移；
场景六：出过一次差额后再更正，下一期如何结清；
场景七：集尘机临时降容——登记故障、留用与暂停、报验复工、账单权重。
"""

import json
import os
import tempfile

from client import RunningServer, call
from samples import (derate_network, flip_network, split_network, twin_network,
                     xor_network)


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


def scenario_future_reservation(base, now):
    print()
    print("=" * 76)
    print("场景三：提前预约占住未来时段，没有预定结束时间的临时工单被拒")
    print("=" * 76)
    print("管网：WS1 与 WS2 各接一台 10 风量集尘机，互不共用。\n")
    t = now[0]
    show("登记管网", call(base, "POST", "/network", split_network())[1])
    code, r = call(base, "POST", "/reservations",
                   {"reservation_id": "R-FUT", "team_id": "A", "demand": 10,
                    "workstations": ["WS1"], "start": t + 100, "end": t + 200})
    print("班组预约 WS1 @ [t+100, t+200) → HTTP %d" % code)
    show("受理结果", {k: r.get(k) for k in
                     ("reservation_id", "status", "workstations", "start", "end")})

    print("\n值班员想开一笔没有预定结束时间的临时工单到 WS1：")
    print("它会一直覆盖所有未来时段（关停前都算），必然撞上未来预约。")
    code, r = call(base, "POST", "/orders",
                   {"order_id": "T-WS1", "workstation": "WS1", "demand": 5,
                    "team_id": "B"})
    print("开工 T-WS1 → HTTP %d" % code)
    show("拒绝原因", {"error": r.get("error")})

    print("\n同一时段另一台独立集尘机上的 WS2 不受影响：")
    code, r = call(base, "POST", "/orders",
                   {"order_id": "T-WS2", "workstation": "WS2", "demand": 10,
                    "team_id": "B"})
    print("开工 T-WS2 → HTTP %d" % code)
    call(base, "POST", "/orders/T-WS2/close")

    print("\n取消这笔未来预约后，WS1 立刻可用：")
    code, r = call(base, "POST", "/reservations/R-FUT/cancel")
    print("取消 R-FUT → HTTP %d" % code)
    show("预约状态", r.get("status"))
    code, r = call(base, "POST", "/orders",
                   {"order_id": "T-WS1b", "workstation": "WS1", "demand": 5,
                    "team_id": "B"})
    print("开工 T-WS1b → HTTP %d" % code)


def scenario_reassignment_and_shared(base, now):
    print()
    print("=" * 76)
    print("场景四：改派怎样腾出另一个工位；两笔预约如何共用工位")
    print("=" * 76)
    print("管网：WS1、WS2 各接一台独立集尘机，各 10 风量。\n")
    t = now[0]
    show("登记管网", call(base, "POST", "/network", split_network())[1])
    code, r = call(base, "POST", "/reservations",
                   {"reservation_id": "R-ANY", "team_id": "A", "demand": 10,
                    "workstations": ["WS1", "WS2"], "start": t, "end": t + 30})
    print("预约 R-ANY 允许 WS1 或 WS2，需求 10 → HTTP %d" % code)
    show("受理时的工位分配（选 WS1，腾出 WS2）", r.get("chosen_assignment"))
    code, r = call(base, "POST", "/orders",
                   {"order_id": "T-WS2", "workstation": "WS2", "demand": 10,
                    "team_id": "B"})
    print("临时工单 T-WS2 占另一台独立集尘机 → HTTP %d（改派后可行）" % code)
    code, r = call(base, "POST", "/orders",
                   {"order_id": "T-WS1", "workstation": "WS1", "demand": 1,
                    "team_id": "B"})
    print("再往 WS1 加 1 → HTTP %d（两台集尘机都已满）" % code)
    call(base, "POST", "/orders/T-WS2/close")

    print("\n对照：若预约只留 WS1，就失去改派余地，WS1 上的临时工单会被拒：")
    code, _ = call(base, "POST", "/reservations/R-ANY/cancel")
    show("取消 R-ANY", {"status": _["status"]})
    code, r = call(base, "POST", "/reservations",
                   {"reservation_id": "R-ONLY1", "team_id": "A", "demand": 10,
                    "workstations": ["WS1"], "start": t, "end": t + 30})
    print("预约只允许 WS1 → HTTP %d" % code)
    code, r = call(base, "POST", "/orders",
                   {"order_id": "T-WS1b", "workstation": "WS1", "demand": 1,
                    "team_id": "B"})
    print("开工 WS1 → HTTP %d" % code)
    show("拒绝原因", {"error": r.get("error")})
    code, r = call(base, "POST", "/orders",
                   {"order_id": "T-WS2b", "workstation": "WS2", "demand": 10,
                    "team_id": "B"})
    print("开工 WS2（另一台独立集尘机）→ HTTP %d" % code)
    call(base, "POST", "/orders/T-WS2b/close")
    call(base, "POST", "/reservations/R-ONLY1/cancel")

    print("\n共用工位：换成一台 10 风量集尘机接两个工位，同一时段两笔预约可共用。")
    show("登记管网", call(base, "POST", "/network", twin_network())[1])
    code, _ = call(base, "POST", "/reservations",
                   {"reservation_id": "R-A", "team_id": "A", "demand": 6,
                    "workstations": ["WS1"], "start": t, "end": t + 30})
    print("预约 A（WS1，6 风量）→ HTTP %d" % code)
    code, _ = call(base, "POST", "/reservations",
                   {"reservation_id": "R-B", "team_id": "B", "demand": 4,
                    "workstations": ["WS1"], "start": t, "end": t + 30})
    print("预约 B（同一工位，4 风量）→ HTTP %d（6+4 正好 10，共用可行）" % code)
    code, _ = call(base, "POST", "/reservations",
                   {"reservation_id": "R-C", "team_id": "C", "demand": 1,
                    "workstations": ["WS1"], "start": t, "end": t + 30})
    print("预约 C（再多 1）→ HTTP %d（超载）" % code)
    # 收尾：取消仍有效的预约，越过它们的期末，交给下一个场景
    for rid in ("R-A", "R-B"):
        call(base, "POST", "/reservations/%s/cancel" % rid)
    now[0] = max(now[0], t + 40)


def scenario_fee_transfer(base, now):
    print()
    print("=" * 76)
    print("场景五：抄表员补录历史读数，两个班组之间的电费在下一期转移")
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
    print("场景六：出过一次差额后再更正共享边界读数，下一期如何结清")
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


def scenario_fault_derate(base, now):
    print()
    print("=" * 76)
    print("场景七：集尘机临时降容——登记故障、留用与暂停、报验复工、账单权重")
    print("=" * 76)
    print("管网：WS1 始终走 VAC1；D1=0 时 WS2 走 VAC2，D1=1 时 WS2 也汇入 VAC1。")
    print("两台集尘机各 10 风量。换位指令已领取、回执未归时，VAC1 降容到 6。\n")
    t0 = now[0]
    show("登记管网", call(base, "POST", "/network", derate_network())[1])
    show("开账", call(base, "POST", "/billing/open",
                      {"initial_reading": 0, "price": 10})[1])
    show("开工 J1（班组A，WS1，6 风量）",
         call(base, "POST", "/orders",
              {"order_id": "J1", "workstation": "WS1", "demand": 6,
               "team_id": "A"})[1]["order"])
    now[0] += 10
    show("开工 J2（班组B，WS2，4 风量）",
         call(base, "POST", "/orders",
              {"order_id": "J2", "workstation": "WS2", "demand": 4,
               "team_id": "B"})[1]["order"])
    _, sess = call(base, "POST", "/sessions", {"target": {"D1": 1, "D2": 0}})
    show("换位步序", sess["instructions"])
    _, r = call(base, "POST", "/sessions/current/fetch")
    instr = r["instruction"]
    print("现场已领取指令 %s（把 D1 拨到 1），但回执未归。" % instr["id"])

    now[0] += 10
    print("\nVAC1 临时降容到 6：值班员用故障号 F1 登记各机可用容量。")
    code, r = call(base, "POST", "/faults",
                   {"fault_id": "F1", "capacities": {"VAC1": 6, "VAC2": 10},
                    "request_id": "Q1"})
    print("登记故障 → HTTP %d" % code)
    show("  被终止的换位", r["terminated_session"])
    show("  尚待确认的位置", r["positions_pending"])
    show("  继续作业", [o["order_id"] for o in r["continuing_orders"]])
    show("  暂停待恢复", [o["order_id"] for o in r["suspended_orders"]])
    print("J1 在「已拨/未拨」两种位置下都能取得 6 风量 → 继续；")
    print("J2 在 D1=1 时要与 J1 合流（6+4>6）→ 暂停。原计划的指令不能再领取：")
    code, _ = call(base, "POST", "/sessions/current/fetch")
    print("  再领取 → HTTP %d" % code)
    code, _ = call(base, "POST", "/sessions/current/reports",
                   {"instruction_id": instr["id"], "result": "flipped"})
    print("  旧未决指令的回报 → HTTP %d（不得替代报验）" % code)

    now[0] += 30
    print("\n现场停止执行该指令并报验：实际没有拨动，仍是 D1=0。")
    code, r = call(base, "POST", "/faults/current/verify",
                   {"fault_id": "F1", "positions": {"D1": 0, "D2": 0},
                    "request_id": "Q2"})
    print("报验 → HTTP %d" % code)
    show("  确认位置", r["confirmed_position"])
    show("  继续作业", [o["order_id"] for o in r["continuing_orders"]])
    print("确认 D1=0 后 J2 回到 VAC2，立即按原编号、班组、工位复工。")

    print("\n值班员报告容量全部恢复，解除故障、恢复正常受理：")
    show("  恢复额定容量",
         call(base, "POST", "/faults/current/capacities",
              {"fault_id": "F1", "capacities": {"VAC1": 10, "VAC2": 10},
               "request_id": "Q3"})[1]["capacities"])
    code, r = call(base, "POST", "/faults/current/resolve",
                   {"fault_id": "F1", "request_id": "Q4"})
    print("  解除 → HTTP %d" % code)
    show("  确认位置", r["confirmed_position"])

    now[0] += 10
    call(base, "POST", "/orders/J1/close")
    call(base, "POST", "/orders/J2/close")
    call(base, "POST", "/billing/readings", {"time": now[0], "value": 12})
    _, bill = call(base, "POST", "/billing/close", {"end": now[0]})
    print("\n关账：J2 暂停的 30 秒不计入权重——")
    print("  J1：6 风量 × 60 秒 = 360；J2：4 风量 × (10+10) 秒 = 80")
    show("  各段权重", bill["segments"][0]["weights"])
    show("  班组分摊", bill["team_shares"])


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
            scenario_future_reservation(server.base, now)
            call(server.base, "POST", "/reset")
            now[0] += 500   # 让场景四的预约时间落在「未来」
            scenario_reassignment_and_shared(server.base, now)
            call(server.base, "POST", "/reset")
            t1, t2 = scenario_fee_transfer(server.base, now)
            scenario_second_correction(server.base, now, t1, t2)
        finally:
            server.stop()
        # 场景七需要一套尚未开账的新服务（开账后 /reset 会被拒绝）
        now[0] += 1000
        server = RunningServer(os.path.join(d, "demo-state-fault.json"),
                               now_fn=lambda: now[0])
        try:
            scenario_fault_derate(server.base, now)
        finally:
            server.stop()


if __name__ == "__main__":
    main()
