# -*- coding: utf-8 -*-
"""临期积分优先路由回归测试（composition/SOTA 专属包识别、模型匹配加权、expiring-first 策略、回退与 API）。

    python tests/_test_expiring_routing.py
"""
import collections
import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import qoder_accounts as A
import qoder_proxy as P
import qoder_routing as R
import qoder_settings as S
import qoder_wb_compat as WB


class _FakeHandler:
    def __init__(self, body=None, panel_ok=True):
        self._panel_ok_flag = panel_ok
        self.headers = {}
        self.client_address = ("127.0.0.1", 55556)
        self.responses = []
        raw = json.dumps(body).encode("utf-8") if body is not None else b""
        self.headers["Content-Length"] = str(len(raw))
        self.rfile = io.BytesIO(raw)

    def _panel_ok(self):
        return self._panel_ok_flag

    def _json(self, code, payload, extra_headers=None):
        self.responses.append((code, payload, extra_headers or {}))


def _make_acc(uid, nickname, realm="intl", packages=None, composition=None):
    acc = A.Account({
        "uid": uid,
        "nickname": nickname,
        "realm": realm,
        "accessToken": "dt-fake",
        "expiresAt": time.time() + 7200,
    })
    acc.enabled = True
    acc.credits = {
        "remain": 1000,
        "remain_effective": 1000,
        "used": 0,
        "size": 1000,
        "packages": packages or [],
        "composition": composition or [],
    }
    return acc


class ExpiringRoutingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="qd-exproute-test-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_composition_sota_package_expiry_and_model_matching(self):
        now = time.time()
        acc = A.Account({"uid": "sota1", "realm": "intl", "accessToken": "dt-x"})
        acc.enabled = True
        acc.path = None
        payload = {
            "userId": "u",
            "expiresAt": 253402214400,
            "userQuota": {"total": 500, "used": 100, "remaining": 400},
            "addOnQuota": {"total": 200, "used": 0, "remaining": 200},
            "dedicatedResourcePackages": [
                {
                    "total": 2000,
                    "used": 200,
                    "remaining": 1800,
                    "expiresAt": now + 2 * 86400,
                    "displayLabels": [
                        {"dimension": "title", "valueI18n": {"zh-CN": "SOTA 专属积分"}}
                    ],
                }
            ],
        }
        orig_http = A.http_json
        A.http_json = lambda *a, **k: payload
        try:
            res = acc.fetch_credits()
        finally:
            A.http_json = orig_http
        self.assertTrue(res["ok"])

        # SOTA model matches exclusive SOTA package in composition
        sum_sota = acc.expiring_credit_summary(now=now, model="claude-sonnet-4-5")
        self.assertIsNotNone(sum_sota["soonest_days"])
        self.assertAlmostEqual(sum_sota["soonest_days"], 2.0, delta=0.1)
        self.assertTrue(sum_sota["matched_exclusive"])
        self.assertEqual(sum_sota["exclusive_remain"], 1800)

        # Lightweight/flash model must NOT match SOTA-only exclusive package
        sum_lite = acc.expiring_credit_summary(now=now, model="qwen3-coder-flash")
        self.assertIsNone(sum_lite["soonest_days"])
        self.assertFalse(sum_lite["matched_exclusive"])

        # Explicit model scope list on a package
        acc_scoped = _make_acc(
            "sc1", "Scoped",
            composition=[{
                "name": "Gemini Pack",
                "kind": "pack",
                "remain": 500,
                "days_left": 1.5,
                "models": ["gemini-*", "kmodel"],
            }],
        )
        self.assertTrue(acc_scoped.expiring_credit_summary(model="gemini-2.5-pro")["matched_exclusive"])
        self.assertIsNone(acc_scoped.expiring_credit_summary(model="gpt-5")["soonest_days"])

    def test_expiring_first_strategy_prioritizes_urgent_and_exclusive(self):
        pool = A.AccountPool(self.tmp, log=lambda *a, **k: None)
        # a_sota: expires in 2d, SOTA exclusive pack (weight = ((14-2)+1)*2 = 26)
        a_sota = _make_acc("a_sota", "SOTA-2d", composition=[{
            "name": "SOTA 专属积分", "kind": "sota", "remain": 600, "days_left": 2.0,
        }])
        # a_pack: expires in 2d, general pack (weight = (14-2)+1 = 13)
        a_pack = _make_acc("a_pack", "Pack-2d", packages=[{
            "name": "资源包", "kind": "pack", "remain": 600, "days_left": 2.0,
        }])
        # a_later: expires in 12d, general pack (weight = (14-12)+1 = 3)
        a_later = _make_acc("a_later", "Pack-12d", packages=[{
            "name": "资源包", "kind": "pack", "remain": 600, "days_left": 12.0,
        }])
        # a_never: no expiry -> should NOT be selected while expiring accounts are ready
        a_never = _make_acc("a_never", "NoExpiry", packages=[{
            "name": "基础额度", "remain": 1000, "no_expiry": True,
        }])
        pool.accounts.extend([a_never, a_later, a_pack, a_sota])

        R.save_config(
            self.tmp,
            policy={
                "strategy": "expiring-first",
                "session_affinity": False,
                "request_retry": 0,
                "max_retry_accounts": 0,
                "expiring_window_days": 14,
            },
        )
        decision = R.resolve(self.tmp, pool.accounts, "claude-sonnet-4-5", explicit_realm="intl")
        self.assertEqual(decision["strategy"], "expiring-first")

        # 42 picks should follow exact 26 : 13 : 3 smooth weighted distribution; a_never = 0
        counts = collections.Counter(
            R.pick(pool, decision, "intl", "claude-sonnet-4-5").uid for _ in range(42)
        )
        self.assertEqual(counts["a_sota"], 26, dict(counts))
        self.assertEqual(counts["a_pack"], 13, dict(counts))
        self.assertEqual(counts["a_later"], 3, dict(counts))
        self.assertEqual(counts["a_never"], 0, dict(counts))

        # Preview matches exact proportional shares and exposes metadata
        pv = R.preview(self.tmp, pool.accounts, "claude-sonnet-4-5", realm="intl")
        by_uid = {m["uid"]: m for m in pv["tiers"][0]["members"]}
        self.assertGreater(by_uid["a_sota"]["share"], by_uid["a_pack"]["share"])
        self.assertGreater(by_uid["a_pack"]["share"], by_uid["a_later"]["share"])
        self.assertEqual(by_uid["a_never"]["share"], 0.0)
        self.assertTrue(by_uid["a_sota"]["matched_exclusive"])

        # Fallback to round-robin when NO account has expiring credits
        pool_plain = A.AccountPool(self.tmp, log=lambda *a, **k: None)
        pool_plain.accounts.extend([
            _make_acc("p1", "P1"),
            _make_acc("p2", "P2"),
        ])
        dec_plain = R.resolve(self.tmp, pool_plain.accounts, "auto", explicit_realm="intl")
        plain_counts = collections.Counter(
            R.pick(pool_plain, dec_plain, "intl", "auto").uid for _ in range(10)
        )
        self.assertEqual(plain_counts, {"p1": 5, "p2": 5})

    def test_wb_compat_routing_api_and_limits_sync(self):
        pool = A.AccountPool(self.tmp, log=lambda *a, **k: None)
        pool.accounts.extend([
            _make_acc("u1", "Urgent", realm="cn", composition=[{
                "name": "SOTA 专属积分", "kind": "sota", "remain": 500, "days_left": 3.0,
            }]),
            _make_acc("u2", "Normal", realm="cn"),
        ])
        orig_dir, orig_pool = P.ACCOUNTS_DIR, P.POOL
        P.ACCOUNTS_DIR, P.POOL = self.tmp, pool
        try:
            h_get = _FakeHandler()
            self.assertTrue(WB.handle_api(P, h_get, "GET", "/api/settings/routing", {}))
            self.assertEqual(h_get.responses[0][0], 200)
            body_get = h_get.responses[0][1]
            self.assertIn("expiring-first", body_get["strategies"])
            self.assertEqual(len(body_get["expiring_accounts"]), 1)
            self.assertEqual(body_get["expiring_accounts"][0]["uid"], "u1")

            h_put = _FakeHandler(body={
                "strategy": "expiring-first",
                "expiring_window_days": 10,
                "session_affinity": True,
            })
            self.assertTrue(WB.handle_api(P, h_put, "PUT", "/api/settings/routing", {}))
            self.assertEqual(h_put.responses[0][0], 200)
            self.assertEqual(h_put.responses[0][1]["policy"]["strategy"], "expiring-first")
            self.assertEqual(h_put.responses[0][1]["policy"]["expiring_window_days"], 10)
            # Synced into limits.expiring_window_days and live pool accounts
            self.assertEqual(S.limit_value(self.tmp, "expiring_window_days"), 10)
            self.assertEqual(pool.get("u1").expiring_window_days, 10)

            h_pv = _FakeHandler(body={"model": "claude-sonnet-4-5", "realm": "cn"})
            self.assertTrue(WB.handle_api(P, h_pv, "POST", "/api/settings/routing/preview", {}))
            self.assertEqual(h_pv.responses[0][0], 200)
            members = {m["uid"]: m for m in h_pv.responses[0][1]["tiers"][0]["members"]}
            self.assertEqual(members["u1"]["share"], 100.0)
            self.assertEqual(members["u2"]["share"], 0.0)
        finally:
            P.ACCOUNTS_DIR, P.POOL = orig_dir, orig_pool


if __name__ == "__main__":
    unittest.main(verbosity=2)
