"""job.org_id (the job's org, stamped at submit)

Revision ID: d9a4c7e2b5f1
Revises: b7e3f1a8c5d2
Create Date: 2026-12-08 23:30:00.000000

Adds ONE additive nullable column to `job`:

  job.org_id  INTEGER NULL. The org the job belonged to when it was submitted (the creator's
              org, or the referenced content's org for a pseudo-actor). jobs.job_org_id reads
              it first, so a job never follows its creator to another org after
              move_user_to_org. NULL (every legacy row) = resolved as before.

Hand-written off the head b7e3f1a8c5d2. The SQLite non-alembic boot path carries the same
column in db._ADDED_COLUMNS["job"].
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'd9a4c7e2b5f1'
down_revision: Union[str, None] = 'b7e3f1a8c5d2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('job', schema=None) as batch_op:
        batch_op.add_column(sa.Column('org_id', sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('job', schema=None) as batch_op:
        batch_op.drop_column('org_id')
