# -*- coding: utf-8 -*-
"""演示与测试共用的示例管网。"""


def xor_network():
    """两条串联支路：支路一要求 (D1=0 且 D2=0)，支路二要求 (D1=1 且 D2=1)。

    因此只有 (0,0) 与 (1,1) 两种风门组合可供风；(1,0)、(0,1) 完全断流。
    用于演示「两端都可供风，却无法逐步抵达」。
    """
    return {
        "dampers": {"D1": {"position": 0}, "D2": {"position": 0}},
        "workstations": {"WS": "W"},
        "collectors": {"VAC": {"node": "C", "capacity": 10}},
        "segments": [
            {"id": "s1", "from": "W", "to": "A", "capacity": 10,
             "gate": {"damper": "D1", "position": 0}},
            {"id": "s2", "from": "A", "to": "C", "capacity": 10,
             "gate": {"damper": "D2", "position": 0}},
            {"id": "s3", "from": "W", "to": "B", "capacity": 10,
             "gate": {"damper": "D1", "position": 1}},
            {"id": "s4", "from": "B", "to": "C", "capacity": 10,
             "gate": {"damper": "D2", "position": 1}},
        ],
    }


def flip_network():
    """单风门双通路：D1=0 走 s1，D1=1 走 s2，各 10 风量；任何位置都可供风。"""
    return {
        "dampers": {"D1": {"position": 0}},
        "workstations": {"WS": "W"},
        "collectors": {"VAC": {"node": "C", "capacity": 10}},
        "segments": [
            {"id": "s1", "from": "W", "to": "C", "capacity": 10,
             "gate": {"damper": "D1", "position": 0}},
            {"id": "s2", "from": "W", "to": "C", "capacity": 10,
             "gate": {"damper": "D1", "position": 1}},
        ],
    }


def chain_network():
    """可行状态为 (0,0)、(1,0)、(1,1) 的链；(0,1) 断流。

    s1+s2 串联要求 (D1=0 且 D2=0)；s3 要求 D1=1（与 D2 无关）。
    从 (0,0) 到 (1,1) 的步序必为：先拨 D1→1，再拨 D2→1。
    """
    return {
        "dampers": {"D1": {"position": 0}, "D2": {"position": 0}},
        "workstations": {"WS": "W"},
        "collectors": {"VAC": {"node": "C", "capacity": 10}},
        "segments": [
            {"id": "s1", "from": "W", "to": "A", "capacity": 10,
             "gate": {"damper": "D1", "position": 0}},
            {"id": "s2", "from": "A", "to": "C", "capacity": 10,
             "gate": {"damper": "D2", "position": 0}},
            {"id": "s3", "from": "W", "to": "C", "capacity": 10,
             "gate": {"damper": "D1", "position": 1}},
        ],
    }


def twin_network():
    """两个工位共享一台 10 风量集尘机，但各自有独立支路。

    W1 → C1 容量 10、W2 → C2 容量 10，再合并到集尘机 VAC（总容量 10）。
    用于演示预约：两笔预约可以共用工位（同一台机器不同时超载即可），
    以及「改派能腾出名额」——两个工位都行时留下一个，临时工单就能用另一个。
    """
    return {
        "dampers": {"D1": {"position": 0}},
        "workstations": {"WS1": "W1", "WS2": "W2"},
        "collectors": {"VAC": {"node": "C", "capacity": 10}},
        "segments": [
            {"id": "s1", "from": "W1", "to": "C", "capacity": 10},
            {"id": "s2", "from": "W2", "to": "C", "capacity": 10},
        ],
    }

def split_network():
    """两条独立支路各配一台 10 风量集尘机：WS1 只能走 VAC1，WS2 只能走 VAC2。

    用于演示「改派腾出名额」：预约只用 WS1 时，临时工单还能用 WS2 与 VAC2；
    预约若占住两个工位就会把 WS2 也锁住。
    """
    return {
        "dampers": {"D1": {"position": 0}},
        "workstations": {"WS1": "W1", "WS2": "W2"},
        "collectors": {"VAC1": {"node": "C1", "capacity": 10},
                       "VAC2": {"node": "C2", "capacity": 10}},
        "segments": [
            {"id": "s1", "from": "W1", "to": "C1", "capacity": 10},
            {"id": "s2", "from": "W2", "to": "C2", "capacity": 10},
        ],
    }


def derate_network():
    """D1=0 时 WS2 走 VAC2；D1=1 时 WS2 也汇入 VAC1。WS1 始终走 VAC1。

    两台集尘机各 10 风量。用于演示故障降容处置：换位指令未决时两种位置
    （D1=0 / D1=1）都要能供风才留用；报验确认 D1=0 后 WS2 回到 VAC2，
    被暂停的工单即可复工。D2 不接任何管段，只用于演示
    「报验只能确认未决指令已拨/未拨两种位置之一」。
    """
    return {
        "dampers": {"D1": {"position": 0}, "D2": {"position": 0}},
        "workstations": {"WS1": "W1", "WS2": "W2"},
        "collectors": {"VAC1": {"node": "C1", "capacity": 10},
                       "VAC2": {"node": "C2", "capacity": 10}},
        "segments": [
            {"id": "s1", "from": "W1", "to": "C1", "capacity": 10},
            {"id": "s2", "from": "W2", "to": "C2", "capacity": 10,
             "gate": {"damper": "D1", "position": 0}},
            {"id": "s3", "from": "W2", "to": "C1", "capacity": 10,
             "gate": {"damper": "D1", "position": 1}},
        ],
    }
