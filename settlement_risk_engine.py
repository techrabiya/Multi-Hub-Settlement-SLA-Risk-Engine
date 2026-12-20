from __future__ import annotations

from collections import defaultdict
from datetime import date
from typing import Any


VALID_STATUSES = {"SETTLED", "HELD", "CHARGEBACK", "REVERSED"}


def _to_float(value: Any, default: float = 0.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _parse_date_key(txn_date: Any) -> tuple[int, str]:
    """एक ही दिन के एकाधिक ट्रांज़ैक्शन का क्रम सुरक्षित रखने के लिए की।"""
    if isinstance(txn_date, date):
        return (0, txn_date.isoformat())
    if isinstance(txn_date, str) and txn_date.strip():
        return (0, txn_date.strip())
    return (1, "")


def _is_quarantined(rec: dict[str, Any]) -> bool:
    invoice_amt = _to_float(rec.get("invoice_amt"), default=-1.0)
    expected_days = _to_float(rec.get("expected_days"), default=-1.0)
    actual_days = _to_float(rec.get("actual_days"), default=-1.0)
    return invoice_amt <= 0 or expected_days <= 0 or actual_days < 0


def compute_drift_loss(rec: dict[str, Any]) -> float:
    status = str(rec.get("status") or "").strip().upper()
    invoice_amt = _to_float(rec.get("invoice_amt"))
    expected_days = _to_float(rec.get("expected_days"))
    actual_days = _to_float(rec.get("actual_days"))
    raw_cb = rec.get("chargeback_amt")

    if status in {"CHARGEBACK", "REVERSED"}:
        if raw_cb is None:
            return round(invoice_amt, 2)
        cb_amt = _to_float(raw_cb)
        return round(invoice_amt if cb_amt == 0.0 else cb_amt, 2)

    if status == "HELD":
        return round(invoice_amt * 0.15, 2)

    if status == "SETTLED" and actual_days > expected_days:
        return round(invoice_amt * 0.04 * (actual_days - expected_days), 2)

    return 0.0


def audit_settlements(records: list[dict[str, Any]] | None) -> dict[str, Any]:
    """
    हर रिकॉर्ड की जाँच, ड्रिफ्ट लॉस गणना, मर्चेंट-वार ब्रीच स्ट्रीक्स और
    एस्केलेशन वर्डिक्ट लौटाता है।
    """
    if not records:
        return {
            "valid_count": 0,
            "quarantined_count": 0,
            "quarantined": [],
            "total_drift_loss": 0.0,
            "merchant_streaks": {},
            "escalations": [],
        }

    quarantined: list[dict[str, Any]] = []
    valid_records: list[dict[str, Any]] = []
    total_drift_loss = 0.0

    for idx, rec in enumerate(records):
        if not isinstance(rec, dict):
            quarantined.append({"index": idx, "reason": "invalid_record_type", "record": rec})
            continue

        if _is_quarantined(rec):
            quarantined.append({"index": idx, "reason": "invalid_values", "record": rec})
            continue

        loss = compute_drift_loss(rec)
        total_drift_loss = round(total_drift_loss + loss, 2)

        enriched = dict(rec)
        enriched["_orig_index"] = idx
        enriched["drift_loss"] = loss
        enriched["is_breach"] = _to_float(rec.get("actual_days")) > _to_float(rec.get("expected_days"))
        enriched["is_dispute"] = str(rec.get("dispute") or "").strip().upper() == "YES"
        valid_records.append(enriched)

    by_merchant: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for rec in valid_records:
        merchant_id = str(rec.get("merchant_id") or "UNKNOWN")
        by_merchant[merchant_id].append(rec)

    merchant_streaks: dict[str, list[dict[str, Any]]] = {}
    escalations: list[dict[str, Any]] = []

    for merchant_id, m_records in by_merchant.items():
        # स्थिर सॉर्ट (Python Timsort): एक ही दिन के ट्रांज़ैक्शन का मूल क्रम सुरक्षित रहता है
        ordered = sorted(
            m_records,
            key=lambda r: (_parse_date_key(r.get("txn_date")), r["_orig_index"]),
        )

        # Gaps & Islands: लगातार breaches के समूह बनाना
        streaks: list[list[dict[str, Any]]] = []
        current_island: list[dict[str, Any]] = []

        for rec in ordered:
            if rec["is_breach"]:
                current_island.append(rec)
            else:
                if current_island:
                    streaks.append(current_island)
                    current_island = []
        if current_island:
            streaks.append(current_island)

        qualifying_streaks = [s for s in streaks if len(s) >= 2]
        streak_summaries: list[dict[str, Any]] = []
        prev_loss: float | None = None

        for s_idx, island in enumerate(qualifying_streaks, start=1):
            streak_loss = round(sum(item["drift_loss"] for item in island), 2)
            dispute_count = sum(1 for item in island if item["is_dispute"])

            if prev_loss is not None and prev_loss > 0:
                jump_ratio: float | None = round(streak_loss / prev_loss, 2)
            else:
                jump_ratio = None

            if prev_loss is not None and streak_loss > prev_loss:
                verdict = "CRITICAL_ACCEL" if dispute_count >= 2 else "WATCH_SPIKE"
            else:
                verdict = "FIRST_OR_IMPROVED"

            summary = {
                "merchant_id": merchant_id,
                "streak_number": s_idx,
                "streak_len": len(island),
                "start_date": island[0].get("txn_date"),
                "end_date": island[-1].get("txn_date"),
                "txn_ids": [item.get("txn_id") for item in island],
                "streak_loss": streak_loss,
                "prev_loss": prev_loss,
                "jump_ratio": jump_ratio,
                "dispute_count": dispute_count,
                "verdict": verdict,
            }
            streak_summaries.append(summary)

            if verdict in {"CRITICAL_ACCEL", "WATCH_SPIKE"}:
                escalations.append(summary)

            prev_loss = streak_loss

        merchant_streaks[merchant_id] = streak_summaries

    return {
        "valid_count": len(valid_records),
        "quarantined_count": len(quarantined),
        "quarantined": quarantined,
        "total_drift_loss": total_drift_loss,
        "merchant_streaks": merchant_streaks,
        "escalations": escalations,
    }


if __name__ == "__main__":
    # Edge-case test 1: Quarantined / invalid record + empty/None resilience + same-day txns
    edge_records_1 = [
        {
            "txn_id": "Q1",
            "merchant_id": "M1",
            "hub_city": "Mumbai",
            "txn_date": "2026-12-01",
            "expected_days": 2,
            "actual_days": 1,
            "invoice_amt": 0,  # quarantine होना चाहिए
            "chargeback_amt": None,
            "status": "SETTLED",
            "dispute": "NO",
        },
        {
            "txn_id": "T1",
            "merchant_id": "M1",
            "hub_city": "Mumbai",
            "txn_date": "2026-12-02",
            "expected_days": 2,
            "actual_days": 4,
            "invoice_amt": 1000,
            "chargeback_amt": None,
            "status": "SETTLED",
            "dispute": "YES",
        },
        {
            "txn_id": "T2",
            "merchant_id": "M1",
            "hub_city": "Mumbai",
            "txn_date": "2026-12-02",  # उसी दिन दूसरा ट्रांज़ैक्शन
            "expected_days": 2,
            "actual_days": 5,
            "invoice_amt": 1000,
            "chargeback_amt": None,
            "status": "HELD",
            "dispute": "YES",
        },
    ]

    # Edge-case test 2: CRITICAL_ACCEL (streak_loss > prev_loss और dispute_count >= 2)
    edge_records_2 = [
        # Streak 1 (loss = 100 + 100 = 200)
        {"txn_id": "A1", "merchant_id": "M2", "hub_city": "Pune", "txn_date": "2026-11-01", "expected_days": 2, "actual_days": 3, "invoice_amt": 100, "chargeback_amt": None, "status": "CHARGEBACK", "dispute": "NO"},
        {"txn_id": "A2", "merchant_id": "M2", "hub_city": "Pune", "txn_date": "2026-11-02", "expected_days": 2, "actual_days": 4, "invoice_amt": 100, "chargeback_amt": None, "status": "CHARGEBACK", "dispute": "NO"},
        # Gap (breach नहीं)
        {"txn_id": "A3", "merchant_id": "M2", "hub_city": "Pune", "txn_date": "2026-11-05", "expected_days": 3, "actual_days": 2, "invoice_amt": 500, "chargeback_amt": 0, "status": "SETTLED", "dispute": "NO"},
        # Streak 2 (loss = 500 + 600 = 1100 > 200, disputes = 2 -> CRITICAL_ACCEL)
        {"txn_id": "A4", "merchant_id": "M2", "hub_city": "Pune", "txn_date": "2026-11-10", "expected_days": 2, "actual_days": 5, "invoice_amt": 500, "chargeback_amt": None, "status": "CHARGEBACK", "dispute": "YES"},
        {"txn_id": "A5", "merchant_id": "M2", "hub_city": "Pune", "txn_date": "2026-11-11", "expected_days": 2, "actual_days": 6, "invoice_amt": 600, "chargeback_amt": None, "status": "REVERSED", "dispute": "YES"},
    ]

    res1 = audit_settlements(edge_records_1)
    res2 = audit_settlements(edge_records_2)
    res_empty = audit_settlements([])

    assert res1["quarantined_count"] == 1
    assert res1["merchant_streaks"]["M1"][0]["streak_len"] == 2
    assert res2["escalations"][0]["verdict"] == "CRITICAL_ACCEL"
    assert res2["escalations"][0]["jump_ratio"] == 5.5
    assert res_empty["valid_count"] == 0
