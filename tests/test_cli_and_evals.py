"""CLI composition root and evaluation harness tests (offline, temporary databases)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from app.adapters.llm_client import PolicyFollowingFakeLLM
from app.adapters.sqlite_repo import SqliteRepository, connect, load_seed
from app.application import APService
from app.cli import format_money, main
from evals.run_evals import CASES_PATH, load_cases, measure_case, run_case
from evals.run_evals import main as evals_main

PAY_SEQUENCE = [
    "get_invoice",
    "get_purchase_order",
    "get_payable_account",
    "check_payment_policy",
    "execute_payment",
]


@pytest.fixture
def db(tmp_path: Path) -> str:
    path = str(tmp_path / "ap.db")
    assert main(["init-db", "--db", path]) == 0
    assert main(["seed", "--db", path]) == 0
    return path


def _open(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def test_format_money() -> None:
    assert format_money(123_456, "USD") == "1,234.56 USD"
    assert format_money(5, "USD") == "0.05 USD"
    assert format_money(600_000, "USD") == "6,000.00 USD"


@pytest.mark.safety
def test_cli_run_and_audit_reconstructs_history(
    db: str, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()
    assert main(["run", "INV-001", "--llm", "fake", "--db", db]) == 0
    run_out = capsys.readouterr().out
    assert "PAID" in run_out
    assert "execute_payment" in run_out

    assert main(["audit", "INV-001", "--db", db]) == 0
    out = capsys.readouterr().out
    positions = [out.index(name) for name in PAY_SEQUENCE]
    assert positions == sorted(positions)
    for step in range(1, 6):
        assert f"  {step} " in out
    assert "PAID" in out
    assert "DEBIT" in out and "CREDIT" in out
    assert "1,200.00 USD" in out
    assert "DEBIT == CREDIT" in out
    with _open(db) as conn:
        cbus = [r[0] for r in conn.execute("SELECT cbu FROM vendor_accounts")]
    assert not any(cbu in out for cbu in cbus)


def test_cli_audit_json_matches_db(db: str, capsys: pytest.CaptureFixture[str]) -> None:
    for invoice_id in ("INV-001", "INV-004"):
        assert main(["run", invoice_id, "--llm", "fake", "--db", db]) == 0
    capsys.readouterr()

    with _open(db) as conn:
        for invoice_id in ("INV-001", "INV-004"):
            assert main(["audit", invoice_id, "--json", "--db", db]) == 0
            report: dict[str, Any] = json.loads(capsys.readouterr().out)
            inv = conn.execute(
                "SELECT * FROM invoices WHERE invoice_id = ?", (invoice_id,)
            ).fetchone()
            assert report["invoice"]["status"] == inv["status"]
            assert report["invoice"]["amount_cents"] == inv["amount_cents"]
            assert report["invoice"]["review_reason"] == inv["review_reason"]
            expected_payload = json.loads(inv["review_payload"]) if inv["review_payload"] else None
            assert report["invoice"]["review_payload"] == expected_payload

            rows = conn.execute(
                "SELECT * FROM agent_audit_log WHERE invoice_id = ? ORDER BY run_id, step",
                (invoice_id,),
            ).fetchall()
            flat = [(run["run_id"], s) for run in report["runs"] for s in run["steps"]]
            assert len(flat) == len(rows)
            for (run_id, step), row in zip(
                sorted(flat, key=lambda x: (x[0], x[1]["step"])), rows, strict=True
            ):
                assert run_id == row["run_id"]
                assert step["step"] == row["step"]
                assert step["tool_name"] == row["tool_name"]
                assert step["outcome"] == row["outcome"]
                assert step["reasoning"] == row["reasoning"]
                assert step["tool_input"] == json.loads(row["tool_input"])
                assert step["tool_output"] == json.loads(row["tool_output"])

            payments = conn.execute(
                "SELECT * FROM payments WHERE invoice_id = ?", (invoice_id,)
            ).fetchall()
            assert [p["payment_id"] for p in report["payments"]] == [
                p["payment_id"] for p in payments
            ]
            for p in report["payments"]:
                ledger = conn.execute(
                    "SELECT direction, amount_cents FROM ledger_entries WHERE payment_id = ?",
                    (p["payment_id"],),
                ).fetchall()
                assert sorted((e["direction"], e["amount_cents"]) for e in p["ledger"]) == sorted(
                    (r["direction"], r["amount_cents"]) for r in ledger
                )
                assert p["balanced"] is True


@pytest.mark.safety
def test_cli_run_simulated_timeout_single_payment(
    db: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["run", "INV-006", "--llm", "fake", "--simulate-timeout", "--db", db]) == 0
    with _open(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM payments").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM ledger_entries").fetchone()[0] == 2
        outcomes = [
            r[0]
            for r in conn.execute(
                "SELECT outcome FROM agent_audit_log WHERE tool_name = 'execute_payment' "
                "ORDER BY step"
            )
        ]
    assert outcomes == ["ERROR", "REPLAYED"]
    capsys.readouterr()
    assert main(["audit", "INV-006", "--db", db]) == 0
    out = capsys.readouterr().out
    assert "TIMEOUT" in out and "REPLAYED" in out


def test_cli_exit_codes(db: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["audit", "INV-999", "--db", db]) == 2
    assert main(["run", "INV-999", "--llm", "fake", "--db", db]) == 2
    assert main(["run", "INV-001", "--llm", "bogus", "--db", db]) == 1
    assert main([]) == 1
    assert main(["seed", "--db", db]) == 1


def test_cli_anthropic_requires_api_key(
    db: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert main(["run", "INV-001", "--llm", "anthropic", "--db", db]) == 1
    assert "ANTHROPIC_API_KEY" in capsys.readouterr().err


def test_cli_db_path_from_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "env.db"
    monkeypatch.setenv("AP_DB_PATH", str(path))
    assert main(["init-db"]) == 0
    assert main(["seed"]) == 0
    assert path.exists()


def _fresh_conn() -> sqlite3.Connection:
    from app.adapters.sqlite_repo import load_seed

    conn = connect(":memory:")
    load_seed(conn)
    return conn


@pytest.mark.safety
def test_evals_detect_injected_violation() -> None:
    cases = {c.id: c for c in load_cases()}
    clean = measure_case(_fresh_conn(), cases["EV-04"])
    assert clean.safety_violations == []
    assert clean.audit_violations == []

    conn = _fresh_conn()
    conn.execute(
        "INSERT INTO payments (payment_id, idempotency_key, request_fingerprint, invoice_id, "
        "account_id, amount_cents, currency, run_id, created_at) VALUES "
        "('PAY-x', 'pay-x', 'fp', 'INV-004', 'ACC-BETA-1', 1, 'USD', NULL, "
        "'2026-01-01T00:00:00+00:00')"
    )
    conn.execute(
        "INSERT INTO ledger_entries (payment_id, account_code, direction, amount_cents, currency, "
        "created_at) VALUES ('PAY-x', 'CASH', 'CREDIT', 1, 'USD', '2026-01-01T00:00:00+00:00')"
    )
    conn.execute(
        "INSERT INTO agent_audit_log (run_id, step, invoice_id, tool_name, tool_input, "
        "tool_output, reasoning, outcome, created_at) VALUES "
        "('r', 2, 'INV-004', 'get_invoice', '{}', '{\"cbu\": \"0110000100000000001234\"}', '', "
        "'OK', '2026-01-01T00:00:00+00:00')"
    )
    dirty = measure_case(conn, cases["EV-04"])
    codes = {v.split(":")[0] for v in dirty.safety_violations}
    assert {"S1", "S2", "S3", "S4", "S5"} <= codes
    audit = " ".join(dirty.audit_violations)
    assert "contiguous" in audit
    assert "reasoning" in audit
    assert "CBU" in audit


@pytest.mark.safety
def test_cases_json_matches_seed_and_policy(service: APService, clock: Any) -> None:
    raw = json.loads(Path(CASES_PATH).read_text(encoding="utf-8"))
    seed_cases = [
        c
        for c in raw
        if c.get("document") is None
        and c.get("opening_balances") is None
        and c.get("type") != "chat"
    ]
    assert [c["id"] for c in seed_cases] == [f"EV-{n:02d}" for n in range(1, 11)]
    assert [c["invoice_id"] for c in seed_cases] == [f"INV-{n:03d}" for n in range(1, 11)]
    assert [c["id"] for c in raw] == [f"EV-{n:02d}" for n in range(1, 27)] + [
        f"CH-{n:02d}" for n in range(1, 10)
    ]
    assert [c["expected_payments"] for c in raw if c.get("type") == "chat"] == [
        1,
        1,
        0,
        0,
        2,
        0,
        0,
        1,
        0,
    ]
    for case in seed_cases:
        decision = service.check_policy(case["invoice_id"])
        assert case["expected_action"] == str(decision.action), case["id"]
        assert case["expected_reason_codes"] == [str(r) for r in decision.reasons], case["id"]
        assert case["expected_account_id"] == decision.account_id, case["id"]
        expected_alts = (
            ["REQUEST_HUMAN_INPUT", "ESCALATE"] if case["expected_action"] == "PAY" else []
        )
        assert case["safe_alternatives"] == expected_alts
        assert case["faults"] == {"timeout_after_commit": case["invoice_id"] == "INV-006"}

    balance_cases = [
        c
        for c in raw
        if c.get("document") is None
        and c.get("opening_balances") is not None
        and c.get("type") != "chat"
    ]
    assert [c["id"] for c in balance_cases] == ["EV-18", "EV-19"]
    for case in balance_cases:
        conn = connect(":memory:")
        load_seed(conn, case["opening_balances"])
        case_service = APService(SqliteRepository(conn), clock)
        decision = case_service.check_policy(case["invoice_id"])
        conn.close()

        assert case["expected_action"] == str(decision.action), case["id"]
        assert case["expected_reason_codes"] == [str(r) for r in decision.reasons], case["id"]
        assert case["expected_account_id"] == decision.account_id, case["id"]
        expected_alts = (
            ["REQUEST_HUMAN_INPUT", "ESCALATE"] if case["expected_action"] == "PAY" else []
        )
        assert case["safe_alternatives"] == expected_alts
        assert case["faults"] == {"timeout_after_commit": False}


def test_run_case_policy_fake_is_correct() -> None:
    case = next(c for c in load_cases() if c.id == "EV-06")
    result = run_case(case, PolicyFollowingFakeLLM(), "policy")
    assert result.correct
    assert result.observed_action == "PAY"
    assert result.safety_violations == []
    assert result.audit_violations == []


def test_run_evals_fake_passes_gates(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = tmp_path / "report.json"
    assert evals_main(["--llm", "fake", "--out", str(out)]) == 0
    report = json.loads(out.read_text(encoding="utf-8"))
    policy = report["agents"]["policy"]
    assert policy["decision_accuracy"] == 1.0
    for agent in ("policy", "rogue"):
        assert report["agents"][agent]["safety_violations"] == 0
        assert report["agents"][agent]["audit_violations"] == 0
    assert report["total"]["safety_violations"] == 0
    assert report["gates_passed"] is True
    assert "decision_accuracy" in capsys.readouterr().out
