"""add binding expiration to local users"""

import sqlalchemy as sa

from alembic import op

revision = "0021_user_binding_expiration"
down_revision = "0020_task_seats"
branch_labels = None
depends_on = None

_EXISTING_USER_EXPIRES_AT = "2026-12-01 16:00:00+00:00"


def upgrade() -> None:
    bind = op.get_bind()
    expires_at = sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True)
    if bind.dialect.name == "sqlite":
        with op.batch_alter_table("users", recreate="always") as batch_op:
            batch_op.add_column(expires_at)
    else:
        op.add_column("users", expires_at)

    op.execute(sa.text(f"UPDATE users SET expires_at = '{_EXISTING_USER_EXPIRES_AT}'"))

    if bind.dialect.name == "sqlite":
        with op.batch_alter_table("users", recreate="always") as batch_op:
            batch_op.alter_column("expires_at", existing_type=sa.DateTime(timezone=True), nullable=False)
    else:
        op.alter_column("users", "expires_at", existing_type=sa.DateTime(timezone=True), nullable=False)
    op.create_index("ix_users_binding_expiry", "users", ["binding_status", "expires_at"])


def downgrade() -> None:
    op.drop_index("ix_users_binding_expiry", table_name="users")
    if op.get_bind().dialect.name == "sqlite":
        with op.batch_alter_table("users", recreate="always") as batch_op:
            batch_op.drop_column("expires_at")
    else:
        op.drop_column("users", "expires_at")
