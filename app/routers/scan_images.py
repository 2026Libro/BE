"""로봇 사진 업로드·AI 분석 결과 API (BE 정식 통신 구조, 2026-12-05).

HW → POST /scan-sessions/{id}/images (사진 파일 그대로, 202) → 백엔드가 원본 저장 후 백그라운드에서 AI 분석 요청
AI → POST /scan-images/{id}/analysis-result (백엔드가 AI를 부르지 않는 경우, AI가 결과를 직접 보냄)
HW·프론트 → GET /scan-images/{id}/analysis (분석 상태 + AI 결과 원본, 약 3초 간격 조회)
            GET /scan-images/{id}/rescan   (AI 재촬영 요청 + 올라온 재촬영 사진)
            GET /scan-images/{id}/file     (원본 사진, 좌표 기준)
            GET /scan-sessions/{id}/images (세션의 사진·촬영 차수·상태 목록)
"""

from typing import Any

from fastapi import APIRouter, BackgroundTasks, Body, Depends, Query, Request, Response, status
from fastapi.responses import FileResponse
from pydantic import AwareDatetime
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.core.config import Settings, get_settings
from app.core.enums import DeviceType
from app.core.ids import SCAN_IMAGE_ID_PATTERN, SLOT_ID_PATTERN
from app.core.security import require_admin, require_device
from app.db.session import get_db, get_session_factory
from app.models import DeviceCredential
from app.schemas.scan_image import OcrResult, ScanImageAnalysis, ScanImageRead, ScanImageRescan
from app.services import scan_image as service
from app.services.observation import image_path
from app.services.scan_session import get_session

router = APIRouter(tags=["scan-images"])


@router.post(
    "/scan-sessions/{session_id}/images",
    response_model=ScanImageRead,
    status_code=status.HTTP_202_ACCEPTED,
    openapi_extra={"requestBody": {"required": True, "content": {
        "image/jpeg": {"schema": {"type": "string", "format": "binary"}},
        "image/png": {"schema": {"type": "string", "format": "binary"}}}}},
    responses={200: {"description": "같은 image_id로 이미 올린 사진 (재전송, 다시 저장하지 않음)"}},
)
async def upload_image(
    session_id: str,
    request: Request,
    response: Response,
    background: BackgroundTasks,
    slot_id: str = Query(pattern=SLOT_ID_PATTERN, description="사진을 찍은 칸"),
    captured_at: AwareDatetime = Query(description="촬영 시각, 시간대 필수 (예: 2026-11-23T16:01:00+09:00)"),
    image_id: str | None = Query(default=None, pattern=SCAN_IMAGE_ID_PATTERN,
                                 description="로봇이 정하는 사진 ID (IMG-…). 넣으면 재전송해도 한 번만 저장된다"),
    capture_round: int | None = Query(default=None, ge=1, le=100,
                                      description="촬영 차수. 생략하면 최초 촬영 1, 재촬영은 기준 사진 차수 + 1"),
    parent_image_id: str | None = Query(default=None, pattern=SCAN_IMAGE_ID_PATTERN,
                                        description="부분 재촬영일 때 기준 사진 ID (같은 세션·칸)"),
    rescan_request_id: str | None = Query(default=None, min_length=1, max_length=64,
                                          description="부분 재촬영일 때 기준 사진의 rescan.requests[].request_id"),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    session_factory=Depends(get_session_factory),
    robot: DeviceCredential = Depends(require_device(DeviceType.ROBOT)),
):
    """로봇이 칸 사진 1장을 올린다 (로봇 API 키 필요). 본문은 사진 파일 그대로 (Content-Type: image/jpeg·image/png).

    - 202: 저장함. AI_OCR_URL이 있으면 백엔드가 백그라운드에서 AI 분석을 요청한다 (업로드 응답은 분석을 기다리지 않음).
      상태는 GET /scan-images/{id}/analysis로 약 3초 간격으로 본다.
    - 부분 재촬영: parent_image_id(+ rescan_request_id)를 넣으면 새 사진으로 따로 저장된다 (기준 사진을 덮어쓰지 않음).
    - 한 칸을 여러 장으로 찍으면 왼쪽 사진부터 촬영 시각 순서로 올린다. 겹쳐 찍어도 된다 (중복은 백엔드가 합침).
    - 촬영을 다 끝내면 POST /scan-sessions/{id}/finish. 모든 사진의 OCR이 끝나면 백엔드가 분석 완료를 처리한다.
    """
    data = await request.body()
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    image, created = await run_in_threadpool(
        service.save_image, db, settings, session_id, robot.device_id, slot_id, captured_at, content_type, data,
        image_id, capture_round, parent_image_id, rescan_request_id)
    if not created:
        response.status_code = status.HTTP_200_OK
    elif settings.ai_ocr_url:
        background.add_task(service.run_ocr, session_factory, image.id, settings)
    return image


@router.get("/scan-sessions/{session_id}/images", response_model=list[ScanImageRead])
def list_images(session_id: str, db: Session = Depends(get_db)):
    """세션의 사진과 사진별 OCR 진행 상태 (칸 → 촬영 시각 순)."""
    get_session(db, session_id)
    return service.list_images(db, session_id)


@router.get("/scan-images/{image_id}", response_model=ScanImageRead)
def get_image(image_id: str, db: Session = Depends(get_db)):
    return service.get_image(db, image_id)


@router.get("/scan-images/{image_id}/analysis", response_model=ScanImageAnalysis)
def get_image_analysis(image_id: str, db: Session = Depends(get_db)):
    """사진 1장의 AI 분석 상태와 결과 (HW 제어 화면·프론트 공용, 약 3초 간격 조회).

    - ocr_status: PENDING 분석 대기 · PROCESSING 분석 중 · DONE 결과 저장 완료 · FAILED 실패(ocr_error_type·ocr_error)
    - result·rescan은 AI 응답 그대로다. 식별 점수·좌표·재촬영 판단을 백엔드가 바꾸지 않는다. DONE 전에는 null.
    - 진행률은 AI가 주지 않아 없다.
    """
    return service.get_analysis(service.get_image(db, image_id))


@router.get("/scan-images/{image_id}/rescan", response_model=ScanImageRescan)
def get_image_rescan(image_id: str, db: Session = Depends(get_db)):
    """AI 재촬영 요청 (rescan 객체 그대로)과 이 사진을 기준으로 이미 올라온 재촬영 사진.

    재촬영 필요 여부는 rescan.required다. rescan_provided가 false면 AI가 보내지 않은 것(미제공)이다.
    재촬영 사진이 올라왔다고 요청이 해결된 것은 아니다 (해결 판단은 AI 몫).
    """
    return service.get_rescan(db, service.get_image(db, image_id))


@router.get(
    "/scan-images/{image_id}/file",
    response_class=FileResponse,
    responses={200: {"content": {"image/jpeg": {}, "image/png": {}}, "description": "사진 파일"}},
)
def get_image_file(image_id: str, db: Session = Depends(get_db), settings: Settings = Depends(get_settings)):
    return FileResponse(image_path(service.get_image(db, image_id), settings.image_root))


@router.post("/scan-images/{image_id}/analysis-result", response_model=ScanImageRead,
             dependencies=[Depends(require_device(DeviceType.AI))])
def submit_analysis_result(image_id: str, body: dict[str, Any] = Body(
        description="AI 분석 응답 그대로: {image_ref, result: {books: [...]}, rescan: {...}}. "
                    "분석 실패는 {image_ref, status: \"FAILED\", error: \"사유\"}"),
        db: Session = Depends(get_db), settings: Settings = Depends(get_settings)):
    """AI가 분석 결과를 직접 보낸다 (AI API 키 필요, 비동기 방식). 본문을 그대로 저장하고 DONE으로 바꾼다.

    - 같은 본문 재전송은 그대로 200. 이미 다른 결과가 저장돼 있으면 409 (이전 결과로 덮어쓰지 않음).
    - status FAILED로 보내면 FAILED(AI_ANALYSIS_FAILED)로 기록한다.
    """
    image = service.get_image(db, image_id)
    try:
        return service.apply_ai_response(db, image, body, settings)
    except service.AiAnalysisFailed as exc:
        return service.record_analysis_failure(db, image, str(exc))


@router.post("/scan-images/{image_id}/ocr-result", response_model=ScanImageRead,
             dependencies=[Depends(require_device(DeviceType.AI))], deprecated=True)
def submit_ocr_result(image_id: str, result: OcrResult, db: Session = Depends(get_db),
                      settings: Settings = Depends(get_settings)):
    """이전 형식(books+fragments·groups)의 결과 수신. 새로 붙이는 AI는 analysis-result를 쓴다."""
    return service.apply_ocr_result(db, service.get_image(db, image_id), result, settings)


@router.post("/scan-images/{image_id}/retry-ocr", response_model=ScanImageRead, status_code=status.HTTP_202_ACCEPTED)
def retry_ocr(image_id: str, background: BackgroundTasks, db: Session = Depends(get_db),
              settings: Settings = Depends(get_settings), session_factory=Depends(get_session_factory),
              _admin: str = Depends(require_admin)):
    """분석에 실패했거나 PROCESSING에 멈춘 사진을 AI에 다시 보낸다 (관리자)."""
    image = service.reset_for_retry(db, service.get_image(db, image_id), settings)
    background.add_task(service.run_ocr, session_factory, image.id, settings)
    return image
