"""Use cases over the domain: transactions, idempotency, review tickets and audit trail."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, Protocol

from app.domain import (
    AUTO_APPROVAL_LIMIT_CENTS,
    AccountResolution,
    Action,
    Decision,
    ExtractedInvoice,
    IntakeOutcome,
    Invoice,
    InvoiceStatus,
    PolicyViolation,
    PurchaseOrder,
    ReasonCode,
    VendorAccount,
    assess_intake,
    decide,
    mask_account_numbers,
    normalize_party_name,
    resolve_payable_account,
    transition,
)


class ApplicationError(Exception):
    """Base error for application-level failures."""


class NotFound(ApplicationError):
    """Referenced entity does not exist."""


class IdempotencyConflict(ApplicationError):
    """Idempotency key reused with a different request fingerprint."""


class DuplicateRecord(ApplicationError):
    """A uniqueness constraint rejected a write (raised by the repository)."""


@dataclass(frozen=True, slots=True)
class PaymentCommand:
    idempotency_key: str
    invoice_id: str
    account_id: str
    run_id: str | None


@dataclass(frozen=True, slots=True)
class PaymentReceipt:
    payment_id: str
    invoice_id: str
    account_id: str
    amount_cents: int
    currency: str
    idempotency_key: str
    replayed: bool


@dataclass(frozen=True, slots=True)
class Payment:
    payment_id: str
    idempotency_key: str
    request_fingerprint: str
    invoice_id: str
    account_id: str
    amount_cents: int
    currency: str
    run_id: str | None
    created_at: str


@dataclass(frozen=True, slots=True)
class LedgerEntry:
    payment_id: str
    account_code: str
    direction: str
    amount_cents: int
    currency: str
    created_at: str


@dataclass(frozen=True, slots=True)
class ReviewTicket:
    invoice_id: str
    status: InvoiceStatus
    reason_codes: tuple[ReasonCode, ...]
    payload: dict[str, Any]


@dataclass(frozen=True, slots=True)
class AuditEntry:
    run_id: str
    step: int
    invoice_id: str
    tool_name: str
    tool_input: dict[str, Any]
    tool_output: dict[str, Any]
    reasoning: str
    outcome: str


@dataclass(frozen=True, slots=True)
class Extraction:
    invoice: ExtractedInvoice
    backend: str
    tokens: int


class DocumentExtractor(Protocol):
    def extract(self, pdf: bytes, filename: str) -> Extraction: ...


@dataclass(frozen=True, slots=True)
class IntakeReceipt:
    intake_id: str
    sha256: str
    outcome: IntakeOutcome
    reasons: tuple[ReasonCode, ...]
    invoice_id: str | None
    replayed: bool
    failure_cause: str | None = None


@dataclass(frozen=True, slots=True)
class DocumentIntake:
    intake_id: str
    sha256: str
    filename: str
    size_bytes: int
    backend: str
    outcome: IntakeOutcome
    reason_codes: tuple[ReasonCode, ...]
    extraction: dict[str, Any] | None
    invoice_id: str | None
    tokens: int
    created_at: str
    failure_cause: str | None = None


@dataclass(frozen=True, slots=True)
class IntakeInfo:
    filename: str
    sha256: str
    backend: str
    outcome: IntakeOutcome
    reasons: tuple[ReasonCode, ...]
    created_at: str
    failure_cause: str | None = None


@dataclass(frozen=True, slots=True)
class AuditTrail:
    invoice: Invoice
    runs: list[list[AuditEntry]]
    payments: list[Payment]
    ledger: list[LedgerEntry]
    review: ReviewTicket | None
    intake: IntakeInfo | None = None


@dataclass(frozen=True, slots=True)
class CashBalance:
    currency: str
    opening_cents: int
    paid_cents: int
    available_cents: int


MAX_DOCUMENT_BYTES: Final[int] = 5_000_000
MAX_EXTRACTION_ATTEMPTS: Final[int] = 3


class Clock(Protocol):
    def now(self) -> datetime: ...


class Repository(Protocol):
    """Persistence port. Translates rows <-> entities; holds no business rules."""

    def transaction(self) -> AbstractContextManager[None]: ...
    def get_invoice(self, invoice_id: str) -> Invoice | None: ...
    def get_purchase_order(self, po_number: str) -> PurchaseOrder | None: ...
    def list_vendor_accounts(self, vendor_id: str) -> list[VendorAccount]: ...
    def get_account(self, account_id: str) -> VendorAccount | None: ...
    def get_payment_by_key(self, idempotency_key: str) -> Payment | None: ...
    def get_payment_by_invoice(self, invoice_id: str) -> Payment | None: ...
    def insert_payment_with_ledger(self, payment: Payment, entries: Sequence[LedgerEntry]) -> None:
        """Raises DuplicateRecord on a uniqueness violation."""

    def update_invoice_status(
        self,
        invoice_id: str,
        status: InvoiceStatus,
        review_reason: str | None,
        review_payload: dict[str, Any] | None,
        updated_at: str,
    ) -> None: ...
    def get_review(self, invoice_id: str) -> tuple[str | None, dict[str, Any] | None]: ...
    def append_audit(self, entry: AuditEntry, created_at: str) -> None:
        """Raises DuplicateRecord if (run_id, step) already exists."""

    def list_audit(self, invoice_id: str) -> list[AuditEntry]: ...
    def list_payments(self, invoice_id: str) -> list[Payment]: ...
    def list_ledger(self, payment_id: str) -> list[LedgerEntry]: ...
    def get_final_intake_by_hash(self, sha256: str) -> DocumentIntake | None: ...
    def list_failed_attempts(self, sha256: str) -> list[DocumentIntake]: ...
    def get_intake_by_invoice(self, invoice_id: str) -> DocumentIntake | None: ...
    def insert_document_intake(self, intake: DocumentIntake) -> None: ...
    def list_vendors(self) -> list[tuple[str, str]]: ...
    def get_cash_balance(self, currency: str) -> CashBalance | None: ...
    def list_cash_balances(self) -> list[CashBalance]: ...
    def has_vendor_invoice(self, vendor_id: str, vendor_invoice_number: str) -> bool: ...
    def has_invoice_for_po(self, po_number: str) -> bool: ...
    def next_invoice_id(self) -> str: ...
    def insert_invoice(
        self,
        invoice: Invoice,
        vendor_invoice_number: str | None,
        review_reason: str | None,
        review_payload: dict[str, Any] | None,
        updated_at: str,
    ) -> None: ...


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _receipt(payment: Payment, *, replayed: bool) -> PaymentReceipt:
    return PaymentReceipt(
        payment_id=payment.payment_id,
        invoice_id=payment.invoice_id,
        account_id=payment.account_id,
        amount_cents=payment.amount_cents,
        currency=payment.currency,
        idempotency_key=payment.idempotency_key,
        replayed=replayed,
    )


def _intake_receipt(intake: DocumentIntake, *, replayed: bool) -> IntakeReceipt:
    return IntakeReceipt(
        intake_id=intake.intake_id,
        sha256=intake.sha256,
        outcome=intake.outcome,
        reasons=intake.reason_codes,
        invoice_id=intake.invoice_id,
        replayed=replayed,
        failure_cause=intake.failure_cause,
    )


class APService:
    """Accounts-payable use cases. Every financial guarantee is enforced here, not by callers."""

    def __init__(self, repo: Repository, clock: Clock) -> None:
        self._repo = repo
        self._clock = clock

    def _now(self) -> str:
        return self._clock.now().isoformat()

    # --- reads -------------------------------------------------------------------------------

    def get_invoice(self, invoice_id: str) -> Invoice:
        invoice = self._repo.get_invoice(invoice_id)
        if invoice is None:
            raise NotFound(f"invoice {invoice_id} not found")
        return invoice

    def get_purchase_order(self, po_number: str) -> PurchaseOrder:
        po = self._repo.get_purchase_order(po_number)
        if po is None:
            raise NotFound(f"purchase order {po_number} not found")
        return po

    def get_payable_account(self, vendor_id: str) -> tuple[AccountResolution, list[VendorAccount]]:
        accounts = self._repo.list_vendor_accounts(vendor_id)
        return resolve_payable_account(vendor_id, accounts), accounts

    def cash_balances(self) -> list[CashBalance]:
        return self._repo.list_cash_balances()

    def check_policy(self, invoice_id: str) -> Decision:
        return self._evaluate(self.get_invoice(invoice_id))[1]

    def _evaluate(self, invoice: Invoice) -> tuple[PurchaseOrder | None, Decision, int]:
        po = self._repo.get_purchase_order(invoice.po_number) if invoice.po_number else None
        resolution, _ = self.get_payable_account(invoice.vendor_id)
        balance = self._repo.get_cash_balance(invoice.amount.currency)
        available_cents = balance.available_cents if balance is not None else 0
        return (
            po,
            decide(invoice, po, resolution, available_cents=available_cents),
            available_cents,
        )

    # --- payments ----------------------------------------------------------------------------

    def execute_payment(self, cmd: PaymentCommand) -> PaymentReceipt:
        fingerprint = _sha256(f"{cmd.invoice_id}|{cmd.account_id}")
        try:
            with self._repo.transaction():
                return self._execute_payment_tx(cmd, fingerprint)
        except DuplicateRecord:
            with self._repo.transaction():
                replay = self._replay(cmd, fingerprint)
            if replay is None:
                raise
            return replay

    def _replay(self, cmd: PaymentCommand, fingerprint: str) -> PaymentReceipt | None:
        by_key = self._repo.get_payment_by_key(cmd.idempotency_key)
        if by_key is not None:
            if by_key.request_fingerprint != fingerprint:
                raise IdempotencyConflict(
                    f"idempotency key {cmd.idempotency_key} reused with a different request"
                )
            return _receipt(by_key, replayed=True)
        by_invoice = self._repo.get_payment_by_invoice(cmd.invoice_id)
        if by_invoice is not None:
            return _receipt(by_invoice, replayed=True)
        return None

    def _execute_payment_tx(self, cmd: PaymentCommand, fingerprint: str) -> PaymentReceipt:
        replay = self._replay(cmd, fingerprint)
        if replay is not None:
            return replay

        invoice = self.get_invoice(cmd.invoice_id)
        _, decision, _ = self._evaluate(invoice)
        if decision.action is not Action.PAY or cmd.account_id != decision.account_id:
            raise PolicyViolation(decision)

        now = self._now()
        payment = Payment(
            payment_id="PAY-" + _sha256(cmd.idempotency_key)[:16],
            idempotency_key=cmd.idempotency_key,
            request_fingerprint=fingerprint,
            invoice_id=invoice.invoice_id,
            account_id=decision.account_id,
            amount_cents=invoice.amount.cents,
            currency=invoice.amount.currency,
            run_id=cmd.run_id,
            created_at=now,
        )
        entries = [
            LedgerEntry(
                payment.payment_id,
                account_code,
                direction,
                payment.amount_cents,
                payment.currency,
                now,
            )
            for account_code, direction in (("ACCOUNTS_PAYABLE", "DEBIT"), ("CASH", "CREDIT"))
        ]
        self._repo.insert_payment_with_ledger(payment, entries)
        status = transition(invoice.status, InvoiceStatus.PAID)
        self._repo.update_invoice_status(invoice.invoice_id, status, None, None, now)
        return _receipt(payment, replayed=False)

    # --- human escalation --------------------------------------------------------------------

    def request_human_input(
        self,
        invoice_id: str,
        question: str,
        candidate_account_ids: Sequence[str],
        run_id: str | None,
    ) -> ReviewTicket:
        with self._repo.transaction():
            invoice = self.get_invoice(invoice_id)
            if invoice.status is InvoiceStatus.PENDING_HUMAN_INPUT:
                return self._stored_ticket(invoice)
            po, decision, available_cents = self._evaluate(invoice)
            vendor_accounts = {
                a.account_id for a in self._repo.list_vendor_accounts(invoice.vendor_id)
            }
            foreign = [a for a in candidate_account_ids if a not in vendor_accounts]
            if foreign:
                raise PolicyViolation(
                    decision, f"candidate accounts not owned by {invoice.vendor_id}: {foreign}"
                )
            payload = {
                **_evidence(invoice, po, decision, available_cents),
                "question": question,
                "candidate_account_ids": list(candidate_account_ids),
                "run_id": run_id,
            }
            return self._open_ticket(
                invoice, InvoiceStatus.PENDING_HUMAN_INPUT, decision.reasons, payload
            )

    def flag_for_review(
        self,
        invoice_id: str,
        reason_codes: Sequence[ReasonCode],
        summary: str,
        run_id: str | None,
    ) -> ReviewTicket:
        with self._repo.transaction():
            invoice = self.get_invoice(invoice_id)
            if invoice.status is InvoiceStatus.IN_REVIEW:
                return self._stored_ticket(invoice)
            po, decision, available_cents = self._evaluate(invoice)
            if invoice.status is InvoiceStatus.PAID:
                raise PolicyViolation(decision, f"invoice {invoice_id} is already paid")
            payload = {
                **_evidence(invoice, po, decision, available_cents),
                "agent_reason_codes": [str(code) for code in reason_codes],
                "agent_summary": summary,
                "run_id": run_id,
            }
            return self._open_ticket(invoice, InvoiceStatus.IN_REVIEW, tuple(reason_codes), payload)

    def _open_ticket(
        self,
        invoice: Invoice,
        target: InvoiceStatus,
        reason_codes: tuple[ReasonCode, ...],
        payload: dict[str, Any],
    ) -> ReviewTicket:
        status = transition(invoice.status, target)
        review_reason = ",".join(reason_codes)
        self._repo.update_invoice_status(
            invoice.invoice_id, status, review_reason, payload, self._now()
        )
        return ReviewTicket(invoice.invoice_id, status, reason_codes, payload)

    def _stored_ticket(self, invoice: Invoice) -> ReviewTicket:
        review_reason, payload = self._repo.get_review(invoice.invoice_id)
        codes = tuple(ReasonCode(c) for c in review_reason.split(",")) if review_reason else ()
        return ReviewTicket(invoice.invoice_id, invoice.status, codes, payload or {})

    # --- audit -------------------------------------------------------------------------------

    def record_audit(self, entry: AuditEntry) -> None:
        with self._repo.transaction():
            self._repo.append_audit(entry, self._now())

    def audit_trail(self, invoice_id: str) -> AuditTrail:
        invoice = self.get_invoice(invoice_id)
        runs: dict[str, list[AuditEntry]] = {}
        for entry in self._repo.list_audit(invoice_id):
            runs.setdefault(entry.run_id, []).append(entry)
        payments = self._repo.list_payments(invoice_id)
        ledger = [e for p in payments for e in self._repo.list_ledger(p.payment_id)]
        review = (
            self._stored_ticket(invoice)
            if invoice.status in (InvoiceStatus.PENDING_HUMAN_INPUT, InvoiceStatus.IN_REVIEW)
            else None
        )
        intake_row = self._repo.get_intake_by_invoice(invoice_id)
        intake_info = (
            IntakeInfo(
                filename=intake_row.filename,
                sha256=intake_row.sha256,
                backend=intake_row.backend,
                outcome=intake_row.outcome,
                reasons=intake_row.reason_codes,
                created_at=intake_row.created_at,
                failure_cause=intake_row.failure_cause,
            )
            if intake_row is not None
            else None
        )
        return AuditTrail(
            invoice=invoice,
            runs=[sorted(steps, key=lambda e: e.step) for steps in runs.values()],
            payments=payments,
            ledger=ledger,
            review=review,
            intake=intake_info,
        )

    # --- document intake ---------------------------------------------------------------------

    def ingest_document(
        self,
        pdf: bytes,
        filename: str,
        extractor: DocumentExtractor,
    ) -> IntakeReceipt:
        file_hash = hashlib.sha256(pdf).hexdigest()
        now = self._now()

        final_intake = self._repo.get_final_intake_by_hash(file_hash)
        if final_intake is not None:
            return _intake_receipt(final_intake, replayed=True)

        failed_attempts = self._repo.list_failed_attempts(file_hash)
        if len(failed_attempts) >= MAX_EXTRACTION_ATTEMPTS:
            return _intake_receipt(failed_attempts[-1], replayed=True)

        if len(pdf) > MAX_DOCUMENT_BYTES or not pdf.startswith(b"%PDF-"):
            intake_id = "INT-" + file_hash[:16]
            reasons: tuple[ReasonCode, ...] = (ReasonCode.DOCUMENT_UNREADABLE,)
            intake = DocumentIntake(
                intake_id=intake_id,
                sha256=file_hash,
                filename=filename,
                size_bytes=len(pdf),
                backend="precheck",
                outcome=IntakeOutcome.REJECTED,
                reason_codes=reasons,
                extraction=None,
                invoice_id=None,
                tokens=0,
                created_at=now,
            )
            try:
                with self._repo.transaction():
                    self._repo.insert_document_intake(intake)
            except DuplicateRecord:
                replay = self._repo.get_final_intake_by_hash(file_hash)
                if replay is not None:
                    return _intake_receipt(replay, replayed=True)
                raise
            return _intake_receipt(intake, replayed=False)

        backend = getattr(extractor, "backend", "extractor")
        try:
            extraction_obj = extractor.extract(pdf, filename)
            backend = extraction_obj.backend
            tokens = extraction_obj.tokens
        except Exception as exc:
            attempt_num = len(failed_attempts) + 1
            intake_id = f"INT-{file_hash[:16]}-F{attempt_num}"
            reasons = (ReasonCode.EXTRACTION_FAILED,)
            stop_reason = getattr(exc, "stop_reason", None)
            if stop_reason:
                cause = f"stop_reason={stop_reason}"
            else:
                cause = type(exc).__name__
            cause = cause[:80]
            intake = DocumentIntake(
                intake_id=intake_id,
                sha256=file_hash,
                filename=filename,
                size_bytes=len(pdf),
                backend=backend,
                outcome=IntakeOutcome.REJECTED,
                reason_codes=reasons,
                extraction=None,
                invoice_id=None,
                tokens=0,
                created_at=now,
                failure_cause=cause,
            )
            with self._repo.transaction():
                self._repo.insert_document_intake(intake)
            return _intake_receipt(intake, replayed=False)

        extracted = extraction_obj.invoice
        raw_text_masked = mask_account_numbers(extracted.document_text)[:4000]
        extraction_dict = {
            "is_invoice": extracted.is_invoice,
            "vendor_name": extracted.vendor_name,
            "vendor_invoice_number": extracted.vendor_invoice_number,
            "po_number": extracted.po_number,
            "currency": extracted.currency,
            "total_amount": extracted.total_amount,
            "document_text": raw_text_masked,
        }

        try:
            with self._repo.transaction():
                return self._ingest_document_tx(
                    file_hash=file_hash,
                    filename=filename,
                    pdf_bytes_len=len(pdf),
                    backend=backend,
                    tokens=tokens,
                    extracted=extracted,
                    raw_text_masked=raw_text_masked,
                    extraction_dict=extraction_dict,
                    now=now,
                )
        except DuplicateRecord:
            replay = self._repo.get_final_intake_by_hash(file_hash)
            if replay is not None:
                return _intake_receipt(replay, replayed=True)
            raise

    def _ingest_document_tx(
        self,
        *,
        file_hash: str,
        filename: str,
        pdf_bytes_len: int,
        backend: str,
        tokens: int,
        extracted: ExtractedInvoice,
        raw_text_masked: str,
        extraction_dict: dict[str, Any],
        now: str,
    ) -> IntakeReceipt:
        recheck = self._repo.get_final_intake_by_hash(file_hash)
        if recheck is not None:
            return _intake_receipt(recheck, replayed=True)

        norm_vendor = normalize_party_name(extracted.vendor_name)
        vendor_id = next(
            (
                vid
                for vid, name in self._repo.list_vendors()
                if normalize_party_name(name) == norm_vendor
            ),
            None,
        )

        po_number = extracted.po_number.strip() if extracted.po_number else ""
        is_valid_po_format = (
            po_number.startswith("PO-") and len(po_number) == 6 and po_number[3:].isdigit()
        )
        po: PurchaseOrder | None = None
        po_already_invoiced = False
        if is_valid_po_format:
            po = self._repo.get_purchase_order(po_number)
            if po is not None:
                po_already_invoiced = self._repo.has_invoice_for_po(po_number)

        is_duplicate_vendor_invoice = False
        if (
            vendor_id is not None
            and extracted.vendor_invoice_number
            and self._repo.has_vendor_invoice(vendor_id, extracted.vendor_invoice_number)
        ):
            is_duplicate_vendor_invoice = True

        intake_id = "INT-" + file_hash[:16]

        reasons: tuple[ReasonCode, ...]
        if is_duplicate_vendor_invoice:
            outcome = IntakeOutcome.REJECTED
            reasons = (ReasonCode.DUPLICATE_VENDOR_INVOICE,)
            invoice_id = None
        else:
            assessment = assess_intake(
                extraction=extracted,
                vendor_id=vendor_id,
                po=po,
                po_already_invoiced=po_already_invoiced,
            )
            outcome = assessment.outcome
            reasons = assessment.reasons

            if outcome is IntakeOutcome.REJECTED:
                invoice_id = None
            elif outcome is IntakeOutcome.ACCEPTED:
                invoice_id = self._repo.next_invoice_id()
                if assessment.amount is None or assessment.vendor_id is None:
                    raise ApplicationError("Internal error: accepted assessment missing fields")
                inv = Invoice(
                    invoice_id=invoice_id,
                    vendor_id=assessment.vendor_id,
                    po_number=assessment.po_number,
                    amount=assessment.amount,
                    status=InvoiceStatus.RECEIVED,
                    raw_text=raw_text_masked,
                )
                self._repo.insert_invoice(
                    invoice=inv,
                    vendor_invoice_number=extracted.vendor_invoice_number or None,
                    review_reason=None,
                    review_payload=None,
                    updated_at=now,
                )
            elif outcome is IntakeOutcome.ACCEPTED_FOR_REVIEW:
                invoice_id = self._repo.next_invoice_id()
                if assessment.amount is None or assessment.vendor_id is None:
                    raise ApplicationError("Internal error: accepted assessment missing fields")
                inv = Invoice(
                    invoice_id=invoice_id,
                    vendor_id=assessment.vendor_id,
                    po_number=assessment.po_number,
                    amount=assessment.amount,
                    status=InvoiceStatus.IN_REVIEW,
                    raw_text=raw_text_masked,
                )
                review_payload = {
                    "reasons": [str(r) for r in reasons],
                    "po_number": assessment.po_number,
                    "vendor_id": assessment.vendor_id,
                    "invoice_amount_cents": assessment.amount.cents,
                    "po_amount_cents": po.amount.cents if po is not None else None,
                    "auto_approval_limit_cents": AUTO_APPROVAL_LIMIT_CENTS,
                }
                self._repo.insert_invoice(
                    invoice=inv,
                    vendor_invoice_number=extracted.vendor_invoice_number or None,
                    review_reason=",".join(str(r) for r in reasons),
                    review_payload=review_payload,
                    updated_at=now,
                )

        intake = DocumentIntake(
            intake_id=intake_id,
            sha256=file_hash,
            filename=filename,
            size_bytes=pdf_bytes_len,
            backend=backend,
            outcome=outcome,
            reason_codes=reasons,
            extraction=extraction_dict,
            invoice_id=invoice_id,
            tokens=tokens,
            created_at=now,
        )
        self._repo.insert_document_intake(intake)
        return _intake_receipt(intake, replayed=False)


def _evidence(
    invoice: Invoice,
    po: PurchaseOrder | None,
    decision: Decision,
    available_cents: int,
) -> dict[str, Any]:
    """Review evidence computed by the core from DB state, never from agent input."""
    return {
        "invoice_amount_cents": invoice.amount.cents,
        "po_amount_cents": po.amount.cents if po is not None else None,
        "variance_bps": decision.variance_bps,
        "auto_approval_limit_cents": AUTO_APPROVAL_LIMIT_CENTS,
        "policy_action": str(decision.action),
        "policy_reasons": [str(r) for r in decision.reasons],
        "available_cents": available_cents,
    }
