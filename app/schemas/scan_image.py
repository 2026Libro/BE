"""로봇 사진 업로드와 AI OCR 결과 형식.

흐름: 로봇이 사진을 백엔드에 올림 → 백엔드가 AI OCR에 보냄 → AI가 책별 글자 조각·박스를 돌려줌
     → 백엔드가 책마다 관측을 만들어 매칭·흐름 검사.
[가정] AI OCR 응답 형식(OcrResult)은 AI 담당자와 협의 전이다. 지금 AI 출력(책 그룹별 글자 조각 + 신뢰도)에
박스 좌표만 더한 형태로 정했다.
"""
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, computed_field, model_validator

from app.core.enums import OcrErrorType, OcrStatus
from app.schemas.common import UtcDatetime


class ScanImageRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    scan_session_id: str
    slot_id: str
    image_ref: str
    image_width: int | None
    image_height: int | None
    captured_at: UtcDatetime
    received_at: UtcDatetime
    ocr_status: OcrStatus = Field(description="PENDING 분석 대기 · PROCESSING 분석 중 · DONE 결과 저장 완료 · FAILED 실패")
    ocr_error: str | None = Field(description="실패 사유 (FAILED일 때)")
    ocr_error_type: OcrErrorType | None = Field(
        description="실패 종류: AI_CONNECTION·AI_HTTP_ERROR(통신) / AI_INVALID_RESPONSE / AI_ANALYSIS_FAILED(AI 분석 실패) "
                    "/ RESULT_SAVE_FAILED")
    book_count: int | None = Field(description="AI가 찾은 책 수 (DONE일 때)")
    analysis_started_at: UtcDatetime | None = Field(description="백엔드가 AI에 분석을 요청한 시각")
    ocr_completed_at: UtcDatetime | None = Field(description="분석 결과 저장 완료 시각")
    capture_round: int = Field(description="촬영 차수. 1 = 최초 촬영, 2부터 부분 재촬영")
    parent_image_id: str | None = Field(description="재촬영 기준 사진 ID (최초 촬영이면 null)")
    rescan_request_id: str | None = Field(description="기준 사진 rescan.requests[].request_id (parent_image_id와 함께 식별)")
    ai_versions: dict[str, Any] | None = Field(default=None, description="AI 분석 버전 (*_version 필드 모음)")
    ai_timings: dict[str, Any] | None = Field(default=None, description="AI 단계별 처리 시간 (AI timings 그대로)")
    coverage_verified: bool | None = Field(default=None, description="AI가 사진 속 책을 빠짐없이 검출했다고 검증했는지 "
                                                                     "(false면 빠진 책이 있을 수 있음)")

    @computed_field(description="AI 분석 소요 시간(초) = 결과 저장 시각 − 분석 요청 시각. 백엔드가 AI를 부르지 않았으면 null")
    @property
    def analysis_elapsed_seconds(self) -> float | None:
        if self.analysis_started_at and self.ocr_completed_at:
            return round((self.ocr_completed_at - self.analysis_started_at).total_seconds(), 1)
        return None

    @computed_field
    @property
    def image_id(self) -> str:
        """id와 같다 (요청서 필드 이름)."""
        return self.id

    @computed_field
    @property
    def image_url(self) -> str:
        """사진 파일 경로. 서버 주소 뒤에 붙여 <img src>로 쓴다."""
        return f"/scan-images/{self.id}/file"


class OcrFragment(BaseModel):
    model_config = ConfigDict(extra="ignore")

    text: str = Field(min_length=1)
    confidence: float | None = Field(default=None, ge=0.0, le=1.0, description="0.0~1.0 (93.8% → 0.938)")


class OcrBook(BaseModel):
    """책 1권(책등 1개)."""

    model_config = ConfigDict(extra="ignore")

    order: int | None = Field(default=None, ge=1, description="사진 안 왼쪽부터 순번. 없으면 bbox x 좌표로 정한다")
    bbox: list[int] | None = Field(default=None, min_length=4, max_length=4,
                                   description="원본 픽셀 [x, y, width, height], 왼쪽 위 원점")
    detection_confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    fragments: list[OcrFragment | str] = Field(default_factory=list, description="읽은 글자 조각 (순서 무관)")
    uncertain: bool = Field(default=False, description="AI가 인식이 불확실하다고 판단했는지")
    uncertain_reasons: list[str] = Field(default_factory=list, max_length=10,
                                         description="불확실 이유 (low_ocr_confidence, no_title_text 등)")

    @model_validator(mode="after")
    def _check_bbox(self) -> "OcrBook":
        if self.bbox is not None:
            x, y, w, h = self.bbox
            if x < 0 or y < 0 or w <= 0 or h <= 0:
                raise ValueError("bbox는 [x, y, width, height]이며 x·y는 0 이상, width·height는 1 이상이어야 합니다.")
        return self

    def texts(self) -> list[tuple[str, float | None]]:
        out = []
        for f in self.fragments:
            text, conf = (f, None) if isinstance(f, str) else (f.text, f.confidence)
            if text.strip():
                out.append((text.strip()[:200], conf))
        # 관측은 조각 30개까지 받으므로 신뢰도 높은 순으로 자른다
        if len(out) > 30:
            out = sorted(out, key=lambda t: -(t[1] or 0))[:30]
        return out


class OcrResult(BaseModel):
    """AI OCR 응답 (또는 AI가 POST /scan-images/{id}/ocr-result로 보내는 본문).

    두 형식을 받는다: {"books": [{order, bbox, fragments}]} 또는 AI 서버 형식 {"groups": [{order, bbox, items}]}.
    """

    model_config = ConfigDict(extra="ignore")

    books: list[OcrBook] = Field(max_length=200)

    @model_validator(mode="before")
    @classmethod
    def _from_groups(cls, data):
        if isinstance(data, dict) and "books" not in data and isinstance(data.get("groups"), list):
            data = {**data, "books": [
                {"order": g.get("order"), "bbox": _int_box(g.get("bbox")),
                 "detection_confidence": g.get("detection_confidence"), "fragments": g.get("items") or [],
                 "uncertain": bool(g.get("uncertain")), "uncertain_reasons": g.get("uncertain_reasons") or []}
                if isinstance(g, dict) else g
                for g in data["groups"]]}
        return data


def _int_box(bbox):
    """AI 좌표는 소수일 수 있다 → 정수 픽셀로 (x·y는 내림, 너비·높이는 1 이상)."""
    if not isinstance(bbox, list) or len(bbox) != 4 or not all(isinstance(v, (int, float)) for v in bbox):
        return bbox
    x, y, w, h = bbox
    return [int(x), int(y), max(1, round(w)), max(1, round(h))]


# ---------------------------------------------------------------------------
# 분석 결과·재촬영 요청 조회 (BE 정식 통신 구조, 2026-12-05). HW 제어 화면과 프론트가 같은 값을 본다.
# result·rescan은 AI 응답을 그대로 내려준다. 백엔드는 점수·좌표·재촬영 판단을 바꾸거나 다시 계산하지 않는다.
# ---------------------------------------------------------------------------
class ScanImageAnalysis(ScanImageRead):
    """GET /scan-images/{id}/analysis: 사진 정보 + 분석 상태 + AI 결과 원본."""

    result: dict[str, Any] | None = Field(
        description="AI 응답의 result 그대로 (books 배열: anchor_id·order·book_id_candidate·title_candidate·"
                    "call_number_candidate·identification_score(0~1)·identification_score_percent·score_gap·"
                    "score_color·identification_status·holding_confirmed·book_copy_id·bbox[x,y,w,h] 등). "
                    "DONE이 아니거나 AI가 이전 형식(groups)으로 답했으면 null")
    rescan: dict[str, Any] | None = Field(
        description="AI 응답의 rescan 객체 그대로 (version·source_image_id·required·request_count·target_book_count·"
                    "detected_book_count·coverage_verified·status·requests[]). DONE이 아니거나 AI가 보내지 않았으면 null")


class RescanUpload(BaseModel):
    """이 사진을 기준으로 올라온 재촬영 사진. 올라왔다는 사실일 뿐 요청이 해결됐다는 뜻은 아니다."""

    image_id: str
    rescan_request_id: str | None
    capture_round: int
    captured_at: UtcDatetime
    ocr_status: OcrStatus


class ScanImageRescan(BaseModel):
    """GET /scan-images/{id}/rescan: AI 재촬영 요청 (rescan 객체 그대로) + 이미 올라온 재촬영 사진."""

    image_id: str
    scan_session_id: str
    slot_id: str
    capture_round: int
    ocr_status: OcrStatus
    rescan_provided: bool = Field(description="AI가 rescan 객체를 보냈는지. false면 미제공(분석 전·실패·이전 형식)")
    rescan: dict[str, Any] | None = Field(description="AI rescan 객체 그대로. 재촬영 필요 여부는 rescan.required 기준")
    rescan_uploads: list[RescanUpload] = Field(description="parent_image_id가 이 사진인 재촬영 사진 (촬영 순)")
    request_states: list[dict[str, Any]] = Field(
        default_factory=list, description="이 사진 기준 재촬영 요청의 처리 상태 [{id, request_id, status, status_reason, "
                                          "target_round}] (자세한 이력은 GET /rescan-requests/{id})")
