"""청구기호 흐름 검사: sequence_status에 IN_PLACE(엉뚱한 책은 아님, 순서는 미검사) 추가

엉뚱한 책 검사와 순서 검사 기준 분리 (팀 합의 2026-12-06).

Revision ID: d8f2b6a4c710
Revises: c5e8a1f4b937
Create Date: 2026-12-06 12:00:00

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'd8f2b6a4c710'
down_revision: Union[str, Sequence[str], None] = 'c5e8a1f4b937'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 상태 코드 CHECK 제약 변경은 autogenerate가 감지하지 못하므로 직접 작성했다.
OLD = ("IN_ORDER", "OUT_OF_ORDER", "OUT_OF_PLACE", "UNIDENTIFIED", "DUPLICATE")
NEW = OLD + ("IN_PLACE",)


def _replace_check(values: tuple[str, ...]) -> None:
    op.drop_constraint("ck_verification_results_sequence_status", "verification_results", type_="check")
    op.create_check_constraint("ck_verification_results_sequence_status", "verification_results",
                               "sequence_status IN (" + ", ".join(f"'{v}'" for v in values) + ")")


def upgrade() -> None:
    """Upgrade schema."""
    _replace_check(NEW)


def downgrade() -> None:
    """Downgrade schema. IN_PLACE로 기록된 결과는 IN_ORDER로 되돌린다 (분류 흐름상 제자리였으므로)."""
    op.execute("UPDATE verification_results SET sequence_status = 'IN_ORDER' WHERE sequence_status = 'IN_PLACE'")
    _replace_check(OLD)
