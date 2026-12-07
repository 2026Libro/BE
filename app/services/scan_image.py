"""로봇 사진 → AI 분석 → 결과 저장·관측.

1. save_image: 로봇이 올린 사진을 IMAGE_ROOT/scans/<세션>/<사진ID>.<확장자>에 원본 그대로 저장하고 ScanImage를 만든다.
   부분 재촬영 사진은 새 사진 ID로 따로 저장한다 (capture_round·parent_image_id·rescan_request_id). 원본을 덮어쓰지 않는다.
2. run_ocr: (AI_OCR_URL이 있으면 백그라운드에서) AI에 사진을 보내 결과를 받는다. 업로드 응답(202)은 분석을 기다리지 않는다.
   AI_OCR_URL이 없으면 AI가 POST /scan-images/{id}/analysis-result로 결과를 보낸다.
3. apply_ai_response: AI 응답 본문을 그대로 저장하고(ai_response), 최초 촬영 사진이면 책마다 관측을 만든다
   (청구기호 흐름 검사용). 점수·좌표·재촬영 판단은 AI 값을 그대로 둔다.
4. complete_if_ready: 로봇이 촬영 종료를 보고했고 최초 촬영 사진이 모두 DONE이면 분석 완료(미관측 판정·흐름 검사)를 한다.

재촬영 사진의 결과는 최초 촬영 결과와 합치지 않는다 (AI의 재촬영 통합·중복 제거가 완성될 때까지). 관측도 만들지 않는다.
"""
import logging
import secrets
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.enums import CheckScope, OcrErrorType, OcrStatus, RescanRequestStatus, ScanSessionStatus
from app.core.errors import AppError
from app.db.base import utcnow
from app.models import BookCopy, ScanImage, ScanSession, ShelfSlot
from app.schemas.common import ErrorCode
from app.schemas.observation import ObservationCreate
from app.schemas.scan_image import OcrResult
from app.services import ai_ocr, analysis_store, check_scope, rescan_request
from app.services.observation import receive_observation
from app.services.verification import Thresholds, check_unobserved

log = logging.getLogger(__name__)
CONTENT_TYPES = {"image/jpeg": "jpg", "image/png": "png"}
FAILED_STATES = {"FAILED", "FAILURE", "ERROR"}   # AI가 분석 실패를 알리는 status 값 [가정: AI 담당자와 협의]


class AiAnalysisFailed(Exception):
    """AI가 응답은 했지만 분석 실패라고 알림."""


def image_size(data: bytes) -> tuple[int, int] | None:
    """PNG·JPEG 헤더에서 (가로, 세로)를 읽는다."""
    if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
        return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    if data[:2] == b"\xff\xd8":
        i = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                i += 1
                continue
            marker, length = data[i + 1], int.from_bytes(data[i + 2:i + 4], "big")
            if marker in (0xC0, 0xC1, 0xC2):
                return int.from_bytes(data[i + 7:i + 9], "big"), int.from_bytes(data[i + 5:i + 7], "big")
            i += 2 + length
    return None


def get_image(db: Session, image_id: str) -> ScanImage:
    image = db.get(ScanImage, image_id)
    if image is None:
        raise AppError(ErrorCode.NOT_FOUND, f"사진 '{image_id}'를 찾을 수 없습니다.", status_code=404)
    return image


def list_images(db: Session, session_id: str) -> list[ScanImage]:
    return list(db.scalars(select(ScanImage).where(ScanImage.scan_session_id == session_id)
                           .order_by(ScanImage.slot_id, ScanImage.captured_at, ScanImage.id)))


def _rescan_lineage(db: Session, session_id: str, slot_id: str, capture_round: int | None,
                    parent_image_id: str | None, rescan_request_id: str | None, settings: Settings) -> int:
    """재촬영 관계를 검사하고 촬영 차수를 정한다."""
    def invalid(field: str, message: str, code=ErrorCode.VALIDATION_ERROR, status_code=422):
        return AppError(code, message, status_code=status_code, details=[{"field": field, "message": message}])

    if parent_image_id is None:
        if rescan_request_id:
            raise invalid("rescan_request_id", "rescan_request_id는 parent_image_id(기준 사진)와 함께 보내야 합니다.")
        if capture_round not in (None, 1):
            raise invalid("capture_round", "재촬영(capture_round 2 이상)은 parent_image_id(기준 사진)가 필요합니다.")
        return 1
    parent = db.get(ScanImage, parent_image_id)
    if parent is None:
        raise invalid("parent_image_id", f"기준 사진 '{parent_image_id}'가 없습니다.")
    if (parent.scan_session_id, parent.slot_id) != (session_id, slot_id):
        raise invalid("parent_image_id", f"기준 사진 '{parent_image_id}'는 다른 세션·칸의 사진입니다 "
                                         f"({parent.scan_session_id} / {parent.slot_id}).")
    if capture_round is None:
        capture_round = parent.capture_round + 1
    elif capture_round <= parent.capture_round:
        raise invalid("capture_round", f"재촬영 차수는 기준 사진 차수({parent.capture_round})보다 커야 합니다.")
    if capture_round > 1 + settings.max_rescan_rounds:
        raise invalid("capture_round", f"추가 촬영은 최대 {settings.max_rescan_rounds}회입니다 "
                                       f"(최대 촬영 차수 {1 + settings.max_rescan_rounds}).")
    if rescan_request_id:
        if parent.ocr_status is not OcrStatus.DONE:
            raise invalid("rescan_request_id", f"기준 사진의 분석이 끝나지 않았습니다 ({parent.ocr_status}).",
                          ErrorCode.INVALID_STATE, 409)
        req = rescan_request.find(db, parent.id, rescan_request_id)
        if req is None:   # 상태 기록이 없는 예전 결과면 AI 응답 원본에서 찾는다
            rescan = rescan_of(parent)
            ids = [r.get("request_id") for r in (rescan or {}).get("requests") or [] if isinstance(r, dict)]
            if rescan_request_id not in ids:
                raise invalid("rescan_request_id",
                              f"기준 사진의 재촬영 요청에 '{rescan_request_id}'가 없습니다 (있는 요청: {ids}).")
        elif req.status in rescan_request.FINAL:
            raise invalid("rescan_request_id", f"이미 끝난 재촬영 요청입니다 ({req.status}).", ErrorCode.INVALID_STATE, 409)
    return capture_round


def save_image(db: Session, settings: Settings, session_id: str, robot_id: str, slot_id: str,
               captured_at: datetime, content_type: str, data: bytes, image_id: str | None,
               capture_round: int | None = None, parent_image_id: str | None = None,
               rescan_request_id: str | None = None) -> tuple[ScanImage, bool]:
    """(사진, 새로 저장했는지). 같은 image_id로 다시 올리면 기존 사진을 돌려준다 (로봇 재전송 안전)."""
    if image_id and (existing := db.get(ScanImage, image_id)):
        same_parent = (existing.parent_image_id, existing.rescan_request_id) == (parent_image_id, rescan_request_id)
        if (existing.scan_session_id != session_id or existing.slot_id != slot_id or not same_parent
                or capture_round not in (None, existing.capture_round)):
            raise AppError(ErrorCode.DUPLICATE_REQUEST,
                           f"image_id '{image_id}'가 다른 세션·칸·재촬영 정보의 사진으로 이미 있습니다.", status_code=409)
        return existing, False

    session = db.get(ScanSession, session_id)
    if session is None:
        raise AppError(ErrorCode.NOT_FOUND, f"스캔 세션 '{session_id}'를 찾을 수 없습니다.", status_code=404)
    if session.robot_id != robot_id:
        raise AppError(ErrorCode.FORBIDDEN, f"이 세션은 로봇 '{session.robot_id}'의 세션입니다.", status_code=403)
    if session.status is not ScanSessionStatus.IN_PROGRESS:
        raise AppError(ErrorCode.INVALID_STATE, f"이미 종료된 세션입니다 ({session.status}).", status_code=409)
    slot = db.get(ShelfSlot, slot_id)
    if slot is None or slot.shelf_id != session.shelf_id:
        raise AppError(ErrorCode.VALIDATION_ERROR, f"칸 '{slot_id}'는 이 세션의 서가 '{session.shelf_id}'에 없습니다.",
                       status_code=422, details=[{"field": "slot_id", "message": "서가에 없는 칸"}])
    round_ = _rescan_lineage(db, session_id, slot_id, capture_round, parent_image_id, rescan_request_id, settings)
    if content_type not in CONTENT_TYPES:
        raise AppError(ErrorCode.VALIDATION_ERROR, "사진은 image/jpeg 또는 image/png로 보내야 합니다.", status_code=415,
                       details=[{"field": "Content-Type", "message": content_type or "(없음)"}])
    if not data:
        raise AppError(ErrorCode.VALIDATION_ERROR, "사진 파일이 비어 있습니다.", status_code=422)
    if len(data) > settings.max_image_bytes:
        raise AppError(ErrorCode.VALIDATION_ERROR, f"사진이 너무 큽니다 (최대 {settings.max_image_bytes // 1024 // 1024}MB).",
                       status_code=413)
    size = image_size(data)
    if size is None:
        raise AppError(ErrorCode.VALIDATION_ERROR, "JPEG·PNG 파일로 읽을 수 없습니다.", status_code=422)

    image_id = image_id or f"IMG-{utcnow():%Y%m%d%H%M%S}-{secrets.token_hex(3)}"
    image_ref = f"scans/{session_id}/{image_id}.{CONTENT_TYPES[content_type]}"
    path = Path(settings.image_root) / image_ref
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)   # 원본 그대로 (리사이즈·회전 없음 → AI 좌표와 화면 좌표가 같다)
    image = ScanImage(id=image_id, scan_session_id=session_id, slot_id=slot_id, image_ref=image_ref,
                      content_type=content_type, image_width=size[0], image_height=size[1],
                      captured_at=captured_at.astimezone(UTC).replace(tzinfo=None),
                      capture_round=round_, parent_image_id=parent_image_id, rescan_request_id=rescan_request_id)
    db.add(image)
    db.flush()
    rescan_request.advance(db, rescan_request.of_image(db, image), RescanRequestStatus.CAPTURED, f"사진 {image.id}")
    db.commit()
    return image, True


# ---------------------------------------------------------------------------
# AI 응답 읽기 (본문은 그대로 저장하고, 아래 함수로 필요한 부분만 꺼낸다)
# ---------------------------------------------------------------------------
def result_of(image: ScanImage) -> dict[str, Any] | None:
    """정식 형식의 result 객체 (books 배열 포함). 이전 형식이나 분석 전이면 None."""
    body = image.ai_response if image.ocr_status is OcrStatus.DONE else None
    result = (body or {}).get("result")
    return result if isinstance(result, dict) and isinstance(result.get("books"), list) else None


def rescan_of(image: ScanImage) -> dict[str, Any] | None:
    """AI rescan 객체. 최상위에 없으면 result 안에서 찾는다. 없으면 None(미제공)."""
    body = image.ai_response if image.ocr_status is OcrStatus.DONE else None
    if not isinstance(body, dict):
        return None
    for holder in (body, body.get("result")):
        if isinstance(holder, dict) and isinstance(holder.get("rescan"), dict):
            return holder["rescan"]
    return None


def _rescan_in(body: dict) -> dict[str, Any] | None:
    """AI 응답 본문의 rescan 객체 (최상위 또는 result 안)."""
    for holder in (body, body.get("result")):
        if isinstance(holder, dict) and isinstance(holder.get("rescan"), dict):
            return holder["rescan"]
    return None


def _analysis_failure(body: dict) -> str | None:
    """AI가 분석 실패를 알렸으면 사유. [가정] status가 FAILED·ERROR이거나 success가 false."""
    status = body.get("status")
    if (isinstance(status, str) and status.upper() in FAILED_STATES) or body.get("success") is False:
        reason = body.get("error") or body.get("message") or body.get("detail") or status or "AI 분석 실패"
        return str(reason)[:400]
    return None


def _num(value) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _clip_box(bbox, image: ScanImage) -> list[int] | None:
    """[x, y, w, h] 숫자 4개 → 정수 픽셀, 사진 밖으로 나간 부분은 자른다. 형식이 다르면 None."""
    if not isinstance(bbox, list) or len(bbox) != 4 or any(_num(v) is None for v in bbox):
        return None
    x, y, w, h = int(bbox[0]), int(bbox[1]), max(1, round(bbox[2])), max(1, round(bbox[3]))
    if x < 0 or y < 0:
        return None
    if image.image_width and image.image_height:
        x, y = min(x, image.image_width - 1), min(y, image.image_height - 1)
        w, h = max(1, min(w, image.image_width - x)), max(1, min(h, image.image_height - y))
    return [x, y, w, h]


def _base_observation(db: Session, image: ScanImage, order: int, settings: Settings) -> dict:
    return dict(observation_id=f"OBS-{image.id.removeprefix('IMG-')}-{order:03d}",
                scan_session_id=image.scan_session_id, robot_id=_robot_of(db, image), shelf_id=_shelf_of(db, image),
                slot_id=image.slot_id, image_ref=image.image_ref, order=order,
                image_width=image.image_width, image_height=image.image_height,
                captured_at=image.captured_at.replace(tzinfo=UTC))


def _held_copies(db: Session, books: list[dict]) -> dict[int, str]:
    """책(dict의 id())마다 우리 장서에서 찾은 복본 ID. book_copy_id 우선, 없으면 복본이 1권뿐인 서지(book_id_candidate).
    새 형식(check_scope.is_new_format)은 book_copy_id만 쓴다 (null이면 후보값으로 대체하지 않음, AI 요청 2026-12-07)."""
    def text(v):
        return v.strip() if isinstance(v, str) and v.strip() else None

    def bib(v):   # AI의 book_id_candidate = 우리 books.id (실제 응답 2026-12-05 확인: 68565 → 811.86 공78ㅅ)
        if isinstance(v, bool):
            return None
        if isinstance(v, int):
            return v
        return int(v) if isinstance(v, str) and v.strip().isdigit() else None
    def copy_of(b):   # holding_confirmed=false: AI가 복본까지 확정하지 못함 → 등록번호를 그대로 쓰지 않음 (2026-12-07)
        return None if b.get("holding_confirmed") is False else text(b.get("book_copy_id"))
    copy_ids = {c for b in books if (c := copy_of(b))}
    copies = set(db.scalars(select(BookCopy.id).where(BookCopy.id.in_(copy_ids)))) if copy_ids else set()
    found = {id(b): c for b in books if (c := copy_of(b)) in copies}
    bib_ids = {c for b in books if id(b) not in found and not check_scope.is_new_format(b)
               and (c := bib(b.get("book_id_candidate"))) is not None}
    by_bib: dict[int, list[str]] = {}
    if bib_ids:
        for book_id, copy_id in db.execute(select(BookCopy.book_id, BookCopy.id).where(BookCopy.book_id.in_(bib_ids))):
            by_bib.setdefault(book_id, []).append(copy_id)
    for b in books:
        if id(b) not in found and not check_scope.is_new_format(b)                 and len(by_bib.get(bib(b.get("book_id_candidate")), [])) == 1:
            found[id(b)] = by_bib[bib(b.get("book_id_candidate"))][0]
    return found


def _observe_result_books(db: Session, image: ScanImage, books: list, settings: Settings) -> dict[int, str]:
    """정식 형식 result.books → 관측 (청구기호 흐름 검사용).

    AI가 고른 복본(book_copy_id = 등록번호)이 우리 장서에 있으면 그 복본을 AI 점수 그대로 후보로 넣는다.
    book_id_candidate는 서지 ID(= 우리 books.id, 숫자)라 복본과 구분한다: 그 서지의 복본이 1권뿐일 때만 그 복본을 쓴다.
    없으면 AI가 읽은 청구기호·서명 후보 글자로 백엔드가 장서에서 찾는다 (흐름 검사용 내부 매칭, AI 점수는 바꾸지 않음).
    새 형식은 후보값으로 대체하지 않는다: 복본이 없으면 AI 검증 값(verified_call_number → verified_classification)만
    관측에 담아 흐름 검사에 쓰고, 백엔드 글자 매칭은 하지 않는다 (AI 요청 2026-12-07).
    책마다 흐름 검사 범위(check_scope)를 정한다 (check_scope.scope_of). NONE이면 후보를 넣지 않아 미확인으로 남는다.
    AI가 verified_call_number(검증된 청구기호)를 주면 call_number_candidate 대신 그것으로 찾는다.
    돌려주는 값: id(책 dict) → 관측 ID (검출 객체와 연결용).
    """
    items = [b for b in books if isinstance(b, dict)]
    positions = check_scope.shelf_positions(items)   # spatial_order → order (복구 영역 R001도 같은 줄에 들어감)
    if positions:
        ordered = [b for _, b in sorted(zip(positions, items), key=lambda p: p[0])]
        orders = sorted(positions)
    else:   # 순번이 없거나 겹치면 박스 x 좌표 순서로
        ordered = sorted(items, key=lambda b: _num((b.get("bbox") or [0])[0] if isinstance(b.get("bbox"), list) else 0) or 0)
        orders = list(range(1, len(ordered) + 1))
    held = _held_copies(db, ordered)
    th = Thresholds.from_settings(settings)
    made: dict[int, str] = {}
    for order, book in zip(orders, ordered):
        score = _num(book.get("identification_score"))
        score = min(1.0, max(0.0, score)) if score is not None else None
        title, call = book.get("title_candidate"), book.get("verified_call_number") or book.get("call_number_candidate")
        title = title.strip()[:500] if isinstance(title, str) and title.strip() else None
        call = call.strip()[:200] if isinstance(call, str) and call.strip() else None
        strict = check_scope.is_new_format(book)
        scope, reason = check_scope.scope_of(book, call, settings, has_copy=id(book) in held)
        anchor = book.get("anchor_id")
        usable = scope is not CheckScope.NONE
        copy_id = held.get(id(book)) if usable else None
        verified = check_scope.verified_value(book) if usable and strict else None
        match = usable and not copy_id and not strict   # 이전 형식만 백엔드 글자 매칭
        data = ObservationCreate(
            **_base_observation(db, image, order, settings),
            detected_text=" / ".join(t for t in (title, call) if t)[:500] or None,
            title_text=title if match else None,
            call_number_text=call if match else None, check_scope=scope, check_scope_reason=reason,
            verified_call_number=verified[:200] if verified else None,
            anchor_id=str(anchor)[:64] if anchor not in (None, "") else None,
            candidates=[{"book_copy_id": copy_id, "score": score or 0.0}] if copy_id else [],
            confidence={"detection": settings.ocr_default_detection, "ocr": 0.9,
                        "identification": score if copy_id and score is not None else 0.0},
            bbox=_clip_box(book.get("bbox"), image))
        obs, _ = receive_observation(db, data, th)
        made[id(book)] = obs.id
    return made


def _observe_legacy(db: Session, image: ScanImage, result: OcrResult, settings: Settings) -> int:
    """이전 형식(groups·books+fragments) → 관측. 글자 조각으로 백엔드가 매칭한다."""
    books = list(result.books)
    if any(b.order is None for b in books):   # 순번이 없으면 박스 x 좌표(없으면 받은 순서)로 왼쪽부터
        books.sort(key=lambda b: b.bbox[0] if b.bbox else 0)
        orders = list(range(1, len(books) + 1))
    else:
        books.sort(key=lambda b: b.order)
        orders = [b.order for b in books]
    if image.parent_image_id is not None:
        return len(books)
    th = Thresholds.from_settings(settings)
    for order, book in zip(orders, books):
        texts = book.texts()
        confs = [c for _, c in texts if c is not None]
        data = ObservationCreate(
            **_base_observation(db, image, order, settings),
            detected_text=" / ".join(t for t, _ in texts)[:500] or None,
            text_fragments=[t for t, _ in texts],
            uncertain=book.uncertain, uncertain_reasons=book.uncertain_reasons,
            confidence={"detection": book.detection_confidence if book.detection_confidence is not None
                        else settings.ocr_default_detection,
                        "ocr": round(sum(confs) / len(confs), 3) if confs else (0.0 if not texts else 0.9)},
            bbox=_clip_box(book.bbox, image))
        receive_observation(db, data, th)
    return len(books)


def apply_ai_response(db: Session, image: ScanImage, body: dict, settings: Settings) -> ScanImage:
    """AI 응답 본문을 저장하고 DONE으로 바꾼다. 한 사진의 결과는 한 번만 받는다 (같은 본문 재전송은 그대로 돌려줌).

    - 정식 형식 {"result": {"books": [...]}, "rescan": {...}}: 본문 그대로 저장. 최초 촬영 사진이면 관측도 만든다.
    - 이전 형식 {"groups"}·{"books"+fragments}: 지금까지처럼 관측을 만든다.
    - AI가 분석 실패를 알리면 AiAnalysisFailed, 형식이 다르면 AppError(422).
    """
    if not isinstance(body, dict):
        raise AppError(ErrorCode.VALIDATION_ERROR, "AI 결과는 JSON 객체여야 합니다.", status_code=422)
    if image.ocr_status is OcrStatus.DONE:
        if image.ai_response == body:
            return image   # 재전송
        raise AppError(ErrorCode.INVALID_STATE, f"사진 '{image.id}'의 분석 결과를 이미 받았습니다.", status_code=409)
    if body.get("image_ref") not in (None, image.id):
        raise AppError(ErrorCode.VALIDATION_ERROR, f"다른 사진의 결과입니다 (image_ref {body.get('image_ref')}).",
                       status_code=422, details=[{"field": "image_ref", "message": str(body.get("image_ref"))}])
    if reason := _analysis_failure(body):
        raise AiAnalysisFailed(reason)

    result = body.get("result")
    if isinstance(result, dict) and isinstance(result.get("books"), list):
        if len(result["books"]) > 500:
            raise AppError(ErrorCode.VALIDATION_ERROR, "result.books가 너무 많습니다 (최대 500).", status_code=422)
        made = _observe_result_books(db, image, result["books"], settings) if image.parent_image_id is None else {}
        # 검출 객체는 최초 촬영·재촬영 모두 저장 (재촬영 사진은 관측·검증을 만들지 않고 통합 결과로만 검수에 반영)
        analysis_store.store_detected_books(db, image, result["books"], made)
        book_count = len(result["books"])
    else:
        try:
            legacy = OcrResult.model_validate(body)
        except ValidationError as exc:
            raise AppError(ErrorCode.VALIDATION_ERROR, "AI 결과 형식이 아닙니다 (result.books 또는 groups 필요).",
                           status_code=422, details=[{"field": ".".join(map(str, e["loc"])), "message": e["msg"]}
                                                     for e in exc.errors()[:10]]) from exc
        book_count = _observe_legacy(db, image, legacy, settings)

    image.ai_response = body
    image.ai_versions = analysis_store.versions_of(body)
    image.ai_timings = analysis_store.timings_of(body)
    rescan_request.create_from(db, _rescan_in(body), image, settings)
    rescan_request.advance(db, rescan_request.of_image(db, image), RescanRequestStatus.ANALYZED, f"사진 {image.id} 분석 완료")
    image.ocr_status = OcrStatus.DONE
    image.ocr_error = None
    image.ocr_error_type = None
    image.book_count = book_count
    image.ocr_completed_at = utcnow()
    db.commit()
    complete_if_ready(db, image.scan_session_id, settings)
    return image


def apply_ocr_result(db: Session, image: ScanImage, result: OcrResult, settings: Settings) -> ScanImage:
    """이전 이름 (POST /scan-images/{id}/ocr-result). 검증된 OcrResult를 본문으로 저장한다."""
    return apply_ai_response(db, image, result.model_dump(mode="json"), settings)


def _robot_of(db: Session, image: ScanImage) -> str:
    return db.get(ScanSession, image.scan_session_id).robot_id


def _shelf_of(db: Session, image: ScanImage) -> str:
    return db.get(ScanSession, image.scan_session_id).shelf_id


def _fail(db: Session, image_id: str, kind: OcrErrorType, message: str) -> None:
    db.rollback()
    image = db.get(ScanImage, image_id)
    if image is None or image.ocr_status is OcrStatus.DONE:   # 그사이 AI가 결과를 직접 보냈으면 덮어쓰지 않는다
        return
    image.ocr_status = OcrStatus.FAILED
    image.ocr_error_type = kind
    image.ocr_error = message[:500]
    rescan_request.advance(db, rescan_request.of_image(db, image), RescanRequestStatus.FAILED, f"{kind}: {message}")
    db.commit()


def record_analysis_failure(db: Session, image: ScanImage, reason: str) -> ScanImage:
    """AI가 analysis-result로 분석 실패를 알렸을 때. 이미 DONE이면 덮어쓰지 않고 409."""
    if image.ocr_status is OcrStatus.DONE:
        raise AppError(ErrorCode.INVALID_STATE, f"사진 '{image.id}'의 분석 결과를 이미 받았습니다.", status_code=409)
    _fail(db, image.id, OcrErrorType.AI_ANALYSIS_FAILED, f"AI 분석 실패: {reason}")
    return db.get(ScanImage, image.id)


# AI 서버는 한 번에 1건만 분석한다 (AI 답변 2026-12-05). 이 서버(프로세스) 안의 분석 요청을 한 줄로 세운다.
_ai_lock = threading.Lock()
_BUSY_WAITS = (5, 10, 20, 30)   # 503 busy 재시도 간격(초). 이후로는 30초씩


def _request_with_busy_retry(settings: Settings, image: ScanImage) -> dict:
    """AI가 503 busy면 ai_ocr_busy_retry_seconds까지 간격을 두고 다시 보낸다. 그동안 사진은 PROCESSING 그대로."""
    return call_with_busy_retry(
        settings, image.id, lambda: ai_ocr.request_ocr(settings, image, Path(settings.image_root) / image.image_ref))


def call_with_busy_retry(settings: Settings, label: str, call: Callable[[], dict]) -> dict:
    """AI 호출 call()을 503 busy면 간격을 두고 다시 한다 (사진 분석·통합 분석 공통)."""
    deadline = time.monotonic() + settings.ai_ocr_busy_retry_seconds
    attempt = 0
    while True:
        try:
            return call()
        except ai_ocr.OcrCallError as exc:
            wait = _BUSY_WAITS[min(attempt, len(_BUSY_WAITS) - 1)]
            if not exc.busy or time.monotonic() + wait > deadline:
                if exc.busy:
                    exc.args = (f"{exc} (AI 서버가 {settings.ai_ocr_busy_retry_seconds:.0f}초 동안 계속 바쁨)",)
                raise
            log.info("AI 서버 바쁨 %s: %d초 뒤 다시 요청", label, wait)
            time.sleep(wait)
            attempt += 1


def run_ocr(session_factory: Callable, image_id: str, settings: Settings) -> None:
    """백그라운드 작업: AI에 사진을 보내고 결과를 저장한다. 실패하면 FAILED + 사유 종류를 남긴다.

    AI 호출은 한 번에 1건씩: 앞 사진 분석이 끝날 때까지 이 사진은 PENDING으로 기다린다.
    같은 사진의 분석이 동시에 두 번 돌지 않도록 PENDING·FAILED → PROCESSING을 조건부 UPDATE로 한 번만 바꾼다.
    """
    with _ai_lock:
        _run_ocr(session_factory, image_id, settings)


def _run_ocr(session_factory: Callable, image_id: str, settings: Settings) -> None:
    with session_factory() as db:
        claimed = db.execute(
            update(ScanImage).where(ScanImage.id == image_id,
                                    ScanImage.ocr_status.in_([OcrStatus.PENDING, OcrStatus.FAILED]))
            .values(ocr_status=OcrStatus.PROCESSING, ocr_error=None, ocr_error_type=None,
                    analysis_started_at=utcnow())
            .execution_options(synchronize_session=False)).rowcount
        db.commit()
        if claimed != 1:
            return
        image = db.get(ScanImage, image_id)
        db.refresh(image)
        if rescan_request.advance(db, rescan_request.of_image(db, image), RescanRequestStatus.ANALYZING):
            db.commit()
        try:
            raw = _request_with_busy_retry(settings, image)
        except ai_ocr.OcrCallError as exc:
            log.warning("AI 분석 요청 실패 %s: %s", image_id, exc)
            return _fail(db, image_id, exc.kind, str(exc))
        except OSError as exc:
            return _fail(db, image_id, OcrErrorType.RESULT_SAVE_FAILED, f"사진 파일을 읽을 수 없습니다: {exc}")
        try:
            apply_ai_response(db, image, raw, settings)
            if image.parent_image_id:
                _auto_merge(session_factory, image, settings)
        except AiAnalysisFailed as exc:
            _fail(db, image_id, OcrErrorType.AI_ANALYSIS_FAILED, f"AI 분석 실패: {exc}")
        except AppError as exc:
            kind = (OcrErrorType.AI_INVALID_RESPONSE if exc.status_code == 422 else OcrErrorType.RESULT_SAVE_FAILED)
            _fail(db, image_id, kind, f"결과 저장 실패: {exc.message}")
        except Exception as exc:   # noqa: BLE001  백그라운드라 사진이 PROCESSING에 멈추지 않게 기록한다
            log.exception("AI 결과 저장 중 오류 %s", image_id)
            _fail(db, image_id, OcrErrorType.RESULT_SAVE_FAILED, f"결과 저장 실패: {type(exc).__name__}")


def _auto_merge(session_factory: Callable, image: ScanImage, settings: Settings) -> None:
    """재촬영 사진 분석이 끝났을 때: AI_MERGE_URL이 있고 같은 칸에 분석 중인 사진이 없으면 통합 분석을 부른다.

    이미 AI 호출 잠금(_ai_lock) 안이므로 바로 실행한다. 통합 실패는 통합 결과에만 기록하고 사진 결과는 그대로 둔다.
    """
    if not settings.ai_merge_url:
        return
    from app.services import merge   # 순환 import 방지
    try:
        with session_factory() as db:
            started = merge.start_merge_if_idle(db, image.scan_session_id, image.slot_id, settings)
        if started:
            merge._run_merge(session_factory, started, settings)
    except Exception:   # noqa: BLE001  통합 실패가 사진 분석 결과를 실패로 만들지 않게
        log.exception("자동 통합 분석 시작 실패 %s/%s", image.scan_session_id, image.slot_id)


def complete_if_ready(db: Session, session_id: str, settings: Settings) -> bool:
    """촬영 종료 + 최초 촬영 사진이 1장 이상이고 모두 DONE이면 분석 완료 처리. 처리했으면 True.

    재촬영 사진은 기다리지 않는다 (결과를 최초 촬영과 합치지 않으므로).
    """
    session = db.get(ScanSession, session_id)
    if session is None or session.status is ScanSessionStatus.IN_PROGRESS or session.unobserved_checked_at:
        return False
    total, done = db.execute(select(func.count(), func.sum(ScanImage.ocr_status == OcrStatus.DONE))
                             .where(ScanImage.scan_session_id == session_id,
                                    ScanImage.parent_image_id.is_(None))).one()
    if not total or int(done or 0) != total:
        return False
    try:
        check_unobserved(db, session_id, settings.loan_status_reliable)
    except AppError:   # 다른 요청이 먼저 처리함
        db.rollback()
        return False
    return True


def reset_for_retry(db: Session, image: ScanImage, settings: Settings) -> ScanImage:
    """실패한 사진, 또는 시간 제한이 지나도 PROCESSING에 멈춘 사진(서버 재시작 등)을 다시 대기로."""
    if not settings.ai_ocr_url:
        raise AppError(ErrorCode.INVALID_STATE, "AI_OCR_URL이 설정되지 않아 백엔드가 AI를 부를 수 없습니다.", status_code=409)
    stuck = (image.ocr_status is OcrStatus.PROCESSING and image.analysis_started_at is not None
             and utcnow() - image.analysis_started_at > timedelta(seconds=settings.ai_ocr_timeout_seconds
                                                                  + settings.ai_ocr_busy_retry_seconds + 60))
    if image.ocr_status is not OcrStatus.FAILED and not stuck:
        raise AppError(ErrorCode.INVALID_STATE, f"실패했거나 멈춘 사진만 다시 시도할 수 있습니다 ({image.ocr_status}).",
                       status_code=409)
    image.ocr_status = OcrStatus.PENDING
    db.commit()
    return image


def get_analysis(image: ScanImage) -> dict:
    """GET /scan-images/{id}/analysis 응답 재료."""
    from app.schemas.scan_image import ScanImageRead
    return {**ScanImageRead.model_validate(image).model_dump(), "result": result_of(image), "rescan": rescan_of(image)}


def get_rescan(db: Session, image: ScanImage) -> dict:
    """GET /scan-images/{id}/rescan 응답 재료."""
    rescan = rescan_of(image)
    uploads = db.scalars(select(ScanImage).where(ScanImage.parent_image_id == image.id)
                         .order_by(ScanImage.captured_at, ScanImage.id))
    states = db.scalars(select(rescan_request.RescanRequest).where(
        rescan_request.RescanRequest.source_image_id == image.id).order_by(rescan_request.RescanRequest.id))
    return {"image_id": image.id, "scan_session_id": image.scan_session_id, "slot_id": image.slot_id,
            "capture_round": image.capture_round, "ocr_status": image.ocr_status,
            "rescan_provided": rescan is not None, "rescan": rescan,
            "request_states": [{"id": r.id, "request_id": r.request_id, "status": r.status,
                                "status_reason": r.status_reason, "target_round": r.target_round} for r in states],
            "rescan_uploads": [{"image_id": u.id, "rescan_request_id": u.rescan_request_id,
                                "capture_round": u.capture_round, "captured_at": u.captured_at,
                                "ocr_status": u.ocr_status} for u in uploads]}
