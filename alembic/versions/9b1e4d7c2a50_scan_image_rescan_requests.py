"""scan_images.rescan_requests (AI 재촬영 요청)

Revision ID: 9b1e4d7c2a50
Revises: 35717e80cf94
Create Date: 2026-12-05 19:00:00

NULL = AI가 재촬영 요청 정보를 보내지 않음(미제공), [] = 재촬영 요청 없음.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = '9b1e4d7c2a50'
down_revision: Union[str, Sequence[str], None] = '35717e80cf94'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('scan_images', sa.Column('rescan_requests', sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column('scan_images', 'rescan_requests')
