"""workflowstep.doc_agent_options (per-step add-on settings; an inert column here)

Revision ID: b7e3f1a8c5d2
Revises: a6d2e9b4c1f7
Create Date: 2026-11-11 23:00:00.000000

Adds ONE additive nullable column to `workflowstep`:

  workflowstep.doc_agent_options  JSON NULL. Per-step add-on settings. This edition
                                  never reads or writes it; it exists so the schema
                                  matches other editions. NULL = the built-in defaults.

Hand-written off the head a6d2e9b4c1f7. The SQLite non-alembic boot path carries the same
column in db._ADDED_COLUMNS["workflowstep"] (the nullability-parity CI guard compares the two).
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'b7e3f1a8c5d2'
down_revision: Union[str, None] = 'a6d2e9b4c1f7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('workflowstep', schema=None) as batch_op:
        batch_op.add_column(sa.Column('doc_agent_options', sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('workflowstep', schema=None) as batch_op:
        batch_op.drop_column('doc_agent_options')
