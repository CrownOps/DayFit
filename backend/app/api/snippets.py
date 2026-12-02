from calendar import monthrange
from datetime import date, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Query as OrmQuery
from sqlalchemy.orm import Session, joinedload

from app.core.database import get_db
from app.core.deps import get_current_user
from app.models.snippet import Snippet
from app.models.user import User
from app.schemas.snippet import (
    HeatmapDay,
    SnippetAuthor,
    SnippetCreate,
    SnippetFeedbackOut,
    SnippetImportOut,
    SnippetOrganizeOut,
    SnippetOut,
    SnippetUpdate,
    TeamHealthEntry,
)
from app.services import gcs_pulse_client as gcs
from app.services import llm
from app.services.gcs_pulse_client import GcsPulseError
from app.services.notification_scheduler import APP_TIMEZONE
from app.services.snippet_parser import extract_ai_score, extract_condition_score

router = APIRouter(tags=["snippets"])


def _today() -> date:
    """팀의 오늘(KST). 서버는 UTC라 date.today()를 쓰면 오전 9시까지 전날이 된다."""
    return datetime.now(APP_TIMEZONE).date()


def _to_snippet_out(item: Snippet) -> SnippetOut:
    return SnippetOut(
        id=item.id,
        user_id=item.user_id,
        author=SnippetAuthor(id=item.user.id, name=item.user.name, email=item.user.email),
        date=item.date,
        content=item.content,
        condition_score=extract_condition_score(item.content),
        ai_score=extract_ai_score(item.feedback),
        created_at=item.created_at,
        updated_at=item.updated_at,
    )


def _query(db: Session, user: User, scope: str) -> OrmQuery:
    """Snippets visible to `user`, newest first."""
    query = db.query(Snippet).options(joinedload(Snippet.user))
    # 팀이 없는 사용자끼리(team_id == "") 한 팀으로 묶이면 안 된다.
    if scope == "team" and user.team_id:
        query = query.filter(Snippet.user.has(User.team_id == user.team_id))
    else:
        query = query.filter(Snippet.user_id == user.id)
    return query.order_by(Snippet.date.desc(), Snippet.id.desc())


def _find(db: Session, user: User, day: date) -> Snippet | None:
    return db.query(Snippet).filter(Snippet.user_id == user.id, Snippet.date == day).first()


def _own_snippet(db: Session, user: User, snippet_id: int) -> Snippet:
    snippet = db.get(Snippet, snippet_id)
    if snippet is None or snippet.user_id != user.id:
        raise HTTPException(status_code=404, detail="스니펫을 찾을 수 없습니다")
    return snippet


def _ask_claude(call):
    if not llm.is_configured():
        raise HTTPException(
            status_code=503, detail="AI 기능이 설정되어 있지 않습니다 (서버에 ANTHROPIC_API_KEY 필요)"
        )
    try:
        return call()
    except llm.LlmError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.get("/api/snippets", response_model=list[SnippetOut])
def list_snippets(
    scope: str = Query("own", pattern="^(own|team)$"),
    from_date: date | None = None,
    to_date: date | None = None,
    limit: int = Query(200, ge=1, le=500, description="가져올 최대 개수"),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    query = _query(db, user, scope)
    if from_date:
        query = query.filter(Snippet.date >= from_date)
    if to_date:
        query = query.filter(Snippet.date <= to_date)
    return [_to_snippet_out(item) for item in query.limit(limit).all()]


@router.post("/api/snippets", response_model=SnippetOut)
def create_snippet(
    payload: SnippetCreate, user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    """Save today's snippet. Writing twice on one day updates the first copy."""
    user_id, today = user.id, _today()
    snippet = _find(db, user, today)
    if snippet is None:
        snippet = Snippet(user_id=user_id, date=today, content=payload.content)
        db.add(snippet)
        try:
            db.commit()
        except IntegrityError:  # 다른 기기에서 동시에 저장한 경우
            db.rollback()
            snippet = _find(db, user, today)
            if snippet is None:
                raise
            snippet.content = payload.content
            db.commit()
    else:
        snippet.content = payload.content
        db.commit()
    db.refresh(snippet)
    return _to_snippet_out(snippet)


@router.post("/api/snippets/organize", response_model=SnippetOrganizeOut)
def organize_snippet(payload: SnippetCreate, user: User = Depends(get_current_user)):
    """AI 제안: return an AI-reorganized version of the draft (does not save)."""
    organized = _ask_claude(lambda: llm.organize_snippet(payload.content))
    return SnippetOrganizeOut(date=_today(), organized_content=organized)


def _grade(db: Session, user: User, content: str) -> SnippetFeedbackOut:
    today = _today()
    # 응답을 기다리는 수십 초 동안 DB 커넥션을 붙잡고 있지 않는다.
    user_id = user.id
    db.commit()
    feedback = _ask_claude(lambda: llm.grade_snippet(content))

    snippet = db.query(Snippet).filter(Snippet.user_id == user_id, Snippet.date == today).first()
    # 채점하는 사이에 내용이 바뀌었으면 그 점수는 지금 글의 점수가 아니다.
    if snippet is not None and snippet.content == content:
        snippet.feedback = feedback
        db.commit()
    return SnippetFeedbackOut(date=today, ai_score=extract_ai_score(feedback), feedback=feedback)


@router.get("/api/snippets/feedback", response_model=SnippetFeedbackOut)
def snippet_feedback(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """AI 채점 of today's saved snippet. Kept for old PWA bundles; new ones POST."""
    snippet = _find(db, user, _today())
    if snippet is None:
        raise HTTPException(status_code=404, detail="오늘 작성한 스니펫이 없습니다")
    return _grade(db, user, snippet.content)


@router.post("/api/snippets/feedback", response_model=SnippetFeedbackOut)
def snippet_feedback_with_content(
    payload: SnippetCreate, user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    """AI 채점: grade the draft (the caller saves it first) and keep the score."""
    return _grade(db, user, payload.content)


@router.post("/api/snippets/import-pulse", response_model=SnippetImportOut)
def import_from_pulse(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Copy the user's own GCS Pulse history into DayFit.

    Safe to repeat: days that already have a DayFit snippet are left alone, and
    nothing on the GCS Pulse side changes.
    """
    try:
        items = gcs.list_all_own_snippets(user)
    except GcsPulseError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)

    taken = {row.date for row in db.query(Snippet.date).filter(Snippet.user_id == user.id).all()}
    imported = 0
    for item in items:
        day = date.fromisoformat(item["date"][:10])
        if day in taken:
            continue
        taken.add(day)
        db.add(
            Snippet(
                user_id=user.id,
                date=day,
                content=item["content"],
                feedback=item.get("feedback"),
                created_at=datetime.fromisoformat(item["created_at"]),
                updated_at=datetime.fromisoformat(item["updated_at"]),
            )
        )
        imported += 1
    try:
        db.commit()
    except IntegrityError:  # 두 번 눌렀거나 그 사이 오늘 스니펫을 저장한 경우
        db.rollback()
        raise HTTPException(status_code=409, detail="다른 저장과 겹쳤습니다. 다시 시도해 주세요.")
    return SnippetImportOut(imported=imported, skipped=len(items) - imported)


@router.put("/api/snippets/{snippet_id}", response_model=SnippetOut)
def update_snippet(
    snippet_id: int,
    payload: SnippetUpdate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    snippet = _own_snippet(db, user, snippet_id)
    snippet.content = payload.content
    db.commit()
    db.refresh(snippet)
    return _to_snippet_out(snippet)


@router.delete("/api/snippets/{snippet_id}", status_code=204)
def delete_snippet(
    snippet_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    db.delete(_own_snippet(db, user, snippet_id))
    db.commit()


@router.get("/api/snippets/heatmap", response_model=list[HeatmapDay])
def snippet_heatmap(
    year: int = Query(...),
    month: int = Query(..., ge=1, le=12),
    scope: str = Query("own", pattern="^(own|team)$"),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _, last_day = monthrange(year, month)
    rows = (
        _query(db, user, scope)
        .filter(Snippet.date >= date(year, month, 1), Snippet.date <= date(year, month, last_day))
        .all()
    )
    by_date: dict[date, Snippet] = {}
    for item in rows:
        by_date.setdefault(item.date, item)

    days = []
    for day_num in range(1, last_day + 1):
        d = date(year, month, day_num)
        item = by_date.get(d)
        days.append(
            HeatmapDay(
                date=d,
                written=item is not None,
                condition_score=extract_condition_score(item.content) if item else None,
            )
        )
    return days


def load_latest_snippet(db: Session, user: User) -> SnippetOut | None:
    """The user's most recent snippet, or None."""
    item = _query(db, user, "own").first()
    return _to_snippet_out(item) if item else None


def load_team_health(db: Session, user: User, days: int = 14) -> list[TeamHealthEntry]:
    """Latest health-check per team member over the last `days` days.

    Shows every member who has written at least one snippet in the window
    (not just today's writers), using their most recent snippet's condition.
    """
    today = _today()
    rows = (
        _query(db, user, "team")
        .filter(Snippet.date >= today - timedelta(days=days), Snippet.date <= today)
        .all()
    )
    latest_by_user: dict[int, Snippet] = {}
    for item in rows:  # newest first
        latest_by_user.setdefault(item.user_id, item)

    entries = [
        TeamHealthEntry(
            user_id=item.user_id,
            name=item.user.name,
            date=item.date,
            condition_score=extract_condition_score(item.content),
            has_snippet_today=item.date == today,
            content_preview=item.content[:120],
        )
        for item in latest_by_user.values()
    ]
    entries.sort(key=lambda e: ((e.condition_score is None), e.condition_score or 0))
    return entries


@router.get("/api/team/health", response_model=list[TeamHealthEntry])
def team_health(
    days: int = Query(14, ge=1, le=90),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return load_team_health(db, user, days)
