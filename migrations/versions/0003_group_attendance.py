import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"


def upgrade():
    op.add_column("visits", sa.Column("source_attendance", sa.Integer()))
    op.add_column("visits", sa.Column("manual_attendance", sa.Integer()))
