# -*- coding: utf-8 -*-
"""测试 / 演示共用的微型 HTTP 客户端与服务器夹具。"""

import json
import threading
import urllib.error
import urllib.request

import server as srv


def call(base, method, path, body=None):
    """发起一次 JSON 请求，返回 (status, obj)。"""
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8")
        return e.code, (json.loads(raw) if raw else {})


class RunningServer:
    """在后台线程里跑一个随机端口的服务实例。

    now_fn：可选的整数秒时钟（测试/演示用），缺省用真实时间。
    """

    def __init__(self, state_file=None, now_fn=None):
        self.httpd = srv.make_httpd("127.0.0.1", 0, state_file, now_fn=now_fn)
        self.base = "http://127.0.0.1:%d" % self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join()
