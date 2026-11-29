import hashlib
import inspect
import json
import logging
import unittest
from urllib.parse import parse_qsl, urlsplit

from bitunix_readonly import (
    BitunixAPIError,
    BitunixConfigError,
    BitunixReadOnlyClient,
    build_query_string_for_sign,
    sign_request,
)
from bitunix_readonly import client as client_module

API_KEY = "test-api-key-123"
SECRET = "test-secret-456"


class FakeTransport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, method, url, headers, timeout):
        self.calls.append({"method": method, "url": url, "headers": dict(headers)})
        status, body = self.responses.pop(0)
        return status, body if isinstance(body, str) else json.dumps(body)


def make_client(*responses):
    transport = FakeTransport(responses)
    client = BitunixReadOnlyClient(
        API_KEY, SECRET,
        transport=transport,
        clock=lambda: 1700000000.123,
        nonce_factory=lambda: "a" * 32,
    )
    return client, transport


def ok(data):
    return 200, {"code": 0, "msg": "Success", "data": data}


class SigningTests(unittest.TestCase):
    def test_query_string_sorted_and_concatenated(self):
        self.assertEqual(build_query_string_for_sign({"uid": 200, "id": 1}), "id1uid200")
        self.assertEqual(build_query_string_for_sign({"a": None, "b": True}), "btrue")
        self.assertEqual(build_query_string_for_sign(None), "")

    def test_sign_matches_documented_formula(self):
        nonce, ts, qp = "123456", "20241120123045", "id1uid200"
        body = '{"uid":"2899","arr":[{"id":1,"name":"maple"},{"id":2,"name":"lily"}]}'
        digest = hashlib.sha256((nonce + ts + "yourApiKey" + qp + body).encode()).hexdigest()
        expected = hashlib.sha256((digest + "yourSecretKey").encode()).hexdigest()
        self.assertEqual(
            sign_request(api_key="yourApiKey", secret_key="yourSecretKey",
                         nonce=nonce, timestamp=ts, query_params=qp, body=body),
            expected,
        )

    def test_request_headers_and_signature(self):
        client, transport = make_client(ok({"marginCoin": "USDT", "available": "10"}))
        client.get_account()
        call = transport.calls[0]
        h = call["headers"]
        self.assertEqual(call["method"], "GET")
        self.assertEqual(h["api-key"], API_KEY)
        self.assertEqual(h["nonce"], "a" * 32)
        self.assertEqual(h["timestamp"], "1700000000123")
        self.assertEqual(h["sign"], sign_request(
            api_key=API_KEY, secret_key=SECRET, nonce="a" * 32,
            timestamp="1700000000123", query_params="marginCoinUSDT"))
        self.assertNotIn(SECRET, json.dumps(call))  # secret never sent


class EndpointTests(unittest.TestCase):
    def test_get_account(self):
        client, transport = make_client(ok({"marginCoin": "USDT", "available": "123.45"}))
        acc = client.get_account()
        self.assertEqual(acc["available"], "123.45")
        parts = urlsplit(transport.calls[0]["url"])
        self.assertEqual(parts.netloc, "fapi.bitunix.com")
        self.assertEqual(parts.path, "/api/v1/futures/account")
        self.assertEqual(dict(parse_qsl(parts.query)), {"marginCoin": "USDT"})

    def test_get_account_list_shape(self):
        client, _ = make_client(ok([{"marginCoin": "USDT", "available": "1"}]))
        self.assertEqual(client.get_account()["available"], "1")

    def test_get_pending_positions(self):
        pos = [{"positionId": "1", "symbol": "BTCUSDT", "side": "LONG", "qty": "0.01"}]
        client, transport = make_client(ok(pos))
        self.assertEqual(client.get_pending_positions("BTCUSDT"), pos)
        parts = urlsplit(transport.calls[0]["url"])
        self.assertEqual(parts.path, "/api/v1/futures/position/get_pending_positions")
        self.assertEqual(dict(parse_qsl(parts.query)), {"symbol": "BTCUSDT"})

    def test_get_pending_positions_empty(self):
        client, transport = make_client(ok(None))
        self.assertEqual(client.get_pending_positions(), [])
        self.assertEqual(urlsplit(transport.calls[0]["url"]).query, "")

    def test_get_pending_orders_filters_limit(self):
        orders = [
            {"orderId": "1", "orderType": "LIMIT", "price": "60000"},
            {"orderId": "2", "orderType": "MARKET"},
        ]
        client, transport = make_client(ok({"orderList": orders, "total": 2}))
        result = client.get_pending_orders("BTCUSDT")
        self.assertEqual([o["orderId"] for o in result], ["1"])
        parts = urlsplit(transport.calls[0]["url"])
        self.assertEqual(parts.path, "/api/v1/futures/trade/get_pending_orders")
        self.assertEqual(dict(parse_qsl(parts.query)),
                         {"symbol": "BTCUSDT", "limit": "100", "skip": "0"})

    def test_get_pending_orders_all_types(self):
        client, _ = make_client(ok({"orderList": [{"orderType": "MARKET"}], "total": 1}))
        self.assertEqual(len(client.get_pending_orders(order_type=None)), 1)

    def test_limit_validation(self):
        client, _ = make_client()
        with self.assertRaises(ValueError):
            client.get_pending_orders(limit=500)


class ErrorTests(unittest.TestCase):
    def test_api_error_code(self):
        client, _ = make_client((200, {"code": 10003, "msg": "Signature error", "data": None}))
        with self.assertRaises(BitunixAPIError) as ctx:
            client.get_account()
        self.assertEqual(ctx.exception.code, 10003)
        self.assertNotIn(API_KEY, str(ctx.exception))
        self.assertNotIn(SECRET, str(ctx.exception))

    def test_http_error(self):
        client, _ = make_client((401, {"code": 401, "msg": "Unauthorized"}))
        with self.assertRaises(BitunixAPIError) as ctx:
            client.get_pending_positions()
        self.assertEqual(ctx.exception.http_status, 401)

    def test_non_json(self):
        client, _ = make_client((502, "<html>Bad gateway</html>"))
        with self.assertRaises(BitunixAPIError):
            client.get_account()


class SecretHandlingTests(unittest.TestCase):
    def test_from_env_missing(self):
        with self.assertRaises(BitunixConfigError) as ctx:
            BitunixReadOnlyClient.from_env({"BITUNIX_API_KEY": "x"})
        self.assertIn("BITUNIX_API_SECRET", str(ctx.exception))

    def test_from_env_ok(self):
        c = BitunixReadOnlyClient.from_env(
            {"BITUNIX_API_KEY": API_KEY, "BITUNIX_API_SECRET": SECRET})
        self.assertIsInstance(c, BitunixReadOnlyClient)

    def test_repr_hides_secrets(self):
        client, _ = make_client()
        self.assertNotIn(API_KEY, repr(client))
        self.assertNotIn(SECRET, repr(client))

    def test_logs_do_not_contain_secrets(self):
        client, _ = make_client(ok({}))
        with self.assertLogs(client_module.logger, level=logging.DEBUG) as logs:
            client.get_account()
        joined = "\n".join(logs.output)
        self.assertNotIn(API_KEY, joined)
        self.assertNotIn(SECRET, joined)


class ReadOnlyGuaranteeTests(unittest.TestCase):
    def test_no_trading_methods(self):
        forbidden = ("place", "cancel", "modify", "close", "flash", "order_create",
                     "transfer", "withdraw", "leverage", "batch", "post", "put", "delete")
        names = [n.lower() for n, _ in inspect.getmembers(BitunixReadOnlyClient)
                 if not n.startswith("__")]
        for name in names:
            for word in forbidden:
                self.assertNotIn(word, name, f"unexpected method {name}")

    def test_only_get_is_used(self):
        src = inspect.getsource(client_module)
        self.assertNotIn('"POST"', src)
        self.assertNotIn('"DELETE"', src)

    def test_path_allowlist(self):
        client, _ = make_client(ok({}))
        with self.assertRaises(ValueError):
            client._get("/api/v1/futures/trade/place_order", {})


if __name__ == "__main__":
    unittest.main()
