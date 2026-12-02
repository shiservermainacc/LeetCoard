"""LeetCode API client (wraps leetcode-api-pied) with:
- async httpx
- multi-session rotation
- per-session cooldown after 429 / network errors
- everything logged but never raises beyond `LeetCodeError` to callers
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import List, Optional
from urllib.parse import quote

import httpx

log = logging.getLogger("gdg.leetcode")


class LeetCodeError(RuntimeError):
    """Caller-visible error. Workers should catch this and continue."""


class LeetCodeNotFoundError(LeetCodeError):
    """The upstream API could not find the requested LeetCode resource."""


def is_valid_leetcode_username(username: str) -> bool:
    """Accept Unicode usernames and common punctuation as one safe path segment.

    LeetCode does not publish a complete username character specification, so
    profile lookup remains the authority on whether the account actually exists.
    """
    if not username or len(username) > 50 or username in {".", ".."}:
        return False
    return all(
        unicodedata.category(char)[0] in {"L", "M", "N"} or char in "._-"
        for char in username
    )


@dataclass
class _SessionState:
    cookie: str
    cooled_until: Optional[datetime] = None
    consecutive_failures: int = 0


@dataclass
class LeetCodeClient:
    api_base: str
    sessions: List[str]
    timeout: float = 10.0
    _client: Optional[httpx.AsyncClient] = None
    _states: List[_SessionState] = field(default_factory=list)
    _idx: int = 0
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def __post_init__(self) -> None:
        self._states = [_SessionState(cookie=c) for c in self.sessions]

    async def __aenter__(self) -> "LeetCodeClient":
        self._client = httpx.AsyncClient(timeout=self.timeout, follow_redirects=True)
        return self

    async def __aexit__(self, *exc) -> None:
        if self._client:
            await self._client.aclose()
            self._client = None

    async def aclose(self) -> None:
        if self._client:
            await self._client.aclose()
            self._client = None

    # -------- session picker --------

    async def _pick_session(self) -> Optional[_SessionState]:
        if not self._states:
            return None
        async with self._lock:
            now = datetime.now(timezone.utc)
            n = len(self._states)
            for _ in range(n):
                cand = self._states[self._idx % n]
                self._idx = (self._idx + 1) % n
                if cand.cooled_until is None or cand.cooled_until <= now:
                    return cand
            # All cooling — return the one with earliest cooldown anyway.
            return min(self._states, key=lambda s: s.cooled_until or now)

    def _cool(self, sess: Optional[_SessionState], seconds: float) -> None:
        if not sess:
            return
        sess.cooled_until = datetime.now(timezone.utc) + timedelta(seconds=seconds)
        sess.consecutive_failures += 1

    def _ok(self, sess: Optional[_SessionState]) -> None:
        if not sess:
            return
        sess.cooled_until = None
        sess.consecutive_failures = 0

    # -------- low-level GET --------

    async def _get(
        self,
        path: str,
        *,
        params: Optional[dict] = None,
        with_session: bool = False,
    ) -> dict | list:
        if not self._client:
            raise LeetCodeError("client not started")
        url = f"{self.api_base.rstrip('/')}{path}"
        params = dict(params or {})
        sess: Optional[_SessionState] = None
        if with_session:
            sess = await self._pick_session()
            if sess:
                params.setdefault("x_leetcode_session", sess.cookie)

        try:
            resp = await self._client.get(url, params=params)
        except (httpx.RequestError, asyncio.TimeoutError) as exc:
            self._cool(sess, 30)
            raise LeetCodeError(f"{path}: network {type(exc).__name__}: {exc}") from exc

        if resp.status_code == 429:
            self._cool(sess, 60)
            raise LeetCodeError(f"{path}: rate limited (429)")
        if resp.status_code >= 500:
            self._cool(sess, 30)
            raise LeetCodeError(f"{path}: upstream {resp.status_code}")
        if resp.status_code == 404:
            raise LeetCodeNotFoundError(f"{path}: not found")
        if resp.status_code >= 400:
            raise LeetCodeError(f"{path}: client error {resp.status_code}")

        try:
            data = resp.json()
        except ValueError as exc:
            raise LeetCodeError(f"{path}: invalid JSON") from exc

        self._ok(sess)
        return data

    # -------- high-level wrappers --------

    async def health(self) -> bool:
        try:
            await self._get("/health")
            return True
        except LeetCodeError:
            return False

    async def get_user_profile(self, username: str) -> dict:
        if not is_valid_leetcode_username(username):
            raise LeetCodeError("invalid LeetCode username format")
        encoded_username = quote(username, safe="._-")
        data = await self._get(f"/user/{encoded_username}")
        if not isinstance(data, dict):
            raise LeetCodeError(f"unexpected user profile shape for {username}")
        profile = data.get("profile")
        if not isinstance(profile, dict) or not profile:
            raise LeetCodeNotFoundError(f"/user/{username}: profile not found")
        return data

    async def get_problem(self, slug: str) -> dict:
        data = await self._get(f"/problem/{slug}")
        if not isinstance(data, dict):
            raise LeetCodeError(f"unexpected problem shape for {slug}")
        return data

    async def search_problems(self, query: str, limit: int = 12) -> List[dict]:
        """Search problems by title fragment. Each item is
        {frontend_id, id, title, title_slug, url}. Errors return [].
        """
        if not query:
            return []
        try:
            data = await self._get("/search", params={"query": query})
        except LeetCodeError:
            return []
        if not isinstance(data, list):
            return []
        out: List[dict] = []
        for item in data[:limit]:
            if not isinstance(item, dict):
                continue
            slug = item.get("title_slug") or item.get("titleSlug")
            title = item.get("title")
            if not isinstance(slug, str) or not isinstance(title, str):
                continue
            out.append({
                "title": title,
                "title_slug": slug,
                "frontend_id": item.get("frontend_id") or item.get("id"),
            })
        return out

    async def get_recent_submissions(self, username: str, limit: int = 5) -> List[dict]:
        """Returns the most recent N submissions across all problems for `username`."""
        data = await self._get(f"/user/{username}/submissions", params={"limit": limit})
        return _coerce_submission_list(data)

    async def get_submission_runtime_percentile(self, submission_id: str) -> Optional[float]:
        """Fetch the runtime beat percentile for an AC submission via LeetCode's GraphQL API.

        Returns None when no session cookie is configured, the submission has no
        percentile yet, or any failure. Best-effort enrichment — never raises.
        Rate-limit / network errors cool down the picked session like other calls.
        """
        if not self._client or not self._states:
            log.warning("Beat percentile lookup unavailable: LeetCode client/session is not configured")
            return None
        try:
            sid_int = int(submission_id)
        except (TypeError, ValueError):
            return None
        payload = {
            "operationName": "submissionDetails",
            "variables": {"submissionId": sid_int},
            "query": (
                "query submissionDetails($submissionId: Int!) {"
                " submissionDetails(submissionId: $submissionId) { runtimePercentile }"
                " }"
            ),
        }
        attempted: set[int] = set()
        for _ in range(len(self._states)):
            sess = await self._pick_session()
            if sess is None or id(sess) in attempted:
                break
            attempted.add(id(sess))
            headers = {
                "content-type": "application/json",
                "origin": "https://leetcode.com",
                "referer": f"https://leetcode.com/submissions/detail/{sid_int}/",
                "user-agent": "Mozilla/5.0",
                "cookie": f"LEETCODE_SESSION={sess.cookie}",
            }
            try:
                resp = await self._client.post(
                    "https://leetcode.com/graphql/", json=payload, headers=headers,
                )
            except (httpx.RequestError, asyncio.TimeoutError) as exc:
                self._cool(sess, 30)
                log.debug("graphql submissionDetails network: %s: %s", type(exc).__name__, exc)
                continue
            if resp.status_code == 429:
                self._cool(sess, 60)
                log.warning("Beat percentile lookup rate limited for submission %s (429)", sid_int)
                continue
            if resp.status_code >= 400:
                if resp.status_code in (401, 403) or resp.status_code >= 500:
                    self._cool(sess, 60 if resp.status_code < 500 else 30)
                log.warning(
                    "Beat percentile lookup failed for submission %s (HTTP %s)",
                    sid_int,
                    resp.status_code,
                )
                continue
            try:
                data = resp.json()
            except ValueError:
                log.warning("Beat percentile lookup returned invalid JSON for submission %s", sid_int)
                continue
            errors = (data or {}).get("errors")
            if errors:
                # A stale cookie can yield HTTP 200 with a GraphQL auth error.
                self._cool(sess, 60)
                log.info("Beat percentile GraphQL error for submission %s; trying another session", sid_int)
                continue
            details = ((data or {}).get("data") or {}).get("submissionDetails") or {}
            pct = details.get("runtimePercentile")
            if pct is None:
                # Could be delayed stats or a session that cannot view details.
                log.info("Beat percentile missing for submission %s; trying another session", sid_int)
                continue
            try:
                f = float(pct)
            except (TypeError, ValueError):
                log.warning("Beat percentile had an invalid value for submission %s", sid_int)
                continue
            if 0.0 <= f <= 100.0:
                self._ok(sess)
                return f
        if not self._states:
            log.warning("Beat percentile lookup unavailable for submission %s: no session configured", sid_int)
        else:
            log.info("Beat percentile unavailable after trying configured sessions for submission %s", sid_int)
        return None


def _coerce_submission_list(data) -> List[dict]:
    """leetcode-api-pied returns either a list or a wrapping object — accept both."""

    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for key in ("submissions", "data", "recentSubmissions", "recentAcSubmissionList"):
            v = data.get(key)
            if isinstance(v, list):
                return [x for x in v if isinstance(x, dict)]
        # leetcode-api-pied sometimes inlines a single submission
        if "id" in data and "statusDisplay" in data:
            return [data]
    return []
