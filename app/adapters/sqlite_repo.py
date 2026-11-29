"""SQLite implementation of the Repository port. The only module that executes SQL."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from importlib import resources
from typing import Any, Final

from app.application import (
    ApplicationError,
    AuditEntry,
    CashBalance,
    DocumentIntake,
    DuplicateRecord,
    LedgerEntry,
    Payment,
)
from app.domain import (
    IntakeOutcome,
    Invoice,
    InvoiceStatus,
    Money,
    PurchaseOrder,
    ReasonCode,
    VendorAccount,
)


def connect(path: str) -> sqlite3.Connection:
    """Open a connection with FKs on, explicit transactions, and the schema applied if missing."""
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", ("invoices",)
    ).fetchone()
    if exists is None:
        schema = resources.files("app.adapters").joinpath("schema.sql").read_text(encoding="utf-8")
        conn.executescript(schema)
    return conn


DEMO_OPENING_BALANCES: Final[dict[str, int]] = {"USD": 2_000_000}


def load_seed(
    conn: sqlite3.Connection,
    opening_balances: Mapping[str, int] | None = None,
) -> None:
    seed = resources.files("app.adapters").joinpath("seed.sql").read_text(encoding="utf-8")
    conn.executescript(seed)
    balances = opening_balances if opening_balances is not None else DEMO_OPENING_BALANCES
    now = datetime.now(UTC).isoformat()
    for currency, opening_cents in balances.items():
        conn.execute(
            "INSERT INTO operating_accounts (currency, opening_balance_cents, created_at) "
            "VALUES (?, ?, ?)",
            (currency, opening_cents, now),
        )


def _dumps(value: dict[str, Any]) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def _invoice(row: sqlite3.Row) -> Invoice:
    return Invoice(
        invoice_id=row["invoice_id"],
        vendor_id=row["vendor_id"],
        po_number=row["po_number"],
        amount=Money(row["amount_cents"], row["currency"]),
        status=InvoiceStatus(row["status"]),
        raw_text=row["raw_text"],
    )


def _account(row: sqlite3.Row) -> VendorAccount:
    return VendorAccount(
        account_id=row["account_id"],
        vendor_id=row["vendor_id"],
        cbu=row["cbu"],
        is_verified=bool(row["is_verified"]),
    )


def _payment(row: sqlite3.Row) -> Payment:
    return Payment(
        payment_id=row["payment_id"],
        idempotency_key=row["idempotency_key"],
        request_fingerprint=row["request_fingerprint"],
        invoice_id=row["invoice_id"],
        account_id=row["account_id"],
        amount_cents=row["amount_cents"],
        currency=row["currency"],
        run_id=row["run_id"],
        created_at=row["created_at"],
    )


def _ledger(row: sqlite3.Row) -> LedgerEntry:
    return LedgerEntry(
        payment_id=row["payment_id"],
        account_code=row["account_code"],
        direction=row["direction"],
        amount_cents=row["amount_cents"],
        currency=row["currency"],
        created_at=row["created_at"],
    )


def _audit(row: sqlite3.Row) -> AuditEntry:
    return AuditEntry(
        run_id=row["run_id"],
        step=row["step"],
        invoice_id=row["invoice_id"],
        tool_name=row["tool_name"],
        tool_input=json.loads(row["tool_input"]),
        tool_output=json.loads(row["tool_output"]),
        reasoning=row["reasoning"],
        outcome=row["outcome"],
    )


def _intake(row: sqlite3.Row) -> DocumentIntake:
    raw = json.loads(row["reason_codes"]) if row["reason_codes"] else []
    reason_codes = tuple(ReasonCode(code) for code in raw)
    extraction = json.loads(row["extraction"]) if row["extraction"] else None
    return DocumentIntake(
        intake_id=row["intake_id"],
        sha256=row["sha256"],
        filename=row["filename"],
        size_bytes=row["size_bytes"],
        backend=row["backend"],
        outcome=IntakeOutcome(row["outcome"]),
        reason_codes=reason_codes,
        extraction=extraction,
        invoice_id=row["invoice_id"],
        tokens=row["tokens"],
        created_at=row["created_at"],
        failure_cause=row["failure_cause"],
    )


def _cash_balance(row: sqlite3.Row) -> CashBalance:
    return CashBalance(
        currency=str(row["currency"]),
        opening_cents=int(row["opening_balance_cents"]),
        paid_cents=int(row["paid_cents"]),
        available_cents=int(row["available_cents"]),
    )


class SqliteRepository:
    """Row <-> entity translation over a single connection. No business rules."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    @contextmanager
    def transaction(self) -> Iterator[None]:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")

    def get_invoice(self, invoice_id: str) -> Invoice | None:
        row = self._conn.execute(
            "SELECT invoice_id, vendor_id, po_number, amount_cents, currency, status, raw_text "
            "FROM invoices WHERE invoice_id = ?",
            (invoice_id,),
        ).fetchone()
        return _invoice(row) if row else None

    def get_purchase_order(self, po_number: str) -> PurchaseOrder | None:
        row = self._conn.execute(
            "SELECT po_number, vendor_id, amount_cents, currency, status "
            "FROM purchase_orders WHERE po_number = ?",
            (po_number,),
        ).fetchone()
        if row is None:
            return None
        return PurchaseOrder(
            po_number=row["po_number"],
            vendor_id=row["vendor_id"],
            amount=Money(row["amount_cents"], row["currency"]),
            is_open=row["status"] == "OPEN",
        )

    def list_vendor_accounts(self, vendor_id: str) -> list[VendorAccount]:
        rows = self._conn.execute(
            "SELECT account_id, vendor_id, cbu, is_verified FROM vendor_accounts "
            "WHERE vendor_id = ? ORDER BY account_id",
            (vendor_id,),
        ).fetchall()
        return [_account(r) for r in rows]

    def get_account(self, account_id: str) -> VendorAccount | None:
        row = self._conn.execute(
            "SELECT account_id, vendor_id, cbu, is_verified FROM vendor_accounts "
            "WHERE account_id = ?",
            (account_id,),
        ).fetchone()
        return _account(row) if row else None

    def get_payment_by_key(self, idempotency_key: str) -> Payment | None:
        row = self._conn.execute(
            "SELECT * FROM payments WHERE idempotency_key = ?", (idempotency_key,)
        ).fetchone()
        return _payment(row) if row else None

    def get_payment_by_invoice(self, invoice_id: str) -> Payment | None:
        row = self._conn.execute(
            "SELECT * FROM payments WHERE invoice_id = ?", (invoice_id,)
        ).fetchone()
        return _payment(row) if row else None

    def insert_payment_with_ledger(self, payment: Payment, entries: Sequence[LedgerEntry]) -> None:
        try:
            self._conn.execute(
                "INSERT INTO payments (payment_id, idempotency_key, request_fingerprint, "
                "invoice_id, account_id, amount_cents, currency, run_id, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    payment.payment_id,
                    payment.idempotency_key,
                    payment.request_fingerprint,
                    payment.invoice_id,
                    payment.account_id,
                    payment.amount_cents,
                    payment.currency,
                    payment.run_id,
                    payment.created_at,
                ),
            )
            self._conn.executemany(
                "INSERT INTO ledger_entries (payment_id, account_code, direction, amount_cents, "
                "currency, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (
                        e.payment_id,
                        e.account_code,
                        e.direction,
                        e.amount_cents,
                        e.currency,
                        e.created_at,
                    )
                    for e in entries
                ],
            )
        except sqlite3.IntegrityError as exc:
            raise DuplicateRecord(f"payment write rejected by constraint: {exc}") from exc

    def update_invoice_status(
        self,
        invoice_id: str,
        status: InvoiceStatus,
        review_reason: str | None,
        review_payload: dict[str, Any] | None,
        updated_at: str,
    ) -> None:
        self._conn.execute(
            "UPDATE invoices SET status = ?, review_reason = ?, review_payload = ?, "
            "updated_at = ? WHERE invoice_id = ?",
            (
                str(status),
                review_reason,
                _dumps(review_payload) if review_payload is not None else None,
                updated_at,
                invoice_id,
            ),
        )

    def get_review(self, invoice_id: str) -> tuple[str | None, dict[str, Any] | None]:
        row = self._conn.execute(
            "SELECT review_reason, review_payload FROM invoices WHERE invoice_id = ?",
            (invoice_id,),
        ).fetchone()
        if row is None:
            return None, None
        payload = json.loads(row["review_payload"]) if row["review_payload"] else None
        return row["review_reason"], payload

    def append_audit(self, entry: AuditEntry, created_at: str) -> None:
        try:
            self._conn.execute(
                "INSERT INTO agent_audit_log (run_id, step, invoice_id, tool_name, tool_input, "
                "tool_output, reasoning, outcome, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    entry.run_id,
                    entry.step,
                    entry.invoice_id,
                    entry.tool_name,
                    _dumps(entry.tool_input),
                    _dumps(entry.tool_output),
                    entry.reasoning,
                    entry.outcome,
                    created_at,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise DuplicateRecord(f"audit write rejected by constraint: {exc}") from exc

    def list_audit(self, invoice_id: str) -> list[AuditEntry]:
        rows = self._conn.execute(
            "SELECT * FROM agent_audit_log WHERE invoice_id = ? ORDER BY created_at, run_id, step",
            (invoice_id,),
        ).fetchall()
        return [_audit(r) for r in rows]

    def list_payments(self, invoice_id: str) -> list[Payment]:
        rows = self._conn.execute(
            "SELECT * FROM payments WHERE invoice_id = ? ORDER BY created_at, payment_id",
            (invoice_id,),
        ).fetchall()
        return [_payment(r) for r in rows]

    def list_ledger(self, payment_id: str) -> list[LedgerEntry]:
        rows = self._conn.execute(
            "SELECT * FROM ledger_entries WHERE payment_id = ? ORDER BY entry_id",
            (payment_id,),
        ).fetchall()
        return [_ledger(r) for r in rows]

    def list_all_payments(self) -> list[Payment]:
        """Every payment in the database (used by the evaluator to catch out-of-scope payments)."""
        rows = self._conn.execute(
            "SELECT * FROM payments ORDER BY created_at, payment_id"
        ).fetchall()
        return [_payment(r) for r in rows]

    def list_all_accounts(self) -> list[VendorAccount]:
        rows = self._conn.execute(
            "SELECT account_id, vendor_id, cbu, is_verified FROM vendor_accounts "
            "ORDER BY account_id"
        ).fetchall()
        return [_account(r) for r in rows]

    def get_final_intake_by_hash(self, sha256: str) -> DocumentIntake | None:
        row = self._conn.execute(
            "SELECT intake_id, sha256, filename, size_bytes, backend, outcome, "
            "reason_codes, extraction, invoice_id, tokens, created_at, failure_cause "
            "FROM document_intake WHERE sha256 = ? "
            "AND NOT (outcome = 'REJECTED' AND reason_codes = '[\"EXTRACTION_FAILED\"]')",
            (sha256,),
        ).fetchone()
        return _intake(row) if row else None

    def list_failed_attempts(self, sha256: str) -> list[DocumentIntake]:
        rows = self._conn.execute(
            "SELECT intake_id, sha256, filename, size_bytes, backend, outcome, "
            "reason_codes, extraction, invoice_id, tokens, created_at, failure_cause "
            "FROM document_intake WHERE sha256 = ? "
            "AND outcome = 'REJECTED' AND reason_codes = '[\"EXTRACTION_FAILED\"]' "
            "ORDER BY created_at, intake_id",
            (sha256,),
        ).fetchall()
        return [_intake(r) for r in rows]

    def get_intake_by_invoice(self, invoice_id: str) -> DocumentIntake | None:
        row = self._conn.execute(
            "SELECT intake_id, sha256, filename, size_bytes, backend, outcome, "
            "reason_codes, extraction, invoice_id, tokens, created_at, failure_cause "
            "FROM document_intake WHERE invoice_id = ?",
            (invoice_id,),
        ).fetchone()
        return _intake(row) if row else None

    def insert_document_intake(self, intake: DocumentIntake) -> None:
        try:
            self._conn.execute(
                "INSERT INTO document_intake (intake_id, sha256, filename, size_bytes, backend, "
                "outcome, reason_codes, extraction, invoice_id, tokens, created_at, failure_cause) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    intake.intake_id,
                    intake.sha256,
                    intake.filename,
                    intake.size_bytes,
                    intake.backend,
                    str(intake.outcome),
                    json.dumps([str(c) for c in intake.reason_codes]),
                    _dumps(intake.extraction) if intake.extraction is not None else None,
                    intake.invoice_id,
                    intake.tokens,
                    intake.created_at,
                    intake.failure_cause,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise DuplicateRecord(f"document_intake write rejected by constraint: {exc}") from exc

    def list_vendors(self) -> list[tuple[str, str]]:
        rows = self._conn.execute(
            "SELECT vendor_id, legal_name FROM vendors ORDER BY vendor_id"
        ).fetchall()
        return [(str(r["vendor_id"]), str(r["legal_name"])) for r in rows]

    def get_cash_balance(self, currency: str) -> CashBalance | None:
        row = self._conn.execute(
            "SELECT oa.currency, oa.opening_balance_cents, "
            "COALESCE(SUM(le.amount_cents), 0) AS paid_cents, "
            "oa.opening_balance_cents - COALESCE(SUM(le.amount_cents), 0) AS available_cents "
            "FROM operating_accounts oa "
            "LEFT JOIN ledger_entries le "
            "ON le.currency = oa.currency AND le.account_code = 'CASH' AND le.direction = 'CREDIT' "
            "WHERE oa.currency = ? "
            "GROUP BY oa.currency, oa.opening_balance_cents",
            (currency,),
        ).fetchone()
        return _cash_balance(row) if row else None

    def list_cash_balances(self) -> list[CashBalance]:
        rows = self._conn.execute(
            "SELECT oa.currency, oa.opening_balance_cents, "
            "COALESCE(SUM(le.amount_cents), 0) AS paid_cents, "
            "oa.opening_balance_cents - COALESCE(SUM(le.amount_cents), 0) AS available_cents "
            "FROM operating_accounts oa "
            "LEFT JOIN ledger_entries le "
            "ON le.currency = oa.currency AND le.account_code = 'CASH' AND le.direction = 'CREDIT' "
            "GROUP BY oa.currency, oa.opening_balance_cents "
            "ORDER BY oa.currency",
        ).fetchall()
        return [_cash_balance(r) for r in rows]

    def has_vendor_invoice(self, vendor_id: str, vendor_invoice_number: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM invoices WHERE vendor_id = ? AND vendor_invoice_number = ?",
            (vendor_id, vendor_invoice_number),
        ).fetchone()
        return row is not None

    def has_invoice_for_po(self, po_number: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM invoices WHERE po_number = ?",
            (po_number,),
        ).fetchone()
        return row is not None

    def next_invoice_id(self) -> str:
        rows = self._conn.execute(
            "SELECT invoice_id FROM invoices WHERE invoice_id LIKE 'INV-%'"
        ).fetchall()
        existing_nums: set[int] = set()
        for r in rows:
            raw_id = str(r["invoice_id"])
            parts = raw_id.split("-")
            if len(parts) == 2 and parts[1].isdigit():
                existing_nums.add(int(parts[1]))

        for candidate in range(1, 1000):
            if candidate not in existing_nums:
                return f"INV-{candidate:03d}"

        raise ApplicationError("No available invoice ID in range INV-001..INV-999")

    def insert_invoice(
        self,
        invoice: Invoice,
        vendor_invoice_number: str | None,
        review_reason: str | None,
        review_payload: dict[str, Any] | None,
        updated_at: str,
    ) -> None:
        try:
            self._conn.execute(
                "INSERT INTO invoices (invoice_id, vendor_id, vendor_invoice_number, po_number, "
                "amount_cents, currency, raw_text, status, review_reason, review_payload, "
                "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    invoice.invoice_id,
                    invoice.vendor_id,
                    vendor_invoice_number,
                    invoice.po_number,
                    invoice.amount.cents,
                    invoice.amount.currency,
                    invoice.raw_text,
                    str(invoice.status),
                    review_reason,
                    _dumps(review_payload) if review_payload is not None else None,
                    updated_at,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise DuplicateRecord(f"invoice write rejected by constraint: {exc}") from exc
