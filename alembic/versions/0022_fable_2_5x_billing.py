"""Bill existing Fable subscription usage at 2.5 times its API cost."""

from datetime import UTC, datetime
from decimal import Decimal

import sqlalchemy as sa

from alembic import op

revision = "0022_fable_2_5x_billing"
down_revision = "0021_user_binding_expiration"
branch_labels = None
depends_on = None

_ZERO = Decimal("0")
_MONEY_LIMIT = Decimal("100000000")
_MONEY_QUANTUM = Decimal("0.0000000001")
_FABLE_SURCHARGE_MULTIPLIER = Decimal("1.5")
_ESTIMATE_FIELDS = ("estimated_total_usd", "estimate_used_usd", "estimate_percent", "estimate_snapshot_at", "estimate_recorded_at")
_AUDIT_ACTION = "DEVICE_FABLE_RATE_MIGRATED"


def _invalid_evidence_at(segment):
    if segment["latest_sampled_at"] is None and segment["confirmed_used_usd"] is None:
        return None
    return segment["latest_sampled_at"] or segment["baseline_captured_at"]


def _repair_segment(bind, segments, segment):
    before = segment["confirmed_used_usd"]
    amount = before
    quality = segment["quality"]
    values = {}
    endpoints = (
        segment["baseline_total_usd"],
        segment["latest_total_usd"],
        segment["baseline_fable_usd"],
        segment["latest_fable_usd"],
    )
    if segment["billing_valid"]:
        if all(value is not None for value in endpoints):
            raw_delta = segment["latest_total_usd"] - segment["baseline_total_usd"]
            fable_delta = segment["latest_fable_usd"] - segment["baseline_fable_usd"]
            candidate = (
                (segment["imported_used_usd"] or _ZERO) + raw_delta + fable_delta * _FABLE_SURCHARGE_MULTIPLIER
            ).quantize(_MONEY_QUANTUM)
            if raw_delta < 0 or fable_delta < 0 or candidate >= _MONEY_LIMIT or (before is not None and candidate < before):
                quality = "NEEDS_REVIEW"
                values.update(billing_valid=False, billing_invalid_at=_invalid_evidence_at(segment))
            else:
                amount = candidate
        else:
            quality = "NEEDS_REVIEW"
            values.update(billing_valid=False, billing_invalid_at=_invalid_evidence_at(segment))

    values.update(confirmed_used_usd=amount, quality=quality)
    bind.execute(segments.update().where(segments.c.id == segment["id"]).values(**values))
    return amount, quality


def _repair_current_rounds(bind, tables, now):
    cycles = tables["device_quota_cycles"]
    ledgers = tables["device_cycle_ledgers"]
    segments = tables["device_usage_segments"]
    audits = tables["audit_logs"]
    current_ledgers = bind.execute(sa.select(ledgers).join(cycles, cycles.c.id == ledgers.c.cycle_id).where(
        cycles.c.status != "EXPIRED", cycles.c.started_at <= now, cycles.c.reset_at > now,
    )).mappings().all()
    for ledger in current_ledgers:
        rows = bind.execute(sa.select(segments).where(segments.c.ledger_id == ledger["id"]).order_by(segments.c.id)).mappings().all()
        amounts = []
        review_ids = []
        unknown = False
        for segment in rows:
            amount, quality = _repair_segment(bind, segments, segment)
            if amount is not None:
                amounts.append(amount)
            else:
                unknown = True
            if quality == "NEEDS_REVIEW":
                review_ids.append(segment["id"])
            elif quality != "VERIFIED":
                unknown = True

        amount = sum(amounts, _ZERO) if amounts else None
        old_amount = ledger["confirmed_used_usd"]
        review = bool(review_ids) or ledger["quality"] == "NEEDS_REVIEW" or (unknown and bool(amounts))
        invalid_total = False
        if amount is not None and amount >= _MONEY_LIMIT:
            amount = old_amount
            review = True
            invalid_total = True
        if old_amount is not None and (amount is None or amount < old_amount):
            amount = old_amount
            review = True
            invalid_total = True
        if invalid_total:
            for segment in rows:
                bind.execute(segments.update().where(segments.c.id == segment["id"]).values(
                    billing_valid=False, billing_invalid_at=_invalid_evidence_at(segment),
                ))
            review_ids = [segment["id"] for segment in rows]
        quality = "NEEDS_REVIEW" if review else "VERIFIED" if rows and not unknown and amount is not None else "UNKNOWN"
        bind.execute(ledgers.update().where(ledgers.c.id == ledger["id"]).values(
            confirmed_used_usd=amount, quality=quality, updated_at=now,
        ))
        bind.execute(audits.insert().values(
            actor_type="SYSTEM", action=_AUDIT_ACTION, target_type="DEVICE_CYCLE_LEDGER",
            target_id=str(ledger["id"]), result=quality, created_at=now,
            parameters_summary={
                "cycle_id": ledger["cycle_id"],
                "fable_rate": "2.5",
                "old_confirmed_used_usd": str(old_amount) if old_amount is not None else None,
                "new_confirmed_used_usd": str(amount) if amount is not None else None,
                "review_segment_ids": review_ids,
            },
        ))


def upgrade() -> None:
    bind = op.get_bind()
    metadata = sa.MetaData()
    metadata.reflect(bind=bind, only=["device_quota_cycles", "device_cycle_ledgers", "device_usage_segments", "audit_logs"])
    now = datetime.now(UTC)
    _repair_current_rounds(bind, metadata.tables, now)
    bind.execute(metadata.tables["device_quota_cycles"].update().values(**dict.fromkeys(_ESTIMATE_FIELDS)))


def downgrade() -> None:
    bind = op.get_bind()
    migrated = bind.execute(sa.text("SELECT 1 FROM audit_logs WHERE action = :action LIMIT 1"), {"action": _AUDIT_ACTION}).first()
    recorded = bind.execute(sa.text(
        "SELECT 1 FROM device_usage_segments WHERE baseline_fable_usd IS NOT NULL OR latest_fable_usd IS NOT NULL LIMIT 1"
    )).first()
    if migrated is not None or recorded is not None:
        raise RuntimeError("cannot downgrade 0022_fable_2_5x_billing after subscription billing is migrated")
