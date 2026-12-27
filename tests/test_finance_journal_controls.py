"""内存 SQLite 模拟月结。"""

import json
import sqlite3
from unittest import TestCase

from warden_agent.finance.journal_controls import (
    authorize_journal,
    init_journal_controls,
    journal_audit,
    journal_status,
    record_journal,
)

A = "ab" * 32
B = "bc" * 32
MONTH = "2026-09"


class TestJournalControls(TestCase):
    def setUp(self) -> None:
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        init_journal_controls(self.db)
        self.db.execute("BEGIN IMMEDIATE")

    def act(
        self,
        action: str,
        digest: str = A,
        *,
        actor: str = "甲",
        role: str = "maker",
        month: str = MONTH,
        book: str = "一",
    ) -> str:
        return record_journal(self.db, book, month, digest, actor, role, action)

    def close(self, digest: str = A) -> str:
        return self.act("close", digest, actor="乙", role="reviewer")

    def test_permissions(self) -> None:
        allowed = {
            "maker": {"post", "request_close", "report"},
            "reviewer": {"close", "report", "audit"},
            "auditor": {"report", "audit"},
            "admin": set(),
            "": set(),
        }
        for role, actions in allowed.items():
            for action in ("post", "request_close", "close", "report", "audit", "delete"):
                with self.subTest(role=role, action=action):
                    if action in actions:
                        authorize_journal(role, action)
                    else:
                        with self.assertRaises(PermissionError):
                            self.act(action, role=role)
        self.assertEqual(journal_audit(self.db, "一"), [])

    def test_empty_then_close_and_report(self) -> None:
        self.assertEqual(journal_status(self.db, "一", MONTH, A), "open")
        self.assertEqual(self.act("report", role="auditor"), "open")
        with self.assertRaises(ValueError):
            self.act("request_close")
        self.assertEqual(self.act("post"), "open")
        with self.assertRaises(ValueError):
            self.close()
        self.assertEqual(self.act("request_close"), "requested")
        self.assertEqual(self.act("audit", role="auditor"), "requested")
        with self.assertRaises(PermissionError):
            self.act("close", role="reviewer")
        with self.assertRaises(ValueError):
            self.act("request_close", actor="丙")
        self.assertEqual(self.close(), "closed")
        with self.assertRaises(ValueError):
            self.close()
        with self.assertRaises(ValueError):
            self.act("post", B)
        with self.assertRaises(ValueError):
            self.act("request_close")
        self.assertEqual(self.act("report"), "closed")
        self.assertEqual(self.act("audit", role="reviewer"), "closed")
        self.assertEqual(journal_status(self.db, "一", MONTH, A), "closed")
        log = journal_audit(self.db, "一")
        self.assertEqual(json.loads(json.dumps(log)), log)
        self.assertEqual([e["seq"] for e in log], list(range(1, 8)))
        self.assertEqual(log[4]["actor"], "乙")
        self.assertEqual(log[4]["action"], "close")
        self.assertEqual(log[4]["month"], MONTH)
        self.assertEqual(log[4]["digest"], A)
        self.assertEqual(log[4]["prev_hash"], log[3]["hash"])
        self.assertEqual(
            set(log[4]),
            {
                "book",
                "seq",
                "month",
                "digest",
                "actor",
                "role",
                "action",
                "at",
                "prev_hash",
                "hash",
            },
        )

    def test_repost_revokes_request_and_digest_is_bound(self) -> None:
        self.act("post")
        with self.assertRaises(ValueError):
            self.act("request_close", B)
        self.act("request_close")
        with self.assertRaises(ValueError):
            self.close(B)
        self.assertEqual(self.act("post", B), "open")
        with self.assertRaises(ValueError):
            journal_status(self.db, "一", MONTH, A)
        with self.assertRaises(ValueError):
            self.act("report", A)
        with self.assertRaises(ValueError):
            self.act("audit", A, role="auditor")
        with self.assertRaises(ValueError):
            self.close(B)
        self.act("request_close", B)
        self.act("post", B)
        with self.assertRaises(ValueError):
            self.close(B)
        self.act("request_close", B)
        self.assertEqual(self.close(B), "closed")
        with self.assertRaises(ValueError):
            journal_status(self.db, "一", MONTH, A)

    def test_book_and_month_are_independent(self) -> None:
        self.act("post")
        self.act("request_close")
        self.act("post", B, book="二")
        self.act("post", B, month="2026-10")
        self.assertEqual(journal_status(self.db, "二", MONTH, B), "open")
        self.assertEqual(journal_status(self.db, "一", "2026-10", B), "open")
        self.assertEqual(self.close(), "closed")
        self.assertEqual([e["seq"] for e in journal_audit(self.db, "二")], [1])
        self.assertEqual(len(journal_audit(self.db, "一")), 4)

    def test_invalid_metadata(self) -> None:
        for month in ("0000-01", "2026-00", "2026-13", "2026-9", "2026-09-01"):
            with self.assertRaises(ValueError):
                self.act("post", month=month)
        for digest in ("", A.upper(), A[:-1], "g" * 64):
            with self.assertRaises(ValueError):
                self.act("post", digest)
        with self.assertRaises(ValueError):
            self.act("post", book=" ")
        with self.assertRaises(ValueError):
            self.act("post", actor="甲 ")
        self.assertEqual(journal_audit(self.db, "一"), [])

    def test_tampering_blocks_reads_and_writes(self) -> None:
        self.act("post")
        self.act("request_close")
        self.act("report")
        changes = [
            "UPDATE finance_journal_audit_log SET actor='丁' WHERE seq=2",
            "UPDATE finance_journal_audit_log SET digest=X'41' WHERE seq=1",
            "UPDATE finance_journal_audit_log SET prev_hash='坏' WHERE seq=3",
            "DELETE FROM finance_journal_audit_log WHERE seq=2",
            "DELETE FROM finance_journal_audit_log WHERE seq=3",
            "DELETE FROM finance_journal_audit_log",
            "DELETE FROM finance_journal_audit_heads",
            "UPDATE finance_journal_audit_heads SET hash='坏'",
        ]
        for change in changes:
            with self.subTest(change=change):
                self.db.execute("SAVEPOINT tamper")
                self.db.execute(change)
                with self.assertRaisesRegex(ValueError, "审计链"):
                    journal_audit(self.db, "一")
                with self.assertRaisesRegex(ValueError, "审计链"):
                    journal_status(self.db, "一", MONTH, A)
                with self.assertRaisesRegex(ValueError, "审计链"):
                    self.close()
                with self.assertRaisesRegex(ValueError, "审计链"):
                    self.act("post", B)
                self.assertEqual(self.act("post", book="二"), "open")
                self.db.execute("ROLLBACK TO tamper")
                self.db.execute("RELEASE tamper")

    def test_caller_can_rollback_approval(self) -> None:
        self.act("post")
        self.act("request_close")
        self.db.commit()
        self.db.execute("BEGIN IMMEDIATE")
        self.close()
        init_journal_controls(self.db)
        self.assertTrue(self.db.in_transaction)
        self.db.rollback()
        self.assertEqual(journal_status(self.db, "一", MONTH, A), "requested")
        self.assertEqual(len(journal_audit(self.db, "一")), 2)
