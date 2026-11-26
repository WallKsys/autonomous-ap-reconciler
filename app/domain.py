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
