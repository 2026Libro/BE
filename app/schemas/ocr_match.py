"""OCR 결과 → DB 매칭 테스트 형식 (AI 담당자가 정한 사진 1장 단위 JSON).

요청: 사진 1장에서 책별로 묶인 OCR 결과. text는 OCR이 읽은 그대로 보낸다 (오타 포함).
응답: 책(order)마다 OCR 원문과 DB 매칭 결과를 함께 돌려준다. DB에는 아무것도 저장하지 않는다.
"""
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, model_validator


def _check_bbox(bbox: list[float] | None) -> None:
    if bbox is not None:
        x, y, w, h = bbox
        if x < 0 or y < 0 or w <= 0 or h <= 0:
            raise ValueError("bbox는 [x, y, width, height]이며 x·y는 0 이상, width·height는 0보다 커야 합니다.")


class OcrItem(BaseModel):
    """책등에서 읽힌 문자열 1개 (제목·청구기호가 여러 줄이면 줄마다 1개)."""

    model_config = ConfigDict(extra="ignore")

    text: str
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    bbox: list[float] | None = Field(default=None, min_length=4, max_length=4)

    @model_validator(mode="after")
    def _bbox(self) -> "OcrItem":
        _check_bbox(self.bbox)
        return self


class OcrGroup(BaseModel):
    """책 1권으로 묶인 OCR 영역."""

    model_config = ConfigDict(extra="ignore")

    order: int = Field(ge=1, description="사진 안에서 왼쪽부터 몇 번째 책인지")
    bbox: list[float] | None = Field(default=None, min_length=4, max_length=4,
                                     description="원본 픽셀 [x, y, width, height]")
    items: list[OcrItem] = Field(default_factory=list, max_length=50)
    uncertain: bool = False
    uncertain_reasons: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _bbox(self) -> "OcrGroup":
        _check_bbox(self.bbox)
        return self


class OcrMatchRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    image_ref: str = Field(min_length=1, max_length=255, description="사진 ID")
    groups: list[OcrGroup] = Field(max_length=200)

    @model_validator(mode="after")
    def _unique_order(self) -> "OcrMatchRequest":
        orders = [g.order for g in self.groups]
        if len(orders) != len(set(orders)):
            raise ValueError("groups[].order가 겹칩니다. 사진 안에서 책마다 다른 순번이어야 합니다.")
        return self


class MatchStatus(StrEnum):
    COPY_CONFIRMED = "COPY_CONFIRMED"     # 도서·복본(등록번호)까지 확정
    BOOK_CONFIRMED = "BOOK_CONFIRMED"     # 도서는 확정, 어느 복본인지는 미확정
    UNCONFIRMED = "UNCONFIRMED"           # 후보 도서가 여러 권이라 미확정
    NOT_FOUND = "NOT_FOUND"               # DB에서 비슷한 책을 찾지 못함


class MatchCandidate(BaseModel):
    book_id: int
    book_copy_id: str = Field(description="등록번호")
    title: str
    call_number: str
    score: float


class OcrGroupMatch(BaseModel):
    order: int
    bbox: list[float] | None
    uncertain: bool
    uncertain_reasons: list[str]
    ocr_texts: list[str] = Field(description="OCR이 읽은 원문 그대로 (items[].text)")
    match_status: MatchStatus
    match_score: float = Field(description="0~1. 1등 후보 점수 (NOT_FOUND면 0)")
    book_id: int | None = Field(description="매칭된 도서 ID (COPY_CONFIRMED·BOOK_CONFIRMED일 때)")
    book_copy_id: str | None = Field(description="등록번호 (COPY_CONFIRMED일 때만)")
    matched_title: str | None = Field(description="DB 서명 (확정했을 때)")
    matched_call_number: str | None = Field(description="DB 청구기호 (확정했을 때. 복본 미확정이면 1등 복본 기준)")
    candidates: list[MatchCandidate] = Field(description="점수 높은 순 후보 (최대 5개)")


class OcrMatchResponse(BaseModel):
    image_ref: str
    book_count: int
    results: list[OcrGroupMatch]
