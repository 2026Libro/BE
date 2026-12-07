"""AI 결과의 책(사진 검출 객체·통합 도서) 1권을 흐름 검사에서 어디까지 쓸지 정한다.

새 형식 (AI가 place_check_eligible을 보냄, AI 요청 2026-12-07): AI가 준 값만 따른다.
  - requires_review=true                      → 판정 제외 (식별 점수가 높아도 오배가로 확정하지 않음)
  - place_check_eligible이 true가 아님        → 판정 제외 (ORDER 책도 엉뚱한 책 검사를 받으므로 순서 검사도 하지 않음)
  - 판정에 쓰는 값은 AI가 검증한 값뿐: book_copy_id(복본 확정) → verified_call_number → verified_classification.
    셋 다 null이면 후보값(call_number_candidate·top10 등)으로 대체하지 않고 판정 제외 (NO_VERIFIED_VALUE)
  - order_check_eligible=true + (확정 복본 또는 검증된 청구기호) → ORDER (엉뚱한 책 + 순서 검사)
  - 그 밖                                     → PLACE (엉뚱한 책 검사만)
이전 형식 (place_check_eligible 없음, 현재 운영 AI 서버): 팀 합의 2026-12-06 시연 기준
  - order_check_eligible=true → ORDER / 점수 ≥ OUT_OF_PLACE_MIN_SCORE + 사진에서 읽은 분류번호(강목) 교차 확인 → PLACE
판정에서 뺀 책은 회색 '미확인'으로 보이고 이유(UnidentifiedReason)를 함께 남긴다.
"""
from app.core.call_number import class_division
from app.core.config import Settings
from app.core.enums import CheckScope, UnidentifiedReason


def _num(value) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def read_classifications(item: dict) -> list[str]:
    """AI가 사진에서 직접 읽은 분류번호 후보 (extracted_candidates.classification[].value)."""
    found = (item.get("extracted_candidates") or {}).get("classification") if isinstance(
        item.get("extracted_candidates"), dict) else None
    return [c["value"] for c in found or [] if isinstance(c, dict) and isinstance(c.get("value"), str) and c["value"]]


def is_new_format(item: dict) -> bool:
    """AI가 검사 가능 여부를 직접 주는 새 형식인가 (place_check_eligible 키가 있음)."""
    return "place_check_eligible" in item


def _text(value) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def verified_value(item: dict) -> str | None:
    """판정에 쓸 AI 검증 값: verified_call_number → verified_classification (후보값으로 대체하지 않음)."""
    return _text(item.get("verified_call_number")) or _text(item.get("verified_classification"))


def scope_of(item: dict, call: str | None, settings: Settings,
             has_copy: bool = False) -> tuple[CheckScope, UnidentifiedReason | None]:
    """call: 이전 형식에서 쓰는 청구기호 후보. has_copy: AI book_copy_id가 우리 장서의 복본으로 확정됨."""
    if item.get("requires_review") is True:
        return CheckScope.NONE, UnidentifiedReason.REQUIRES_REVIEW
    if is_new_format(item):
        if item.get("place_check_eligible") is not True:
            return CheckScope.NONE, UnidentifiedReason.AI_NOT_ELIGIBLE
        full = has_copy or _text(item.get("verified_call_number"))
        if not full and not verified_value(item):
            return CheckScope.NONE, UnidentifiedReason.NO_VERIFIED_VALUE
        return (CheckScope.ORDER, None) if item.get("order_check_eligible") is True and full else (CheckScope.PLACE, None)
    if item.get("order_check_eligible") is True:
        return CheckScope.ORDER, None   # 청구기호 글자가 없어도 복본·서지 ID로 장서에서 찾는다
    score = _num(item.get("identification_score"))
    if score is None or not call:
        return CheckScope.NONE, UnidentifiedReason.NO_AI_CANDIDATE
    if score < settings.out_of_place_min_score:
        return CheckScope.NONE, UnidentifiedReason.LOW_IDENTIFICATION_SCORE
    read = read_classifications(item)
    mine = class_division(call)
    if read and mine and all(class_division(v) != mine for v in read):
        return CheckScope.NONE, UnidentifiedReason.CLASSIFICATION_MISMATCH
    return CheckScope.PLACE, None


def _position(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 1 else None


def shelf_positions(items: list[dict]) -> list[int] | None:
    """책들의 좌우 순번. spatial_order(이미지상 좌우 순서) → order 순으로, 모두 있고 겹치지 않는 값을 쓴다.
    둘 다 쓸 수 없으면 None (부르는 쪽이 bbox x 좌표로 정한다)."""
    for key in ("spatial_order", "order"):
        values = [_position(i.get(key)) for i in items]
        if items and None not in values and len(set(values)) == len(values):
            return values
    return None
