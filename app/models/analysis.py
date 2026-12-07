"""AI 분석 결과 저장 구조 (AI 고도화 대응, 2026-12-07).

AI가 검출·OCR·식별·다중 이미지 통합 알고리즘을 바꿔 가며 실험하므로, 특정 모델이나 점수 산식에 묶이지 않는
공통 구조로 저장한다. 필드 이름은 AI와 협의 중인 [가정]이고, 원본(raw)은 항상 함께 남긴다.

- DetectedBook: 사진 1장에서 검출한 책 객체 (최초 촬영·재촬영 모두, DB 식별에 실패해도 저장)
- MergeResult: 세션·칸 단위 통합 분석 결과 (갱신해도 이전 결과를 이력으로 유지, is_current가 현재 결과)
- BookTrack: 통합 결과의 '세션 안 실제 책 1권' (AI가 정한 book_track_id, 여러 사진의 anchor를 묶음)
- IdentificationCandidate: 검출 객체 또는 통합 도서의 식별 후보 (개수 가변, 후보별 근거)
- RescanRequest / RescanRequestEvent: 재촬영 요청 1건의 처리 상태와 이력
"""
from datetime import datetime
from typing import Any

from sqlalchemy import JSON, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.enums import MergeTrigger, OcrErrorType, OcrStatus, RescanRequestStatus
from app.db.base import Base, TimestampMixin, UtcDateTime, enum_type, utcnow


class _IdentificationFields:
    """검출 객체·통합 도서 공통: AI 최종 식별 상태와 검사 가능 여부 (AI 회신 2026-12-07)."""

    identification_status: Mapped[str | None] = mapped_column(String(32))     # AI 값 그대로 (SUGGESTED 등)
    identification_score: Mapped[float | None]                                 # AI 점수 (확률 아님)
    identification_verified: Mapped[bool | None]                               # 도서 식별 검증 여부
    place_check_eligible: Mapped[bool | None]                                  # 오배가 검사 가능 여부
    order_check_eligible: Mapped[bool | None]                                  # 순서 검사 가능 여부
    verified_classification: Mapped[str | None] = mapped_column(String(64))    # 검증된 분류기호
    verified_call_number: Mapped[str | None] = mapped_column(String(200))      # 검증된 전체 청구기호
    book_id_candidate: Mapped[int | None]                                      # 서지 ID (= books.id)
    book_copy_id: Mapped[str | None] = mapped_column(String(32))               # 개별 소장 도서 (등록번호)
    holding_confirmed: Mapped[bool | None]

    # AI 요청 2026-12-07 (독립 객체 검출·누락 영역 복구): 원본(raw)에서 읽는다. 판정은 check_scope.scope_of
    @property
    def requires_review(self) -> bool | None:
        value = (self.raw or {}).get("requires_review")
        return value if isinstance(value, bool) else None

    @property
    def source(self) -> str | None:
        """검출 출처: OCR_ANCHOR(OCR 앵커, A001…) / HYBRID_RECOVERY(누락 영역 복구, R001…)."""
        value = (self.raw or {}).get("source")
        return str(value)[:32] if isinstance(value, str) and value else None

    @property
    def spatial_order(self) -> int | None:
        """이미지상 좌우 순서 (1부터)."""
        value = (self.raw or {}).get("spatial_order")
        return value if isinstance(value, int) and not isinstance(value, bool) and value >= 1 else None


class DetectedBook(_IdentificationFields, Base):
    """사진 1장에서 검출한 책 객체."""

    __tablename__ = "detected_books"
    __table_args__ = (UniqueConstraint("scan_image_id", "anchor_id"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    scan_image_id: Mapped[str] = mapped_column(ForeignKey("scan_images.id"), index=True)
    scan_session_id: Mapped[str] = mapped_column(ForeignKey("scan_sessions.id"), index=True)
    slot_id: Mapped[str] = mapped_column(String(32))
    capture_round: Mapped[int]
    anchor_id: Mapped[str | None] = mapped_column(String(64))
    order: Mapped[int | None] = mapped_column("order_in_image")
    bbox: Mapped[list[float] | None] = mapped_column(JSON)              # 원본 픽셀 [x, y, w, h]
    normalized_bbox: Mapped[list[float] | None] = mapped_column(JSON)   # 0~1
    # 최초 촬영 사진이면 검수(흐름 검사·검증)에 쓰는 관측과 연결. 재촬영 사진은 통합 결과로만 검수에 반영
    observation_id: Mapped[str | None] = mapped_column(ForeignKey("observations.id"))
    ocr_observed: Mapped[dict[str, Any] | None] = mapped_column(JSON)   # 실제 OCR 관측 정보 (extracted_candidates 등)
    raw: Mapped[dict[str, Any]] = mapped_column(JSON)                   # AI result.books[] 항목 원본

    candidates: Mapped[list["IdentificationCandidate"]] = relationship(
        order_by="IdentificationCandidate.rank", foreign_keys="IdentificationCandidate.detected_book_id")


class MergeResult(Base):
    """세션·칸 단위 통합 분석 결과 1회분. 새 통합 결과가 오면 새 행을 만들고 is_current를 옮긴다."""

    __tablename__ = "merge_results"
    __table_args__ = (UniqueConstraint("scan_session_id", "slot_id", "seq"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)   # MRG-…
    scan_session_id: Mapped[str] = mapped_column(ForeignKey("scan_sessions.id"), index=True)
    slot_id: Mapped[str] = mapped_column(ForeignKey("shelf_slots.id"))
    seq: Mapped[int]                                                 # 이 칸의 몇 번째 통합인지 (1부터)
    is_current: Mapped[bool] = mapped_column(default=False)
    status: Mapped[OcrStatus] = mapped_column(enum_type(OcrStatus))
    trigger: Mapped[MergeTrigger] = mapped_column(enum_type(MergeTrigger))
    error_type: Mapped[OcrErrorType | None] = mapped_column(enum_type(OcrErrorType))
    error: Mapped[str | None] = mapped_column(String(500))
    source_image_ids: Mapped[list[str]] = mapped_column(JSON)       # 통합에 쓴 사진들
    ai_response: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    versions: Mapped[dict[str, Any] | None] = mapped_column(JSON)   # pipeline_version, merge_version 등
    timings: Mapped[dict[str, Any] | None] = mapped_column(JSON)    # 단계별 처리 시간
    requested_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    completed_at: Mapped[datetime | None] = mapped_column(UtcDateTime)

    tracks: Mapped[list["BookTrack"]] = relationship(order_by="BookTrack.order")


class BookTrack(_IdentificationFields, Base):
    """통합 결과의 세션 안 실제 책 1권. 같은 제목·청구기호의 복본도 AI가 다른 track으로 나누면 따로 센다."""

    __tablename__ = "book_tracks"
    __table_args__ = (UniqueConstraint("merge_result_id", "book_track_id"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    merge_result_id: Mapped[str] = mapped_column(ForeignKey("merge_results.id"), index=True)
    scan_session_id: Mapped[str] = mapped_column(ForeignKey("scan_sessions.id"), index=True)
    slot_id: Mapped[str] = mapped_column(String(32))
    book_track_id: Mapped[str] = mapped_column(String(64))
    order: Mapped[int | None] = mapped_column("order_in_slot")       # 칸 안 왼쪽부터 순번
    anchors: Mapped[list[dict[str, Any]]] = mapped_column(JSON)      # [{image_id, anchor_id}] 이 책이 보인 곳
    raw: Mapped[dict[str, Any]] = mapped_column(JSON)

    candidates: Mapped[list["IdentificationCandidate"]] = relationship(
        order_by="IdentificationCandidate.rank", foreign_keys="IdentificationCandidate.book_track_pk")


class IdentificationCandidate(Base):
    """식별 후보 1개와 근거. 검출 객체(detected_book_id) 또는 통합 도서(book_track_pk) 중 하나에 속한다.

    evidence: 후보별 비교 결과 (제목·저자·출판사·분류기호·저자기호·청구기호·권차·복본기호 유사도).
    AI 규칙: 비교할 정보가 없으면 null, 비교했으나 다르면 0. 그대로 저장한다.
    """

    __tablename__ = "identification_candidates"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    detected_book_id: Mapped[int | None] = mapped_column(ForeignKey("detected_books.id"), index=True)
    book_track_pk: Mapped[int | None] = mapped_column(ForeignKey("book_tracks.id"), index=True)
    rank: Mapped[int]
    book_id: Mapped[int | None]                                    # 서지 ID (= books.id)
    book_copy_id: Mapped[str | None] = mapped_column(String(32))   # 등록번호 후보
    call_number: Mapped[str | None] = mapped_column(String(200))   # DB 후보 정보
    title: Mapped[str | None] = mapped_column(String(500))
    score: Mapped[float | None]
    evidence: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    raw: Mapped[dict[str, Any]] = mapped_column(JSON)


class RescanRequest(TimestampMixin, Base):
    """재촬영 요청 1건. source_image_id(좌표 기준 사진) + request_id로 구분한다."""

    __tablename__ = "rescan_requests"
    __table_args__ = (UniqueConstraint("source_image_id", "request_id"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    scan_session_id: Mapped[str] = mapped_column(ForeignKey("scan_sessions.id"), index=True)
    slot_id: Mapped[str] = mapped_column(String(32))
    source_image_id: Mapped[str] = mapped_column(ForeignKey("scan_images.id"), index=True)
    merge_result_id: Mapped[str | None] = mapped_column(ForeignKey("merge_results.id"))   # 통합 결과에서 나온 요청
    request_id: Mapped[str] = mapped_column(String(64))
    target_round: Mapped[int]                                     # 재촬영 사진이 가질 촬영 차수
    status: Mapped[RescanRequestStatus] = mapped_column(enum_type(RescanRequestStatus))
    status_reason: Mapped[str | None] = mapped_column(String(500))
    raw: Mapped[dict[str, Any]] = mapped_column(JSON)             # AI rescan.requests[] 항목 원본

    events: Mapped[list["RescanRequestEvent"]] = relationship(order_by="RescanRequestEvent.id")


class RescanRequestEvent(Base):
    """재촬영 요청 상태 변경 이력."""

    __tablename__ = "rescan_request_events"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    rescan_request_pk: Mapped[int] = mapped_column(ForeignKey("rescan_requests.id"), index=True)
    from_status: Mapped[str | None] = mapped_column(String(32))
    to_status: Mapped[str] = mapped_column(String(32))
    actor: Mapped[str] = mapped_column(String(64))                # SYSTEM / ROBOT:R001 / ADMIN:admin / AI
    note: Mapped[str | None] = mapped_column(String(500))
    at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
