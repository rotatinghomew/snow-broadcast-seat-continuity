"""本地观看认证与交付控制查询服务。

复用 ``transcript`` 的只读来件，按 ``at`` 参数做时间旅行快照，
对播放器、商户和版权方分别暴露最小必要视图。纯标准库实现。
"""
import argparse
import json
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from transcript import load
from control import Snapshot


class GatewayError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def _int_param(query, name, default=None):
    if name not in query:
        return default
    try:
        return int(query[name][0])
    except ValueError as exc:
        raise GatewayError(400, f"{name} 应为整数秒") from exc


def _str_param(query, name, default=None, required=False):
    if name not in query:
        if required:
            raise GatewayError(400, f"缺少参数 {name}")
        return default
    return query[name][0]


def dispatch(path, query, records):
    """把一次只读查询路由到引擎方法，返回可 JSON 序列化的对象。"""
    at = _int_param(query, "at")
    snap = Snapshot.build(records, now=at)

    if path == "/health":
        return {"status": "ok", "as_of": snap.now}
    if path == "/claims":
        return [asdict(c) for c in snap.claims]
    if path == "/transfers":
        return [asdict(t) for t in snap.transfers]
    if path == "/control":
        trade_ref = _str_param(query, "trade_ref", required=True)
        view = snap.control(trade_ref)
        if view is None:
            raise GatewayError(404, "未找到该席位")
        return view
    if path == "/viewable":
        trade_ref = _str_param(query, "trade_ref", required=True)
        if trade_ref not in snap.seats:
            raise GatewayError(404, "未找到该席位")
        return snap.viewable(trade_ref)
    if path == "/decide":
        required = ("merchant", "trade_ref", "kind", "segment", "zone", "device")
        values = {name: _str_param(query, name, required=True) for name in required}
        values["at"] = at if at is not None else snap.now
        if values["trade_ref"] not in snap.seats:
            raise GatewayError(404, "未找到该席位")
        return asdict(snap.decide(at=values["at"], **{
            key: value for key, value in values.items() if key != "at"}))
    if path == "/receipts":
        merchant = _str_param(query, "merchant", required=True)
        if merchant not in {m.merchant for m in snap.members}:
            raise GatewayError(404, "未登记该转播商")
        return snap.merchant_receipts(merchant)
    if path == "/settlement":
        return snap.settlement()
    if path == "/overlaps":
        return snap.overlaps()
    if path == "/omissions":
        return snap.omissions()
    raise GatewayError(404, "未找到资料入口")


def make_handler(records):
    class Gateway(BaseHTTPRequestHandler):
        def reply(self, status, body):
            encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self):
            request = urlsplit(self.path)
            try:
                body = dispatch(request.path, parse_qs(request.query), records)
            except GatewayError as error:
                self.reply(error.status, {"message": error.message})
                return
            self.reply(200, body)

        def log_message(self, *_args):
            return  # 演练服务保持安静

    return Gateway


def serve(host, port, root=None):
    _, records = load() if root is None else load(root)
    server = ThreadingHTTPServer((host, port), make_handler(records))
    return server


def main():
    parser = argparse.ArgumentParser(description="本地观看认证与交付控制服务")
    parser.add_argument("--port", default=8092, type=int, help="本机监听端口")
    args = parser.parse_args()
    with serve("127.0.0.1", args.port) as server:
        print(f"本地控制端口 {server.server_address[1]}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
