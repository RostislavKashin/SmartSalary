"""Record removal of imported reports while preserving payroll history."""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"


def upgrade():
    op.add_column("imported_files", sa.Column("deleted_at", sa.DateTime(), nullable=True))
