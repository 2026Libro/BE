"""청구기호 정렬 규칙, 관측의 bbox·순번, 같은 칸 안 순서 검사."""
import pytest

from app.core.call_number import out_of_order, sort_key
from app.core.enums import DeviceType
from app.models import Robot
from app.services.device import issue_api_key
from tests.conftest import ADMIN_HEADERS

# ---------- 1. 청구기호 정렬 ----------

ORDERED = [
    "005.1 K12a",
    "005.133 김54ㄱ",
    "005.2 가12ㄴ",            # 소수: 005.133 < 005.2
    "811.16 김54ㄱ",
    "811.16 김54ㄱ c.2",       # 복본 기호는 맨 마지막
    "811.16 김542ㄴ",          # 저자번호는 소수처럼: 54 < 542 < 55
    "811.16 김55ㄷ",
    "811.16 박1ㄱ",
    "823.914 T455r이 v.1",
    "823.914 T455r이 v.1 c.2",
    "823.914 T455r이 v.2",
    "823.914 T455r이 v.10",    # 권차는 크기 순: 2 < 10
    "823.914 T455s김",
]


def test_sort_order():
    assert sorted(ORDERED[::-1], key=sort_key) == ORDERED


def test_messy_copy_and_volume_marks_read_the_same():
    assert sort_key("811.16 김54ㄱ C.2") == sort_key("811.16 김54ㄱ c,2") == sort_key("811.16 김54ㄱ c.2")
    assert sort_key("823.914 T455r이 v,1") == sort_key("823.914 T455r이 v.1")


@pytest.mark.parametrize("shelf, wrong", [
    (ORDERED[:6], set()),
    (["811.16 김54ㄱ", "811.16 김542ㄴ", "823 A12b", "811.16 김55ㄷ", "811.16 박1ㄱ"], {2}),   # 한 권만 튐
    (["811.16 박1ㄱ", "811.16 김54ㄱ", "811.16 김542ㄴ", "811.16 김55ㄷ"], {0}),               # 맨 앞 책
    (["005.1 K12a", "005.1 K12a"], set()),                                                   # 같은 청구기호
    ([], set()),
])
def test_out_of_order(shelf, wrong):
    assert out_of_order(shelf) == wrong


# ---------- 2. 관측 bbox·순번 ----------

CALLS = {"EM9800001": "811.16 김54ㄱ", "EM9800002": "811.16 김54ㄱ c.2", "EM9800003": "811.16 김542ㄴ",
         "EM9800004": "811.16 김55ㄷ", "EM9800005": "823 A12b", "EM9800006": "811.16 박1ㄱ",
         "EM9800007": "330.9 박12ㄱ"}


@pytest.fixture
def shelf_env(client, db):
    db.add(Robot(id="R980"))
    db.commit()
    client.post("/shelves", json={"id": "S-01", "slot_count": 2}, headers=ADMIN_HEADERS)
    book_ids = {}
    for copy_id, call in CALLS.items():
        base = call.removesuffix(" c.2")
        if base not in book_ids:
            book_ids[base] = client.post("/books", json={"title": f"책 {base}", "call_number": base},
                                         headers=ADMIN_HEADERS).json()["id"]
        res = client.post(f"/books/{book_ids[base]}/copies", headers=ADMIN_HEADERS,
                          json={"id": copy_id, "slot_id": "S-01-01", "call_number": call, "room": "고양캠퍼스 대출실"})
        assert res.status_code == 201, res.text
    session_id = client.post("/scan-sessions", json={"robot_id": "R980", "shelf_id": "S-01"},
                             headers=ADMIN_HEADERS).json()["id"]
    return {"session_id": session_id, "ai": {"X-API-Key": issue_api_key(db, DeviceType.AI, "ai-order")},
            "robot": {"X-API-Key": issue_api_key(db, DeviceType.ROBOT, "R980")}}


_n = iter(range(1, 10_000))


def observe(client, env, order, copy_id=None, candidates=(), image="img/s01-01.jpg", bbox="auto", slot="S-01-01",
            reobservation_of=None, expect=201, **extra):
    data = {
        "observation_id": f"OBS-ORD-{next(_n):04d}", "scan_session_id": env["session_id"], "robot_id": "R980",
        "shelf_id": "S-01", "slot_id": slot, "detected_text": "x", "book_copy_id": copy_id,
        "confidence": {"detection": 0.95, "ocr": 0.9, "identification": 0.9},
        "candidates": [{"book_copy_id": c, "score": s} for c, s in candidates],
        "reobservation_of": reobservation_of, "image_ref": image, "order": order,
        "bbox": [(order or 1) * 100, 0, 80, 600] if bbox == "auto" else bbox, "image_width": 1920, "image_height": 1080,
        "captured_at": "2026-11-16T10:00:00+09:00", **extra,
    }
    res = client.post("/observations", headers=env["ai"], json=data)
    assert res.status_code == expect, res.text
    return res.json()


def test_bbox_and_order_saved(client, shelf_env):
    obs = observe(client, shelf_env, 1, "EM9800001")
    assert (obs["order"], obs["bbox"], obs["image_width"], obs["image_height"]) == (1, [100, 0, 80, 600], 1920, 1080)


@pytest.mark.parametrize("order, extra", [
    (1, {"bbox": [0, 0, 80]}),                  # 4개가 아님
    (1, {"bbox": [0, 0, 0, 100]}),              # 폭 0
    (1, {"bbox": [1900, 0, 80, 100]}),          # 이미지 밖
    (0, {}),                                    # 순번은 1부터
    (1, {"image": None}),                       # 위치만 있고 이미지 ID 없음
])
def test_bad_position_rejected(client, shelf_env, order, extra):
    observe(client, shelf_env, order, "EM9800001", expect=422, **extra)


def test_old_payload_without_position_still_works(client, shelf_env):
    obs = observe(client, shelf_env, None, "EM9800001", image=None, bbox=None)
    assert obs["order"] is None


# ---------- 3. 서가 청구기호 흐름 검사 ----------

def order_check(client, env, slot="S-01-01"):
    res = client.get(f"/scan-sessions/{env['session_id']}/slots/{slot}/order-check")
    assert res.status_code == 200, res.text
    return res.json()


def shelf_check(client, env):
    res = client.get(f"/scan-sessions/{env['session_id']}/order-check")
    assert res.status_code == 200, res.text
    return res.json()


def statuses(books):
    return [(b["book_copy_id"], b["status"]) for b in books]


def test_out_of_place_vs_out_of_order(client, shelf_env):
    #  김54 → 김55 → 김542(같은 811 안에서 순서만 틀림) → 330.9(경제 책: 엉뚱한 책) → 박1
    for order, copy_id in enumerate(["EM9800001", "EM9800004", "EM9800003", "EM9800007", "EM9800006"], start=1):
        observe(client, shelf_env, order, copy_id)
    result = order_check(client, shelf_env)
    assert (result["out_of_order_count"], result["out_of_place_count"]) == (1, 1)
    [image] = result["images"]
    assert image["image_ref"] == "img/s01-01.jpg" and image["image_width"] == 1920
    assert statuses(image["books"]) == [("EM9800001", "IN_ORDER"), ("EM9800004", "IN_ORDER"),
                                        ("EM9800003", "OUT_OF_ORDER"), ("EM9800007", "OUT_OF_PLACE"),
                                        ("EM9800006", "IN_ORDER")]
    assert image["books"][3]["neighbors"] == ["811.16 김55ㄷ", "811.16 박1ㄱ"]   # 판단 근거


def test_flow_continues_across_slots(client, shelf_env):
    observe(client, shelf_env, 1, "EM9800001", image="img/1.jpg")
    observe(client, shelf_env, 2, "EM9800004", image="img/1.jpg")
    observe(client, shelf_env, 1, "EM9800007", image="img/2.jpg", slot="S-01-02")   # 다음 칸 맨 앞에 경제 책
    observe(client, shelf_env, 2, "EM9800006", image="img/2.jpg", slot="S-01-02")

    shelf = shelf_check(client, shelf_env)
    assert (shelf["shelf_id"], shelf["out_of_place_count"]) == ("S-01", 1)
    assert [s["slot_id"] for s in shelf["slots"]] == ["S-01-01", "S-01-02"]
    assert statuses(order_check(client, shelf_env, "S-01-02")["images"][0]["books"]) == [
        ("EM9800007", "OUT_OF_PLACE"), ("EM9800006", "IN_ORDER")]           # 사진 한 장만 보면 못 찾는 경우


def test_candidates_of_same_book_use_base_call_number(client, shelf_env):
    observe(client, shelf_env, 1, candidates=[("EM9800001", 0.7), ("EM9800002", 0.7)])   # 복본 구분 불가
    observe(client, shelf_env, 2, "EM9800004")
    observe(client, shelf_env, 3, candidates=[("EM9800001", 0.6), ("EM9800005", 0.6)])   # 서로 다른 책
    books = order_check(client, shelf_env)["images"][0]["books"]
    assert (books[0]["book_copy_id"], books[0]["call_number"], books[0]["status"]) == (None, "811.16 김54ㄱ", "IN_ORDER")
    assert books[2]["status"] == "UNIDENTIFIED"


def test_reobservation_replaces_old_result(client, shelf_env):
    observe(client, shelf_env, 1, "EM9800001")
    wrong = observe(client, shelf_env, 2, "EM9800007")
    observe(client, shelf_env, 3, "EM9800006")
    assert order_check(client, shelf_env)["out_of_place_count"] == 1

    observe(client, shelf_env, 2, "EM9800003", reobservation_of=wrong["id"])   # 다시 보니 김542
    books = order_check(client, shelf_env)["images"][0]["books"]
    assert statuses(books) == [("EM9800001", "IN_ORDER"), ("EM9800003", "IN_ORDER"), ("EM9800006", "IN_ORDER")]


def test_analysis_complete_records_and_alerts_out_of_place(client, shelf_env):
    observe(client, shelf_env, 1, "EM9800001")
    observe(client, shelf_env, 2, "EM9800007")
    observe(client, shelf_env, 3, "EM9800006")
    client.post(f"/scan-sessions/{shelf_env['session_id']}/finish", json={"status": "COMPLETED"},
                headers=shelf_env["robot"])
    res = client.post(f"/scan-sessions/{shelf_env['session_id']}/analysis-complete", headers=shelf_env["ai"])
    assert res.status_code == 200, res.text
    assert res.json()["out_of_place_count"] == 1

    page = client.get("/verifications", params={"scan_session_id": shelf_env["session_id"],
                                                "observation_status": "OBSERVED", "limit": 100}).json()
    rows = {v["book_copy_id"]: v for v in page["items"]}
    wrong = rows["EM9800007"]
    assert (wrong["sequence_status"], wrong["badge"], wrong["workflow_status"]) ==         ("OUT_OF_PLACE", "OUT_OF_PLACE", "REVIEW_REQUIRED")
    assert "청구기호 흐름 이탈" in wrong["note"]
    assert (rows["EM9800001"]["sequence_status"], rows["EM9800001"]["badge"]) == ("IN_ORDER", "NORMAL")

    alerts = client.get("/alerts", params={"alert_type": "OUT_OF_PLACE"}, headers=ADMIN_HEADERS).json()
    assert [a["book_copy_id"] for a in alerts["items"]] == ["EM9800007"]


def test_order_check_empty_slot_and_errors(client, shelf_env):
    assert order_check(client, shelf_env, "S-01-02") == {
        "scan_session_id": shelf_env["session_id"], "slot_id": "S-01-02", "out_of_order_count": 0,
        "out_of_place_count": 0, "images": []}
    assert shelf_check(client, shelf_env)["slots"] == []
    assert client.get(f"/scan-sessions/{shelf_env['session_id']}/slots/S-01/order-check").status_code == 422
    assert client.get("/scan-sessions/SCAN-none/slots/S-01-01/order-check").status_code == 404
    assert client.get("/scan-sessions/SCAN-none/order-check").status_code == 404


@pytest.mark.parametrize("verdict, sequence, expected", [
    ("NORMAL", "OUT_OF_PLACE", "OUT_OF_PLACE"),              # 등록 칸은 맞아도 흐름상 엉뚱한 책
    ("MISPLACED_SUSPECTED", "OUT_OF_PLACE", "MISPLACED_SUSPECTED"),
    ("NORMAL", "OUT_OF_ORDER", "OUT_OF_ORDER"),
    ("UNDETERMINED", "IN_ORDER", "NORMAL"),                  # 등록 칸이 없어도 흐름상 제자리
    ("UNDETERMINED", None, "LOCATION_UNDETERMINED"),
])
def test_badge_with_sequence(verdict, sequence, expected):
    from app.core.enums import IdentificationStatus, LocationVerdict, ObservationStatus, ShelfOrderStatus
    from app.models import VerificationResult
    from app.services.verification import result_badge
    row = VerificationResult(observation_status=ObservationStatus.OBSERVED,
                             identification_status=IdentificationStatus.IDENTIFIED,
                             location_verdict=LocationVerdict(verdict),
                             sequence_status=ShelfOrderStatus(sequence) if sequence else None)
    assert result_badge(row) == expected


# ---------- 4. 겹쳐 찍은 사진 ----------

def shot(client, env, image, minute, books, slot="S-01-01"):
    """사진 한 장의 책들 (왼쪽부터). None은 가장자리에 잘려 식별 못 한 책."""
    return [observe(client, env, order, copy_id, image=image, slot=slot,
                    captured_at=f"2026-11-16T10:{minute:02d}:00+09:00")
            for order, copy_id in enumerate(books, start=1)]


def test_overlapping_photos_count_once(client, shelf_env):
    first = shot(client, shelf_env, "img/a.jpg", 0, ["EM9800001", "EM9800003", "EM9800004"])
    shot(client, shelf_env, "img/b.jpg", 1, ["EM9800003", "EM9800004", "EM9800006"])   # 앞 사진 2권과 겹침
    result = order_check(client, shelf_env)
    assert (result["out_of_order_count"], result["out_of_place_count"]) == (0, 0)  # 겹친 2권 때문에 순서 오류가 나지 않음
    second = result["images"][1]["books"]
    assert [b["status"] for b in second] == ["DUPLICATE", "DUPLICATE", "IN_ORDER"]
    assert [b["duplicate_of"] for b in second[:2]] == [first[1]["id"], first[2]["id"]]


def test_overlap_skips_cut_off_book_at_edge(client, shelf_env):
    shot(client, shelf_env, "img/a.jpg", 0, ["EM9800001", "EM9800003", None])
    shot(client, shelf_env, "img/b.jpg", 1, [None, "EM9800003", "EM9800007", "EM9800006"])
    second = order_check(client, shelf_env)["images"][1]["books"]
    assert [b["status"] for b in second] == ["DUPLICATE", "DUPLICATE", "OUT_OF_PLACE", "IN_ORDER"]
    assert second[0]["duplicate_of"] is None          # 잘린 책은 어느 책인지 모름


def test_three_photos_chain_points_to_first_sighting(client, shelf_env):
    first = shot(client, shelf_env, "img/a.jpg", 0, ["EM9800001", "EM9800003"])
    shot(client, shelf_env, "img/b.jpg", 1, ["EM9800003", "EM9800004"])
    shot(client, shelf_env, "img/c.jpg", 2, ["EM9800003", "EM9800004", "EM9800006"])
    images = order_check(client, shelf_env)["images"]
    assert [b["status"] for b in images[2]["books"]] == ["DUPLICATE", "DUPLICATE", "IN_ORDER"]
    assert images[2]["books"][0]["duplicate_of"] == first[1]["id"]


def test_no_overlap_between_different_slots_or_different_books(client, shelf_env):
    shot(client, shelf_env, "img/a.jpg", 0, ["EM9800001", "EM9800004"])
    shot(client, shelf_env, "img/b.jpg", 1, ["EM9800004", "EM9800006"], slot="S-01-02")   # 다른 칸: 합치지 않음
    shot(client, shelf_env, "img/c.jpg", 2, ["EM9800006"], slot="S-01-02")
    assert [b["status"] for b in order_check(client, shelf_env, "S-01-02")["images"][0]["books"]] == [
        "IN_ORDER", "IN_ORDER"]
    assert order_check(client, shelf_env, "S-01-02")["images"][1]["books"][0]["status"] == "DUPLICATE"


def test_analysis_complete_records_duplicate(client, shelf_env):
    shot(client, shelf_env, "img/a.jpg", 0, ["EM9800001", "EM9800003"])
    dup = shot(client, shelf_env, "img/b.jpg", 1, ["EM9800003", "EM9800006"])[0]
    client.post(f"/scan-sessions/{shelf_env['session_id']}/finish", json={"status": "COMPLETED"},
                headers=shelf_env["robot"])
    res = client.post(f"/scan-sessions/{shelf_env['session_id']}/analysis-complete", headers=shelf_env["ai"])
    assert res.status_code == 200 and res.json()["out_of_place_count"] == 0, res.text
    page = client.get("/verifications", params={"scan_session_id": shelf_env["session_id"], "limit": 100}).json()
    assert {v["observation_id"]: v["sequence_status"] for v in page["items"]}[dup["id"]] == "DUPLICATE"


# ---------- 5. 못 정한 책: 앞뒤 책 순서로 추정 ----------

def test_ambiguous_book_inferred_from_neighbors(client, shelf_env):
    observe(client, shelf_env, 1, "EM9800001")                                               # 김54ㄱ
    observe(client, shelf_env, 2, candidates=[("EM9800005", 0.82), ("EM9800004", 0.80)])     # 823(1등) vs 김55ㄷ
    observe(client, shelf_env, 3, "EM9800006")                                               # 박1ㄱ
    books = order_check(client, shelf_env)["images"][0]["books"]
    assert (books[1]["call_number"], books[1]["status"], books[1]["inferred"]) == ("811.16 김55ㄷ", "IN_ORDER", True)
    assert books[1]["book_copy_id"] is None and books[0]["inferred"] is False


def test_no_inference_when_no_candidate_fits(client, shelf_env):
    observe(client, shelf_env, 1, "EM9800001")
    observe(client, shelf_env, 2, candidates=[("EM9800005", 0.8), ("EM9800007", 0.8)])      # 823 vs 330: 둘 다 안 맞음
    observe(client, shelf_env, 3, "EM9800006")
    observe(client, shelf_env, 4, candidates=[("EM9800004", 0.9), ("EM9800005", 0.7)])      # 점수 차 커서 1등 그대로
    books = order_check(client, shelf_env)["images"][0]["books"]
    assert (books[1]["status"], books[1]["inferred"]) == ("UNIDENTIFIED", False)
    assert (books[3]["call_number"], books[3]["inferred"]) == ("811.16 김55ㄷ", False)   # 원래 규칙대로 1등 책


# ---------- 4. AI 불확실 표시 (uncertain_reasons별 처리, 2026-12-01 AI 담당자와 합의) ----------

LOW = {"uncertain": True, "uncertain_reasons": ["low_ocr_confidence"]}


def test_low_ocr_confidence_with_weak_evidence_is_held_not_out_of_place(client, shelf_env):
    #  김54 → (330.9 후보 0.75, 글자 신뢰도 낮음) → 김542 → (330.9 후보 0.95, 글자 신뢰도 낮음) → 김55
    #       → (후보 없음) → (823·330.9 후보 동점, 앞뒤 어디에도 안 맞음) → 박1
    observe(client, shelf_env, 1, "EM9800001")
    observe(client, shelf_env, 2, candidates=[("EM9800007", 0.75)], **LOW)
    observe(client, shelf_env, 3, "EM9800003")
    observe(client, shelf_env, 4, candidates=[("EM9800007", 0.95)], **LOW)
    observe(client, shelf_env, 5, "EM9800004")
    observe(client, shelf_env, 6)
    observe(client, shelf_env, 7, candidates=[("EM9800005", 0.8), ("EM9800007", 0.8)])
    observe(client, shelf_env, 8, "EM9800006")
    books = order_check(client, shelf_env)["images"][0]["books"]
    assert [(b["status"], b["unidentified_reason"]) for b in books] == [
        ("IN_ORDER", None),
        ("UNIDENTIFIED", "LOW_OCR_CONFIDENCE"),   # 근거가 약하면 오배가로 보지 않고 보류 (재관측 대상)
        ("IN_ORDER", None),
        ("OUT_OF_PLACE", None),                   # 글자 신뢰도가 낮아도 매칭 근거가 강하면 판단
        ("IN_ORDER", None),
        ("UNIDENTIFIED", "NO_MATCH"),
        ("UNIDENTIFIED", "AMBIGUOUS"),
        ("IN_ORDER", None)]
    assert (books[1]["uncertain"], books[1]["uncertain_reasons"]) == (True, ["low_ocr_confidence"])
    assert books[1]["call_number"] is None


def test_low_ocr_confidence_needs_margin_over_other_book(client, shelf_env):
    # 1등 점수가 높아도(0.95) 다른 책 후보(0.93)와 차이가 작으면 보류. 앞뒤 책으로 추정하지도 않는다
    observe(client, shelf_env, 1, "EM9800001")
    observe(client, shelf_env, 2, candidates=[("EM9800007", 0.95), ("EM9800003", 0.93)], **LOW)
    observe(client, shelf_env, 3, "EM9800004")
    books = order_check(client, shelf_env)["images"][0]["books"]
    assert [(b["status"], b["unidentified_reason"], b["inferred"]) for b in books] == [
        ("IN_ORDER", None, False), ("UNIDENTIFIED", "LOW_OCR_CONFIDENCE", False), ("IN_ORDER", None, False)]


def test_no_title_text_is_judged_by_call_number_and_copy_left_open(client, shelf_env):
    observe(client, shelf_env, 1, "EM9800001")
    # 제목은 못 읽었지만 청구기호로 같은 책 복본 2권(김54ㄱ, 김54ㄱ c.2)까지 좁힘 → 책 단위로 판단, 복본은 보류
    observe(client, shelf_env, 2, candidates=[("EM9800001", 0.7), ("EM9800002", 0.7)],
            uncertain=True, uncertain_reasons=["no_title_text"])
    observe(client, shelf_env, 3, candidates=[("EM9800007", 0.7)], uncertain=True, uncertain_reasons=["no_title_text"])
    observe(client, shelf_env, 4, "EM9800006")
    books = order_check(client, shelf_env)["images"][0]["books"]
    assert [(b["book_copy_id"], b["call_number"], b["status"]) for b in books] == [
        ("EM9800001", "811.16 김54ㄱ", "IN_ORDER"),
        (None, "811.16 김54ㄱ", "IN_ORDER"),       # 복본 미확정: 책 단위 청구기호로 판단
        (None, "330.9 박12ㄱ", "OUT_OF_PLACE"),
        ("EM9800006", "811.16 박1ㄱ", "IN_ORDER")]


def test_unidentified_reason_is_kept_for_reobservation(client, shelf_env):
    observe(client, shelf_env, 1, "EM9800001")
    observe(client, shelf_env, 2, candidates=[("EM9800007", 0.6)], **LOW)
    observe(client, shelf_env, 3, "EM9800006")
    client.post(f"/scan-sessions/{shelf_env['session_id']}/finish", json={"status": "COMPLETED"},
                headers=shelf_env["robot"])
    res = client.post(f"/scan-sessions/{shelf_env['session_id']}/analysis-complete", headers=shelf_env["ai"])
    assert res.status_code == 200 and res.json()["out_of_place_count"] == 0, res.text
    page = client.get("/verifications", params={"scan_session_id": shelf_env["session_id"],
                                                "observation_status": "OBSERVED", "limit": 100}).json()
    held = [v for v in page["items"] if v["sequence_status"] == "UNIDENTIFIED"]
    assert len(held) == 1 and "흐름 검사 미확인: LOW_OCR_CONFIDENCE" in held[0]["note"]


def test_copy_order_is_not_judged(client, shelf_env):
    # 실제 HW 사진(2026-12-01): '구64ㅇ c.2' 다음에 복본 미확정 '구64ㅇ'이 와서 순서 오류로 잘못 잡혔던 경우
    observe(client, shelf_env, 1, "EM9800002")                                          # 김54ㄱ c.2
    observe(client, shelf_env, 2, candidates=[("EM9800001", 0.8), ("EM9800002", 0.8)])  # 김54ㄱ (복본 미확정)
    observe(client, shelf_env, 3, "EM9800001")                                          # 김54ㄱ (c.1)
    observe(client, shelf_env, 4, "EM9800003")
    books = order_check(client, shelf_env)["images"][0]["books"]
    assert [b["status"] for b in books] == ["IN_ORDER"] * 4
