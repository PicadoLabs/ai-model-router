"""Add explicit is_admin flag to api_keys table."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "9c3b8f12e4a1"
down_revision = "f7ad29b54c16"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = inspect(op.get_bind())
    if not inspector.has_table("api_keys"):
        return
    columns = {col["name"] for col in inspector.get_columns("api_keys")}
    if "is_admin" not in columns:
        op.add_column(
            "api_keys",
            sa.Column("is_admin", sa.Boolean(), nullable=False, server_default=sa.false()),
        )


def downgrade() -> None:
    inspector = inspect(op.get_bind())
    if not inspector.has_table("api_keys"):
        return
    columns = {col["name"] for col in inspector.get_columns("api_keys")}
    if "is_admin" in columns:
        op.drop_column("api_keys", "is_admin")
