#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""共享木工教室集尘管网调度 HTTP 服务（纯模拟，不接真实设备）。

运行：
    python3 server.py --host 127.0.0.1 --port 8080 --state-file dustctl-state.json

所有接口均以 JSON 收发；全局一把锁把换位、回报与工单操作串行化，
因此任何并发交错都对应一个完整的先后顺序；每次变更原子落盘，重启后续跑。
"""

import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse

from core import ApiError, Store

API_DOC = {
    "service": "共享木工教室集尘管网调度（模拟）",
    "endpoints": [
        "POST /network                        登记固定管网（风门/节点/有向管段/工位/集尘机）",
        "GET  /network                        查看已登记管网",
        "POST /reset                           清空全部状态（已开账时拒绝）",
        "GET  /state                          总览：已确认位置/未决指令/开工工单/预约/回执历史",
        "POST /feasibility                    试算某组风门位置下当前工单与预约是否可供风 {positions}",
        "POST /reservations                   预约受理 {reservation_id, team_id, demand, workstations, start, end}",
        "GET  /reservations                   全部预约、已锁定工位与实际工单状态",
        "GET  /reservations/{id}              单笔预约状态",
        "POST /reservations/{id}/checkin      到场开工 {request_id, workstation, order_id}",
        "POST /reservations/{id}/cancel       取消预约（须无在用预约工单）",
        "POST /orders                         开工申请 {order_id, workstation, demand[, team_id]}（开账后须带班组编号）",
        "POST /orders/{id}/close              关停工单并释放风量（或 DELETE /orders/{id}）",
        "POST /sessions                       申请换位 {target: {风门: 0|1, ...}}（完整目标）",
        "GET  /sessions/current               查询当前换位的步序与进度",
        "POST /sessions/current/fetch         领取下一条风门指令（未决时重复领取返回同一条）",
        "POST /sessions/current/reports       回报 {instruction_id, result: flipped|not_flipped}",
        "POST /sessions/current/terminate     终止当前换位（须无未决指令）",
        "POST /faults                         登记故障 {fault_id, capacities, request_id}（终止进行中换位）",
        "GET  /faults                         当前故障与已解除故障档案",
        "GET  /faults/current                 故障状态/可用容量/待确认位置/留用与暂停工单",
        "POST /faults/current/capacities      报告新容量 {fault_id, capacities, request_id}",
        "POST /faults/current/verify          报验实际风门位置 {fault_id, positions, request_id}",
        "POST /faults/current/resolve         解除故障 {fault_id, request_id}（须已确认位置并恢复额定容量）",
        "POST /billing/open                   开账 {initial_reading, price}（须无开工工单）",
        "GET  /billing                        结算概览：读数、已关账期、当前期起点",
        "POST /billing/readings               抄表 {time, value}（同刻覆盖；累计值不许下降）",
        "GET  /billing/readings               查看全部读数",
        "POST /billing/close                  关账 {end}（同一期末重试取回原账单）",
        "GET  /billing/periods/{seq}          查账：原账单/最新应收/累计已列账/仍待补退",
    ],
}


def route(store, method, path, body):
    parts = [unquote(p) for p in path.split("/") if p != ""]
    body = body if isinstance(body, dict) else {}

    if method == "GET" and not parts:
        return 200, API_DOC
    if method == "POST" and parts == ["reset"]:
        store.reset()
        return 200, {"ok": True}
    if parts == ["network"]:
        if method == "POST":
            return 201, store.register_network(body)
        if method == "GET":
            return 200, store.network_view()
    if method == "GET" and parts == ["state"]:
        return 200, store.state_view()
    if method == "POST" and parts == ["feasibility"]:
        return 200, store.check_feasibility(body.get("positions"))
    if method == "POST" and parts == ["reservations"]:
        return 201, store.create_reservation(
            body.get("reservation_id"), body.get("team_id"), body.get("demand"),
            body.get("workstations"), body.get("start"), body.get("end"))
    if method == "GET" and parts == ["reservations"]:
        return 200, store.reservations_view()
    if len(parts) == 2 and parts[0] == "reservations" and method == "GET":
        return 200, store.reservation_view(parts[1])
    if len(parts) == 3 and parts[0] == "reservations" \
            and parts[2] == "checkin" and method == "POST":
        return 201, store.check_in_reservation(
            parts[1], body.get("request_id"), body.get("workstation"),
            body.get("order_id"))
    if len(parts) == 3 and parts[0] == "reservations" \
            and parts[2] == "cancel" and method == "POST":
        return 200, store.cancel_reservation(parts[1])
    if method == "POST" and parts == ["orders"]:
        return 201, store.add_order(body.get("order_id"),
                                    body.get("workstation"),
                                    body.get("demand"),
                                    body.get("team_id"))
    if len(parts) == 2 and parts[0] == "orders" and method == "DELETE":
        return 200, store.close_order(parts[1])
    if len(parts) == 3 and parts[0] == "orders" and parts[2] == "close" and method == "POST":
        return 200, store.close_order(parts[1])
    if method == "POST" and parts == ["sessions"]:
        return 201, store.create_session(body.get("target"))
    if method == "GET" and parts == ["sessions", "current"]:
        return 200, store.current_session_view()
    if method == "POST" and parts == ["sessions", "current", "fetch"]:
        return 200, store.fetch_instruction()
    if method == "POST" and parts == ["sessions", "current", "reports"]:
        return 200, store.report_instruction(body.get("instruction_id"),
                                             body.get("result"))
    if method == "POST" and parts == ["sessions", "current", "terminate"]:
        return 200, store.terminate_session()
    if method == "POST" and parts == ["faults"]:
        return 201, store.register_fault(body.get("fault_id"),
                                         body.get("capacities"),
                                         body.get("request_id"))
    if method == "GET" and parts == ["faults"]:
        return 200, store.faults_view()
    if method == "GET" and parts == ["faults", "current"]:
        return 200, store.fault_view()
    if method == "POST" and parts == ["faults", "current", "capacities"]:
        return 200, store.update_fault_capacities(body.get("fault_id"),
                                                  body.get("capacities"),
                                                  body.get("request_id"))
    if method == "POST" and parts == ["faults", "current", "verify"]:
        return 200, store.verify_fault_position(body.get("fault_id"),
                                                body.get("positions"),
                                                body.get("request_id"))
    if method == "POST" and parts == ["faults", "current", "resolve"]:
        return 200, store.resolve_fault(body.get("fault_id"),
                                        body.get("request_id"))
    if method == "GET" and parts == ["billing"]:
        return 200, store.billing_view()
    if method == "POST" and parts == ["billing", "open"]:
        return 201, store.open_billing(body.get("initial_reading"),
                                       body.get("price"))
    if parts == ["billing", "readings"]:
        if method == "POST":
            return 201, store.add_reading(body.get("time"), body.get("value"))
        if method == "GET":
            return 200, store.readings_view()
    if method == "POST" and parts == ["billing", "close"]:
        bill = store.close_period(body.get("end"))
        return (200 if bill.get("duplicate") else 201), bill
    if method == "GET" and len(parts) == 3 and parts[:2] == ["billing", "periods"]:
        try:
            seq = int(parts[2])
        except ValueError:
            raise ApiError(400, "账期号必须是整数: %r" % parts[2])
        return 200, store.period_view(seq)
    raise ApiError(404, "未知接口: %s %s" % (method, path))


class Handler(BaseHTTPRequestHandler):
    server_version = "DustCtl/1.0"

    def log_message(self, *args):  # 静默访问日志
        pass

    def _send_json(self, code, obj):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n == 0:
            return {}
        raw = self.rfile.read(n)
        try:
            return json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ApiError(400, "请求体不是合法 JSON")

    def _dispatch(self, method):
        try:
            body = self._read_body() if method in ("POST", "PUT", "PATCH") else None
            with self.server.store.lock:  # 串行化：任何并发都对应一个完整先后顺序
                self.server.store.sweep()  # 先结算已到期末的预约，再处理本次请求
                code, obj = route(self.server.store, method,
                                  urlparse(self.path).path, body)
                self.server.store.sweep()  # 迟到的请求先结算已到期末的预约
            self._send_json(code, obj)
        except ApiError as e:
            payload = {"error": e.message}
            payload.update(e.details)
            self._send_json(e.status, payload)
        except Exception as e:  # noqa: BLE001
            self._send_json(500, {"error": "内部错误: %r" % (e,)})

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_DELETE(self):
        self._dispatch("DELETE")


def make_httpd(host, port, state_file=None, now_fn=None):
    store = Store(state_file, now_fn=now_fn)
    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.store = store
    return httpd


def main(argv=None):
    ap = argparse.ArgumentParser(description="共享木工教室集尘管网调度服务（模拟）")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--state-file", default="dustctl-state.json",
                    help="状态持久化文件（重启后从该文件恢复原流程）")
    args = ap.parse_args(argv)
    httpd = make_httpd(args.host, args.port, args.state_file)
    print("listening on http://%s:%d  state=%s"
          % (args.host, httpd.server_address[1], args.state_file))
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
