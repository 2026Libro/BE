"""AI 고도화 대응 (2026-12-07): 검출 객체·후보·근거, 버전·처리 시간, 재촬영 요청 상태, 통합 결과·통합 도서."""
import copy

import pytest

from app.services import ai_ocr
from app.services import scan_image as service
from tests.test_scan_image_results import ANALYSIS, _book, ai_returns, analysis_for, books
from tests.test_scan_images import ADMIN_HEADERS, env, upload  # noqa: F401  (env fixture 재사용)

MERGE_URL = "http://ai.test/ocr/merge"


def first_body(image):
    """최초 촬영 결과: ANALYSIS + 버전·처리 시간 + 후보 Top-N(근거 포함)."""
    body = analysis_for(image)
    body["pipeline_version"] = "p-1"
    body["result"]["identification_version"] = "multi-candidate-retrieval-v1"
    body["result"]["timings"] = {"ocr_seconds": 65.4, "total_seconds": 70.7}
    body["result"]["books"][3]["top10"] = [
        {"book_id": 11, "registration_candidate": "EM9800004", "call_number": "811.16 김55ㄷ", "title": "책",
         "score": 0.55, "features": {"title": 0.7, "author": None, "copy": 0}},
        {"book_id": 12, "registration_candidate": "EM9800005", "call_number": "823 A12b", "score": 0.41}]
    return body


def rescan_body(image):
    """재촬영 사진 결과: 4번 책 영역을 다시 찍은 것."""
    return {"image_ref": image.id, "result": {"books": [
        {"anchor_id": "B1", "order": 1, "call_number_candidate": "811.16 김55ㄷ", "identification_score": 0.97,
         "book_copy_id": "EM9800004", "order_check_eligible": True, "bbox": [10, 10, 80, 600]}]}}


def answer(make_first=first_body, make_rescan=rescan_body):
    def make(image):
        return make_rescan(image) if image.parent_image_id else make_first(image)
    return make


def requests_of(client, env, **params):
    res = client.get(f"/scan-sessions/{env['session_id']}/rescan-requests", params=params)
    assert res.status_code == 200, res.text
    return res.json()


def rescan_upload(client, env, parent, request_id="R1", minute=5, expect=202, **params):
    return upload(client, env, minute=minute, expect=expect, parent_image_id=parent, rescan_request_id=request_id,
                  **params)


def merge_body(env, first_id, rescan_id, **extra):
    return {"scan_session_id": env["session_id"], "slot_id": "S-01-01", "merge_version": "m-1",
            "timings": {"merge_seconds": 1.5},
            "tracks": [
                {"book_track_id": "T1", "order": 1, "anchors": [{"image_id": first_id, "anchor_id": "A1"}],
                 "book_copy_id": "EM9800002", "place_check_eligible": True, "order_check_eligible": True, "identification_score": 0.93},
                {"book_track_id": "T2", "order": 2, "anchors": [{"image_id": first_id, "anchor_id": "A2"}],
                 "verified_call_number": "330.9 박12ㄱ", "place_check_eligible": True, "order_check_eligible": False,
                 "identification_score": 0.88},
                {"book_track_id": "T3", "order": 3, "anchors": [{"image_id": first_id, "anchor_id": "A3"}],
                 "book_copy_id": "EM9800006", "place_check_eligible": True, "order_check_eligible": True, "identification_score": 0.95},
                {"book_track_id": "T4", "order": 4, "anchors": [{"image_id": first_id, "anchor_id": "A4"},
                                                                {"image_id": rescan_id, "anchor_id": "B1"}],
                 "book_copy_id": "EM9800004", "place_check_eligible": True, "order_check_eligible": True, "identification_score": 0.97,
                 "candidates": [{"book_id": 11, "book_copy_id": "EM9800004", "score": 0.97,
                                 "evidence": {"title": 0.9, "publisher": None, "volume": 0}}]},
            ],
            "request_results": [{"source_image_id": first_id, "request_id": "R1", "status": "RESOLVED"}],
            **extra}


def test_detected_books_candidates_versions_are_stored(client, env, monkeypatch):
    ai_returns(monkeypatch, env, answer())
    image = upload(client, env)
    detected = client.get(f"/scan-images/{image['id']}/detected-books").json()
    assert [d["anchor_id"] for d in detected] == ["A1", "A2", "A3", "A4"]
    assert all(d["observation_id"] for d in detected)                  # 최초 촬영: 검수 관측과 연결
    a1, a4 = detected[0], detected[3]
    assert (a1["order_check_eligible"], a1["book_copy_id"], a1["ocr_observed"]["classification"][0]["value"]) == (
        True, "EM9800002", "811.16")
    assert [(c["rank"], c["book_copy_id"], c["score"]) for c in a4["candidates"]] == [
        (1, "EM9800004", 0.55), (2, "EM9800005", 0.41)]
    assert a4["candidates"][0]["evidence"] == {"title": 0.7, "author": None, "copy": 0}   # null·0 구분 그대로
    a = client.get(f"/scan-images/{image['id']}/analysis").json()
    assert a["ai_versions"] == {"identification_version": "multi-candidate-retrieval-v1", "pipeline_version": "p-1"}
    assert a["ai_timings"] == {"ocr_seconds": 65.4, "total_seconds": 70.7}


def test_rescan_request_lifecycle(client, env, monkeypatch):
    ai_returns(monkeypatch, env, answer())
    first = upload(client, env)
    [req] = requests_of(client, env)
    assert (req["request_id"], req["source_image_id"], req["status"], req["target_round"]) == (
        "R1", first["id"], "REQUESTED", 2)
    assert req["raw"]["target_anchors"] == ["A4"]

    # 로봇에 전달 (로봇 키) → 재촬영 업로드 → 분석
    res = client.post(f"/rescan-requests/{req['id']}/status", json={"status": "DISPATCHED"}, headers=env["robot"])
    assert res.status_code == 200 and res.json()["status"] == "DISPATCHED"
    assert client.post(f"/rescan-requests/{req['id']}/status", json={"status": "DISPATCHED"},
                       headers=env["other_robot"]).status_code == 403
    assert client.post(f"/rescan-requests/{req['id']}/status", json={"status": "RESOLVED"},
                       headers=env["robot"]).status_code == 422                 # AI 판정 상태는 직접 못 바꿈
    shot = rescan_upload(client, env, first["id"])
    assert shot["capture_round"] == 2
    done = client.get(f"/rescan-requests/{req['id']}").json()
    assert done["status"] == "ANALYZED"   # 통합 주소가 없으면 여기서 멈춤
    assert [e["to_status"] for e in done["events"]] == ["REQUESTED", "DISPATCHED", "CAPTURED", "ANALYZING", "ANALYZED"]

    # 재촬영 사진도 검출 객체로 저장 (관측·검증은 만들지 않음)
    detected = client.get(f"/scan-images/{shot['id']}/detected-books").json()
    assert [(d["anchor_id"], d["capture_round"], d["observation_id"]) for d in detected] == [("B1", 2, None)]
    assert client.get(f"/scan-images/{first['id']}/rescan").json()["request_states"][0]["status"] == "ANALYZED"


def test_rescan_rounds_are_limited_and_finished_requests_closed(client, env, monkeypatch):
    def again(image):   # 재촬영 사진 결과에도 재촬영 요청이 옴
        body = rescan_body(image)
        body["rescan"] = {"source_image_id": image.id, "requests": [{"request_id": "R9", "target_anchors": ["B1"]}]}
        return body
    ai_returns(monkeypatch, env, answer(make_rescan=again))
    first = upload(client, env)
    r2 = rescan_upload(client, env, first["id"])
    r3 = rescan_upload(client, env, r2["id"], "R9", minute=6)          # 2회차 결과의 요청 → 3회차 (최대)
    assert r3["capture_round"] == 3
    assert len(requests_of(client, env)) == 3          # R1(최초) · R9(2회차 기준) · R9(3회차 기준)
    from_r3 = [r for r in requests_of(client, env) if r["source_image_id"] == r3["id"]]
    assert [(r["status"], r["target_round"]) for r in from_r3] == [("UNRESOLVED", 4)]   # 최대 추가 촬영 2회 초과 → 미해결
    assert "최대 추가 촬영" in from_r3[0]["status_reason"]
    res = rescan_upload(client, env, r3["id"], "R9", minute=7, expect=422)
    assert "최대 2회" in res["error"]["message"]

    req = next(r for r in requests_of(client, env) if r["source_image_id"] == first["id"])
    client.post(f"/rescan-requests/{req['id']}/status", json={"status": "SKIPPED"}, headers=ADMIN_HEADERS)
    res = rescan_upload(client, env, first["id"], minute=8, expect=409, capture_round=2)
    assert "이미 끝난" in res["error"]["message"]


def test_be_calls_merge_after_rescan_and_order_check_uses_tracks(client, env, monkeypatch):
    env["settings"].ai_merge_url = MERGE_URL
    sent = []

    def fake_merge(settings, payload):
        sent.append(payload)
        first_id = next(i["image_id"] for i in payload["images"] if i["capture_round"] == 1)
        rescan_id = next(i["image_id"] for i in payload["images"] if i["capture_round"] == 2)
        return merge_body(env, first_id, rescan_id)
    monkeypatch.setattr(ai_ocr, "call_merge", fake_merge)
    ai_returns(monkeypatch, env, answer())
    first = upload(client, env)
    shot = rescan_upload(client, env, first["id"])

    assert len(sent) == 1 and [i["image_id"] for i in sent[0]["images"]] == [first["id"], shot["id"]]
    assert sent[0]["images"][0]["analysis"]["result"]["books"][0]["anchor_id"] == "A1"   # 개별 분석 원본을 보냄
    assert sent[0]["images"][0]["rescan_request"] is None                 # 최초 촬영
    req_info = sent[0]["images"][1]["rescan_request"]                    # 재촬영: 원본 요청 영역·좌표 그대로
    assert (req_info["request_id"], req_info["source_image_id"], req_info["target_round"]) == ("R1", first["id"], 2)
    assert req_info["bbox"] == [360, 40, 100, 620] and req_info["normalized_bbox"][0] == 0.28125
    assert req_info["target_anchors"] == ["A4"] and sent[0]["previous_result"] is None
    [merge] = client.get(f"/scan-sessions/{env['session_id']}/slots/S-01-01/merge-results").json()
    assert (merge["status"], merge["trigger"], merge["is_current"], merge["seq"]) == ("DONE", "BE_CALL", True, 1)
    assert (merge["versions"], merge["timings"]) == ({"merge_version": "m-1"}, {"merge_seconds": 1.5})
    detail = client.get(f"/merge-results/{merge['id']}").json()
    assert [t["book_track_id"] for t in detail["tracks"]] == ["T1", "T2", "T3", "T4"]
    assert detail["tracks"][3]["anchors"][1] == {"image_id": shot["id"], "anchor_id": "B1"}
    assert detail["tracks"][3]["candidates"][0]["evidence"] == {"title": 0.9, "publisher": None, "volume": 0}
    [req] = requests_of(client, env)
    assert req["status"] == "RESOLVED" and [e["to_status"] for e in req["events"]][-2:] == ["MERGING", "RESOLVED"]

    # 흐름 검사: 통합 도서 기준 (재촬영으로 4번 책도 식별됨), 엉뚱한 책은 흐름 기준 '의심'
    check = client.get(f"/scan-sessions/{env['session_id']}/slots/S-01-01/order-check").json()
    [group] = check["images"]
    assert (group["image_ref"], group["merge_result_id"], group["image_url"]) == (
        f"MERGE:{merge['id']}", merge["id"], None)
    shown = group["books"]
    assert [(b["track_id"], b["check_scope"]) for b in shown] == [
        ("T1", "ORDER"), ("T2", "PLACE"), ("T3", "ORDER"), ("T4", "ORDER")]
    assert [b["status"] for b in shown[:2]] == ["IN_ORDER", "OUT_OF_PLACE"]
    # 재촬영으로 4번 책(김55ㄷ)이 식별되자 박1ㄱ과의 순서 오류가 드러남 (둘 중 하나가 순서 오류)
    assert sorted(b["status"] for b in shown[2:]) == ["IN_ORDER", "OUT_OF_ORDER"]
    assert shown[1]["place_basis"] == "FLOW" and shown[1]["call_number"] == "330.9 박12ㄱ"
    assert all(b["observation_id"] for b in shown)          # 최초 촬영 관측과 anchor로 연결


def test_manual_merge_history_and_failure(client, env, monkeypatch):
    env["settings"].ai_merge_url = MERGE_URL
    calls = []

    def fake_merge(settings, payload):
        calls.append(payload["previous_merge_id"])
        if len(calls) == 2:
            raise ai_ocr.OcrCallError("AI 통합 서버 연결 실패", ai_ocr.OcrErrorType.AI_CONNECTION)
        first_id = payload["images"][0]["image_id"]
        return merge_body(env, first_id, first_id, request_results=[])
    monkeypatch.setattr(ai_ocr, "call_merge", fake_merge)
    ai_returns(monkeypatch, env, answer())
    first = upload(client, env)
    url = f"/scan-sessions/{env['session_id']}/slots/S-01-01/merge"
    assert client.post(url).status_code == 401
    one = client.post(url, headers=ADMIN_HEADERS)
    assert one.status_code == 202
    two = client.post(url, headers=ADMIN_HEADERS).json()       # AI 연결 실패
    history = client.get(f"/scan-sessions/{env['session_id']}/slots/S-01-01/merge-results").json()
    assert [(m["seq"], m["status"], m["is_current"], m["error_type"]) for m in history] == [
        (2, "FAILED", False, "AI_CONNECTION"), (1, "DONE", True, None)]          # 실패해도 이전 결과 유지
    assert calls == [None, one.json()["id"]] and two["id"] != one.json()["id"]

    env["settings"].ai_merge_url = ""
    assert client.post(url, headers=ADMIN_HEADERS).status_code == 409             # 통합 주소 없음


def test_ai_pushes_merge_result(client, env, monkeypatch):
    ai_returns(monkeypatch, env, answer())
    first = upload(client, env)
    url = f"/scan-sessions/{env['session_id']}/slots/S-01-01/merge-result"
    body = merge_body(env, first["id"], first["id"])
    assert client.post(url, json=body).status_code == 401
    bad = client.post(url, json={**body, "source_image_ids": ["IMG-nope"]}, headers=env["ai"])
    assert bad.status_code == 422
    assert client.post(url, json={"result": {}}, headers=env["ai"]).status_code == 422      # tracks 없음
    failed = client.post(url, json={"status": "FAILED", "error": "통합 실패"}, headers=env["ai"]).json()
    assert (failed["status"], failed["error_type"], failed["is_current"]) == ("FAILED", "AI_ANALYSIS_FAILED", False)
    ok = client.post(url, json={**body, "rescan": {"requests": [
        {"request_id": "M1", "source_image_id": first["id"], "target_anchors": ["A2"]}]}}, headers=env["ai"])
    assert ok.status_code == 200 and (ok.json()["trigger"], ok.json()["is_current"]) == ("AI_PUSH", True)
    states = {r["request_id"]: r for r in requests_of(client, env)}
    assert states["M1"]["merge_result_id"] == ok.json()["id"] and states["M1"]["status"] == "REQUESTED"
    assert states["R1"]["status"] == "RESOLVED"        # AI가 통합하며 바로 해결 판정


def test_ai_eligibility_fields_override_backend_scope(client, env, monkeypatch):
    body = {"result": {"books": [
        {**_book(1, "811.16 김54ㄱ c.2", 0.95, copy="EM9800002"), "place_check_eligible": True},
        {**_book(2, "330.9 박12ㄱ", 0.99), "place_check_eligible": False},                  # AI: 검사 불가
        {**_book(3, "999 아무거나", 0.5), "place_check_eligible": True, "verified_call_number": "811.16 박1ㄱ"},
        _book(4, "811.16 김55ㄷ", 0.95, copy="EM9800004", eligible=True),
    ]}}
    ai_returns(monkeypatch, env, lambda image: {**body, "image_ref": image.id})
    upload(client, env)
    shown = books(client, env)
    assert [(b["check_scope"], b["status"], b["unidentified_reason"]) for b in shown] == [
        ("PLACE", "IN_PLACE", None), ("NONE", "UNIDENTIFIED", "AI_NOT_ELIGIBLE"), ("PLACE", "IN_PLACE", None),
        ("ORDER", "IN_ORDER", None)]
    assert shown[2]["call_number"] == "811.16 박1ㄱ"      # 검증된 청구기호로 찾음


def test_same_call_number_copies_are_not_merged_as_duplicates(client, env, monkeypatch):
    """겹쳐 찍은 두 사진에 같은 청구기호 책이 있어도, 같은 복본으로 확정되지 않았으면 다른 책으로 센다."""
    shots = iter([
        [_book(1, "811.16 김54ㄱ", 0.95, eligible=True), _book(2, "811.16 김542ㄴ", 0.95, eligible=True)],
        [_book(1, "811.16 김542ㄴ", 0.95, eligible=True), _book(2, "811.16 김55ㄷ", 0.95, eligible=True)],
    ])
    ai_returns(monkeypatch, env, lambda image: {"image_ref": image.id, "result": {"books": next(shots)}})
    upload(client, env, minute=0)
    upload(client, env, minute=1)
    statuses = [b["status"] for img in client.get(
        f"/scan-sessions/{env['session_id']}/slots/S-01-01/order-check").json()["images"] for b in img["books"]]
    assert "DUPLICATE" not in statuses and len(statuses) == 4


def test_merge_retry_after_network_error_keeps_merge_id(client, env, monkeypatch):
    """통신 오류로 실패한 통합을 같은 사진들로 다시 요청하면 같은 merge_id (AI 요청 2026-12-07)."""
    env["settings"].ai_merge_url = MERGE_URL
    sent, fail = [], [True]

    def fake_merge(settings, payload):
        sent.append(payload)
        if fail[0]:
            raise ai_ocr.OcrCallError("AI 서버 연결 실패: ConnectTimeout", service.OcrErrorType.AI_CONNECTION)
        first_id = next(i["image_id"] for i in payload["images"] if i["capture_round"] == 1)
        rescan_id = next(i["image_id"] for i in payload["images"] if i["capture_round"] == 2)
        return merge_body(env, first_id, rescan_id)
    monkeypatch.setattr(ai_ocr, "call_merge", fake_merge)
    ai_returns(monkeypatch, env, answer())
    first = upload(client, env)
    rescan_upload(client, env, first["id"])
    [failed] = client.get(f"/scan-sessions/{env['session_id']}/slots/S-01-01/merge-results").json()
    assert (failed["status"], failed["error_type"]) == ("FAILED", "AI_CONNECTION")
    assert requests_of(client, env)[0]["status"] == "ANALYZED"         # 통합 실패 → 다시 통합 대기

    fail[0] = False
    res = client.post(f"/scan-sessions/{env['session_id']}/slots/S-01-01/merge", headers=ADMIN_HEADERS)
    assert res.status_code == 202 and res.json()["id"] == failed["id"]
    [merge] = client.get(f"/scan-sessions/{env['session_id']}/slots/S-01-01/merge-results").json()
    assert (merge["id"], merge["status"], merge["seq"], merge["is_current"]) == (failed["id"], "DONE", 1, True)
    assert [p["merge_id"] for p in sent] == [failed["id"], failed["id"]]

    # 성공한 뒤 다시 요청하면 새 merge_id, previous_result = 현재 통합 결과 응답 원본 전체
    res = client.post(f"/scan-sessions/{env['session_id']}/slots/S-01-01/merge", headers=ADMIN_HEADERS)
    assert res.status_code == 202 and res.json()["id"] != failed["id"]
    assert sent[-1]["previous_merge_id"] == failed["id"]
    assert sent[-1]["previous_result"]["tracks"][0]["book_track_id"] == "T1"
