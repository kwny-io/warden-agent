"""持续审计的内存 SQLite 模拟测试。"""

import json
import sqlite3
from typing import Any
from unittest import TestCase

from warden_agent.finance.risk_store import (
    init_risks,
    list_risks,
    review_risk,
    risk_history,
    save_scan,
)

A, B, C = "a" * 64, "b" * 64, "c" * 64
MONTH = "2026-09"


def finding(voucher: int = 1, cents: int = 100) -> dict[str, Any]:
    return {
        "voucher_id": voucher,
        "account": "1002",
        "code": "large",
        "问题": "金额偏离",
        "证据": {"金额分": cents, "模型分": [0.76, None]},
    }


class TestRiskStore(TestCase):
    def setUp(self) -> None:
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        init_risks(self.db)
        self.db.execute("BEGIN IMMEDIATE")

    def save(self, digest: str, *items: dict[str, Any]) -> dict[str, Any]:
        return save_scan(self.db, "甲", MONTH, digest, list(items))

    def review(self, item_id: int, status: str = "confirmed") -> dict[str, Any]:
        return review_risk(self.db, "甲", MONTH, item_id, "张", "auditor", status, "已核对")

    def test_idempotence_and_input_integrity(self) -> None:
        self.assertEqual(
            list_risks(self.db, "甲", MONTH), {"digest": "", "items": [], "history": 0}
        )
        first = self.save(A, finding(), finding(2))
        self.assertEqual(self.save(A, finding(2), finding()), first)
        with self.assertRaises(ValueError):
            self.save(A, finding(), finding(2, 105))
        self.save(B)
        with self.assertRaises(ValueError):
            self.save(A, finding())
        self.assertEqual(len(risk_history(self.db, "甲", MONTH)), 2)
        self.assertEqual(list_risks(self.db, "甲", MONTH)["items"], [])

    def test_feedback_and_evidence_lifecycle(self) -> None:
        original = self.save(A, finding(), finding(2), finding(3))["items"]
        reviewed = [
            self.review(item["id"], decision)
            for item, decision in zip(
                original, ("confirmed", "normal", "false_positive"), strict=True
            )
        ]
        self.assertEqual(self.save(A, finding(), finding(2), finding(3))["items"], reviewed)
        items = self.save(B, finding(), finding(2, 101))["items"]
        self.assertEqual(items[0], reviewed[0])
        self.assertEqual(items[1]["status"], "pending")
        self.assertNotEqual(items[1]["id"], original[1]["id"])
        self.assertEqual(len(items), 2)
        restored = self.save(C, finding(3))["items"][0]
        self.assertEqual(restored["status"], "pending")
        self.assertNotEqual(restored["id"], original[2]["id"])
        history = risk_history(self.db, "甲", MONTH)
        self.assertEqual(json.loads(json.dumps(history)), history)
        self.assertEqual([row["seq"] for row in history], list(range(1, 7)))
        self.assertEqual(history[0]["items"], original)
        self.assertEqual(history[2]["item"], reviewed[1])
        self.assertEqual(history[3]["item"]["status"], "false_positive")

    def test_scope_expiry_and_authorization(self) -> None:
        item_id = self.save(A, finding())["items"][0]["id"]
        self.assertGreater(item_id, 0)
        for book, month in (("乙", MONTH), ("甲", "2026-10")):
            other = save_scan(self.db, book, month, A, [finding()])
            self.assertNotEqual(other["items"][0]["id"], item_id)
            with self.assertRaises(ValueError):
                review_risk(self.db, book, month, item_id, "张", "auditor", "normal", "核实")
        with self.assertRaises(PermissionError):
            review_risk(self.db, "甲", MONTH, item_id, "张", "reviewer", "normal", "核实")
        with self.assertRaises(ValueError):
            review_risk(self.db, "甲", MONTH, item_id, "张", "auditor", "normal", " ")
        with self.assertRaises(ValueError):
            self.review(item_id, "pending")
        self.save(B, finding(1, 102))
        with self.assertRaises(ValueError):
            self.review(item_id)
        active = list_risks(self.db, "甲", MONTH)["items"][0]["id"]
        self.review(active)
        with self.assertRaises(ValueError):
            self.review(active)

    def test_equal_findings_do_not_share_feedback(self) -> None:
        items = self.save(A, finding(), finding())["items"]
        self.assertNotEqual(items[0]["id"], items[1]["id"])
        self.review(items[0]["id"])
        new = self.save(B, finding(), finding())["items"]
        self.assertEqual([row["status"] for row in new], ["confirmed", "pending"])

    def test_invalid_data(self) -> None:
        for invalid in ({"voucher_id": True}, {"account": 1}, {"问题": ""}, {"分": float("nan")}):
            with self.assertRaises(ValueError):
                self.save(A, finding(), {**finding(), **invalid})
        with self.assertRaises(ValueError):
            self.save("A" * 64, finding())
        with self.assertRaises(ValueError):
            save_scan(self.db, "甲", "2026-13", A, [])
        self.assertEqual(risk_history(self.db, "甲", MONTH), [])

    def test_corruption_is_detected(self) -> None:
        item_id = self.save(A, finding())["items"][0]["id"]
        self.review(item_id)
        for sql in (
            "UPDATE finance_risk_events SET payload='{}' WHERE seq=1",
            "UPDATE finance_risk_events SET payload='{}' WHERE seq=2",
            "DELETE FROM finance_risk_events WHERE seq=2",
            "DELETE FROM finance_risk_events",
            "DELETE FROM finance_risk_heads",
            "UPDATE finance_risk_heads SET hash='bad'",
        ):
            with self.subTest(sql=sql):
                self.db.execute("SAVEPOINT change")
                self.db.execute(sql)
                with self.assertRaises(ValueError):
                    risk_history(self.db, "甲", MONTH)
                with self.assertRaises(ValueError):
                    list_risks(self.db, "甲", MONTH)
                with self.assertRaises(ValueError):
                    self.save(B)
                self.db.execute("ROLLBACK TO change")
                self.db.execute("RELEASE change")

    def test_rollback_preserves_previous_scan(self) -> None:
        initial = self.save(A, finding())
        self.db.commit()
        self.db.execute("BEGIN IMMEDIATE")
        self.review(initial["items"][0]["id"])
        self.save(B, finding(2))
        init_risks(self.db)
        self.assertTrue(self.db.in_transaction)
        self.db.rollback()
        self.assertEqual(list_risks(self.db, "甲", MONTH), initial)
