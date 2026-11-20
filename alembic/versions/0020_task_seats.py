"""add carpool total seats and per-user seat counts for device tasks"""

import sqlalchemy as sa

from alembic import op

revision = "0020_task_seats"
down_revision = "0019_fable_billing"
branch_labels = None
depends_on = None

_SCOPE_CHECKS = (
    ("ck_device_task_scopes_total_seats_range", "total_seats >= 1 AND total_seats <= 100"),
    (
        "ck_device_task_scopes_pending_total_seats_range",
        "pending_total_seats IS NULL OR (pending_total_seats >= 1 AND pending_total_seats <= 100)",
    ),
    ("ck_device_task_scopes_seat_change_mode", "seat_change_mode IN ('IMMEDIATE', 'NEXT_ROUND')"),
)


def _scope_columns() -> list[sa.Column]:
    return [
        sa.Column("total_seats", sa.Integer(), server_default=sa.text("4"), nullable=False),
        sa.Column("pending_total_seats", sa.Integer(), nullable=True),
        sa.Column("seat_change_mode", sa.String(length=16), server_default=sa.text("'IMMEDIATE'"), nullable=False),
    ]


def upgrade() -> None:
    if op.get_bind().dialect.name == "sqlite":
        with op.batch_alter_table("device_task_scopes", recreate="always") as batch_op:
            for column in _scope_columns():
                batch_op.add_column(column)
            for name, condition in _SCOPE_CHECKS:
                batch_op.create_check_constraint(name, condition)
    else:
        for column in _scope_columns():
            op.add_column("device_task_scopes", column)
        for name, condition in _SCOPE_CHECKS:
            op.create_check_constraint(name, "device_task_scopes", condition)

    op.create_table(
        "device_task_seats",
        sa.Column("task_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("seats", sa.Integer(), nullable=False),
        sa.Column("updated_by", sa.BigInteger()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("seats >= 1 AND seats <= 100", name="ck_device_task_seats_seats_range"),
        sa.ForeignKeyConstraint(["task_id"], ["device_task_scopes.task_id"]),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("task_id", "user_id"),
    )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.execute(sa.text("SELECT 1 FROM device_task_seats LIMIT 1")).first() is not None:
        raise RuntimeError("cannot downgrade 0020_task_seats while per-user seat counts exist")
    if (
        bind.execute(
            sa.text(
                "SELECT 1 FROM device_task_scopes WHERE total_seats <> 4 OR pending_total_seats IS NOT NULL "
                "OR seat_change_mode <> 'IMMEDIATE' LIMIT 1"
            )
        ).first()
        is not None
    ):
        raise RuntimeError("cannot downgrade 0020_task_seats while a device task has a non-default seat configuration")

    op.drop_table("device_task_seats")
    if bind.dialect.name == "sqlite":
        with op.batch_alter_table("device_task_scopes", recreate="always") as batch_op:
            for name, _ in reversed(_SCOPE_CHECKS):
                batch_op.drop_constraint(name, type_="check")
            for column in ("seat_change_mode", "pending_total_seats", "total_seats"):
                batch_op.drop_column(column)
    else:
        for name, _ in reversed(_SCOPE_CHECKS):
            op.drop_constraint(name, "device_task_scopes", type_="check")
        for column in ("seat_change_mode", "pending_total_seats", "total_seats"):
            op.drop_column("device_task_scopes", column)
