"""evalrun.estimated_tokens (the pre-run token estimate, for the department meter)

Revision ID: e3b7c5a9d2f4
Revises: 813a9758cc56
Create Date: 2026-12-09 12:00:00.000000

Adds ONE additive column to `evalrun`:

  evalrun.estimated_tokens  INTEGER NOT NULL DEFAULT 0. An evaluation run's pre-run token
              estimate. Schema parity with other editions; this edition does not use it.
              0 (every legacy row) = nothing reserved.

The SQLite non-alembic boot path carries the same column in db._ADDED_COLUMNS["evalrun"].
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'e3b7c5a9d2f4'
down_revision: Union[str, None] = '813a9758cc56'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('evalrun', schema=None) as batch_op:
        batch_op.add_column(
            sa.Column('estimated_tokens', sa.Integer(), nullable=False, server_default='0')
        )


def downgrade() -> None:
    with op.batch_alter_table('evalrun', schema=None) as batch_op:
        batch_op.drop_column('estimated_tokens')
