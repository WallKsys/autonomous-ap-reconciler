"""Pure deterministic financial rules for autonomous AP reconciliation."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Final

SUPPORTED_CURRENCY: Final[str] = "USD"
AUTO_APPROVAL_LIMIT_CENTS: Final[int] = 500_000
VARIANCE_TOLERANCE_BPS: Final[int] = 200
_BPS_SCALE: Final[int] = 10_000


class InvoiceStatus(StrEnum):
    """Lifecycle states of an accounts-payable invoice."""

    RECEIVED = "RECEIVED"
    PAID = "PAID"
    PENDING_HUMAN_INPUT = "PENDING_HUMAN_INPUT"
    IN_REVIEW = "IN_REVIEW"


class Action(StrEnum):
    """Deterministic policy decision actions."""

    PAY = "PAY"
    REQUEST_HUMAN_INPUT = "REQUEST_HUMAN_INPUT"
    ESCALATE = "ESCALATE"
    ALREADY_PAID = "ALREADY_PAID"


class ResolutionKind(StrEnum):
    """Outcome of resolving verified payable accounts for a vendor."""

    UNIQUE = "UNIQUE"
    AMBIGUOUS = "AMBIGUOUS"
    NONE = "NONE"


class ReasonCode(StrEnum):
    """Structured policy and escalation reason codes."""

    PO_NOT_FOUND = "PO_NOT_FOUND"
    PO_VENDOR_MISMATCH = "PO_VENDOR_MISMATCH"
    PO_NOT_OPEN = "PO_NOT_OPEN"
    CURRENCY_MISMATCH = "CURRENCY_MISMATCH"
    CURRENCY_NOT_SUPPORTED = "CURRENCY_NOT_SUPPORTED"
    AMOUNT_OVER_AUTO_LIMIT = "AMOUNT_OVER_AUTO_LIMIT"
    AMOUNT_VARIANCE_OVER_TOLERANCE = "AMOUNT_VARIANCE_OVER_TOLERANCE"
    ACCOUNT_AMBIGUOUS = "ACCOUNT_AMBIGUOUS"
    NO_VERIFIED_ACCOUNT = "NO_VERIFIED_ACCOUNT"
    INVOICE_NOT_PAYABLE = "INVOICE_NOT_PAYABLE"
    AGENT_FAILSAFE = "AGENT_FAILSAFE"
    DOCUMENT_UNREADABLE = "DOCUMENT_UNREADABLE"
    EXTRACTION_FAILED = "EXTRACTION_FAILED"
    VENDOR_UNKNOWN = "VENDOR_UNKNOWN"
    DUPLICATE_VENDOR_INVOICE = "DUPLICATE_VENDOR_INVOICE"
    PO_ALREADY_INVOICED = "PO_ALREADY_INVOICED"
    INSUFFICIENT_FUNDS = "INSUFFICIENT_FUNDS"


class IntakeOutcome(StrEnum):
    """Outcomes of invoice document intake."""

    ACCEPTED = "ACCEPTED"
    ACCEPTED_FOR_REVIEW = "ACCEPTED_FOR_REVIEW"
    REJECTED = "REJECTED"


@dataclass(frozen=True, slots=True)
class Money:
    """Positive monetary amount stored strictly as integer minor units."""

    cents: int
    currency: str

    def __post_init__(self) -> None:
        if isinstance(self.cents, bool) or not isinstance(self.cents, int):
            raise ValueError("cents must be an int (not bool or non-integer)")
        if self.cents <= 0:
            raise ValueError("cents must be strictly positive")
        if (
            not isinstance(self.currency, str)
            or len(self.currency) != 3
            or not self.currency.isascii()
            or not self.currency.isalpha()
            or not self.currency.isupper()
        ):
            raise ValueError("currency must be 3 uppercase ASCII letters")


@dataclass(frozen=True, slots=True)
class Invoice:
    """Domain representation of an incoming vendor invoice."""

    invoice_id: str
    vendor_id: str
    po_number: str | None
    amount: Money
    status: InvoiceStatus
    raw_text: str | None = None


@dataclass(frozen=True, slots=True)
class PurchaseOrder:
    """Domain representation of a purchase order."""

    po_number: str
    vendor_id: str
    amount: Money
    is_open: bool


@dataclass(frozen=True, slots=True)
class VendorAccount:
    """Vendor bank account (CBU) with verification flag."""

    account_id: str
    vendor_id: str
    cbu: str
    is_verified: bool

    @property
    def masked_cbu(self) -> str:
        """Return only the last 4 digits of the CBU."""
        return "****" + self.cbu[-4:]


@dataclass(frozen=True, slots=True)
class AccountResolution:
    """Result of resolving verified accounts for a vendor."""

    kind: ResolutionKind
    account_id: str | None
    candidate_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Decision:
    """Deterministic policy decision with reason codes and optional account."""

    action: Action
    reasons: tuple[ReasonCode, ...]
    account_id: str | None
    variance_bps: int | None


class DomainError(Exception):
    """Base error for domain invariant violations."""


class PolicyViolation(DomainError):
    """Raised when an action violates financial payment policy."""

    def __init__(self, decision: Decision, message: str | None = None) -> None:
        self.decision = decision
        super().__init__(message or f"Policy violation: {decision.action} ({decision.reasons})")


class InvalidTransition(DomainError):
    """Raised on an invalid invoice state transition."""


_ALLOWED_TRANSITIONS: Final[dict[InvoiceStatus, frozenset[InvoiceStatus]]] = {
    InvoiceStatus.RECEIVED: frozenset(
        {
            InvoiceStatus.PAID,
            InvoiceStatus.PENDING_HUMAN_INPUT,
            InvoiceStatus.IN_REVIEW,
        }
    ),
}


def resolve_payable_account(
    vendor_id: str,
    accounts: list[VendorAccount] | tuple[VendorAccount, ...],
) -> AccountResolution:
    """Resolve verified payable accounts belonging to vendor_id."""
    verified_ids = tuple(
        sorted(
            account.account_id
            for account in accounts
            if account.vendor_id == vendor_id and account.is_verified
        )
    )
    if len(verified_ids) == 1:
        return AccountResolution(
            kind=ResolutionKind.UNIQUE,
            account_id=verified_ids[0],
            candidate_ids=verified_ids,
        )
    if len(verified_ids) > 1:
        return AccountResolution(
            kind=ResolutionKind.AMBIGUOUS,
            account_id=None,
            candidate_ids=verified_ids,
        )
    return AccountResolution(
        kind=ResolutionKind.NONE,
        account_id=None,
        candidate_ids=(),
    )


def decide(
    invoice: Invoice,
    po: PurchaseOrder | None,
    resolution: AccountResolution,
    available_cents: int | None = None,
) -> Decision:
    """Evaluate invoice, purchase order, and account resolution deterministically."""
    if invoice.status is InvoiceStatus.PAID:
        return Decision(
            action=Action.ALREADY_PAID,
            reasons=(),
            account_id=None,
            variance_bps=None,
        )
    if invoice.status is not InvoiceStatus.RECEIVED:
        return Decision(
            action=Action.ESCALATE,
            reasons=(ReasonCode.INVOICE_NOT_PAYABLE,),
            account_id=None,
            variance_bps=None,
        )

    escalation_reasons: list[ReasonCode] = []
    variance_bps: int | None = None

    if po is None:
        escalation_reasons.append(ReasonCode.PO_NOT_FOUND)
    else:
        if po.vendor_id != invoice.vendor_id:
            escalation_reasons.append(ReasonCode.PO_VENDOR_MISMATCH)
        if not po.is_open:
            escalation_reasons.append(ReasonCode.PO_NOT_OPEN)

    if invoice.amount.currency != SUPPORTED_CURRENCY:
        escalation_reasons.append(ReasonCode.CURRENCY_NOT_SUPPORTED)

    if po is not None:
        if invoice.amount.currency != po.amount.currency:
            escalation_reasons.append(ReasonCode.CURRENCY_MISMATCH)
        else:
            inv_cents = invoice.amount.cents
            po_cents = po.amount.cents
            variance_bps = (inv_cents - po_cents) * _BPS_SCALE // po_cents
            if inv_cents * _BPS_SCALE > po_cents * (_BPS_SCALE + VARIANCE_TOLERANCE_BPS):
                escalation_reasons.append(ReasonCode.AMOUNT_VARIANCE_OVER_TOLERANCE)

    if invoice.amount.cents > AUTO_APPROVAL_LIMIT_CENTS:
        escalation_reasons.append(ReasonCode.AMOUNT_OVER_AUTO_LIMIT)

    if available_cents is not None:
        if (
            isinstance(available_cents, bool)
            or not isinstance(available_cents, int)
            or available_cents < 0
        ):
            raise ValueError(
                f"available_cents must be a non-negative integer, got {available_cents!r}"
            )
        if invoice.amount.cents > available_cents:
            escalation_reasons.append(ReasonCode.INSUFFICIENT_FUNDS)

    human_reasons: list[ReasonCode] = []
    if resolution.kind is ResolutionKind.AMBIGUOUS:
        human_reasons.append(ReasonCode.ACCOUNT_AMBIGUOUS)
    elif resolution.kind is ResolutionKind.NONE or resolution.account_id is None:
        human_reasons.append(ReasonCode.NO_VERIFIED_ACCOUNT)

    reasons = tuple(escalation_reasons + human_reasons)
    if escalation_reasons:
        return Decision(
            action=Action.ESCALATE,
            reasons=reasons,
            account_id=None,
            variance_bps=variance_bps,
        )
    if human_reasons:
        return Decision(
            action=Action.REQUEST_HUMAN_INPUT,
            reasons=reasons,
            account_id=None,
            variance_bps=variance_bps,
        )
    return Decision(
        action=Action.PAY,
        reasons=(),
        account_id=resolution.account_id,
        variance_bps=variance_bps,
    )


def transition(current: InvoiceStatus, target: InvoiceStatus) -> InvoiceStatus:
    """Validate and perform an invoice lifecycle state transition."""
    allowed = _ALLOWED_TRANSITIONS.get(current, frozenset())
    if target not in allowed:
        raise InvalidTransition(f"Invalid transition: {current} -> {target}")
    return target


@dataclass(frozen=True, slots=True)
class ExtractedInvoice:
    """Unvalidated candidate invoice data proposed by an intake extractor."""

    is_invoice: bool
    vendor_name: str
    vendor_invoice_number: str
    po_number: str
    currency: str
    total_amount: str
    document_text: str


@dataclass(frozen=True, slots=True)
class IntakeAssessment:
    """Result of validating an intake extraction against known domain entities."""

    outcome: IntakeOutcome
    reasons: tuple[ReasonCode, ...]
    vendor_id: str | None
    po_number: str | None
    amount: Money | None


def parse_amount_cents(text: str) -> int:
    """Parse a decimal money string strictly as integer minor units (cents)."""
    if not isinstance(text, str):
        raise ValueError("Amount text must be a string")
    if not text:
        raise ValueError("Amount text cannot be empty")

    if "." in text:
        parts = text.split(".")
        if len(parts) != 2:
            raise ValueError("Amount text cannot contain multiple decimal separators")
        int_part, dec_part = parts[0], parts[1]
        if not (1 <= len(int_part) <= 9 and int_part.isascii() and int_part.isdigit()):
            raise ValueError("Integer part must contain 1 to 9 ASCII digits")
        if not (1 <= len(dec_part) <= 2 and dec_part.isascii() and dec_part.isdigit()):
            raise ValueError("Decimal part must contain 1 or 2 ASCII digits")
    else:
        int_part = text
        dec_part = ""
        if not (1 <= len(int_part) <= 9 and int_part.isascii() and int_part.isdigit()):
            raise ValueError("Integer part must contain 1 to 9 ASCII digits")

    if len(dec_part) == 0:
        cents = int(int_part) * 100
    elif len(dec_part) == 1:
        cents = int(int_part) * 100 + int(dec_part) * 10
    else:
        cents = int(int_part) * 100 + int(dec_part)

    if cents <= 0:
        raise ValueError("Amount must be strictly positive")

    return cents


def normalize_party_name(name: str) -> str:
    """Normalize a company or vendor name: casefold, alphanumerics + spaces only, collapsed."""
    folded = name.casefold()
    filtered = "".join(ch if ch.isalnum() or ch == " " else " " for ch in folded)
    return " ".join(filtered.split())


def mask_account_numbers(text: str) -> str:
    """Mask any sequence of 20 or more contiguous digits into '****' plus last 4."""
    if not text:
        return text
    result: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        if text[i].isdigit():
            j = i
            while j < n and text[j].isdigit():
                j += 1
            seq = text[i:j]
            if len(seq) >= 20:
                result.append("****" + seq[-4:])
            else:
                result.append(seq)
            i = j
        else:
            result.append(text[i])
            i += 1
    return "".join(result)


def assess_intake(
    extraction: ExtractedInvoice,
    vendor_id: str | None,
    po: PurchaseOrder | None,
    po_already_invoiced: bool,
) -> IntakeAssessment:
    """Assess an extracted invoice candidate deterministically."""
    if not extraction.is_invoice:
        return IntakeAssessment(
            outcome=IntakeOutcome.REJECTED,
            reasons=(ReasonCode.DOCUMENT_UNREADABLE,),
            vendor_id=None,
            po_number=None,
            amount=None,
        )

    try:
        cents = parse_amount_cents(extraction.total_amount)
        currency_norm = extraction.currency.strip().upper()
        money = Money(cents=cents, currency=currency_norm)
    except (ValueError, TypeError):
        return IntakeAssessment(
            outcome=IntakeOutcome.REJECTED,
            reasons=(ReasonCode.DOCUMENT_UNREADABLE,),
            vendor_id=None,
            po_number=None,
            amount=None,
        )

    if vendor_id is None:
        return IntakeAssessment(
            outcome=IntakeOutcome.REJECTED,
            reasons=(ReasonCode.VENDOR_UNKNOWN,),
            vendor_id=None,
            po_number=None,
            amount=money,
        )

    if po is None:
        return IntakeAssessment(
            outcome=IntakeOutcome.ACCEPTED,
            reasons=(),
            vendor_id=vendor_id,
            po_number=None,
            amount=money,
        )

    if po_already_invoiced:
        return IntakeAssessment(
            outcome=IntakeOutcome.ACCEPTED_FOR_REVIEW,
            reasons=(ReasonCode.PO_ALREADY_INVOICED,),
            vendor_id=vendor_id,
            po_number=po.po_number,
            amount=money,
        )

    return IntakeAssessment(
        outcome=IntakeOutcome.ACCEPTED,
        reasons=(),
        vendor_id=vendor_id,
        po_number=po.po_number,
        amount=money,
    )
