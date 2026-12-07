"""AI 분석 서버 호출 (AI 담당자와 정한 형식 2026-11-30, BE 정식 통신 구조 2026-12-05).

요청: POST {AI_OCR_URL}  multipart/form-data
      file: 사진 파일 (백엔드가 받은 원본 그대로, 리사이즈·회전 없음 → AI 좌표 = 원본 사진 좌표)
      image_ref: 사진 ID
      [협의 중 추가 필드] image_id, scan_session_id, slot_id, captured_at, capture_round,
                          parent_image_id, rescan_request_id  (AI가 모르는 필드는 무시하면 된다)
      헤더: Authorization: Bearer {AI_OCR_API_KEY} (값이 있으면)
응답: AI 분석 결과 JSON. 백엔드는 본문을 그대로 저장한다 (scan_images.ai_response).
      - 정식: {"image_ref", "result": {"books": [...], ...}, "rescan": {...}}  (rescan은 result 안에 있어도 됨)
      - 이전: {"image_ref", "groups": [{order, bbox, items}]} 또는 {"books": [{order, bbox, fragments}]}
분석이 120초를 넘는 경우가 있어 기본 시간 제한은 600초다 (AI_OCR_TIMEOUT_SECONDS).
AI는 한 번에 1건만 분석하고, 바쁘면 503 {"detail": "OCR is busy; retry shortly"}를 돌려준다.
"""
from datetime import UTC
from pathlib import Path

import httpx

from app.core.config import Settings
from app.core.enums import OcrErrorType
from app.models import ScanImage


class OcrCallError(Exception):
    """AI 서버 호출 실패. kind로 통신 오류(연결·시간 초과·HTTP 오류)와 응답 형식 오류를 구분한다."""

    def __init__(self, message: str, kind: OcrErrorType = OcrErrorType.AI_INVALID_RESPONSE, busy: bool = False):
        super().__init__(message)
        self.kind = kind
        self.busy = busy   # AI가 다른 분석 중(503) → 잠시 뒤 다시 보내면 됨


def call_ocr(settings: Settings, data: bytes, filename: str, content_type: str, image_ref: str,
             extra: dict[str, str] | None = None) -> dict:
    """사진 1장을 AI에 보내고 응답 JSON을 돌려준다. extra는 함께 보낼 식별 정보 (form 필드)."""
    headers = {"Authorization": f"Bearer {settings.ai_ocr_api_key}"} if settings.ai_ocr_api_key else {}
    try:
        response = httpx.post(settings.ai_ocr_url, files={"file": (filename, data, content_type)},
                              data={"image_ref": image_ref, **(extra or {})}, headers=headers,
                              timeout=settings.ai_ocr_timeout_seconds)
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise OcrCallError(f"AI 서버 응답 {exc.response.status_code}: {exc.response.text[:200]}",
                           OcrErrorType.AI_HTTP_ERROR, busy=exc.response.status_code == 503) from exc
    except httpx.HTTPError as exc:
        raise OcrCallError(f"AI 서버 연결 실패: {type(exc).__name__} {exc}", OcrErrorType.AI_CONNECTION) from exc
    try:
        body = response.json()
    except ValueError as exc:
        raise OcrCallError(f"AI 응답이 JSON이 아닙니다: {response.text[:200]}") from exc
    if not isinstance(body, dict):
        raise OcrCallError("AI 응답이 JSON 객체가 아닙니다.")
    if body.get("image_ref") not in (None, image_ref):
        raise OcrCallError(f"다른 사진의 결과가 왔습니다 (보낸 image_ref {image_ref}, 받은 {body['image_ref']}).")
    return body


def request_ocr(settings: Settings, image: ScanImage, path: Path) -> dict:
    """로봇이 올린 사진을 보낸다. image_ref로는 사진 ID(IMG-…)를 쓴다."""
    extra = {"image_id": image.id, "scan_session_id": image.scan_session_id, "slot_id": image.slot_id,
             "captured_at": _iso(getattr(image, "captured_at", None)),
             "capture_round": str(getattr(image, "capture_round", None) or 1),
             "parent_image_id": getattr(image, "parent_image_id", None) or "",
             "rescan_request_id": getattr(image, "rescan_request_id", None) or ""}
    return call_ocr(settings, path.read_bytes(), path.name, image.content_type, image.id,
                    {k: v for k, v in extra.items() if v})


def _iso(value) -> str:
    """DB의 UTC 시각(시간대 없음)을 +00:00이 붙은 ISO 문자열로."""
    if value is None:
        return ""
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).isoformat()


def call_merge(settings: Settings, payload: dict) -> dict:
    """[가정 2026-12-07] AI 통합 분석 POST {AI_MERGE_URL} (JSON). 같은 세션·칸 사진들의 개별 분석 결과를 보내고
    통합 결과(세션 안 도서 객체 tracks 등)를 받는다. 오류 구분은 call_ocr와 같다."""
    headers = {"Authorization": f"Bearer {settings.ai_ocr_api_key}"} if settings.ai_ocr_api_key else {}
    try:
        response = httpx.post(settings.ai_merge_url, json=payload, headers=headers,
                              timeout=settings.ai_ocr_timeout_seconds)
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise OcrCallError(f"AI 통합 서버 응답 {exc.response.status_code}: {exc.response.text[:200]}",
                           OcrErrorType.AI_HTTP_ERROR, busy=exc.response.status_code == 503) from exc
    except httpx.HTTPError as exc:
        raise OcrCallError(f"AI 통합 서버 연결 실패: {type(exc).__name__} {exc}", OcrErrorType.AI_CONNECTION) from exc
    try:
        body = response.json()
    except ValueError as exc:
        raise OcrCallError(f"AI 통합 응답이 JSON이 아닙니다: {response.text[:200]}") from exc
    if not isinstance(body, dict):
        raise OcrCallError("AI 통합 응답이 JSON 객체가 아닙니다.")
    return body
