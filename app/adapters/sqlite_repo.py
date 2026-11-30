"""SQLite implementation of the Repository port. The only module that executes SQL."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import date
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
    Enrollment,
    IntakeOutcome,
    Invoice,
    InvoiceKind,
    InvoiceStatus,
    Money,
    PurchaseOrder,
    ReasonCode,
    UtilityBill,
    VendorAccount,
)


def connect(path: str, *, check_same_thread: bool = True) -> sqlite3.Connection:
    """Open a connection with FKs on, explicit transactions, and the schema applied if missing."""
    conn = sqlite3.connect(path, isolation_level=None, check_same_thread=check_same_thread)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", ("invoices",)
    ).fetchone()
    if exists is None:
        schema = resources.files("app.adapters").joinpath("schema.sql").read_text(encoding="utf-8")
        conn.executescript(schema)
    return conn


SEED_TIMESTAMP: Final = "2026-01-01T00:00:00+00:00"
DEMO_OPENING_BALANCES: Final[dict[str, int]] = {
    "USD": 2_000_000,
    "ARS": 100_000_000,
}


def load_seed(
    conn: sqlite3.Connection,
    opening_balances: Mapping[str, int] | None = None,
) -> None:
    seed = resources.files("app.adapters").joinpath("seed.sql").read_text(encoding="utf-8")
    conn.executescript(seed)
    balances = opening_balances if opening_balances is not None else DEMO_OPENING_BALANCES
    for currency, opening_cents in balances.items():
        conn.execute(
            "INSERT INTO operating_accounts (currency, opening_balance_cents, created_at) "
            "VALUES (?, ?, ?)",
            (currency, opening_cents, SEED_TIMESTAMP),
        )


def _dumps(value: dict[str, Any]) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


_SQL_LIST_INVOICES_ALL = (
    "SELECT i.invoice_id, i.kind, v.legal_name, i.amount_cents, i.currency, i.status "
    "FROM invoices i JOIN vendors v ON i.vendor_id = v.vendor_id ORDER BY i.invoice_id ASC LIMIT ?"
)
_SQL_LIST_INVOICES_STATUS = (
    "SELECT i.invoice_id, i.kind, v.legal_name, i.amount_cents, i.currency, i.status "
    "FROM invoices i JOIN vendors v ON i.vendor_id = v.vendor_id WHERE i.status = ? "
    "ORDER BY i.invoice_id ASC LIMIT ?"
)
_SQL_LIST_INVOICES_NEEDS_REVIEW = (
    "SELECT i.invoice_id, i.kind, v.legal_name, i.amount_cents, i.currency, i.status "
    "FROM invoices i JOIN vendors v ON i.vendor_id = v.vendor_id "
    "WHERE i.status IN ('PENDING_HUMAN_INPUT', 'IN_REVIEW') ORDER BY i.invoice_id ASC LIMIT ?"
)


def _invoice(row: sqlite3.Row) -> Invoice:
    return Invoice(
        invoice_id=row["invoice_id"],
        vendor_id=row["vendor_id"],
        po_number=row["po_number"],
        amount=Money(row["amount_cents"], row["currency"]),
        status=InvoiceStatus(row["status"]),
        raw_text=row["raw_text"],
        kind=InvoiceKind(row["kind"]),
    )


def _utility_bill(row: sqlite3.Row) -> UtilityBill:
    due_2 = date.fromisoformat(row["due_date_2"]) if row["due_date_2"] else None
    amt_2 = (
        Money(row["amount_due_2_cents"], "ARS") if row["amount_due_2_cents"] is not None else None
    )
    return UtilityBill(
        invoice_id=row["invoice_id"],
        customer_ref=row["customer_ref"],
        billing_period=row["billing_period"],
        due_date_1=date.fromisoformat(row["due_date_1"]),
        due_date_2=due_2,
        amount_due_2=amt_2,
    )


def _enrollment(row: sqlite3.Row) -> Enrollment:
    return Enrollment(
        enrollment_id=row["enrollment_id"],
        vendor_id=row["vendor_id"],
        customer_ref=row["customer_ref"],
        reference_amount=Money(row["reference_amount_cents"], row["currency"]),
        is_verified=bool(row["is_verified"]),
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
            "SELECT invoice_id, vendor_id, po_number, amount_cents, currency, "
            "status, raw_text, kind FROM invoices WHERE invoice_id = ?",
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
            "SELECT payment_id, idempotency_key, request_fingerprint, invoice_id, "
            "COALESCE(account_id, enrollment_id) AS account_id, amount_cents, currency, "
            "run_id, created_at FROM payments WHERE idempotency_key = ?",
            (idempotency_key,),
        ).fetchone()
        return _payment(row) if row else None

    def get_payment_by_invoice(self, invoice_id: str) -> Payment | None:
        row = self._conn.execute(
            "SELECT payment_id, idempotency_key, request_fingerprint, invoice_id, "
            "COALESCE(account_id, enrollment_id) AS account_id, amount_cents, currency, "
            "run_id, created_at FROM payments WHERE invoice_id = ?",
            (invoice_id,),
        ).fetchone()
        return _payment(row) if row else None

    def insert_payment_with_ledger(self, payment: Payment, entries: Sequence[LedgerEntry]) -> None:
        account_col = payment.account_id if payment.account_id.startswith("ACC-") else None
        enrollment_col = payment.account_id if payment.account_id.startswith("ENR-") else None
        try:
            self._conn.execute(
                "INSERT INTO payments (payment_id, idempotency_key, request_fingerprint, "
                "invoice_id, account_id, enrollment_id, amount_cents, currency, run_id, "
                "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    payment.payment_id,
                    payment.idempotency_key,
                    payment.request_fingerprint,
                    payment.invoice_id,
                    account_col,
                    enrollment_col,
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
            "SELECT payment_id, idempotency_key, request_fingerprint, invoice_id, "
            "COALESCE(account_id, enrollment_id) AS account_id, amount_cents, currency, "
            "run_id, created_at FROM payments WHERE invoice_id = ? ORDER BY created_at, payment_id",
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
            "SELECT payment_id, idempotency_key, request_fingerprint, invoice_id, "
            "COALESCE(account_id, enrollment_id) AS account_id, amount_cents, currency, "
            "run_id, created_at FROM payments ORDER BY created_at, payment_id"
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

    def get_vendor(self, vendor_id: str) -> tuple[str, str, str, str | None] | None:
        row = self._conn.execute(
            "SELECT vendor_id, legal_name, kind, cuit FROM vendors WHERE vendor_id = ?",
            (vendor_id,),
        ).fetchone()
        if row is None:
            return None
        return (
            str(row["vendor_id"]),
            str(row["legal_name"]),
            str(row["kind"]),
            str(row["cuit"]) if row["cuit"] is not None else None,
        )

    def get_vendor_by_cuit(self, cuit: str) -> tuple[str, str, str, str | None] | None:
        row = self._conn.execute(
            "SELECT vendor_id, legal_name, kind, cuit FROM vendors WHERE cuit = ?",
            (cuit,),
        ).fetchone()
        if row is None:
            return None
        return (
            str(row["vendor_id"]),
            str(row["legal_name"]),
            str(row["kind"]),
            str(row["cuit"]) if row["cuit"] is not None else None,
        )

    def insert_vendor(self, vendor_id: str, legal_name: str, kind: str, cuit: str | None) -> None:
        try:
            self._conn.execute(
                "INSERT INTO vendors (vendor_id, legal_name, kind, cuit) VALUES (?, ?, ?, ?)",
                (vendor_id, legal_name, kind, cuit),
            )
        except sqlite3.IntegrityError as exc:
            raise DuplicateRecord(f"vendor write rejected by constraint: {exc}") from exc

    def get_utility_bill(self, invoice_id: str) -> UtilityBill | None:
        row = self._conn.execute(
            "SELECT invoice_id, customer_ref, billing_period, due_date_1, "
            "due_date_2, amount_due_2_cents FROM utility_bills WHERE invoice_id = ?",
            (invoice_id,),
        ).fetchone()
        return _utility_bill(row) if row else None

    def insert_utility_bill(self, bill: UtilityBill) -> None:
        try:
            self._conn.execute(
                "INSERT INTO utility_bills (invoice_id, customer_ref, billing_period, due_date_1, "
                "due_date_2, amount_due_2_cents) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    bill.invoice_id,
                    bill.customer_ref,
                    bill.billing_period,
                    bill.due_date_1.isoformat(),
                    bill.due_date_2.isoformat() if bill.due_date_2 else None,
                    bill.amount_due_2.cents if bill.amount_due_2 else None,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise DuplicateRecord(f"utility_bill write rejected by constraint: {exc}") from exc

    def list_enrollments(self, vendor_id: str) -> list[Enrollment]:
        rows = self._conn.execute(
            "SELECT enrollment_id, vendor_id, customer_ref, reference_amount_cents, "
            "currency, is_verified FROM biller_enrollments WHERE vendor_id = ? "
            "ORDER BY enrollment_id",
            (vendor_id,),
        ).fetchall()
        return [_enrollment(r) for r in rows]

    def get_enrollment(self, enrollment_id: str) -> Enrollment | None:
        row = self._conn.execute(
            "SELECT enrollment_id, vendor_id, customer_ref, reference_amount_cents, "
            "currency, is_verified FROM biller_enrollments WHERE enrollment_id = ?",
            (enrollment_id,),
        ).fetchone()
        return _enrollment(row) if row else None

    def get_enrollment_by_ref(self, vendor_id: str, customer_ref: str) -> Enrollment | None:
        row = self._conn.execute(
            "SELECT enrollment_id, vendor_id, customer_ref, reference_amount_cents, "
            "currency, is_verified FROM biller_enrollments WHERE vendor_id = ? "
            "AND customer_ref = ?",
            (vendor_id, customer_ref),
        ).fetchone()
        return _enrollment(row) if row else None

    def insert_enrollment(self, enrollment: Enrollment, created_at: str) -> None:
        try:
            self._conn.execute(
                "INSERT INTO biller_enrollments (enrollment_id, vendor_id, customer_ref, "
                "reference_amount_cents, currency, is_verified, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    enrollment.enrollment_id,
                    enrollment.vendor_id,
                    enrollment.customer_ref,
                    enrollment.reference_amount.cents,
                    enrollment.reference_amount.currency,
                    1 if enrollment.is_verified else 0,
                    created_at,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise DuplicateRecord(f"biller_enrollment write rejected by constraint: {exc}") from exc

    def has_utility_bill_for_period(
        self, vendor_id: str, customer_ref: str, billing_period: str
    ) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM invoices i JOIN utility_bills ub ON i.invoice_id = ub.invoice_id "
            "WHERE i.vendor_id = ? AND ub.customer_ref = ? AND ub.billing_period = ?",
            (vendor_id, customer_ref, billing_period),
        ).fetchone()
        return row is not None

    def list_recent_payments_for_enrollment(
        self, enrollment_id: str, limit: int = 3
    ) -> tuple[int, ...]:
        rows = self._conn.execute(
            "SELECT amount_cents FROM payments WHERE enrollment_id = ? "
            "ORDER BY created_at DESC, payment_id DESC LIMIT ?",
            (enrollment_id, limit),
        ).fetchall()
        return tuple(int(r["amount_cents"]) for r in rows)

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
                "updated_at, kind) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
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
                    str(invoice.kind),
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise DuplicateRecord(f"invoice write rejected by constraint: {exc}") from exc

    def list_invoices(
        self,
        *,
        view: str = "ALL",
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        if view == "OPEN":
            rows = self._conn.execute(_SQL_LIST_INVOICES_STATUS, ("RECEIVED", limit)).fetchall()
        elif view == "PAID":
            rows = self._conn.execute(_SQL_LIST_INVOICES_STATUS, ("PAID", limit)).fetchall()
        elif view == "NEEDS_REVIEW":
            rows = self._conn.execute(_SQL_LIST_INVOICES_NEEDS_REVIEW, (limit,)).fetchall()
        else:
            rows = self._conn.execute(_SQL_LIST_INVOICES_ALL, (limit,)).fetchall()

        return [
            {
                "invoice_id": row[0],
                "kind": row[1],
                "vendor_name": row[2],
                "amount_cents": row[3],
                "currency": row[4],
                "status": row[5],
            }
            for row in rows
        ]
