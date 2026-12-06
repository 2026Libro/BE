"""OCR 결과 → DB 매칭 테스트 API (POST /ocr/match). AI가 보낸 원문과 매칭 결과를 함께 돌려주고, 저장하지 않는다."""
import pytest

from app.core.enums import DeviceType
from app.models import Observation
from app.services.device import issue_api_key
from app.services.fragment_match import parse_fragments
from tests.conftest import ADMIN_HEADERS

LOVE = "사랑은 그렇게 하는 것이 아니다"


@pytest.fixture
def ai(client, db):
    for title, call, copies in [(LOVE, "811.36 김66사", [("EM9000001", ""), ("EM9000002", " c.2")]),
                                ("냉면", "811.36 김66냉", [("EM9000003", "")]),
                                ("도덕경제학", "330 B787m박", [("EM9000004", "")])]:
        book_id = client.post("/books", json={"title": title, "call_number": call}, headers=ADMIN_HEADERS).json()["id"]
        for copy_id, suffix in copies:
            client.post(f"/books/{book_id}/copies", headers=ADMIN_HEADERS,
                        json={"id": copy_id, "call_number": call + suffix, "room": "고양캠퍼스 대출실"})
    return {"X-API-Key": issue_api_key(db, DeviceType.AI, "ai-match")}


def group(order, *texts, **extra):
    return {"order": order, "bbox": [100 * order, 50, 80, 600],
            "items": [{"text": t, "confidence": 0.9, "bbox": [100 * order, 60, 70, 40]} for t in texts], **extra}


def test_match_keeps_ocr_text_and_returns_book_copy_status(client, db, ai):
    body = {"image_ref": "shelf-photo-001", "groups": [
        group(3, "사랑은 그렇계 하는 것이 아니다", "811.36", "김66사", "c.2"),     # 복본 기호까지 → 등록번호 확정
        group(1, "사랑은 그렇계 하는 것이 아니다", "811.36", "김66사"),            # 복본 2권 중 어느 것인지 모름
        group(2, "도덕경제학", "330 B787m박"),                                    # 청구기호가 한 줄로 읽힘, 복본 1권
        group(4, "ㅁ", "8", uncertain=True, uncertain_reasons=["label_occluded"]),
        group(5, "냉면", "811.36", "김66냉"),     # 짧은 서명은 제목 비교에서 빠지고, 저자기호 숫자가 같은 책과 점수 차가 작음
    ]}
    r = client.post("/ocr/match", json=body, headers=ai)
    assert r.status_code == 200, r.text
    data = r.json()
    assert (data["image_ref"], data["book_count"]) == ("shelf-photo-001", 5)
    by_order = {g["order"]: g for g in data["results"]}
    assert list(by_order) == [1, 2, 3, 4, 5]

    first = by_order[1]
    assert first["ocr_texts"][0] == "사랑은 그렇계 하는 것이 아니다"     # OCR 원문은 그대로
    assert first["matched_title"] == LOVE                                # DB 서명은 따로
    assert (first["match_status"], first["book_copy_id"]) == ("BOOK_CONFIRMED", None)
    assert first["book_id"] is not None and first["match_score"] >= 0.7
    assert {c["book_copy_id"] for c in first["candidates"][:2]} == {"EM9000001", "EM9000002"}

    assert (by_order[2]["match_status"], by_order[2]["book_copy_id"]) == ("COPY_CONFIRMED", "EM9000004")
    assert (by_order[2]["matched_title"], by_order[2]["matched_call_number"]) == ("도덕경제학", "330 B787m박")
    assert (by_order[3]["match_status"], by_order[3]["book_copy_id"]) == ("COPY_CONFIRMED", "EM9000002")
    assert by_order[3]["book_id"] == first["book_id"]

    last = by_order[4]
    assert (last["match_status"], last["book_id"], last["match_score"]) == ("NOT_FOUND", None, 0.0)
    assert (last["uncertain"], last["uncertain_reasons"]) == (True, ["label_occluded"])

    short = by_order[5]
    assert (short["match_status"], short["book_id"], short["book_copy_id"]) == ("UNCONFIRMED", None, None)
    assert "EM9000003" in {c["book_copy_id"] for c in short["candidates"]}   # 후보에는 들어 있음
    assert db.query(Observation).count() == 0                            # 테스트용: 저장하지 않음


def test_match_requires_ai_key_and_unique_order(client, ai):
    body = {"image_ref": "p1", "groups": [group(1, "냉면"), group(1, "도덕경제학")]}
    assert client.post("/ocr/match", json=body).status_code == 401
    assert client.post("/ocr/match", json=body, headers=ai).status_code == 422


def test_full_call_number_line_is_split():
    f = parse_fragments(["811.36 김66냉 c.2"])
    assert (f.classes, f.copy_no, f.marks) == (["811.36"], 2, ["김66냉"])
    assert parse_fragments(["004 602"]).classes == ["004.602"]           # 띄어 읽힌 분류번호는 그대로
