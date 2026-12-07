"""세션·칸 단위 AI 통합 분석 (최초 촬영 + 재촬영 결과 합치기, AI 회신 2026-12-07).

통합 결과가 들어오는 두 경로 (둘 다 지원):
  - BE_CALL: 재촬영 사진 분석이 끝나면(AI_MERGE_URL이 있을 때) 또는 관리자가 요청하면 BE가 AI POST /ocr/merge 호출
  - AI_PUSH: AI가 POST /scan-sessions/{id}/slots/{slot}/merge-result로 직접 보냄

통합 결과는 갱신할 때마다 새 행으로 남기고(이력), 칸마다 is_current 1개가 현재 결과다.
현재 통합 결과가 있는 칸은 흐름 검사(엉뚱한 책·순서)를 관측 대신 통합 도서(book_tracks) 기준으로 한다.

[가정] 요청 본문 (BE → AI, JSON)
  {merge_id, scan_session_id, slot_id, previous_merge_id,
   images: [{image_id, capture_round, parent_image_id, rescan_request_id, captured_at, image_width, image_height,
             analysis: <그 사진의 AI 분석 응답 원본>,
             rescan_request: <재촬영 사진이면 대응하는 원본 재촬영 요청 (AI rescan.requests[] 항목 그대로:
                              bbox·normalized_bbox·target_anchors 등) + source_image_id·target_round·status, 아니면 null>}],
   previous_result: <현재 통합 결과(is_current, previous_merge_id) 응답 원본 전체 또는 null>}
  같은 사진들로 다시 요청하면(통신 오류 등으로 실패한 뒤) 같은 merge_id를 다시 쓴다 (AI 요청 2026-12-07).
[가정] 응답 본문
  {scan_session_id, slot_id, status, *_version, timings,
   tracks | result.tracks: [{book_track_id, order, anchors: [{image_id, anchor_id}], identification_*,
                             place_check_eligible, order_check_eligible, verified_classification, verified_call_number,
                             book_id_candidate, book_copy_id, candidates | top10}],
   request_results | result.request_results: [{source_image_id, request_id, status: RESOLVED | UNRESOLVED, reason}],
   rescan: {requests: [{request_id, source_image_id, …}]}   ← 추가 촬영 요청 (없으면 추가 촬영 종료)}
  실패: {status: FAILED, success: false, error}
"""
import logging
import secrets
from collections.abc import Callable

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, selectinload

from app.core.config import Settings
from app.core.enums import MergeTrigger, OcrErrorType, OcrStatus, RescanRequestStatus
from app.core.errors import AppError
from app.db.base import utcnow
from app.models import BookTrack, MergeResult, RescanRequest, ScanImage, ScanSession, ShelfSlot
from app.schemas.common import ErrorCode
from app.services import ai_ocr, analysis_store, rescan_request
from app.services import scan_image as images

log = logging.getLogger(__name__)
RUNNING = (OcrStatus.PENDING, OcrStatus.PROCESSING)


def _done_images(db: Session, session_id: str, slot_id: str) -> list[ScanImage]:
    return list(db.scalars(select(ScanImage).where(
        ScanImage.scan_session_id == session_id, ScanImage.slot_id == slot_id, ScanImage.ocr_status == OcrStatus.DONE)
        .order_by(ScanImage.capture_round, ScanImage.captured_at, ScanImage.id)))


def _running(db: Session, session_id: str, slot_id: str) -> MergeResult | None:
    return db.scalar(select(MergeResult).where(MergeResult.scan_session_id == session_id,
                                               MergeResult.slot_id == slot_id, MergeResult.status.in_(RUNNING)))


def _new_row(db: Session, session_id: str, slot_id: str, trigger: MergeTrigger, status: OcrStatus,
             source_ids: list[str]) -> MergeResult:
    seq = (db.scalar(select(func.max(MergeResult.seq)).where(
        MergeResult.scan_session_id == session_id, MergeResult.slot_id == slot_id)) or 0) + 1
    row = MergeResult(id=f"MRG-{utcnow():%Y%m%d%H%M%S}-{secrets.token_hex(3)}", scan_session_id=session_id,
                      slot_id=slot_id, seq=seq, status=status, trigger=trigger, source_image_ids=source_ids)
    db.add(row)
    db.flush()
    return row


def _check_slot(db: Session, session_id: str, slot_id: str) -> ScanSession:
    session = db.get(ScanSession, session_id)
    if session is None:
        raise AppError(ErrorCode.NOT_FOUND, f"스캔 세션 '{session_id}'를 찾을 수 없습니다.", status_code=404)
    slot = db.get(ShelfSlot, slot_id)
    if slot is None or slot.shelf_id != session.shelf_id:
        raise AppError(ErrorCode.VALIDATION_ERROR, f"칸 '{slot_id}'는 이 세션의 서가 '{session.shelf_id}'에 없습니다.",
                       status_code=422, details=[{"field": "slot_id", "message": "서가에 없는 칸"}])
    return session


RETRYABLE = (OcrErrorType.AI_CONNECTION, OcrErrorType.AI_HTTP_ERROR)   # 통신 오류: 같은 merge_id로 재요청


def _queue(db: Session, session_id: str, slot_id: str, source_ids: list[str]) -> MergeResult:
    """통합 분석을 대기열에 넣는다. 가장 최근 통합이 통신 오류로 실패했고 같은 사진들이면 그 merge_id를 다시 쓴다."""
    last = db.scalar(select(MergeResult).where(MergeResult.scan_session_id == session_id,
                                               MergeResult.slot_id == slot_id).order_by(MergeResult.seq.desc()).limit(1))
    if last is not None and last.trigger is MergeTrigger.BE_CALL and last.status is OcrStatus.FAILED             and last.error_type in RETRYABLE and sorted(last.source_image_ids) == sorted(source_ids):
        last.status, last.error_type, last.error = OcrStatus.PENDING, None, None
        last.started_at = last.completed_at = None
        last.requested_at = utcnow()
        db.flush()
        return last
    return _new_row(db, session_id, slot_id, MergeTrigger.BE_CALL, OcrStatus.PENDING, source_ids)


def start_merge(db: Session, session_id: str, slot_id: str, settings: Settings) -> MergeResult:
    """관리자 요청: 통합 분석을 대기열에 넣는다 (BE가 AI 호출)."""
    _check_slot(db, session_id, slot_id)
    if not settings.ai_merge_url:
        raise AppError(ErrorCode.INVALID_STATE, "AI_MERGE_URL이 설정되지 않아 백엔드가 통합 분석을 부를 수 없습니다.",
                       status_code=409)
    if _running(db, session_id, slot_id):
        raise AppError(ErrorCode.INVALID_STATE, "이 칸의 통합 분석이 이미 진행 중입니다.", status_code=409)
    done = _done_images(db, session_id, slot_id)
    if not done:
        raise AppError(ErrorCode.INVALID_STATE, "이 칸에 분석이 끝난 사진이 없습니다.", status_code=409)
    row = _queue(db, session_id, slot_id, [i.id for i in done])
    db.commit()
    return row


def start_merge_if_idle(db: Session, session_id: str, slot_id: str, settings: Settings) -> str | None:
    """자동 통합: 같은 칸에 분석 대기·진행 중인 사진이나 통합이 없을 때만. 만든 통합 ID."""
    waiting = db.scalar(select(func.count()).select_from(ScanImage).where(
        ScanImage.scan_session_id == session_id, ScanImage.slot_id == slot_id, ScanImage.ocr_status.in_(RUNNING)))
    if waiting or _running(db, session_id, slot_id):
        return None
    done = _done_images(db, session_id, slot_id)
    if not done:
        return None
    row = _queue(db, session_id, slot_id, [i.id for i in done])
    db.commit()
    return row.id


def _request_info(db: Session, image: ScanImage) -> dict | None:
    """재촬영 사진이 응답하는 원본 재촬영 요청 (AI가 보낸 항목 그대로 + BE 상태)."""
    req = rescan_request.of_image(db, image) if image.parent_image_id else None
    if req is None:
        return None
    return {**(req.raw or {}), "request_id": req.request_id, "source_image_id": req.source_image_id,
            "target_round": req.target_round, "status": str(req.status)}


def payload_of(db: Session, merge: MergeResult) -> dict:
    current = current_merge(db, merge.scan_session_id, merge.slot_id)
    shots = [db.get(ScanImage, i) for i in merge.source_image_ids]
    return {"merge_id": merge.id, "scan_session_id": merge.scan_session_id, "slot_id": merge.slot_id,
            "previous_merge_id": current.id if current else None,
            "images": [{"image_id": s.id, "capture_round": s.capture_round, "parent_image_id": s.parent_image_id,
                        "rescan_request_id": s.rescan_request_id, "captured_at": ai_ocr._iso(s.captured_at),
                        "image_width": s.image_width, "image_height": s.image_height, "analysis": s.ai_response,
                        "rescan_request": _request_info(db, s)}
                       for s in shots if s is not None],
            "previous_result": current.ai_response if current else None}


def run_merge(session_factory: Callable, merge_id: str, settings: Settings) -> None:
    """백그라운드 작업: AI 통합 분석 호출. 사진 분석과 같은 AI 호출 줄(_ai_lock)에 선다."""
    with images._ai_lock:
        _run_merge(session_factory, merge_id, settings)


def _slot_requests(db: Session, merge: MergeResult, status: RescanRequestStatus) -> list[RescanRequest]:
    return list(db.scalars(select(RescanRequest).where(
        RescanRequest.scan_session_id == merge.scan_session_id, RescanRequest.slot_id == merge.slot_id,
        RescanRequest.status == status)))


def _run_merge(session_factory: Callable, merge_id: str, settings: Settings) -> None:
    with session_factory() as db:
        claimed = db.execute(update(MergeResult).where(MergeResult.id == merge_id,
                                                       MergeResult.status == OcrStatus.PENDING)
                             .values(status=OcrStatus.PROCESSING, started_at=utcnow())
                             .execution_options(synchronize_session=False)).rowcount
        db.commit()
        if claimed != 1:
            return
        merge = db.get(MergeResult, merge_id)
        db.refresh(merge)
        for req in _slot_requests(db, merge, RescanRequestStatus.ANALYZED):
            rescan_request.advance(db, req, RescanRequestStatus.MERGING, f"통합 {merge.id}")
        payload = payload_of(db, merge)
        db.commit()
        try:
            body = images.call_with_busy_retry(settings, merge.id, lambda: ai_ocr.call_merge(settings, payload))
        except ai_ocr.OcrCallError as exc:
            log.warning("AI 통합 분석 요청 실패 %s: %s", merge_id, exc)
            return _fail(db, merge_id, exc.kind, str(exc))
        try:
            apply_merge_response(db, merge, body, settings)
        except images.AiAnalysisFailed as exc:
            _fail(db, merge_id, OcrErrorType.AI_ANALYSIS_FAILED, f"AI 통합 분석 실패: {exc}")
        except AppError as exc:
            kind = OcrErrorType.AI_INVALID_RESPONSE if exc.status_code == 422 else OcrErrorType.RESULT_SAVE_FAILED
            _fail(db, merge_id, kind, f"통합 결과 저장 실패: {exc.message}")
        except Exception as exc:   # noqa: BLE001  통합이 PROCESSING에 멈추지 않게 기록한다
            log.exception("AI 통합 결과 저장 중 오류 %s", merge_id)
            _fail(db, merge_id, OcrErrorType.RESULT_SAVE_FAILED, f"통합 결과 저장 실패: {type(exc).__name__}")


def _fail(db: Session, merge_id: str, kind: OcrErrorType, message: str) -> None:
    db.rollback()
    merge = db.get(MergeResult, merge_id)
    if merge is None or merge.status is OcrStatus.DONE:
        return
    merge.status, merge.error_type, merge.error, merge.completed_at = OcrStatus.FAILED, kind, message[:500], utcnow()
    for req in _slot_requests(db, merge, RescanRequestStatus.MERGING):
        rescan_request.advance(db, req, RescanRequestStatus.ANALYZED, f"통합 {merge.id} 실패")
    db.commit()


def _section(body: dict, key: str):
    """최상위 또는 result 안의 값."""
    if key in body:
        return body[key]
    result = body.get("result")
    return result.get(key) if isinstance(result, dict) else None


def apply_merge_response(db: Session, merge: MergeResult, body: dict, settings: Settings) -> MergeResult:
    """통합 결과 본문을 저장하고 현재 결과로 바꾼다. 실패 본문이면 AiAnalysisFailed, 형식이 다르면 AppError(422)."""
    if not isinstance(body, dict):
        raise AppError(ErrorCode.VALIDATION_ERROR, "AI 통합 결과는 JSON 객체여야 합니다.", status_code=422)
    for field, mine in (("scan_session_id", merge.scan_session_id), ("slot_id", merge.slot_id)):
        if body.get(field) not in (None, mine):
            raise AppError(ErrorCode.VALIDATION_ERROR, f"다른 {field}의 통합 결과입니다 ({body.get(field)}).",
                           status_code=422, details=[{"field": field, "message": str(body.get(field))}])
    if reason := images._analysis_failure(body):
        raise images.AiAnalysisFailed(reason)
    tracks = _section(body, "tracks")
    if not isinstance(tracks, list):
        raise AppError(ErrorCode.VALIDATION_ERROR, "통합 결과에 tracks 목록이 없습니다.", status_code=422,
                       details=[{"field": "tracks", "message": "list 필요"}])
    if len(tracks) > 500:
        raise AppError(ErrorCode.VALIDATION_ERROR, "tracks가 너무 많습니다 (최대 500).", status_code=422)

    analysis_store.store_tracks(db, merge, tracks)
    merge.ai_response = body
    merge.versions = analysis_store.versions_of(body)
    merge.timings = analysis_store.timings_of(body)
    merge.status, merge.error_type, merge.error, merge.completed_at = OcrStatus.DONE, None, None, utcnow()
    db.execute(update(MergeResult).where(MergeResult.scan_session_id == merge.scan_session_id,
                                         MergeResult.slot_id == merge.slot_id, MergeResult.id != merge.id)
               .values(is_current=False).execution_options(synchronize_session=False))
    merge.is_current = True

    for item in _section(body, "request_results") or []:
        if not isinstance(item, dict):
            continue
        to = {"RESOLVED": RescanRequestStatus.RESOLVED, "UNRESOLVED": RescanRequestStatus.UNRESOLVED}.get(
            str(item.get("status", "")).upper())
        req = rescan_request.find(db, item.get("source_image_id"), item.get("request_id"))
        if to and req:
            rescan_request.judge(db, req, to, f"통합 {merge.id}" + (f": {item['reason']}" if item.get("reason") else ""))
    for req in _slot_requests(db, merge, RescanRequestStatus.MERGING):   # AI가 판정하지 않은 요청
        rescan_request.advance(db, req, RescanRequestStatus.ANALYZED, f"통합 {merge.id}에 판정 없음")
    rescan = _section(body, "rescan")
    rescan_request.create_from(db, rescan if isinstance(rescan, dict) else None, None, settings, merge.id)
    db.commit()

    session = db.get(ScanSession, merge.scan_session_id)
    if session is not None and session.unobserved_checked_at:   # 분석 완료 뒤 통합이 오면 흐름 판정을 다시 기록
        from app.services.shelf_order import record_sequence
        record_sequence(db, session.id)
        db.commit()
    return merge


def receive_merge_result(db: Session, session_id: str, slot_id: str, body: dict, settings: Settings) -> MergeResult:
    """AI가 통합 결과를 직접 보낼 때 (AI_PUSH). 실패 본문이면 FAILED로 기록해 돌려준다."""
    _check_slot(db, session_id, slot_id)
    if not isinstance(body, dict):
        raise AppError(ErrorCode.VALIDATION_ERROR, "AI 통합 결과는 JSON 객체여야 합니다.", status_code=422)
    done = {i.id for i in _done_images(db, session_id, slot_id)}
    sent = body.get("source_image_ids")
    source = [str(i) for i in sent] if isinstance(sent, list) and sent else sorted(done)
    if unknown := [i for i in source if i not in done]:
        raise AppError(ErrorCode.VALIDATION_ERROR, f"이 칸의 분석 완료 사진이 아닙니다: {unknown}", status_code=422,
                       details=[{"field": "source_image_ids", "message": ", ".join(unknown)}])
    merge = _new_row(db, session_id, slot_id, MergeTrigger.AI_PUSH, OcrStatus.PROCESSING, source)
    merge.started_at = utcnow()
    try:
        return apply_merge_response(db, merge, body, settings)
    except images.AiAnalysisFailed as exc:
        merge.status, merge.error_type = OcrStatus.FAILED, OcrErrorType.AI_ANALYSIS_FAILED
        merge.error, merge.completed_at, merge.ai_response = f"AI 통합 분석 실패: {exc}"[:500], utcnow(), body
        db.commit()
        return merge
    except AppError:
        db.rollback()
        raise


def current_merge(db: Session, session_id: str, slot_id: str) -> MergeResult | None:
    return db.scalar(select(MergeResult).where(MergeResult.scan_session_id == session_id,
                                               MergeResult.slot_id == slot_id, MergeResult.is_current.is_(True)))


def list_merges(db: Session, session_id: str, slot_id: str) -> list[MergeResult]:
    return list(db.scalars(select(MergeResult).where(MergeResult.scan_session_id == session_id,
                                                     MergeResult.slot_id == slot_id)
                           .order_by(MergeResult.seq.desc())))


def get_merge(db: Session, merge_id: str) -> MergeResult:
    merge = db.scalar(select(MergeResult).where(MergeResult.id == merge_id).options(
        selectinload(MergeResult.tracks).selectinload(BookTrack.candidates)))
    if merge is None:
        raise AppError(ErrorCode.NOT_FOUND, f"통합 결과 '{merge_id}'를 찾을 수 없습니다.", status_code=404)
    return merge
