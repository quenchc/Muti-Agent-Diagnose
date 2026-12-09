"""Reconcile a restored database against its retired predecessor and provider records."""

import json
import re
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
from uuid import UUID
from zoneinfo import ZoneInfo

from psycopg import Connection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.modules.models.ledger import BILLING_LOCK, MAX_LEDGER_AMOUNT, retired_successor

SHANGHAI = ZoneInfo("Asia/Shanghai")
ZERO = Decimal(0)
PRICE_FIELDS = (
    "model",
    "source_url",
    "effective_from",
    "effective_until",
    "peak_cached",
    "peak_uncached",
    "peak_output",
    "off_peak_cached",
    "off_peak_uncached",
    "off_peak_output",
)


class BillingReconciliationError(RuntimeError):
    pass


@dataclass(frozen=True)
class MonthEvidence:
    billed: Decimal
    available: Decimal
    reserved: Decimal


@dataclass(frozen=True)
class Settlement:
    actual: Decimal
    provider_response_id: str


@dataclass(frozen=True)
class BillingEvidence:
    reference: str
    months: dict[date, MonthEvidence]
    settlements: dict[tuple[UUID, int], Settlement]

    def digest(self) -> str:
        values = [
            self.reference,
            [
                [
                    period.isoformat(),
                    str(m.billed.normalize()),
                    str(m.available.normalize()),
                    str(m.reserved.normalize()),
                ]
                for period, m in sorted(self.months.items())
            ],
            [
                [str(key[0]), key[1], str(s.actual.normalize()), s.provider_response_id]
                for key, s in sorted(self.settlements.items())
            ],
        ]
        return sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class Attempt:
    call_id: UUID
    attempt: int
    task_or_batch_id: str
    scope: str
    price_id: int
    dispatch_intended_at: datetime
    month: date
    reserved: Decimal
    status: str
    actual: Decimal | None
    provider_response_id: str | None
    usage: dict | None
    settlement_evidence: str | None

    @property
    def key(self) -> tuple[UUID, int]:
        return self.call_id, self.attempt

    def intent(self) -> tuple:
        return (
            self.task_or_batch_id,
            self.scope,
            self.dispatch_intended_at,
            self.month,
            self.reserved,
        )


def initialize_billing(connection: Connection) -> None:
    connection.execute("""
        CREATE TABLE cxo_recovery.billing_month (
            month date PRIMARY KEY CHECK (extract(day from month) = 1),
            billed numeric NOT NULL CHECK (billed >= 0 AND billed < 'Infinity'),
            available numeric NOT NULL CHECK (available >= 0 AND available < 'Infinity'),
            reserved numeric NOT NULL CHECK (reserved >= 0 AND reserved < 'Infinity'),
            dispatch_limit numeric NOT NULL
                CHECK (dispatch_limit >= 0 AND dispatch_limit < 'Infinity'),
            reference text NOT NULL,
            evidence_digest text NOT NULL
        )
        """)


def _amount(value, field: str) -> Decimal:
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,16}(?:\.[0-9]{1,12})?", value):
        return Decimal(value)
    if type(value) is int and 0 <= value < MAX_LEDGER_AMOUNT:
        return Decimal(value)
    raise BillingReconciliationError(f"Enter a nonnegative exact RMB amount for {field}")


def _label(value, name: str) -> str:
    if isinstance(value, str) and 0 < len(value.strip()) <= 250 and value.isprintable():
        return value.strip()
    raise BillingReconciliationError(f"Enter a printable {name}")


def _parse_evidence(raw) -> BillingEvidence:
    if not isinstance(raw, dict) or not {"reference", "months"} <= raw.keys() <= {
        "reference",
        "months",
        "settlements",
    }:
        raise BillingReconciliationError(
            "Evidence requires a reference and monthly provider totals"
        )
    reference = _label(raw["reference"], "provider evidence reference")
    if not isinstance(raw["months"], dict) or not raw["months"]:
        raise BillingReconciliationError("Supply affected months as an object keyed by YYYY-MM")
    months = {}
    for name, record in raw["months"].items():
        try:
            month = date.fromisoformat(name + "-01")
        except (TypeError, ValueError):
            raise BillingReconciliationError("Expected affected months in YYYY-MM format") from None
        if not isinstance(record, dict) or record.keys() != {"billed", "available", "reserved"}:
            raise BillingReconciliationError(
                f"{name} requires billed, available and reserved amounts"
            )
        months[month] = MonthEvidence(**{key: _amount(value, key) for key, value in record.items()})
    raw_settlements = raw.get("settlements", [])
    if not isinstance(raw_settlements, list):
        raise BillingReconciliationError("Settlements must be a list of provider receipts")
    settlements = {}
    for row in raw_settlements:
        if not isinstance(row, dict) or row.keys() != {
            "call_id",
            "attempt",
            "actual",
            "provider_response_id",
        }:
            raise BillingReconciliationError(
                "A settlement requires its call ID, attempt and receipt"
            )
        try:
            call_id = UUID(row["call_id"])
        except (AttributeError, TypeError, ValueError):
            raise BillingReconciliationError("Settlement call_id must be a UUID") from None
        attempt = row["attempt"]
        if type(attempt) is not int or not 1 <= attempt <= 3:
            raise BillingReconciliationError("Settlement attempt must be 1, 2 or 3")
        key = call_id, attempt
        if key in settlements:
            raise BillingReconciliationError(f"Duplicate settlement for {call_id}:{attempt}")
        settlements[key] = Settlement(
            _amount(row["actual"], "settlement actual"),
            _label(row["provider_response_id"], "provider receipt ID"),
        )
    return BillingEvidence(reference, months, settlements)


def _affected_months(snapshot: datetime, current: date) -> set[date]:
    first = snapshot.astimezone(SHANGHAI).date().replace(day=1)
    if first > current:
        raise BillingReconciliationError("The snapshot billing month is in the future")
    start = first.year * 12 + first.month - 1
    stop = current.year * 12 + current.month
    return {date(index // 12, index % 12 + 1, 1) for index in range(start, stop)}


def _verify_months(
    months: dict[date, MonthEvidence],
    totals: dict[date, tuple[Decimal, Decimal]],
    affected: set[date],
    current: date,
) -> dict[date, Decimal]:
    if set(months) != affected:
        needed = ", ".join(month.isoformat()[:7] for month in sorted(affected))
        raise BillingReconciliationError(
            f"Provider evidence must cover exactly these months: {needed}"
        )
    limits = {}
    all_reserves = sum(reserved for _, reserved in totals.values())
    for month, provider in sorted(months.items()):
        billed, reserved = totals.get(month, (ZERO, ZERO))
        period = month.isoformat()[:7]
        if billed != provider.billed:
            raise BillingReconciliationError(
                f"{period} provider billed total differs from the ledger"
            )
        if reserved != provider.reserved:
            raise BillingReconciliationError(
                f"{period} outstanding reserve differs from the ledger"
            )
        needed = all_reserves if month == current else reserved
        if provider.available < needed:
            raise BillingReconciliationError(f"{period} available balance does not cover reserves")
        external_reserve = all_reserves - reserved if month == current else ZERO
        limits[month] = billed + provider.available - external_reserve
    return limits


def _attempts(connection: Connection) -> dict[tuple[UUID, int], Attempt]:
    with connection.cursor(row_factory=dict_row) as cursor:
        cursor.execute("""
            SELECT call_id, attempt, task_or_batch_id, scope, price_id, dispatch_intended_at,
                   month, reserved, status, actual, provider_response_id, usage, settlement_evidence
            FROM model_call_ledger
            """)
        return {(row["call_id"], row["attempt"]): Attempt(**row) for row in cursor}


def _prices(connection: Connection) -> dict[int, tuple]:
    return {
        row[0]: row[1:]
        for row in connection.execute(
            f"SELECT id, {', '.join(PRICE_FIELDS)} FROM model_price"
        ).fetchall()
    }


def _map_prices(connection: Connection, original: dict[int, tuple], restored: dict[int, tuple]):
    target_ids = {(p[0], p[2]): id_ for id_, p in restored.items()}
    mapped = {}
    for id_, price in original.items():
        target_id = target_ids.get((price[0], price[2]))
        if target_id is None:
            target_id = connection.execute(
                f"INSERT INTO model_price ({', '.join(PRICE_FIELDS)}) "
                f"VALUES ({', '.join(['%s'] * len(PRICE_FIELDS))}) RETURNING id",
                price,
            ).fetchone()[0]
        elif restored[target_id] != price:
            raise BillingReconciliationError("Restored and retired model prices disagree")
        mapped[id_] = target_id
    return mapped


def _merge_attempt(
    before: Attempt | None,
    original: Attempt,
    target_price: int,
    settlement: Settlement | None,
    reference: str,
) -> Attempt:
    if before is not None and (
        before.intent() != original.intent()
        or before.price_id != target_price
        or (before.actual is not None and before.actual != original.actual)
        or (
            before.provider_response_id
            and before.provider_response_id != original.provider_response_id
        )
    ):
        raise BillingReconciliationError(
            f"Ledger conflict for {original.call_id}:{original.attempt}"
        )
    merged = replace(original, price_id=target_price)
    if settlement is not None:
        response = merged.provider_response_id
        if (response and response != settlement.provider_response_id) or (
            merged.actual is not None and merged.actual != settlement.actual
        ):
            raise BillingReconciliationError(
                f"Conflicting receipt for {original.call_id}:{original.attempt}"
            )
        merged = replace(
            merged,
            status="settled",
            actual=settlement.actual,
            provider_response_id=settlement.provider_response_id,
            settlement_evidence=merged.settlement_evidence or f"recovery: {reference}",
        )
    elif merged.status in {"in_flight", "awaiting_receipt"}:
        merged = replace(merged, status="unknown")
    return merged


def _rollback_receipt(before: Attempt | None, successor: Attempt) -> Attempt:
    if before is None or before.intent() != successor.intent():
        return successor
    if successor.actual is not None or (
        successor.provider_response_id
        and before.provider_response_id != successor.provider_response_id
    ):
        return successor
    if before.actual is not None or (
        before.provider_response_id and not successor.provider_response_id
    ):
        return replace(before, price_id=successor.price_id)
    return successor


def _totals(attempts) -> dict[date, tuple[Decimal, Decimal]]:
    actuals = defaultdict(Decimal)
    reserves = defaultdict(Decimal)
    paid_receipts = set()
    for attempt in attempts:
        if attempt.actual is None:
            reserves[attempt.month] += attempt.reserved
        else:
            actuals[attempt.month] += attempt.actual
            receipt = attempt.provider_response_id
            if receipt and attempt.actual > 0:
                if receipt in paid_receipts:
                    raise BillingReconciliationError("A billed provider receipt appears twice")
                paid_receipts.add(receipt)
    return {month: (actuals[month], reserves[month]) for month in actuals.keys() | reserves.keys()}


def _save_attempt(connection: Connection, attempt: Attempt):
    connection.execute(
        """
        INSERT INTO model_call_ledger (
            call_id, attempt, task_or_batch_id, scope, price_id, dispatch_intended_at, month,
            reserved, status, actual, provider_response_id, usage, settlement_evidence
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (call_id, attempt) DO UPDATE SET
            status = EXCLUDED.status, actual = EXCLUDED.actual,
            provider_response_id = EXCLUDED.provider_response_id, usage = EXCLUDED.usage,
            settlement_evidence = EXCLUDED.settlement_evidence, retryable = false,
            retry_not_before = NULL
        """,
        (
            *attempt.key,
            attempt.task_or_batch_id,
            attempt.scope,
            attempt.price_id,
            attempt.dispatch_intended_at,
            attempt.month,
            attempt.reserved,
            attempt.status,
            attempt.actual,
            attempt.provider_response_id,
            Jsonb(attempt.usage) if attempt.usage is not None else None,
            attempt.settlement_evidence,
        ),
    )


def _report(connection: Connection, reviewed_at: datetime, *, repeated: bool) -> dict:
    rows = connection.execute("""
        SELECT month, billed, available, reserved, dispatch_limit
        FROM cxo_recovery.billing_month ORDER BY month
        """).fetchall()
    return {
        "reviewed_at": reviewed_at.isoformat(),
        "repeated": repeated,
        "months": {
            month.isoformat()[:7]: {
                "billed": str(billed),
                "available": str(available),
                "reserved": str(reserved),
                "dispatch_limit": str(limit),
            }
            for month, billed, available, reserved, limit in rows
        },
    }


def reconcile_billing(target: Connection, source: Connection, evidence: dict) -> dict:
    """Verify and apply the restored billing ledger within the caller's transaction."""
    verified = _parse_evidence(evidence)
    digest = verified.digest()
    # The retired source cannot accrue usage after this read. Serialize with any late local receipt.
    with source.transaction(), target.transaction():
        retired_db = source.execute("SELECT current_database()").fetchone()[0]
        target_db = target.execute("SELECT current_database()").fetchone()[0]
        if retired_db == target_db:
            raise BillingReconciliationError("The restored and retired databases must be distinct")
        source.execute(BILLING_LOCK)
        target.execute(BILLING_LOCK)
        state = target.execute("""
            SELECT source_db, backup_at, activated_at, billing_reviewed_at,
                   date_trunc('month', clock_timestamp() AT TIME ZONE 'Asia/Shanghai')::date,
                   COALESCE((to_jsonb(state)->>'rollback_mode')::boolean, false)
            FROM cxo_recovery.state AS state WHERE id FOR UPDATE
            """).fetchone()
        if state is None or state[2] is None:
            raise BillingReconciliationError(
                "Activate the restored database before reconciling billing"
            )
        source_db, snapshot, _, reviewed, current, rollback = state
        if reviewed is not None:
            prior = target.execute(
                "SELECT DISTINCT evidence_digest FROM cxo_recovery.billing_month"
            ).fetchall()
            if prior != [(digest,)]:
                raise BillingReconciliationError("Recovery billing was already reconciled")
            return _report(target, reviewed, repeated=True)
        if retired_db != source_db or retired_successor(source) != target_db:
            raise BillingReconciliationError(
                "Use the retired database registered for this recovery"
            )

        before = _attempts(target)
        original = _attempts(source)
        retained = before.keys() - original.keys()
        if retained and not rollback:
            raise BillingReconciliationError("The retired ledger is missing restored attempts")
        if verified.settlements.keys() - (original.keys() | retained):
            raise BillingReconciliationError("A provider receipt names an unknown ledger attempt")
        if any(
            original[key].dispatch_intended_at < snapshot for key in original.keys() - before.keys()
        ):
            raise BillingReconciliationError(
                "A retired attempt predates the snapshot and is missing from it"
            )

        prices = _map_prices(target, _prices(source), _prices(target))
        affected = _affected_months(snapshot, current)
        merged = {
            key: _merge_attempt(
                before[key],
                before[key],
                before[key].price_id,
                verified.settlements.get(key),
                verified.reference,
            )
            for key in retained
        }
        affected.update(attempt.month for attempt in merged.values())
        for key, attempt in original.items():
            if rollback:
                attempt = _rollback_receipt(before.get(key), attempt)
            result = _merge_attempt(
                before.get(key),
                attempt,
                prices[attempt.price_id],
                verified.settlements.get(key),
                verified.reference,
            )
            if result.month > current:
                raise BillingReconciliationError("A ledger attempt has a future billing month")
            merged[key] = result
            if result != before.get(key) or result.actual is None:
                affected.add(result.month)
        totals = _totals(merged.values())
        limits = _verify_months(verified.months, totals, affected, current)
        for key, attempt in merged.items():
            if attempt != before.get(key) or attempt.actual is None:
                _save_attempt(target, attempt)
        with target.cursor() as cursor:
            cursor.executemany(
                """
                INSERT INTO cxo_recovery.billing_month
                    (month, billed, available, reserved, dispatch_limit, reference, evidence_digest)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                [
                    (
                        month,
                        m.billed,
                        m.available,
                        m.reserved,
                        limits[month],
                        verified.reference,
                        digest,
                    )
                    for month, m in sorted(verified.months.items())
                ],
            )
        reviewed = target.execute("""
            UPDATE cxo_recovery.state SET billing_reviewed_at = clock_timestamp() WHERE id
            RETURNING billing_reviewed_at
            """).fetchone()[0]
        return _report(target, reviewed, repeated=False)
