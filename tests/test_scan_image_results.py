"""BE 정식 통신 구조 (2026-12-05): AI 분석 상태·결과 원본 저장, /analysis·/rescan 조회, 부분 재촬영, 실패 구분."""
import copy

import pytest

from app.core.config import get_settings
from app.core.enums import OcrErrorType
from app.db.session import get_session_factory
from app.main import app
from app.services import ai_ocr
from app.services import scan_image as service
from tests.test_scan_images import books, env, finish, upload  # noqa: F401  (env fixture 재사용)

# 요청서 9·10장 형식. book_id_candidate는 서지 ID, book_copy_id는 복본(등록번호) ID (AI 답변 2026-12-05).
# 시집(811.16) 사이에 경제 책(330.9). 흐름 검사 기준 (팀 합의 2026-12-06):
#   1·3번: AI order_check_eligible=true → 순서까지 검사 / 2번: 점수 0.87 + 읽은 분류번호 330.9 → 엉뚱한 책 검사
#   4번: 점수 0.55 → 미확인 (재촬영 대상). 2번은 AI가 복본을 못 골라 청구기호 후보 글자로 백엔드가 찾는다.
def _read(*values):
    return {"classification": [{"value": v, "max_confidence": 0.99, "count": 2} for v in values]}


ANALYSIS = {
    "image_ref": None,   # 테스트마다 사진 ID로 채움
    "result": {
        "detected_book_count": 4, "candidate_book_count": 3, "unidentified_book_count": 1,
        "analysis_seconds": 131.4, "coverage_verified": False, "final_review_done": False,
        "books": [
            {"anchor_id": "A1", "order": 1, "book_id_candidate": 999901, "title_candidate": "책 811.16 김54ㄱ",
             "call_number_candidate": "811.16 김54ㄱ c.2", "identification_score": 0.934,
             "identification_score_percent": 93.4, "score_gap": 0.21, "score_color": "BLUE",
             "identification_status": "SUGGESTED", "holding_confirmed": False, "book_copy_id": "EM9800002",
             "order_check_eligible": True, "extracted_candidates": _read("811.16"),
             "bbox": [100.6, 50.2, 80, 600]},
            {"anchor_id": "A2", "order": 2, "book_id_candidate": None, "title_candidate": None,
             "call_number_candidate": "330.9 박12ㄱ", "identification_score": 0.87,
             "identification_score_percent": 87.0, "score_gap": 0.03, "score_color": "YELLOW",
             "identification_status": "SUGGESTED", "holding_confirmed": False, "book_copy_id": None,
             "order_check_eligible": False, "extracted_candidates": _read("330.9", "120"),
             "bbox": [190, 60, 70, 590]},
            {"anchor_id": "A3", "order": 3, "book_id_candidate": 999902, "title_candidate": "책 811.16 박1ㄱ",
             "call_number_candidate": "811.16 박1ㄱ", "identification_score": 0.95,
             "identification_score_percent": 95.0, "score_gap": 0.1, "score_color": "BLUE",
             "identification_status": "SUGGESTED", "holding_confirmed": False, "book_copy_id": "EM9800006",
             "order_check_eligible": True, "bbox": [270, 40, 90, 610], "ai_extra_field": {"kept": True}},
            {"anchor_id": "A4", "order": 4, "book_id_candidate": 999903, "title_candidate": "책 811.16 김55ㄷ",
             "call_number_candidate": "811.16 김55ㄷ", "identification_score": 0.55,
             "identification_score_percent": 55.0, "score_gap": 0.01, "score_color": "ORANGE",
             "identification_status": "SUGGESTED", "holding_confirmed": False, "book_copy_id": None,
             "order_check_eligible": False, "bbox": [370, 45, 80, 600]},
        ]},
    "rescan": {
        "version": "1.0", "source_image_id": None, "required": True, "request_count": 1, "target_book_count": 1,
        "detected_book_count": 4, "coverage_verified": False, "status": "REQUESTED",
        "requests": [{"request_id": "R1", "priority": 1, "reason": "LOW_IDENTIFICATION_SCORE",
                      "reasons": ["LOW_IDENTIFICATION_SCORE"], "target_anchors": ["A4"], "target_book_count": 1,
                      "bbox": [360, 40, 100, 620], "bbox_format": "xywh",
                      "normalized_bbox": [0.28125, 0.055556, 0.078125, 0.861111], "position": "왼쪽 아래",
                      "lowest_score": 0.55, "instruction": "빨간 영역을 가까이에서 다시 찍어 주세요."}]},
}

def ai_returns(monkeypatch, env, make):
    """AI가 사진마다 make(사진)을 돌려주게 한다. 보낸 사진 ID를 기록한다."""
    def fake(_settings, image, _path):
        env["calls"].append((image.id, image.slot_id, b""))
        return make(image)
    monkeypatch.setattr(ai_ocr, "request_ocr", fake)


def analysis_for(image):
    body = copy.deepcopy(ANALYSIS)
    body["image_ref"] = image.id
    body["rescan"]["source_image_id"] = image.id
    return body


def analysis(client, image_id):
    res = client.get(f"/scan-images/{image_id}/analysis")
    assert res.status_code == 200, res.text
    return res.json()


def rescan(client, image_id):
    res = client.get(f"/scan-images/{image_id}/rescan")
    assert res.status_code == 200, res.text
    return res.json()


def test_analysis_keeps_ai_result_and_rescan_as_is(client, env, monkeypatch):
    ai_returns(monkeypatch, env, analysis_for)
    image = upload(client, env)
    a = analysis(client, image["id"])
    assert (a["image_id"], a["ocr_status"], a["ocr_error_type"], a["book_count"]) == (image["id"], "DONE", None, 4)
    assert (a["capture_round"], a["parent_image_id"], a["rescan_request_id"]) == (1, None, None)
    assert a["image_url"] == f"/scan-images/{image['id']}/file" and (a["image_width"], a["image_height"]) == (1280, 720)
    expected = analysis_for(type("I", (), {"id": image["id"]}))
    assert a["result"] == expected["result"]          # 점수·색상·좌표(소수 포함)·AI 추가 필드까지 그대로
    assert a["rescan"] == expected["rescan"]
    assert a["analysis_started_at"] and a["ocr_completed_at"] and a["analysis_elapsed_seconds"] is not None

    r = rescan(client, image["id"])
    assert (r["rescan_provided"], r["rescan"]["required"], r["rescan_uploads"]) == (True, True, [])
    assert r["rescan"]["requests"][0]["normalized_bbox"] == [0.28125, 0.055556, 0.078125, 0.861111]

    # 청구기호 흐름 검사(프론트)도 같은 결과로: 1·3번은 순서까지, 2번(330.9)은 엉뚱한 책, 4번은 점수 미달로 미확인
    shown = books(client, env)
    assert [b["order"] for b in shown] == [1, 2, 3, 4] and [b["bbox"][0] for b in shown] == [100, 190, 270, 370]
    assert [(b["status"], b["check_scope"]) for b in shown] == [
        ("IN_ORDER", "ORDER"), ("OUT_OF_PLACE", "PLACE"), ("IN_ORDER", "ORDER"), ("UNIDENTIFIED", "NONE")]
    assert shown[3]["unidentified_reason"] == "LOW_IDENTIFICATION_SCORE" and shown[3]["call_number"] is None

    # 분석 화면(anchor_id)과 검수 결과(observation_id) 연결: 흐름 검사·관측·검증 결과 모두 anchor_id를 준다
    assert [b["anchor_id"] for b in shown] == ["A1", "A2", "A3", "A4"]
    obs = client.get("/observations", params={"scan_session_id": env["session_id"], "limit": 10}).json()["items"]
    assert sorted((o["anchor_id"], o["check_scope"], o["check_scope_reason"]) for o in obs) == [
        ("A1", "ORDER", None), ("A2", "PLACE", None), ("A3", "ORDER", None), ("A4", "NONE", "LOW_IDENTIFICATION_SCORE")]
    by_obs = {b["observation_id"]: b["anchor_id"] for b in shown}
    page = client.get("/verifications", params={"scan_session_id": env["session_id"], "limit": 100}).json()["items"]
    linked = [v for v in page if v["observation_id"]]
    assert linked and all(v["anchor_id"] == by_obs[v["observation_id"]] for v in linked)


def _book(order, call, score, *, copy=None, eligible=False, read=None):
    book = {"anchor_id": f"A{order}", "order": order, "call_number_candidate": call, "identification_score": score,
            "book_copy_id": copy, "bbox": [order * 100, 40, 80, 600]}
    if eligible:
        book["order_check_eligible"] = True
    if read is not None:
        book["extracted_candidates"] = _read(*read)
    return book


def test_place_and_order_checks_use_separate_criteria(client, env, monkeypatch):
    """엉뚱한 책은 점수 0.8↑ + 읽은 분류번호 교차 확인, 순서는 AI order_check_eligible 책끼리만 (팀 합의 2026-12-06)."""
    body = {"result": {"books": [
        _book(1, "811.16 박1ㄱ", 0.96, copy="EM9800006", eligible=True),    # 순서 검사 대상인데 맨 앞 → 순서 오류
        _book(2, "811.16 김54ㄱ c.2", 0.93, copy="EM9800002", eligible=True),
        _book(3, "811.16 김542ㄴ", 0.95, copy="EM9800003", eligible=True),
        _book(4, "811.16 김55ㄷ", 0.95, copy="EM9800004", eligible=True),
        _book(5, "811.16 김54ㄱ", 0.85),          # 순서는 어긋나지만 엉뚱한 책 검사만 → IN_PLACE (읽은 분류번호 없음 → 점수만)
        _book(6, "330.9 박12ㄱ", 0.85, read=["811.16"]),                    # 후보 330 ≠ 읽은 811 → 미확인
        _book(7, "823 A12b", 0.5),                                          # 점수 미달 → 미확인
        _book(8, None, None),                                               # AI 후보 없음 → 미확인
    ]}}
    ai_returns(monkeypatch, env, lambda image: {**body, "image_ref": image.id})
    upload(client, env)
    shown = books(client, env)
    assert [(b["status"], b["check_scope"]) for b in shown] == [
        ("OUT_OF_ORDER", "ORDER"), ("IN_ORDER", "ORDER"), ("IN_ORDER", "ORDER"), ("IN_ORDER", "ORDER"),
        ("IN_PLACE", "PLACE"), ("UNIDENTIFIED", "NONE"), ("UNIDENTIFIED", "NONE"), ("UNIDENTIFIED", "NONE")]
    assert shown[0]["neighbors"] == ["811.16 김54ㄱ"]   # 복본 미확정이면 c.N 뗀 청구기호
    assert [b["unidentified_reason"] for b in shown[5:]] == [
        "CLASSIFICATION_MISMATCH", "LOW_IDENTIFICATION_SCORE", "NO_AI_CANDIDATE"]

def bib_of(db, copy_id):
    """AI의 book_id_candidate = 우리 books.id (숫자)."""
    from app.models import BookCopy
    return db.get(BookCopy, copy_id).book_id


def reported(client, env):
    obs = client.get("/observations", params={"scan_session_id": env["session_id"], "limit": 10}).json()["items"]
    return {o["order"]: (o["candidates"][0]["book_copy_id"] if o["candidates"] else None) for o in obs}


def test_book_id_candidate_is_bib_id_not_copy_id(client, env, monkeypatch, db):
    """book_copy_id는 복본으로 바로, book_id_candidate(서지 ID)는 그 서지의 복본이 1권일 때만 그 복본으로."""
    body = copy.deepcopy(ANALYSIS)
    body["result"]["books"][2]["book_id_candidate"] = bib_of(db, "EM9800006")   # 3번: 1권뿐인 서지
    body["result"]["books"][0]["book_id_candidate"] = bib_of(db, "EM9800001")   # 1번: 김54ㄱ은 c.1·c.2 두 권
    body["result"]["books"][0]["book_copy_id"] = None          # 1번: 서지만 → 복본 2권이라 못 고름
    body["result"]["books"][1]["book_id_candidate"] = "EM9800007"   # 2번: 등록번호를 서지 칸에 넣어도 복본으로 안 봄
    body["result"]["books"][2].update(title_candidate=None, call_number_candidate=None,   # 3번: 서지 ID로만 찾게
                                      book_copy_id=None)
    ai_returns(monkeypatch, env, lambda image: {**body, "image_ref": image.id})
    upload(client, env)
    got = reported(client, env)
    assert got[3] == "EM9800006"           # 서지 → 1권뿐인 복본
    assert got[1] in (None, "EM9800002")   # 복본 2권 서지는 못 고름 → 청구기호 글자로 찾은 결과만
    assert got[2] in (None, "EM9800007")   # 등록번호를 서지 칸에 넣어도 복본으로 안 봄 → 청구기호 글자로 찾은 결과만


def test_pending_and_processing_have_no_result(client, env):
    settings = env["settings"].model_copy(update={"ai_ocr_url": ""})     # AI가 결과를 보내 줄 때까지 대기
    app.dependency_overrides[get_settings] = lambda: settings
    image = upload(client, env)
    a = analysis(client, image["id"])
    assert (a["ocr_status"], a["result"], a["rescan"], a["analysis_elapsed_seconds"]) == ("PENDING", None, None, None)
    r = rescan(client, image["id"])
    assert (r["rescan_provided"], r["rescan"]) == (False, None)
    assert client.get("/scan-images/IMG-nope/analysis").status_code == 404


@pytest.mark.parametrize("failure, kind", [
    (ai_ocr.OcrCallError("AI 서버 연결 실패: ConnectTimeout", OcrErrorType.AI_CONNECTION), "AI_CONNECTION"),
    (ai_ocr.OcrCallError("AI 서버 응답 502: bad gateway", OcrErrorType.AI_HTTP_ERROR), "AI_HTTP_ERROR"),
    ({"status": "FAILED", "error": "SAM2 메모리 부족"}, "AI_ANALYSIS_FAILED"),
    ({"something": "else"}, "AI_INVALID_RESPONSE"),
])
def test_failures_are_classified(client, env, monkeypatch, failure, kind):
    def fake(_settings, _image, _path):
        if isinstance(failure, Exception):
            raise failure
        return failure
    monkeypatch.setattr(ai_ocr, "request_ocr", fake)
    image = upload(client, env)
    a = analysis(client, image["id"])
    assert (a["ocr_status"], a["ocr_error_type"], a["result"]) == ("FAILED", kind, None)
    assert a["ocr_error"]
    if kind == "AI_ANALYSIS_FAILED":
        assert "SAM2 메모리 부족" in a["ocr_error"]


BUSY = "AI 서버 응답 503: {\"detail\":\"OCR is busy; retry shortly\"}"


def test_ai_busy_503_is_retried_not_failed(client, env, monkeypatch):
    """AI가 다른 분석 중(503)이면 실패로 두지 않고 잠시 뒤 다시 보낸다 (HW 요청 2026-12-05)."""
    sleeps, calls = [], []
    monkeypatch.setattr(service.time, "sleep", sleeps.append)

    def fake(_settings, image, _path):
        assert service._ai_lock.locked()           # AI 호출은 한 번에 1건씩
        calls.append(image.id)
        if len(calls) < 3:
            raise ai_ocr.OcrCallError(BUSY, OcrErrorType.AI_HTTP_ERROR, busy=True)
        return analysis_for(image)
    monkeypatch.setattr(ai_ocr, "request_ocr", fake)
    image = upload(client, env)
    a = analysis(client, image["id"])
    assert (a["ocr_status"], a["ocr_error_type"], a["book_count"], len(calls), sleeps) == ("DONE", None, 4, 3, [5, 10])


def test_ai_busy_too_long_fails_as_http_error(client, env, monkeypatch):
    monkeypatch.setattr(service.time, "sleep", lambda _s: None)
    env["settings"].ai_ocr_busy_retry_seconds = 20       # 5 + 10 까지만 기다림
    calls = []

    def fake(_settings, image, _path):
        calls.append(image.id)
        raise ai_ocr.OcrCallError(BUSY, OcrErrorType.AI_HTTP_ERROR, busy=True)
    monkeypatch.setattr(ai_ocr, "request_ocr", fake)
    a = analysis(client, upload(client, env)["id"])
    assert (a["ocr_status"], a["ocr_error_type"], len(calls)) == ("FAILED", "AI_HTTP_ERROR", 3)
    assert "계속 바쁨" in a["ocr_error"]


def test_other_http_errors_are_not_retried(client, env, monkeypatch):
    monkeypatch.setattr(service.time, "sleep", lambda _s: pytest.fail("503 busy가 아니면 기다리지 않음"))
    calls = []

    def fake(_settings, image, _path):
        calls.append(image.id)
        raise ai_ocr.OcrCallError("AI 서버 응답 500: boom", OcrErrorType.AI_HTTP_ERROR)
    monkeypatch.setattr(ai_ocr, "request_ocr", fake)
    a = analysis(client, upload(client, env)["id"])
    assert (a["ocr_status"], a["ocr_error_type"], len(calls)) == ("FAILED", "AI_HTTP_ERROR", 1)


def test_call_ocr_marks_503_as_busy(monkeypatch):
    import httpx
    settings = get_settings().model_copy(update={"ai_ocr_url": "http://ai.test/ocr"})
    for code, busy in ((503, True), (500, False)):
        monkeypatch.setattr(httpx, "post", lambda url, code=code, **_: httpx.Response(
            code, json={"detail": "OCR is busy; retry shortly"}, request=httpx.Request("POST", url)))
        with pytest.raises(ai_ocr.OcrCallError) as err:
            ai_ocr.call_ocr(settings, b"x", "a.png", "image/png", "IMG-1")
        assert (err.value.kind, err.value.busy) == (OcrErrorType.AI_HTTP_ERROR, busy)


def test_same_image_is_not_analysed_twice(client, env, monkeypatch, db):
    ai_returns(monkeypatch, env, analysis_for)
    image = upload(client, env)
    settings = env["settings"]
    service.run_ocr(app.dependency_overrides[get_session_factory](), image["id"], settings)   # 이미 DONE
    assert len(env["calls"]) == 1


def test_partial_rescan_upload_is_separate_round(client, env, monkeypatch):
    ai_returns(monkeypatch, env, analysis_for)
    first = upload(client, env)
    second = upload(client, env, minute=1, parent_image_id=first["id"], rescan_request_id="R1")
    assert second["id"] != first["id"]
    assert (second["capture_round"], second["parent_image_id"], second["rescan_request_id"]) == (2, first["id"], "R1")
    assert [c[0] for c in env["calls"]] == [first["id"], second["id"]]        # 재촬영 사진도 AI에 보냄
    assert analysis(client, second["id"])["ocr_status"] == "DONE"
    assert analysis(client, first["id"])["result"]["books"][0]["anchor_id"] == "A1"   # 기준 사진 결과 그대로

    up = rescan(client, first["id"])["rescan_uploads"]
    assert [(u["image_id"], u["rescan_request_id"], u["capture_round"]) for u in up] == [(second["id"], "R1", 2)]
    # 재촬영 결과는 최초 촬영과 합치지 않는다: 흐름 검사에는 최초 사진의 3권만
    order = client.get(f"/scan-sessions/{env['session_id']}/slots/S-01-01/order-check").json()
    assert [img["image_ref"].split("/")[-1].split(".")[0] for img in order["images"]] == [first["id"]]
    listed = client.get(f"/scan-sessions/{env['session_id']}/images").json()
    assert [(i["id"], i["capture_round"]) for i in listed] == [(first["id"], 1), (second["id"], 2)]


def test_rescan_upload_validation(client, env, monkeypatch):
    ai_returns(monkeypatch, env, analysis_for)
    first = upload(client, env)
    upload(client, env, minute=1, expect=422, parent_image_id=first["id"], rescan_request_id="R9")   # 없는 요청
    upload(client, env, minute=1, expect=422, rescan_request_id="R1")                             # 기준 사진 없음
    upload(client, env, minute=1, expect=422, capture_round=2)                                    # 기준 사진 없음
    upload(client, env, slot="S-01-02", minute=1, expect=422, parent_image_id=first["id"])        # 다른 칸
    upload(client, env, minute=1, expect=422, parent_image_id=first["id"], capture_round=1)       # 차수가 같음
    upload(client, env, minute=1, expect=422, parent_image_id="IMG-nope")
    # 같은 image_id로 재전송: 재촬영 정보가 같으면 200, 다르면 409
    again = upload(client, env, minute=2, image_id="IMG-retake-1", parent_image_id=first["id"], rescan_request_id="R1")
    upload(client, env, minute=2, expect=200, image_id="IMG-retake-1", parent_image_id=first["id"], rescan_request_id="R1")
    upload(client, env, minute=2, expect=409, image_id="IMG-retake-1")
    assert again["capture_round"] == 2


def test_session_completes_without_waiting_for_rescan_photos(client, env, monkeypatch):
    ai_returns(monkeypatch, env, analysis_for)
    first = upload(client, env)

    def fail(_settings, _image, _path):
        raise ai_ocr.OcrCallError("AI 서버 연결 실패", OcrErrorType.AI_CONNECTION)
    monkeypatch.setattr(ai_ocr, "request_ocr", fail)
    retake = upload(client, env, minute=1, parent_image_id=first["id"], rescan_request_id="R1")
    assert analysis(client, retake["id"])["ocr_status"] == "FAILED"
    finish(client, env)                                     # 최초 촬영 사진이 모두 DONE → 분석 완료
    page = client.get("/verifications", params={"scan_session_id": env["session_id"], "limit": 100}).json()
    assert page["total"] > 0


def test_ai_pushes_analysis_result(client, env):
    settings = env["settings"].model_copy(update={"ai_ocr_url": ""})
    app.dependency_overrides[get_settings] = lambda: settings
    image = upload(client, env)
    body = analysis_for(type("I", (), {"id": image["id"]}))
    url = f"/scan-images/{image['id']}/analysis-result"
    assert client.post(url, json=body).status_code == 401                             # AI 키 필요
    assert client.post(url, json={**body, "image_ref": "IMG-other"}, headers=env["ai"]).status_code == 422
    res = client.post(url, json=body, headers=env["ai"])
    assert res.status_code == 200 and res.json()["ocr_status"] == "DONE", res.text
    assert analysis(client, image["id"])["rescan"] == body["rescan"]
    assert client.post(url, json=body, headers=env["ai"]).status_code == 200          # 같은 결과 재전송
    changed = copy.deepcopy(body)
    changed["result"]["books"] = changed["result"]["books"][:1]
    assert client.post(url, json=changed, headers=env["ai"]).status_code == 409       # 덮어쓰기 거부

    other = upload(client, env, minute=1)
    res = client.post(f"/scan-images/{other['id']}/analysis-result", headers=env["ai"],
                      json={"image_ref": other["id"], "status": "FAILED", "error": "도서 영역 분할 실패"})
    assert res.status_code == 200, res.text
    a = analysis(client, other["id"])
    assert (a["ocr_status"], a["ocr_error_type"]) == ("FAILED", "AI_ANALYSIS_FAILED")
    assert "도서 영역 분할 실패" in a["ocr_error"]


def test_new_pipeline_fields_requires_review_and_recovered_regions(client, env, monkeypatch):
    """AI 독립 객체 검출·누락 영역 복구 (AI 요청 2026-12-07).

    requires_review=true 또는 place_check_eligible=false면 점수가 높아도 판정 제외, 복구 영역(R001)은 A001과 같은 줄에서
    spatial_order(이미지상 좌우 순서)로 정렬, holding_confirmed=false면 book_copy_id를 확정 복본으로 쓰지 않는다."""
    def item(anchor, spatial, call, score, source="OCR_ANCHOR", **flags):
        return {"anchor_id": anchor, "spatial_order": spatial, "order": 7 - spatial, "source": source,
                "call_number_candidate": call, "identification_score": score, "bbox": [spatial * 100, 40, 80, 600],
                **flags}
    body = {"result": {"coverage_verified": True, "books": [   # 일부러 뒤섞어 보냄, order는 거꾸로
        item("R002", 5, "811.16 박1ㄱ", 0.97, "HYBRID_RECOVERY", place_check_eligible=True, order_check_eligible=False,
             holding_confirmed=False, book_copy_id="EM9800006", requires_review=False,
             verified_call_number="811.16 박1ㄱ"),
        item("R003", 6, "811.16 김55ㄷ", 0.99, "HYBRID_RECOVERY", place_check_eligible=True,
             order_check_eligible=True, verified_classification=None, verified_call_number=None, book_copy_id=None),
        item("A001", 1, "811.16 김54ㄱ c.2", 0.96, place_check_eligible=True, order_check_eligible=True,
             holding_confirmed=True, book_copy_id="EM9800002"),
        item("A002", 3, "330.9 박12ㄱ", 0.95, place_check_eligible=False, order_check_eligible=False),
        item("R001", 2, "330.9 박12ㄱ", 0.99, "HYBRID_RECOVERY", place_check_eligible=True, order_check_eligible=True,
             requires_review=True),
        item("A003", 4, "811.16 김55ㄷ", 0.95, place_check_eligible=True, order_check_eligible=True,
             holding_confirmed=True, book_copy_id="EM9800004"),
    ]}}
    ai_returns(monkeypatch, env, lambda image: {**body, "image_ref": image.id})
    image = upload(client, env)
    shown = books(client, env)
    assert [(b["order"], b["anchor_id"], b["status"], b["check_scope"]) for b in shown] == [
        (1, "A001", "IN_ORDER", "ORDER"), (2, "R001", "UNIDENTIFIED", "NONE"), (3, "A002", "UNIDENTIFIED", "NONE"),
        (4, "A003", "IN_ORDER", "ORDER"), (5, "R002", "IN_PLACE", "PLACE"), (6, "R003", "UNIDENTIFIED", "NONE")]
    assert shown[5]["unidentified_reason"] == "NO_VERIFIED_VALUE"   # 검증 값이 모두 null → 후보값으로 대체하지 않음
    assert (shown[4]["call_number"], shown[4]["book_copy_id"]) == ("811.16 박1ㄱ", None)   # 복본 미확정 → 검증 청구기호만
    assert [b["unidentified_reason"] for b in shown[1:3]] == ["REQUIRES_REVIEW", "AI_NOT_ELIGIBLE"]


    found = {d["anchor_id"]: d for d in client.get(f"/scan-images/{image['id']}/detected-books").json()}
    assert set(found) == {"A001", "A002", "A003", "R001", "R002", "R003"}
    assert (found["R001"]["source"], found["R001"]["requires_review"], found["R001"]["spatial_order"]) == (
        "HYBRID_RECOVERY", True, 2)
    assert (found["A001"]["source"], found["A001"]["requires_review"]) == ("OCR_ANCHOR", None)
    assert analysis(client, image["id"])["coverage_verified"] is True


@pytest.mark.parametrize("flags, scope, reason", [
    ({"requires_review": True, "order_check_eligible": True, "place_check_eligible": True}, "NONE", "REQUIRES_REVIEW"),
    ({"order_check_eligible": True, "place_check_eligible": False}, "NONE", "AI_NOT_ELIGIBLE"),
    ({"order_check_eligible": True, "place_check_eligible": True}, "ORDER", None),
    ({"order_check_eligible": False, "place_check_eligible": True}, "PLACE", None),
    ({"order_check_eligible": True, "place_check_eligible": None}, "NONE", "AI_NOT_ELIGIBLE"),   # 새 형식: true만 검사
    ({"order_check_eligible": True, "place_check_eligible": True, "verified_call_number": None},
     "PLACE", None),                                                      # 분류기호만 검증 → 엉뚱한 책 검사만
    ({"place_check_eligible": True, "verified_call_number": None, "verified_classification": None},
     "NONE", "NO_VERIFIED_VALUE"),                                        # 후보값(call)으로 대체하지 않음
    ({"order_check_eligible": False}, "PLACE", None),                     # 이전 형식: 점수 0.9 ≥ 0.8
    ({"requires_review": False, "identification_score": 0.5}, "NONE", "LOW_IDENTIFICATION_SCORE"),
])
def test_scope_rules(flags, scope, reason):
    from app.services.check_scope import scope_of
    item = {"identification_score": 0.9, "verified_call_number": "811.16 김54ㄱ", "verified_classification": "811.16"}
    got = scope_of({**item, **flags}, "811.16 김54ㄱ", get_settings())
    assert (got[0], got[1]) == (scope, reason)
