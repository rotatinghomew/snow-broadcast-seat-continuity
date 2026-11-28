"""本地控制服务的 HTTP 合约测试。"""
import json
import threading
import unittest
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import urlopen

from transcript import load
from gateway import serve


class GatewayContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _, cls.records = load()
        cls.server = serve("127.0.0.1", 0)
        cls.worker = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.worker.start()
        cls.root = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.worker.join(timeout=2)
        cls.server.server_close()

    def get(self, path, **params):
        url = f"{self.root}{path}"
        if params:
            url = f"{url}?{urlencode(params)}"
        with urlopen(url, timeout=2) as response:
            return response.status, json.load(response)

    def get_error(self, path, **params):
        url = f"{self.root}{path}"
        if params:
            url = f"{url}?{urlencode(params)}"
        with self.assertRaises(HTTPError) as failure:
            urlopen(url, timeout=2)
        return failure.exception.code, json.load(failure.exception)

    def test_health_and_control_gating(self):
        status, body = self.get("/health")
        self.assertEqual(status, 200)
        _, waiting = self.get("/control", trade_ref="B-900", at=25)
        self.assertEqual(waiting["transfer"]["state"], "awaiting_old_end")
        self.assertEqual(waiting["transfer"]["wait_until"], 30)
        _, resumed = self.get("/control", trade_ref="B-900", at=34)
        self.assertEqual(resumed["controller"]["merchant"], "cedar")

    def test_decide_endpoint(self):
        _, blocked = self.get(
            "/decide", merchant="cedar", trade_ref="B-900", kind="live",
            segment="jump-3", zone="N", device="box-r", at=25)
        self.assertFalse(blocked["allowed"])
        self.assertEqual(blocked["reasons"], ["await_old_end_stop"])
        _, allowed = self.get(
            "/decide", merchant="cedar", trade_ref="B-900", kind="replay",
            segment="jump-1", zone="N", device="box-r", at=45)
        self.assertTrue(allowed["allowed"])
        self.assertEqual(allowed["rights_version"], 1)

    def test_receipts_and_settlement_scoping(self):
        _, birch = self.get("/receipts", merchant="birch")
        self.assertEqual({r["delivery_ref"] for r in birch},
                         {"B-seg-1", "B-seg-2"})
        _, cedar = self.get("/receipts", merchant="cedar")
        self.assertEqual(cedar, [])
        _, settlement = self.get("/settlement")
        self.assertEqual(settlement["merchant_totals"]["birch"],
                         {"billable_receipts": 2, "charged_units": 1,
                          "open_receipts": 1})
        _, overlaps = self.get("/overlaps")
        self.assertEqual(overlaps, [])
        _, omissions = self.get("/omissions")
        self.assertEqual(len(omissions), 2)

    def test_validation_and_not_found(self):
        code, body = self.get_error("/control", trade_ref="B-900", at="x")
        self.assertEqual(code, 400)
        self.assertIn("整数", body["message"])
        code, body = self.get_error("/control", trade_ref="NO-SUCH")
        self.assertEqual(code, 404)
        code, body = self.get_error("/receipts", merchant="unknown-tv")
        self.assertEqual(code, 404)
        code, body = self.get_error("/elsewhere")
        self.assertEqual(code, 404)


if __name__ == "__main__":
    unittest.main()
