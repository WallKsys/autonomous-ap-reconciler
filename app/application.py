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
    UTILITY_AUTO_APPROVAL_LIMIT_CENTS,
    UTILITY_CURRENCY,
    AccountResolution,
    Action,
    Decision,
    Enrollment,
    ExtractedInvoice,
    IntakeOutcome,
    Invoice,
    InvoiceKind,
    InvoiceStatus,
    Money,
    PolicyViolation,
    PurchaseOrder,
    ReasonCode,
    UtilityBill,
    VendorAccount,
    assess_intake,
    billing_date,
    decide,
    decide_utility,
    is_valid_cuit,
    mask_account_numbers,
    normalize_party_name,
    resolve_enrollment,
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


@dataclass(frozen=True, slots=True)
class PaidReceipt:
    payment_id: str
    account_id: str
    masked_destination: str
    amount_cents: int
    currency: str


@dataclass(frozen=True, slots=True)
class InvoiceStatusView:
    invoice: Invoice
    utility_bill: UtilityBill | None
    review_reason_codes: tuple[str, ...]
    receipt: PaidReceipt | None
    vendor_name: str = ""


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
    def get_vendor(self, vendor_id: str) -> tuple[str, str, str, str | None] | None: ...
    def get_vendor_by_cuit(self, cuit: str) -> tuple[str, str, str, str | None] | None: ...
    def insert_vendor(
        self, vendor_id: str, legal_name: str, kind: str, cuit: str | None
    ) -> None: ...
    def get_utility_bill(self, invoice_id: str) -> UtilityBill | None: ...
    def insert_utility_bill(self, bill: UtilityBill) -> None: ...
    def list_enrollments(self, vendor_id: str) -> list[Enrollment]: ...
    def get_enrollment(self, enrollment_id: str) -> Enrollment | None: ...
    def get_enrollment_by_ref(self, vendor_id: str, customer_ref: str) -> Enrollment | None: ...
    def insert_enrollment(self, enrollment: Enrollment, created_at: str) -> None: ...
    def has_utility_bill_for_period(
        self, vendor_id: str, customer_ref: str, billing_period: str
    ) -> bool: ...
    def list_recent_payments_for_enrollment(
        self, enrollment_id: str, limit: int = 3
    ) -> tuple[int, ...]: ...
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
    def list_invoices(
        self,
        *,
        view: str = "ALL",
        limit: int = 20,
    ) -> list[dict[str, Any]]: ...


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

    def get_payable_account(
        self, vendor_id: str, invoice_id: str | None = None
    ) -> tuple[AccountResolution, list[VendorAccount] | list[Enrollment]]:
        vendor_info = self._repo.get_vendor(vendor_id)
        if vendor_info is not None and vendor_info[2] == "UTILITY":
            enrollments = self._repo.list_enrollments(vendor_id)
            customer_ref = ""
            if invoice_id is not None:
                bill = self._repo.get_utility_bill(invoice_id)
                if bill is not None:
                    customer_ref = bill.customer_ref
            return resolve_enrollment(vendor_id, customer_ref, enrollments), enrollments
        accounts = self._repo.list_vendor_accounts(vendor_id)
        return resolve_payable_account(vendor_id, accounts), accounts

    def enroll(
        self,
        vendor_id: str,
        legal_name: str,
        cuit: str,
        customer_ref: str,
        reference_cents: int,
    ) -> Enrollment:
        if not is_valid_cuit(cuit):
            raise ApplicationError(f"Invalid CUIT: {cuit}")
        with self._repo.transaction():
            vendor = self._repo.get_vendor(vendor_id)
            if vendor is None:
                self._repo.insert_vendor(vendor_id, legal_name, "UTILITY", cuit)
            else:
                _v_id, v_name, _v_kind, v_cuit = vendor
                if v_name != legal_name or v_cuit != cuit:
                    raise ApplicationError(
                        f"Conflicting vendor data for {vendor_id}: DB has name={v_name!r}, "
                        f"cuit={v_cuit!r}; submitted name={legal_name!r}, cuit={cuit!r}"
                    )
            existing = self._repo.get_enrollment_by_ref(vendor_id, customer_ref)
            if existing is not None:
                return existing

            existing_enrollments = self._repo.list_enrollments(vendor_id)
            vendor_suffix = vendor_id[2:] if vendor_id.startswith("V-") else vendor_id
            enrollment_id = f"ENR-{vendor_suffix}-{len(existing_enrollments) + 1}"
            enr = Enrollment(
                enrollment_id=enrollment_id,
                vendor_id=vendor_id,
                customer_ref=customer_ref,
                reference_amount=Money(reference_cents, UTILITY_CURRENCY),
                is_verified=True,
            )
            self._repo.insert_enrollment(enr, self._now())
            return enr

    def cash_balances(self) -> list[CashBalance]:
        return self._repo.list_cash_balances()

    def list_invoices(self, view: str = "ALL", limit: int = 20) -> list[dict[str, Any]]:
        if view not in {"ALL", "OPEN", "PAID", "NEEDS_REVIEW"}:
            raise ValueError(f"unknown view: {view}")
        return self._repo.list_invoices(view=view, limit=limit)

    def invoice_status(self, invoice_id: str) -> InvoiceStatusView:
        invoice = self.get_invoice(invoice_id)
        utility_bill: UtilityBill | None = None
        if invoice.kind == InvoiceKind.UTILITY:
            utility_bill = self._repo.get_utility_bill(invoice_id)

        codes: tuple[str, ...] = ()
        if invoice.status in (InvoiceStatus.PENDING_HUMAN_INPUT, InvoiceStatus.IN_REVIEW):
            review_reason, _ = self._repo.get_review(invoice_id)
            if review_reason:
                codes = tuple(c for c in review_reason.split(",") if c)

        receipt: PaidReceipt | None = None
        if invoice.status == InvoiceStatus.PAID:
            payments = self._repo.list_payments(invoice_id)
            if payments:
                p = payments[-1]
                acc: VendorAccount | Enrollment | None = self._repo.get_account(
                    p.account_id
                ) or self._repo.get_enrollment(p.account_id)
                if acc is None:
                    raise ApplicationError(f"destination account {p.account_id} not found")
                masked = acc.masked_cbu if isinstance(acc, VendorAccount) else acc.masked_reference
                receipt = PaidReceipt(
                    payment_id=p.payment_id,
                    account_id=p.account_id,
                    masked_destination=masked,
                    amount_cents=p.amount_cents,
                    currency=p.currency,
                )

        vendor_record = self._repo.get_vendor(invoice.vendor_id)
        vendor_name = vendor_record[1] if vendor_record else invoice.vendor_id

        return InvoiceStatusView(
            invoice=invoice,
            utility_bill=utility_bill,
            review_reason_codes=codes,
            receipt=receipt,
            vendor_name=vendor_name,
        )

    def check_policy(self, invoice_id: str) -> Decision:
        return self._evaluate(self.get_invoice(invoice_id))[1]

    def _evaluate(self, invoice: Invoice) -> tuple[PurchaseOrder | None, Decision, int]:
        if invoice.kind == InvoiceKind.UTILITY:
            bill = self._repo.get_utility_bill(invoice.invoice_id)
            if bill is None:
                raise ApplicationError(f"utility bill not found for invoice {invoice.invoice_id}")
            resolution, _ = self.get_payable_account(invoice.vendor_id, invoice.invoice_id)
            enrollment = self._repo.get_enrollment_by_ref(invoice.vendor_id, bill.customer_ref)
            recent_paid_cents: tuple[int, ...] = ()
            reference_cents = enrollment.reference_amount.cents if enrollment else None
            if enrollment is not None:
                recent_paid_cents = self._repo.list_recent_payments_for_enrollment(
                    enrollment.enrollment_id, limit=3
                )
            balance = self._repo.get_cash_balance(invoice.amount.currency)
            available_cents = balance.available_cents if balance is not None else 0
            today = billing_date(self._clock.now())
            return (
                None,
                decide_utility(
                    invoice=invoice,
                    bill=bill,
                    resolution=resolution,
                    recent_paid_cents=recent_paid_cents,
                    reference_cents=reference_cents,
                    today=today,
                    available_cents=available_cents,
                ),
                available_cents,
            )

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
        amount_to_pay = (
            decision.payable_cents if decision.payable_cents is not None else invoice.amount.cents
        )
        payment = Payment(
            payment_id="PAY-" + _sha256(cmd.idempotency_key)[:16],
            idempotency_key=cmd.idempotency_key,
            request_fingerprint=fingerprint,
            invoice_id=invoice.invoice_id,
            account_id=decision.account_id,
            amount_cents=amount_to_pay,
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
            if invoice.kind == InvoiceKind.UTILITY:
                vendor_destinations = {
                    e.enrollment_id for e in self._repo.list_enrollments(invoice.vendor_id)
                }
            else:
                vendor_destinations = {
                    a.account_id for a in self._repo.list_vendor_accounts(invoice.vendor_id)
                }
            foreign = [a for a in candidate_account_ids if a not in vendor_destinations]
            if foreign:
                raise PolicyViolation(
                    decision, f"candidate accounts not owned by {invoice.vendor_id}: {foreign}"
                )
            payload = {
                **self._evidence(invoice, po, decision, available_cents),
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
                **self._evidence(invoice, po, decision, available_cents),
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
            stop_reason = getattr(exc, "stop_reason", None)
            if stop_reason:
                cause = f"stop_reason={stop_reason}"
            else:
                cause = type(exc).__name__
            cause = cause[:80]
            with self._repo.transaction():
                final = self._repo.get_final_intake_by_hash(file_hash)
                if final is not None:
                    return _intake_receipt(final, replayed=True)
                failed = self._repo.list_failed_attempts(file_hash)
                if len(failed) >= MAX_EXTRACTION_ATTEMPTS:
                    return _intake_receipt(failed[-1], replayed=True)
                attempt_num = len(failed) + 1
                intake_id = f"INT-{file_hash[:16]}-F{attempt_num}"
                intake = DocumentIntake(
                    intake_id=intake_id,
                    sha256=file_hash,
                    filename=filename,
                    size_bytes=len(pdf),
                    backend=backend,
                    outcome=IntakeOutcome.REJECTED,
                    reason_codes=(ReasonCode.EXTRACTION_FAILED,),
                    extraction=None,
                    invoice_id=None,
                    tokens=0,
                    created_at=now,
                    failure_cause=cause,
                )
                self._repo.insert_document_intake(intake)
                return _intake_receipt(intake, replayed=False)

        extracted = extraction_obj.invoice
        raw_text = mask_account_numbers(extracted.document_text)
        if extracted.customer_ref.strip():
            raw_text = raw_text.replace(
                extracted.customer_ref.strip(),
                "****" + extracted.customer_ref.strip()[-4:],
            )
        raw_text_masked = raw_text[:4000]
        masked_ref_for_dict = (
            "****" + extracted.customer_ref.strip()[-4:] if extracted.customer_ref.strip() else ""
        )
        extraction_dict = {
            "is_invoice": extracted.is_invoice,
            "vendor_name": extracted.vendor_name,
            "vendor_invoice_number": extracted.vendor_invoice_number,
            "po_number": extracted.po_number,
            "currency": extracted.currency,
            "total_amount": extracted.total_amount,
            "document_text": raw_text_masked,
            "issuer_cuit": extracted.issuer_cuit,
            "customer_ref": masked_ref_for_dict,
            "billing_period": extracted.billing_period,
            "due_date_1": extracted.due_date_1,
            "due_date_2": extracted.due_date_2,
            "amount_due_2": extracted.amount_due_2,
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

        cuit_str = extracted.issuer_cuit.strip()
        vendor_info: tuple[str, str, str, str | None] | None = None
        cuit_rejected = False

        if cuit_str:
            if not is_valid_cuit(cuit_str):
                cuit_rejected = True
            else:
                vendor_info = self._repo.get_vendor_by_cuit(cuit_str)
                if vendor_info is None:
                    cuit_rejected = True
                elif extracted.vendor_name:
                    norm_vendor = normalize_party_name(extracted.vendor_name)
                    matching_by_name = next(
                        (
                            v
                            for v in (
                                self._repo.get_vendor(vid) for vid, _ in self._repo.list_vendors()
                            )
                            if v is not None and normalize_party_name(v[1]) == norm_vendor
                        ),
                        None,
                    )
                    if matching_by_name is not None and matching_by_name[3] != cuit_str:
                        cuit_rejected = True
                        vendor_info = None
        else:
            norm_vendor = normalize_party_name(extracted.vendor_name)
            vendor_id_cand = next(
                (
                    vid
                    for vid, name in self._repo.list_vendors()
                    if normalize_party_name(name) == norm_vendor
                ),
                None,
            )
            if vendor_id_cand is not None:
                vendor_info = self._repo.get_vendor(vendor_id_cand)

        if cuit_rejected or vendor_info is None:
            vendor_id = None
            vendor_kind = InvoiceKind.B2B
        else:
            vendor_id = vendor_info[0]
            vendor_kind = InvoiceKind(vendor_info[2])

        po: PurchaseOrder | None = None
        po_already_invoiced = False
        if vendor_kind == InvoiceKind.B2B:
            po_number = extracted.po_number.strip() if extracted.po_number else ""
            is_valid_po_format = (
                po_number.startswith("PO-") and len(po_number) == 6 and po_number[3:].isdigit()
            )
            if is_valid_po_format:
                po = self._repo.get_purchase_order(po_number)
                if po is not None:
                    po_already_invoiced = self._repo.has_invoice_for_po(po_number)
        else:
            po_number = None

        is_duplicate_vendor_invoice = False
        if (
            vendor_kind == InvoiceKind.B2B
            and vendor_id is not None
            and extracted.vendor_invoice_number
            and self._repo.has_vendor_invoice(vendor_id, extracted.vendor_invoice_number)
        ):
            is_duplicate_vendor_invoice = True

        bill_period_already_invoiced = False
        if (
            vendor_kind == InvoiceKind.UTILITY
            and vendor_id is not None
            and extracted.customer_ref.strip()
            and extracted.billing_period.strip()
        ):
            bill_period_already_invoiced = self._repo.has_utility_bill_for_period(
                vendor_id, extracted.customer_ref.strip(), extracted.billing_period.strip()
            )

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
                vendor_kind=vendor_kind,
                bill_period_already_invoiced=bill_period_already_invoiced,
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
                    kind=vendor_kind,
                )
                vendor_inv_num = (
                    None
                    if vendor_kind == InvoiceKind.UTILITY
                    else (extracted.vendor_invoice_number or None)
                )
                self._repo.insert_invoice(
                    invoice=inv,
                    vendor_invoice_number=vendor_inv_num,
                    review_reason=None,
                    review_payload=None,
                    updated_at=now,
                )
                if vendor_kind == InvoiceKind.UTILITY:
                    if assessment.utility_bill is None:
                        raise ApplicationError(
                            "Internal error: accepted utility assessment missing utility_bill"
                        )
                    ub = UtilityBill(
                        invoice_id=invoice_id,
                        customer_ref=assessment.utility_bill.customer_ref,
                        billing_period=assessment.utility_bill.billing_period,
                        due_date_1=assessment.utility_bill.due_date_1,
                        due_date_2=assessment.utility_bill.due_date_2,
                        amount_due_2=assessment.utility_bill.amount_due_2,
                    )
                    self._repo.insert_utility_bill(ub)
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
                    kind=vendor_kind,
                )
                if vendor_kind == InvoiceKind.UTILITY:
                    if assessment.utility_bill is None:
                        raise ApplicationError(
                            "Internal error: accepted utility assessment missing utility_bill"
                        )
                    ub = UtilityBill(
                        invoice_id=invoice_id,
                        customer_ref=assessment.utility_bill.customer_ref,
                        billing_period=assessment.utility_bill.billing_period,
                        due_date_1=assessment.utility_bill.due_date_1,
                        due_date_2=assessment.utility_bill.due_date_2,
                        amount_due_2=assessment.utility_bill.amount_due_2,
                    )
                    review_payload = {
                        "reasons": [str(r) for r in reasons],
                        "vendor_id": assessment.vendor_id,
                        "customer_ref": ub.masked_customer_ref,
                        "billing_period": ub.billing_period,
                        "invoice_amount_cents": assessment.amount.cents,
                        "auto_approval_limit_cents": UTILITY_AUTO_APPROVAL_LIMIT_CENTS,
                    }
                else:
                    review_payload = {
                        "reasons": [str(r) for r in reasons],
                        "po_number": assessment.po_number,
                        "vendor_id": assessment.vendor_id,
                        "invoice_amount_cents": assessment.amount.cents,
                        "po_amount_cents": po.amount.cents if po is not None else None,
                        "auto_approval_limit_cents": AUTO_APPROVAL_LIMIT_CENTS,
                    }
                vendor_inv_num = (
                    None
                    if vendor_kind == InvoiceKind.UTILITY
                    else (extracted.vendor_invoice_number or None)
                )
                self._repo.insert_invoice(
                    invoice=inv,
                    vendor_invoice_number=vendor_inv_num,
                    review_reason=",".join(str(r) for r in reasons),
                    review_payload=review_payload,
                    updated_at=now,
                )
                if vendor_kind == InvoiceKind.UTILITY:
                    self._repo.insert_utility_bill(ub)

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
        self,
        invoice: Invoice,
        po: PurchaseOrder | None,
        decision: Decision,
        available_cents: int,
    ) -> dict[str, Any]:
        """Review evidence computed by the core from DB state, never from agent input."""
        evidence: dict[str, Any] = {
            "invoice_amount_cents": invoice.amount.cents,
            "po_amount_cents": po.amount.cents if po is not None else None,
            "variance_bps": decision.variance_bps,
            "auto_approval_limit_cents": (
                UTILITY_AUTO_APPROVAL_LIMIT_CENTS
                if invoice.kind == InvoiceKind.UTILITY
                else AUTO_APPROVAL_LIMIT_CENTS
            ),
            "policy_action": str(decision.action),
            "policy_reasons": [str(r) for r in decision.reasons],
            "available_cents": available_cents,
        }
        if invoice.kind == InvoiceKind.UTILITY:
            bill = self._repo.get_utility_bill(invoice.invoice_id)
            due_window = "OVERDUE"
            payable_cents: int | None = None
            baseline_cents = 0
            if bill is not None:
                today = billing_date(self._clock.now())
                if today <= bill.due_date_1:
                    due_window = "FIRST"
                    payable_cents = invoice.amount.cents
                elif bill.due_date_2 is not None and bill.due_date_1 < today <= bill.due_date_2:
                    due_window = "SECOND"
                    payable_cents = (
                        bill.amount_due_2.cents if bill.amount_due_2 is not None else None
                    )
                else:
                    due_window = "OVERDUE"
                    payable_cents = None

                enrollment = self._repo.get_enrollment_by_ref(invoice.vendor_id, bill.customer_ref)
                if enrollment is not None:
                    recent = self._repo.list_recent_payments_for_enrollment(
                        enrollment.enrollment_id, limit=3
                    )
                    baseline_cents = (
                        sum(recent) // len(recent) if recent else enrollment.reference_amount.cents
                    )
            evidence["payable_cents"] = payable_cents
            evidence["due_window"] = due_window
            evidence["baseline_cents"] = baseline_cents
        return evidence
