"""AI 분석 결과 조회 구조 (검출 객체, 통합 결과, 통합 도서, 식별 후보, 재촬영 요청 상태). 2026-12-07 [가정]."""
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.core.enums import MergeTrigger, OcrErrorType, OcrStatus, RescanRequestStatus
from app.schemas.common import UtcDatetime


class CandidateRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    rank: int
    book_id: int | None = Field(description="서지 ID (= books.id)")
    book_copy_id: str | None = Field(description="등록번호 후보")
    call_number: str | None = Field(description="DB 후보 청구기호")
    title: str | None
    score: float | None
    evidence: dict[str, Any] | None = Field(description="후보별 비교 결과 (유사도). null = 비교할 정보 없음, 0 = 불일치")


class IdentificationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    identification_status: str | None = Field(description="AI 최종 식별 상태 (AI 값 그대로)")
    identification_score: float | None = Field(description="AI 식별 점수 (확률 아님)")
    identification_verified: bool | None
    place_check_eligible: bool | None = Field(description="오배가 검사 가능 여부 (AI 판단)")
    order_check_eligible: bool | None = Field(description="순서 검사 가능 여부 (AI 판단)")
    verified_classification: str | None
    verified_call_number: str | None
    book_id_candidate: int | None
    book_copy_id: str | None
    holding_confirmed: bool | None = Field(description="실제 복본(등록번호) 확정 여부. false면 BE는 book_copy_id를 확정 복본으로 쓰지 않음")
    requires_review: bool | None = Field(default=None, description="추가 검토 필요. true면 점수가 높아도 판정 제외")
    source: str | None = Field(default=None, description="검출 출처: OCR_ANCHOR(A001…) / HYBRID_RECOVERY(누락 복구, R001…)")
    spatial_order: int | None = Field(default=None, description="이미지상 좌우 순서 (있으면 order보다 우선해 서가 순서로 씀)")
    candidates: list[CandidateRead]


class DetectedBookRead(IdentificationRead):
    """사진 1장에서 검출한 책 객체 (식별 실패 포함)."""

    id: int
    scan_image_id: str
    capture_round: int
    anchor_id: str | None
    order: int | None
    bbox: list[float] | None
    normalized_bbox: list[float] | None
    observation_id: str | None = Field(description="검수 관측 ID (최초 촬영만, 재촬영 사진은 null)")
    ocr_observed: dict[str, Any] | None = Field(description="실제 OCR 관측 정보 (AI extracted_candidates 그대로)")


class BookTrackRead(IdentificationRead):
    """통합 결과의 세션 안 도서 객체."""

    book_track_id: str
    order: int | None
    anchors: list[dict[str, Any]] = Field(description="이 책이 보인 곳 [{image_id, anchor_id}]")


class MergeResultRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    scan_session_id: str
    slot_id: str
    seq: int = Field(description="이 칸의 몇 번째 통합인지")
    is_current: bool = Field(description="현재 판정에 쓰는 통합 결과인지 (칸마다 1개)")
    status: OcrStatus
    trigger: MergeTrigger
    error_type: OcrErrorType | None
    error: str | None
    source_image_ids: list[str]
    versions: dict[str, Any] | None
    timings: dict[str, Any] | None
    requested_at: UtcDatetime
    started_at: UtcDatetime | None
    completed_at: UtcDatetime | None


class MergeResultDetail(MergeResultRead):
    tracks: list[BookTrackRead]
    ai_response: dict[str, Any] | None = Field(description="AI 통합 결과 원본")


class RescanEventRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    from_status: str | None
    to_status: str
    actor: str
    note: str | None
    at: UtcDatetime


class RescanRequestRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    scan_session_id: str
    slot_id: str
    source_image_id: str = Field(description="좌표 기준 사진 (재촬영 업로드의 parent_image_id로 보냄)")
    merge_result_id: str | None = Field(description="통합 결과에서 나온 요청이면 그 통합 ID")
    request_id: str = Field(description="재촬영 업로드의 rescan_request_id로 보냄")
    target_round: int = Field(description="재촬영 사진의 촬영 차수")
    status: RescanRequestStatus
    status_reason: str | None
    raw: dict[str, Any] = Field(description="AI rescan.requests[] 항목 원본 (영역·사유·안내문)")
    created_at: UtcDatetime
    updated_at: UtcDatetime
    events: list[RescanEventRead]


class RescanStatusIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: RescanRequestStatus = Field(description="DISPATCHED(로봇에 전달) / SKIPPED(생략) / FAILED(촬영 실패)")
    note: str | None = Field(default=None, max_length=500)
