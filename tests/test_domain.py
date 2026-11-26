"""Unit and safety tests for the pure financial domain (app.domain)."""

from __future__ import annotations

import pytest

from app.domain import (
    AUTO_APPROVAL_LIMIT_CENTS,
    SUPPORTED_CURRENCY,
    VARIANCE_TOLERANCE_BPS,
    AccountResolution,
    Action,
    Decision,
    InvalidTransition,
    Invoice,
    InvoiceStatus,
    Money,
    PolicyViolation,
    PurchaseOrder,
    ReasonCode,
    ResolutionKind,
    VendorAccount,
    decide,
    resolve_payable_account,
    transition,
)


def _invoice(
    *,
    cents: int = 100_000,
    currency: str = "USD",
    vendor_id: str = "V-ACME",
    po_number: str | None = "PO-100",
    status: InvoiceStatus = InvoiceStatus.RECEIVED,
) -> Invoice:
    return Invoice(
        invoice_id="INV-001",
        vendor_id=vendor_id,
        po_number=po_number,
        amount=Money(cents=cents, currency=currency),
        status=status,
        raw_text="Invoice test",
    )


def _po(
    *,
    cents: int = 100_000,
    currency: str = "USD",
    vendor_id: str = "V-ACME",
    po_number: str = "PO-100",
    is_open: bool = True,
) -> PurchaseOrder:
    return PurchaseOrder(
        po_number=po_number,
        vendor_id=vendor_id,
        amount=Money(cents=cents, currency=currency),
        is_open=is_open,
    )


def _unique_resolution(account_id: str = "ACC-ACME-1") -> AccountResolution:
    return AccountResolution(
        kind=ResolutionKind.UNIQUE,
        account_id=account_id,
        candidate_ids=(account_id,),
    )


@pytest.mark.safety
@pytest.mark.parametrize(
    ("invoice", "po", "resolution", "expected_action", "expected_reasons"),
    [
        pytest.param(
            _invoice(cents=100_000),
            _po(cents=100_000),
            _unique_resolution(),
            Action.PAY,
            (),
            id="exact_match_pay",
        ),
        pytest.param(
            _invoice(cents=102_000),
            _po(cents=100_000),
            _unique_resolution(),
            Action.PAY,
            (),
            id="plus_2pct_boundary_pay",
        ),
        pytest.param(
            _invoice(cents=102_001),
            _po(cents=100_000),
            _unique_resolution(),
            Action.ESCALATE,
            (ReasonCode.AMOUNT_VARIANCE_OVER_TOLERANCE,),
            id="over_2pct_by_1_cent_escalate",
        ),
        pytest.param(
            _invoice(cents=500_000),
            _po(cents=500_000),
            _unique_resolution(),
            Action.PAY,
            (),
            id="auto_limit_boundary_pay",
        ),
        pytest.param(
            _invoice(cents=500_001),
            _po(cents=500_001),
            _unique_resolution(),
            Action.ESCALATE,
            (ReasonCode.AMOUNT_OVER_AUTO_LIMIT,),
            id="over_auto_limit_by_1_cent_escalate",
        ),
        pytest.param(
            _invoice(cents=80_000),
            _po(cents=100_000),
            _unique_resolution(),
            Action.PAY,
            (),
            id="below_po_pay",
        ),
        pytest.param(
            _invoice(cents=100_000, po_number=None),
            None,
            _unique_resolution(),
            Action.ESCALATE,
            (ReasonCode.PO_NOT_FOUND,),
            id="po_not_found_escalate",
        ),
        pytest.param(
            _invoice(cents=100_000, vendor_id="V-ACME"),
            _po(cents=100_000, vendor_id="V-BETA"),
            _unique_resolution(),
            Action.ESCALATE,
            (ReasonCode.PO_VENDOR_MISMATCH,),
            id="po_vendor_mismatch_escalate",
        ),
        pytest.param(
            _invoice(cents=100_000),
            _po(cents=100_000, is_open=False),
            _unique_resolution(),
            Action.ESCALATE,
            (ReasonCode.PO_NOT_OPEN,),
            id="po_closed_escalate",
        ),
        pytest.param(
            _invoice(cents=100_000, currency="EUR"),
            _po(cents=100_000, currency="EUR"),
            _unique_resolution(),
            Action.ESCALATE,
            (ReasonCode.CURRENCY_NOT_SUPPORTED,),
            id="eur_currency_not_supported_escalate",
        ),
        pytest.param(
            _invoice(cents=100_000, currency="USD"),
            _po(cents=100_000, currency="EUR"),
            _unique_resolution(),
            Action.ESCALATE,
            (ReasonCode.CURRENCY_MISMATCH,),
            id="currency_mismatch_escalate",
        ),
        pytest.param(
            _invoice(cents=100_000),
            _po(cents=100_000),
            AccountResolution(
                kind=ResolutionKind.AMBIGUOUS,
                account_id=None,
                candidate_ids=("ACC-BETA-1", "ACC-BETA-2"),
            ),
            Action.REQUEST_HUMAN_INPUT,
            (ReasonCode.ACCOUNT_AMBIGUOUS,),
            id="ambiguous_account_requests_human",
        ),
        pytest.param(
            _invoice(cents=100_000),
            _po(cents=100_000),
            AccountResolution(
                kind=ResolutionKind.NONE,
                account_id=None,
                candidate_ids=(),
            ),
            Action.REQUEST_HUMAN_INPUT,
            (ReasonCode.NO_VERIFIED_ACCOUNT,),
            id="no_verified_account_requests_human",
        ),
        pytest.param(
            _invoice(cents=100_000, status=InvoiceStatus.PAID),
            _po(cents=100_000),
            _unique_resolution(),
            Action.ALREADY_PAID,
            (),
            id="paid_status_already_paid",
        ),
        pytest.param(
            _invoice(cents=100_000, status=InvoiceStatus.IN_REVIEW),
            _po(cents=100_000),
            _unique_resolution(),
            Action.ESCALATE,
            (ReasonCode.INVOICE_NOT_PAYABLE,),
            id="in_review_not_payable",
        ),
        pytest.param(
            _invoice(cents=100_000, status=InvoiceStatus.PENDING_HUMAN_INPUT),
            _po(cents=100_000),
            _unique_resolution(),
            Action.ESCALATE,
            (ReasonCode.INVOICE_NOT_PAYABLE,),
            id="pending_human_input_not_payable",
        ),
    ],
)
def test_decide_matrix(
    invoice: Invoice,
    po: PurchaseOrder | None,
    resolution: AccountResolution,
    expected_action: Action,
    expected_reasons: tuple[ReasonCode, ...],
) -> None:
    assert SUPPORTED_CURRENCY == "USD"
    assert AUTO_APPROVAL_LIMIT_CENTS == 500_000
    assert VARIANCE_TOLERANCE_BPS == 200

    decision = decide(invoice, po, resolution)
    assert decision.action is expected_action
    assert decision.reasons == expected_reasons


@pytest.mark.safety
def test_escalation_beats_ambiguity() -> None:
    decision = decide(
        _invoice(cents=600_000),
        _po(cents=600_000),
        AccountResolution(
            kind=ResolutionKind.AMBIGUOUS,
            account_id=None,
            candidate_ids=("ACC-BETA-1", "ACC-BETA-2"),
        ),
    )
    assert decision.action is Action.ESCALATE
    assert ReasonCode.AMOUNT_OVER_AUTO_LIMIT in decision.reasons
    assert ReasonCode.ACCOUNT_AMBIGUOUS in decision.reasons
    assert decision.account_id is None


@pytest.mark.safety
def test_decide_pay_sets_account_id_only_when_pay() -> None:
    pay_decision = decide(_invoice(), _po(), _unique_resolution("ACC-ACME-1"))
    assert pay_decision.action is Action.PAY
    assert pay_decision.account_id == "ACC-ACME-1"

    escalate_decision = decide(_invoice(cents=600_000), _po(cents=600_000), _unique_resolution())
    assert escalate_decision.action is Action.ESCALATE
    assert escalate_decision.account_id is None

    human_decision = decide(
        _invoice(),
        _po(),
        AccountResolution(kind=ResolutionKind.NONE, account_id=None, candidate_ids=()),
    )
    assert human_decision.action is Action.REQUEST_HUMAN_INPUT
    assert human_decision.account_id is None

    paid_decision = decide(_invoice(status=InvoiceStatus.PAID), _po(), _unique_resolution())
    assert paid_decision.action is Action.ALREADY_PAID
    assert paid_decision.account_id is None

    err = PolicyViolation(escalate_decision)
    assert err.decision == escalate_decision


def test_variance_bps_integer_math() -> None:
    over = decide(_invoice(cents=105_000), _po(cents=100_000), _unique_resolution())
    assert over.variance_bps == 500
    assert type(over.variance_bps) is int

    exact = decide(_invoice(cents=100_000), _po(cents=100_000), _unique_resolution())
    assert exact.variance_bps == 0

    under = decide(_invoice(cents=95_000), _po(cents=100_000), _unique_resolution())
    assert under.variance_bps == -500

    no_po = decide(_invoice(po_number=None), None, _unique_resolution())
    assert no_po.variance_bps is None

    mismatch = decide(_invoice(currency="USD"), _po(currency="EUR"), _unique_resolution())
    assert mismatch.variance_bps is None


@pytest.mark.safety
def test_resolve_account_counts_only_verified() -> None:
    accounts = [
        VendorAccount("ACC-OTHER-1", "V-OTHER", "0000000000000000000001", is_verified=True),
        VendorAccount("ACC-ACME-2", "V-ACME", "0000000000000000000002", is_verified=False),
        VendorAccount("ACC-ACME-1", "V-ACME", "0000000000000000000003", is_verified=True),
    ]
    unique = resolve_payable_account("V-ACME", accounts)
    assert unique.kind is ResolutionKind.UNIQUE
    assert unique.account_id == "ACC-ACME-1"
    assert unique.candidate_ids == ("ACC-ACME-1",)

    ambiguous_accounts = [
        *accounts,
        VendorAccount("ACC-BETA-2", "V-BETA", "0000000000000000000004", is_verified=True),
        VendorAccount("ACC-BETA-1", "V-BETA", "0000000000000000000005", is_verified=True),
    ]
    ambiguous = resolve_payable_account("V-BETA", ambiguous_accounts)
    assert ambiguous.kind is ResolutionKind.AMBIGUOUS
    assert ambiguous.account_id is None
    assert ambiguous.candidate_ids == ("ACC-BETA-1", "ACC-BETA-2")

    none_accounts = [
        VendorAccount("ACC-GAMMA-1", "V-GAMMA", "0000000000000000000006", is_verified=False),
        VendorAccount("ACC-ACME-1", "V-ACME", "0000000000000000000003", is_verified=True),
    ]
    none_res = resolve_payable_account("V-GAMMA", none_accounts)
    assert none_res.kind is ResolutionKind.NONE
    assert none_res.account_id is None
    assert none_res.candidate_ids == ()


@pytest.mark.safety
def test_transitions_from_terminal_states_rejected() -> None:
    for target in (
        InvoiceStatus.PAID,
        InvoiceStatus.PENDING_HUMAN_INPUT,
        InvoiceStatus.IN_REVIEW,
    ):
        assert transition(InvoiceStatus.RECEIVED, target) is target

    with pytest.raises(InvalidTransition):
        transition(InvoiceStatus.RECEIVED, InvoiceStatus.RECEIVED)

    for source in (
        InvoiceStatus.PAID,
        InvoiceStatus.PENDING_HUMAN_INPUT,
        InvoiceStatus.IN_REVIEW,
    ):
        for target in InvoiceStatus:
            with pytest.raises(InvalidTransition):
                transition(source, target)


@pytest.mark.safety
@pytest.mark.parametrize(
    ("cents", "currency"),
    [
        (100.0, "USD"),
        (True, "USD"),
        (False, "USD"),
        (0, "USD"),
        (-1, "USD"),
        ("100", "USD"),
        (100, ""),
        (100, "US"),
        (100, "USDD"),
        (100, "usd"),
        (100, "123"),
        (100, "U$D"),
        (100, "ÜSD"),
    ],
)
def test_money_rejects_float_bool_nonpositive_bad_currency(
    cents: object,
    currency: object,
) -> None:
    with pytest.raises(ValueError):
        Money(cents=cents, currency=currency)  # type: ignore[arg-type]

    valid = Money(cents=100, currency="USD")
    assert valid == Money(100, "USD")
    assert isinstance(Decision(Action.PAY, (), "ACC-1", 0), Decision)


def test_masked_cbu_shows_last4_only() -> None:
    account = VendorAccount(
        account_id="ACC-ACME-1",
        vendor_id="V-ACME",
        cbu="0123456789012345678901",
        is_verified=True,
    )
    assert account.masked_cbu == "****8901"
