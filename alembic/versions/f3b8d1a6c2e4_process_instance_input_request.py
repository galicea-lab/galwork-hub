"""process_instance.input_request: krok systemowy czeka na dane od użytkownika

Revision ID: f3b8d1a6c2e4
Revises: e8a4c2f6b1d9
Create Date: 2026-11-27 12:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = 'f3b8d1a6c2e4'
down_revision: Union[str, Sequence[str], None] = 'e8a4c2f6b1d9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('process_instance', sa.Column(
        'input_request',
        sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), 'postgresql'),
        nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('process_instance', 'input_request')
