"""자체 스니펫: 저장·권한·팀 범위·AI 채점·GCS Pulse 가져오기."""
import json
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest

from app.api import snippets as api
from app.models.snippet import Snippet
from app.services.gcs_pulse_client import GcsPulseError

TODAY = date(2026, 12, 2)
GRADED = json.dumps({"total_score": 86})


@pytest.fixture(autouse=True)
def _fixed_today(monkeypatch):
    monkeypatch.setattr(api, "_today", lambda: TODAY)


@pytest.fixture
def member(make_user, login):
    return login(make_user())


@pytest.fixture
def write(db):
    def _write(user, day=TODAY, content="내용", **kwargs):
        snippet = Snippet(user_id=user.id, date=day, content=content, **kwargs)
        db.add(snippet)
        db.commit()
        return snippet

    return _write


@pytest.fixture
def claude(monkeypatch):
    monkeypatch.setattr(api.llm, "is_configured", lambda: True)
    monkeypatch.setattr(api.llm, "organize_snippet", lambda content: "정리본")
    monkeypatch.setattr(api.llm, "grade_snippet", lambda content: GRADED)


def test_today_follows_korean_time(monkeypatch):
    monkeypatch.undo()

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 1, 16, 0, tzinfo=timezone.utc).astimezone(tz)  # KST 2일 01시

    monkeypatch.setattr(api, "datetime", Clock)
    assert api._today() == date(2026, 12, 2)


def test_write_then_read_without_a_pulse_token(client, member):
    created = client.post("/api/snippets", json={"content": "#### 헬스 체크 (10점)\n\n- 7/10"})
    assert created.status_code == 200, created.text
    body = client.get("/api/snippets").json()
    assert [(s["date"], s["condition_score"]) for s in body] == [("2026-12-02", 7)]
    assert body[0]["author"]["id"] == member.id


def test_saving_twice_in_a_day_updates(client, db, member):
    client.post("/api/snippets", json={"content": "처음"})
    client.post("/api/snippets", json={"content": "다시"})
    assert [s.content for s in db.query(Snippet).all()] == ["다시"]


def test_only_the_author_can_edit_or_delete(client, make_user, member, write):
    other = write(make_user())
    assert client.put(f"/api/snippets/{other.id}", json={"content": "x"}).status_code == 404
    assert client.delete(f"/api/snippets/{other.id}").status_code == 404
    mine = write(member)
    assert client.put(f"/api/snippets/{mine.id}", json={"content": "수정"}).json()["content"] == "수정"
    assert client.delete(f"/api/snippets/{mine.id}").status_code == 204


def test_team_scope_stays_inside_the_team(client, make_user, member, write):
    write(member)
    mate = make_user()
    write(mate)
    write(make_user(team_id="OTHER"))
    ids = {s["user_id"] for s in client.get("/api/snippets", params={"scope": "team"}).json()}
    assert ids == {member.id, mate.id}


def test_users_without_a_team_do_not_see_each_other(client, make_user, login, write):
    me = login(make_user(team_id=""))
    write(make_user(team_id=""))
    write(me)
    body = client.get("/api/snippets", params={"scope": "team"}).json()
    assert [s["user_id"] for s in body] == [me.id]


def test_date_range_and_limit(client, member, write):
    for n in range(5):
        write(member, TODAY - timedelta(days=n))
    params = {"from_date": "2026-11-29", "to_date": "2026-12-01", "limit": 2}
    assert [s["date"] for s in client.get("/api/snippets", params=params).json()] == [
        "2026-12-01",
        "2026-11-30",
    ]


def test_heatmap_marks_written_days(client, member, write):
    write(member, date(2026, 12, 1))
    days = client.get("/api/snippets/heatmap", params={"year": 2026, "month": 12}).json()
    assert len(days) == 31
    assert [d["date"] for d in days if d["written"]] == ["2026-12-01"]


def test_team_health_uses_each_members_latest(client, member, write):
    write(member, TODAY - timedelta(days=1), "#### 헬스 체크\n- 3/10")
    write(member, TODAY, "#### 헬스 체크\n- 8/10")
    body = client.get("/api/team/health").json()
    assert [(e["condition_score"], e["has_snippet_today"]) for e in body] == [(8, True)]


def test_dashboard_reads_snippets_from_the_db(client, member, write, monkeypatch):
    from app.api import dashboard

    monkeypatch.setattr(dashboard.calendar_api, "load_events", lambda *a: [])
    monkeypatch.setattr(dashboard.rooms_api, "load_day_reservations", lambda *a: [])
    write(member)
    params = {"date": "2026-12-02", "start": "2026-12-01T15:00:00Z", "end": "2026-12-02T14:59:59Z"}
    body = client.get("/api/dashboard", params=params).json()
    assert body["failed"] == []
    assert body["latest_snippet"]["date"] == "2026-12-02"
    assert len(body["team_health"]) == 1


# ---- AI ---------------------------------------------------------------------


def test_organize_does_not_save(client, db, member, claude):
    body = client.post("/api/snippets/organize", json={"content": "초안"}).json()
    assert body["organized_content"] == "정리본"
    assert db.query(Snippet).count() == 0


def test_grading_keeps_the_score(client, member, claude, write):
    write(member, content="초안")
    assert client.post("/api/snippets/feedback", json={"content": "초안"}).json()["ai_score"] == 86
    assert client.get("/api/snippets").json()[0]["ai_score"] == 86


def test_score_is_not_stored_on_different_text(client, member, claude, write):
    write(member, content="그 사이 바뀐 글")
    client.post("/api/snippets/feedback", json={"content": "초안"})
    assert client.get("/api/snippets").json()[0]["ai_score"] is None


def test_old_bundle_can_still_grade_with_get(client, member, claude, write):
    assert client.get("/api/snippets/feedback").status_code == 404
    write(member)
    assert client.get("/api/snippets/feedback").json()["ai_score"] == 86


def test_ai_errors_are_readable(client, member, claude, monkeypatch):
    def fail(content):
        raise api.llm.LlmError("Claude에 연결하지 못했습니다")

    monkeypatch.setattr(api.llm, "organize_snippet", fail)
    assert client.post("/api/snippets/organize", json={"content": "x"}).status_code == 502
    monkeypatch.setattr(api.llm, "is_configured", lambda: False)
    assert client.post("/api/snippets/organize", json={"content": "x"}).status_code == 503


# ---- 가져오기 ---------------------------------------------------------------


def _pulse_item(n, day, **kwargs):
    stamp = f"{day}T10:00:00Z"
    return {"id": n, "date": day, "content": f"pulse {n}", "created_at": stamp, "updated_at": stamp, **kwargs}


def test_import_copies_history_once_and_never_overwrites(client, db, member, write, monkeypatch):
    write(member, date(2026, 11, 2), "DayFit에서 쓴 글")
    items = [_pulse_item(1, "2026-11-01", feedback=GRADED), _pulse_item(2, "2026-11-02")]
    monkeypatch.setattr(api.gcs, "list_all_own_snippets", lambda user: items)

    assert client.post("/api/snippets/import-pulse").json() == {"imported": 1, "skipped": 1}
    assert client.post("/api/snippets/import-pulse").json() == {"imported": 0, "skipped": 2}
    body = client.get("/api/snippets").json()
    assert [(s["content"], s["ai_score"]) for s in body] == [("DayFit에서 쓴 글", None), ("pulse 1", 86)]


def test_import_without_a_token_explains_why(client, member):
    response = client.post("/api/snippets/import-pulse")
    assert response.status_code == 400
    assert "토큰" in response.json()["detail"]


def test_import_follows_every_page(monkeypatch):
    rows = [_pulse_item(n, "2026-11-01") for n in range(5)]
    offsets = []

    def fake_request(user, method, url, params):
        offsets.append(params["offset"])
        return httpx.Response(200, json={"items": rows[params["offset"] : params["offset"] + 2]})

    monkeypatch.setattr(api.gcs, "_request", fake_request)
    assert len(api.gcs.list_all_own_snippets(None)) == 5
    assert offsets == [0, 2, 4, 5]


def test_import_failure_reports_the_upstream_error(client, member, monkeypatch):
    def fail(user):
        raise GcsPulseError(502, "연결 실패")

    monkeypatch.setattr(api.gcs, "list_all_own_snippets", fail)
    assert client.post("/api/snippets/import-pulse").status_code == 502
