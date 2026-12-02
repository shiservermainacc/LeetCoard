"""Admin endpoints — gated by `require_admin`.

All write/control surfaces live here. The public router is read-only.
"""

from __future__ import annotations

import csv
import io
import json
import re
from datetime import datetime
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sse_starlette.sse import EventSourceResponse

from ..core.auth import admin_token_for_sse, require_admin
from ..core.sse import broadcaster
from ..domain.models import Difficulty, Problem
from ..domain.state import StartLockError
from ..integrations.leetcode import LeetCodeError, LeetCodeNotFoundError, is_valid_leetcode_username


router = APIRouter()


# ---- Request / Response models ----------------------------------------------

class TimesIn(BaseModel):
    start_time: Optional[datetime] = None
    end_time: Optional[datetime] = None


class BonusTierIn(BaseModel):
    min_beat_pct: float = Field(ge=0.0, le=100.0)
    bonus_pts: int = Field(ge=0)


class ProblemIn(BaseModel):
    title_slug: str
    difficulty: Difficulty
    points: int = Field(ge=0)
    order: int = Field(ge=0)
    title: Optional[str] = None
    frontend_id: Optional[str] = None
    color: Optional[str] = None
    beat_bonus_tiers: List[BonusTierIn] = Field(default_factory=list)


class ProblemsIn(BaseModel):
    problems: List[ProblemIn]


class ParticipantsBulkIn(BaseModel):
    text: str = Field(description="CSV-ish: lines of `username,student_id`")


class ResetIn(BaseModel):
    keep_config: bool = True
    confirm: str = Field(default="")


# ---- Auth ping --------------------------------------------------------------

@router.get("/auth/check")
async def auth_check(_: None = Depends(require_admin)) -> dict:
    return {"ok": True}


# ---- Problems metadata refresh ---------------------------------------------

@router.post("/problems/refresh-metadata")
async def refresh_problem_metadata(
    request: Request,
    _: None = Depends(require_admin),
) -> dict:
    """Trigger best-effort backfill of frontend_id / title for all configured
    problems. Useful when legacy entries pre-date the frontend_id feature."""
    engine = request.app.state.engine
    client = request.app.state.lc_client
    await engine.backfill_problem_metadata(client.get_problem)
    return {"ok": True, "count": len(engine.contest.problems)}


# ---- Snapshot + stream ------------------------------------------------------

@router.get("/snapshot")
async def admin_snapshot(request: Request, _: None = Depends(require_admin)) -> dict:
    engine = request.app.state.engine
    return engine.snapshot_dict(audience="admin")


@router.get("/stream")
async def admin_stream(request: Request, _: bool = Depends(admin_token_for_sse)):
    engine = request.app.state.engine
    sub = await broadcaster.subscribe(audience="admin")

    async def event_gen():
        yield {
            "event": "snapshot",
            "data": json.dumps(engine.snapshot_dict(audience="admin"), ensure_ascii=False, default=str),
        }
        async for item in broadcaster.stream(sub):
            if await request.is_disconnected():
                break
            yield item

    return EventSourceResponse(event_gen(), ping=15)


# ---- Times ------------------------------------------------------------------

@router.put("/times")
async def set_times(body: TimesIn, request: Request, _: None = Depends(require_admin)) -> dict:
    engine = request.app.state.engine
    try:
        await engine.set_times(body.start_time, body.end_time)
    except (ValueError, StartLockError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True}


# ---- Problems ---------------------------------------------------------------

@router.put("/problems")
async def set_problems(body: ProblemsIn, request: Request, _: None = Depends(require_admin)) -> dict:
    engine = request.app.state.engine
    client = request.app.state.lc_client
    problems: list[Problem] = []
    for p in body.problems:
        prob = Problem(**p.model_dump())
        numeric_slug = re.fullmatch(r"#?(\d+)", prob.title_slug.strip())
        if numeric_slug or not prob.frontend_id:
            lookup_key = numeric_slug.group(1) if numeric_slug else prob.title_slug
            data = None
            try:
                data = await client.get_problem(lookup_key)
            except Exception:
                pass

            if data:
                resolved_slug = data.get("titleSlug") or data.get("title_slug")
                if numeric_slug and isinstance(resolved_slug, str) and not re.fullmatch(
                    r"#?\d+", resolved_slug.strip()
                ):
                    prob.title_slug = resolved_slug.strip()
                raw_fid = (
                    data.get("questionFrontendId")
                    or data.get("frontend_id")
                    or data.get("questionId")
                    or data.get("id")
                )
                if raw_fid is not None and not prob.frontend_id:
                    prob.frontend_id = str(raw_fid)
                if not prob.title:
                    prob.title = data.get("title") or prob.title_slug

            # Some problem-detail responses omit the canonical slug when
            # looked up by number. Resolve it from search results by frontend ID.
            if numeric_slug and re.fullmatch(r"#?\d+", prob.title_slug.strip()):
                try:
                    hits = await client.search_problems(prob.title or "", limit=50)
                except Exception:
                    hits = []
                match = next(
                    (
                        hit for hit in hits
                        if str(hit.get("frontend_id") or "") == numeric_slug.group(1)
                        and isinstance(hit.get("title_slug"), str)
                    ),
                    None,
                )
                if match:
                    prob.title_slug = match["title_slug"]

            if numeric_slug and re.fullmatch(r"#?\d+", prob.title_slug.strip()):
                raise HTTPException(
                    status_code=400,
                    detail=f"Could not resolve LeetCode problem number {numeric_slug.group(1)} to a title slug",
                )
        problems.append(prob)
    try:
        added, removed = await engine.set_problems(problems)
    except (ValueError, StartLockError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    return {"ok": True, "count": len(problems), "added": added, "removed": removed}


# ---- Participants -----------------------------------------------------------

@router.put("/participants/bulk")
async def bulk_upsert(body: ParticipantsBulkIn, request: Request, _: None = Depends(require_admin)) -> dict:
    engine = request.app.state.engine
    rows: list[tuple[str, str]] = []
    line_errors: list[str] = []
    reader = csv.reader(io.StringIO(body.text))
    for idx, row in enumerate(reader, start=1):
        cleaned = [c.strip() for c in row if c is not None]
        if not cleaned or all(not c for c in cleaned):
            continue
        if cleaned[0].lower() in ("username", "user", "user_name"):  # header row
            continue
        if len(cleaned) < 2:
            line_errors.append(f"line {idx}: needs `username,student_id`")
            continue
        rows.append((cleaned[0], cleaned[1]))

    # Validate usernames before storing them or interpolating them into the
    # upstream `/user/{username}` path. Cache duplicate checks within this batch.
    client = request.app.state.lc_client
    verified_rows: list[tuple[str, str]] = []
    checked: dict[str, tuple[bool, str]] = {}
    for username, student_id in rows:
        if not is_valid_leetcode_username(username):
            line_errors.append(
                f"invalid LeetCode username {username!r}: use Unicode letters/numbers or '.', '_' and '-'."
            )
            continue
        result = checked.get(username.casefold())
        if result is None:
            try:
                await client.get_user_profile(username)
                result = (True, "")
            except LeetCodeNotFoundError:
                result = (False, "LeetCode account not found")
            except LeetCodeError as exc:
                result = (False, f"Could not verify LeetCode account: {exc}")
            checked[username.casefold()] = result
        if result[0]:
            verified_rows.append((username, student_id))
        else:
            line_errors.append(f"{username}: {result[1]}")
    try:
        created, updated, errors, new_users = await engine.upsert_participants(verified_rows)
    except StartLockError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    # Auto-trigger profile fetch for new users.
    polling = request.app.state.polling_worker
    if polling is not None:
        for u in new_users:
            polling.enqueue_profile_fetch(u)

    return {
        "ok": True,
        "created": created,
        "updated": updated,
        "errors": line_errors + errors,
    }


async def _delete_participant(username: str, request: Request) -> dict:
    engine = request.app.state.engine
    try:
        existed = await engine.remove_participant(username)
    except StartLockError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not existed:
        raise HTTPException(status_code=404, detail="participant not found")
    return {"ok": True}


@router.delete("/participants")
async def delete_participant_query(
    request: Request,
    username: str = Query(min_length=1),
    _: None = Depends(require_admin),
) -> dict:
    """Delete by query parameter so usernames containing `/` remain addressable."""
    return await _delete_participant(username, request)


@router.delete("/participants/{username}")
async def delete_participant_path(
    username: str,
    request: Request,
    _: None = Depends(require_admin),
) -> dict:
    # Keep the old endpoint for existing clients, but reject path separators.
    if not is_valid_leetcode_username(username):
        raise HTTPException(status_code=400, detail="invalid username path segment")
    return await _delete_participant(username, request)


# ---- Lifecycle controls -----------------------------------------------------

@router.post("/contest/start")
async def start_contest(request: Request, _: None = Depends(require_admin)) -> dict:
    engine = request.app.state.engine
    try:
        await engine.start_contest()
    except (ValueError, StartLockError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "status": engine.contest.status.value}


@router.post("/contest/end")
async def end_contest(request: Request, _: None = Depends(require_admin)) -> dict:
    engine = request.app.state.engine
    try:
        await engine.end_contest()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "status": engine.contest.status.value}


@router.post("/contest/reset")
async def reset_contest(body: ResetIn, request: Request, _: None = Depends(require_admin)) -> dict:
    if body.confirm != "RESET":
        raise HTTPException(status_code=400, detail='must POST {"confirm":"RESET"}')
    engine = request.app.state.engine
    await engine.reset_contest(keep_config=body.keep_config)

    # Re-queue profile fetch so any participants that hadn't yet received their
    # LC ranking / E-M-H counts get refreshed cleanly after reset.
    polling = request.app.state.polling_worker
    if polling is not None:
        for u in engine.contest.participants:
            polling.enqueue_profile_fetch(u)

    return {"ok": True, "status": engine.contest.status.value, "keep_config": body.keep_config}
