"""스캔 세션, AI 관측 결과, 식별 후보, 식별·위치 검증 결과."""
from datetime import datetime
from typing import Any

from sqlalchemy import JSON, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.enums import (
    IdentificationStatus,
    LocationVerdict,
    ObservationStatus,
    OcrErrorType,
    OcrStatus,
    ScanSessionStatus,
    ShelfOrderStatus,
    WorkflowStatus,
)
from app.db.base import Base, TimestampMixin, UtcDateTime, enum_type, utcnow


class ScanSession(TimestampMixin, Base):
    """서가 1개를 촬영하는 단위.

    [가정] 세션 1개 = 서가 1개 전체. COMPLETED일 때만 미관측(NOT_OBSERVED)을 판정한다.
    칸 단위 촬영 범위가 필요하면 로봇 담당자와 협의 후 확장한다.
    """

    __tablename__ = "scan_sessions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # SCAN-001
    robot_id: Mapped[str] = mapped_column(ForeignKey("robots.id"), index=True)
    shelf_id: Mapped[str] = mapped_column(ForeignKey("shelves.id"), index=True)
    status: Mapped[ScanSessionStatus] = mapped_column(
        enum_type(ScanSessionStatus), default=ScanSessionStatus.IN_PROGRESS
    )
    started_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    # AI가 분석 완료를 알려 미관측 판정을 마친 시각. 한 세션에 한 번만 판정한다.
    unobserved_checked_at: Mapped[datetime | None] = mapped_column(UtcDateTime)


class ScanImage(Base):
    """로봇이 올린 사진 1장. 백엔드가 저장한 뒤 AI OCR에 보내고, 결과로 책마다 관측(Observation)을 만든다."""

    __tablename__ = "scan_images"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # IMG-…
    scan_session_id: Mapped[str] = mapped_column(ForeignKey("scan_sessions.id"), index=True)
    slot_id: Mapped[str] = mapped_column(ForeignKey("shelf_slots.id"), index=True)
    image_ref: Mapped[str] = mapped_column(String(500))      # IMAGE_ROOT 기준 상대 경로
    content_type: Mapped[str] = mapped_column(String(32))
    image_width: Mapped[int | None]
    image_height: Mapped[int | None]
    captured_at: Mapped[datetime] = mapped_column(UtcDateTime)
    received_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
    ocr_status: Mapped[OcrStatus] = mapped_column(enum_type(OcrStatus), default=OcrStatus.PENDING, index=True)
    ocr_error: Mapped[str | None] = mapped_column(String(500))
    book_count: Mapped[int | None]                             # OCR이 찾은 책 수
    ocr_completed_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    # ---- 2026-12-05 BE 정식 통신 구조: 분석 상태·AI 원본 결과·부분 재촬영 ----
    ocr_error_type: Mapped[OcrErrorType | None] = mapped_column(enum_type(OcrErrorType))
    analysis_started_at: Mapped[datetime | None] = mapped_column(UtcDateTime)   # AI에 보낸 시각
    # AI 응답 본문 그대로 (result.books·rescan 포함). 백엔드가 점수·좌표·재촬영 판단을 바꾸지 않는다.
    ai_response: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    capture_round: Mapped[int] = mapped_column(default=1, server_default="1")  # 1 = 최초 촬영, 2부터 재촬영
    parent_image_id: Mapped[str | None] = mapped_column(ForeignKey("scan_images.id"), index=True)  # 재촬영 기준 사진
    rescan_request_id: Mapped[str | None] = mapped_column(String(64))  # 기준 사진 rescan.requests[].request_id
    # AI 분석 버전·단계별 처리 시간 (AI 응답에서 꺼낸 것, 2026-12-07). 원본은 ai_response에 그대로 있음
    ai_versions: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    ai_timings: Mapped[dict[str, Any] | None] = mapped_column(JSON)

    @property
    def coverage_verified(self) -> bool | None:
        """AI가 사진 속 책을 빠짐없이 검출했다고 검증했는지 (result 또는 rescan의 coverage_verified, 2026-12-07)."""
        body = self.ai_response if isinstance(self.ai_response, dict) else {}
        result = body.get("result") if isinstance(body.get("result"), dict) else {}
        for holder in (result, body, body.get("rescan"), result.get("rescan")):
            if isinstance(holder, dict) and isinstance(holder.get("coverage_verified"), bool):
                return holder["coverage_verified"]
        return None


class Observation(Base):
    """AI 인식 결과 1건. id(observation_id)가 기본키이므로 같은 관측이 두 번 저장되지 않는다."""

    __tablename__ = "observations"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # OBS-001
    scan_session_id: Mapped[str] = mapped_column(ForeignKey("scan_sessions.id"), index=True)
    robot_id: Mapped[str] = mapped_column(ForeignKey("robots.id"))
    shelf_id: Mapped[str] = mapped_column(ForeignKey("shelves.id"))
    slot_id: Mapped[str] = mapped_column(ForeignKey("shelf_slots.id"), index=True)  # 관측 위치
    detected_text: Mapped[str | None] = mapped_column(String(500))
    reported_book_copy_id: Mapped[str | None] = mapped_column(ForeignKey("book_copies.id"))  # AI가 보낸 값 그대로
    detection_confidence: Mapped[float]
    ocr_confidence: Mapped[float]
    identification_confidence: Mapped[float]
    reobservation_of: Mapped[str | None] = mapped_column(ForeignKey("observations.id"), index=True)
    image_ref: Mapped[str | None] = mapped_column(String(500))  # 이미지 ID 겸 파일 경로 (같은 사진의 책은 같은 값)
    # 이미지 안 책등 위치 (AI 합의 2026-11-16). bbox는 원본 픽셀 [x, y, width, height], order는 왼쪽부터 1, 2, 3…
    bbox: Mapped[list[int] | None] = mapped_column(JSON)
    order: Mapped[int | None] = mapped_column("order_in_image")
    image_width: Mapped[int | None]
    image_height: Mapped[int | None]
    # 백엔드 매칭: AI가 등록번호 대신 읽은 글자(call_number_text·title_text·text_fragments)만 보낸 경우의 매칭 방법
    # EXACT / SAME_BOOK / SIMILAR / TITLE / FRAGMENTS / NONE. AI가 등록번호를 직접 보냈으면 NULL
    match_method: Mapped[str | None] = mapped_column(String(16))
    captured_at: Mapped[datetime] = mapped_column(UtcDateTime)
    received_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
    # 원본 JSON 보관. 아직 합의되지 않은 필드가 바뀌어도 원본을 다시 확인할 수 있다.
    raw_payload: Mapped[dict[str, Any]] = mapped_column(JSON)

    candidates: Mapped[list["ObservationCandidate"]] = relationship(
        back_populates="observation", order_by="ObservationCandidate.rank"
    )

    # AI가 읽은 글자 원문 (원본 요청에서 꺼냄, 화면 표시용)
    @property
    def call_number_text(self) -> str | None:
        return (self.raw_payload or {}).get("call_number_text")

    @property
    def title_text(self) -> str | None:
        return (self.raw_payload or {}).get("title_text")

    @property
    def text_fragments(self) -> list[str]:
        return (self.raw_payload or {}).get("text_fragments") or []

    # AI가 판단한 인식 불확실 여부와 이유 (2026-12-01 추가, 그 전 관측은 false·[])
    @property
    def uncertain(self) -> bool:
        return bool((self.raw_payload or {}).get("uncertain"))

    @property
    def uncertain_reasons(self) -> list[str]:
        return (self.raw_payload or {}).get("uncertain_reasons") or []

    @property
    def check_scope(self) -> str | None:
        """흐름 검사 범위 ORDER / PLACE / NONE (AI 정식 결과, 2026-12-06). 예전 관측은 None."""
        return (self.raw_payload or {}).get("check_scope")

    @property
    def check_scope_reason(self) -> str | None:
        """check_scope=NONE인 이유 (UnidentifiedReason 값)."""
        return (self.raw_payload or {}).get("check_scope_reason")

    @property
    def anchor_id(self) -> str | None:
        """AI 분석 결과(result.books[])의 anchor_id. 분석 화면의 책 영역과 이 관측을 잇는다."""
        return (self.raw_payload or {}).get("anchor_id")

    @property
    def verified_call_number(self) -> str | None:
        """AI가 검증한 청구기호 (또는 분류기호). 복본 미확정일 때 흐름 검사에 쓴다 (2026-12-07)."""
        return (self.raw_payload or {}).get("verified_call_number")


class ObservationCandidate(Base):
    """AI가 제시한 식별 후보. 점수만으로 복본을 확정하지 않는다."""

    __tablename__ = "observation_candidates"
    __table_args__ = (UniqueConstraint("observation_id", "book_copy_id"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    observation_id: Mapped[str] = mapped_column(ForeignKey("observations.id"))
    book_copy_id: Mapped[str] = mapped_column(ForeignKey("book_copies.id"), index=True)
    score: Mapped[float]
    rank: Mapped[int]  # 1 = 최고 점수

    observation: Mapped[Observation] = relationship(back_populates="candidates")


class VerificationResult(TimestampMixin, Base):
    """도서 식별 + 위치 검증 결과.

    - 관측된 도서: observation_id가 있다.
    - 미관측 도서: observation_id가 NULL이고 observation_status=NOT_OBSERVED (분실 처리 아님).
    - 위치 판정(location_verdict)과 처리 흐름(workflow_status)은 별도 컬럼이다.
    """

    __tablename__ = "verification_results"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    scan_session_id: Mapped[str] = mapped_column(ForeignKey("scan_sessions.id"), index=True)
    # 관측 1건당 검증 결과 1건 (미관측 행은 NULL이라 여러 개 가능)
    observation_id: Mapped[str | None] = mapped_column(ForeignKey("observations.id"), unique=True)
    book_copy_id: Mapped[str | None] = mapped_column(ForeignKey("book_copies.id"), index=True)  # 식별 실패면 NULL

    identification_status: Mapped[IdentificationStatus | None] = mapped_column(enum_type(IdentificationStatus))
    location_verdict: Mapped[LocationVerdict] = mapped_column(
        enum_type(LocationVerdict), default=LocationVerdict.UNDETERMINED
    )
    observation_status: Mapped[ObservationStatus] = mapped_column(enum_type(ObservationStatus))
    workflow_status: Mapped[WorkflowStatus | None] = mapped_column(enum_type(WorkflowStatus))

    # 판정 당시 값 스냅샷 (등록 위치가 나중에 바뀌어도 당시 근거를 남긴다)
    registered_slot_id: Mapped[str | None] = mapped_column(ForeignKey("shelf_slots.id"))
    observed_slot_id: Mapped[str | None] = mapped_column(ForeignKey("shelf_slots.id"))

    # 청구기호 흐름 검사 결과 (AI 분석 완료 시점에 기록). 위치 정보(order)가 없던 관측·미관측 행은 NULL
    sequence_status: Mapped[ShelfOrderStatus | None] = mapped_column(enum_type(ShelfOrderStatus))

    reobservation_count: Mapped[int] = mapped_column(default=0)
    note: Mapped[str | None] = mapped_column(Text)
