"""scan_images: AI 분석 상태·원본 결과·부분 재촬영 관계 (BE 정식 통신 구조, 2026-12-05)

Revision ID: c5e8a1f4b937
Revises: 9b1e4d7c2a50
Create Date: 2026-12-05 20:00:00

- ocr_error_type: FAILED 사유 종류 (통신 오류와 AI 분석 실패 구분)
- analysis_started_at: AI에 분석을 요청한 시각
- ai_response: AI 응답 본문 그대로 (result.books·rescan 객체 보존)
- capture_round / parent_image_id / rescan_request_id: 최초 촬영과 부분 재촬영의 관계
- rescan_requests 제거: 9b1e4d7c2a50의 임시 초안 형식. 요청서 형식(ai_response 안의 rescan 객체)으로 대체.
  초안을 쓰는 화면·AI가 없어 값이 채워진 적 없다.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

# revision identifiers, used by Alembic.
revision: str = 'c5e8a1f4b937'
down_revision: Union[str, Sequence[str], None] = '9b1e4d7c2a50'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ERROR_TYPES = ('AI_CONNECTION', 'AI_HTTP_ERROR', 'AI_INVALID_RESPONSE', 'AI_ANALYSIS_FAILED', 'RESULT_SAVE_FAILED')
DATETIME = sa.DateTime().with_variant(mysql.DATETIME(fsp=6), 'mysql')


def upgrade() -> None:
    op.add_column('scan_images', sa.Column('ocr_error_type', sa.String(length=32), nullable=True))
    op.create_check_constraint('ck_scan_images_ocr_error_type', 'scan_images',
                               sa.column('ocr_error_type').in_(ERROR_TYPES))
    op.add_column('scan_images', sa.Column('analysis_started_at', DATETIME, nullable=True))
    op.add_column('scan_images', sa.Column('ai_response', sa.JSON(), nullable=True))
    op.add_column('scan_images', sa.Column('capture_round', sa.Integer(), server_default='1', nullable=False))
    op.add_column('scan_images', sa.Column('parent_image_id', sa.String(length=64), nullable=True))
    op.add_column('scan_images', sa.Column('rescan_request_id', sa.String(length=64), nullable=True))
    op.create_index(op.f('ix_scan_images_parent_image_id'), 'scan_images', ['parent_image_id'], unique=False)
    op.create_foreign_key(op.f('fk_scan_images_parent_image_id_scan_images'), 'scan_images', 'scan_images',
                          ['parent_image_id'], ['id'])
    op.drop_column('scan_images', 'rescan_requests')


def downgrade() -> None:
    op.add_column('scan_images', sa.Column('rescan_requests', sa.JSON(), nullable=True))
    op.drop_constraint(op.f('fk_scan_images_parent_image_id_scan_images'), 'scan_images', type_='foreignkey')
    op.drop_index(op.f('ix_scan_images_parent_image_id'), table_name='scan_images')
    op.drop_column('scan_images', 'rescan_request_id')
    op.drop_column('scan_images', 'parent_image_id')
    op.drop_column('scan_images', 'capture_round')
    op.drop_column('scan_images', 'ai_response')
    op.drop_column('scan_images', 'analysis_started_at')
    op.drop_constraint('ck_scan_images_ocr_error_type', 'scan_images', type_='check')
    op.drop_column('scan_images', 'ocr_error_type')
