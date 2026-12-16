"""dataexportrun.built_flags (what an export artifact was built to hold)

Revision ID: 813a9758cc56
Revises: d9a4c7e2b5f1
Create Date: 2026-12-09 14:00:00.000000

Adds ONE additive nullable column to `dataexportrun`:

  dataexportrun.built_flags  JSON NULL. {"sees_hidden_keys", "sees_spend", "key_content"}
              stamped when the run finalizes. A fetch whose caller may not read one of
              those classes is refused (#1438, #1482). NULL (every
              legacy run) = refused below manager until the 72 h retention reaps it.

Hand-written off the head d9a4c7e2b5f1. The SQLite non-alembic boot path carries the same
column in db._ADDED_COLUMNS["dataexportrun"].
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '813a9758cc56'
down_revision: Union[str, None] = 'd9a4c7e2b5f1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('dataexportrun', schema=None) as batch_op:
        batch_op.add_column(sa.Column('built_flags', sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('dataexportrun', schema=None) as batch_op:
        batch_op.drop_column('built_flags')
