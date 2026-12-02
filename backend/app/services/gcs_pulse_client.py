import copy
import time
from threading import Lock

import httpx

from app.core.config import settings
from app.core.security import decrypt_secret
from app.models.user import User


class GcsPulseError(Exception):
    def __init__(self, status_code: int, detail: str):
        self.status_code = status_code
        self.detail = detail
        super().__init__(detail)


_DEFAULT_TIMEOUT = 15.0

# One pooled client for the whole process. Building a client per call meant a
# fresh TCP + TLS handshake on every single request to GCS Pulse — paid again
# for each meeting room, each token-quota check. Keeping the
# connection pool alive removes that handshake from all but the first call.
#
# The Authorization header is deliberately NOT set on the client: the pool is
# shared across users, so credentials go per request instead.
_pool: httpx.Client | None = None
_pool_lock = Lock()


def _pooled_client() -> httpx.Client:
    global _pool
    if _pool is None:
        with _pool_lock:
            if _pool is None:
                _pool = httpx.Client(
                    base_url=settings.gcs_pulse_base_url,
                    timeout=_DEFAULT_TIMEOUT,
                    limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
                )
    return _pool


def close_client() -> None:
    """Release the pooled connections (called on app shutdown)."""
    global _pool
    with _pool_lock:
        if _pool is not None:
            _pool.close()
            _pool = None


# --- Short-lived read cache -------------------------------------------------
# This server runs in us-central1 while GCS Pulse sits near Korea, so every
# Pulse call is a trans-Pacific round trip — and the home dashboard makes
# several per load (room list, then each room's reservations). Repeat views within a few seconds/minutes reuse the answer.
# Writes made through DayFit drop the affected entries for that user, so their
# own changes always show up immediately.
_ROOMS_TTL = 600.0  # the room list itself practically never changes
_READ_TTL = 30.0  # reservations: other people's edits lag ≤ 30s

_cache: dict[tuple, tuple[float, object]] = {}
_cache_lock = Lock()


def _cached(key: tuple, ttl: float, fetch):
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
        if hit is not None and hit[0] > now:
            return copy.deepcopy(hit[1])
    value = fetch()
    with _cache_lock:
        _cache[key] = (now + ttl, value)
        if len(_cache) > 2000:  # bound memory on the 1 GB VM
            for k in [k for k, (exp, _) in _cache.items() if exp <= now]:
                del _cache[k]
    return copy.deepcopy(value)


def _invalidate(user: User, kind: str) -> None:
    with _cache_lock:
        for key in [k for k in _cache if k[0] == user.id and k[1] == kind]:
            del _cache[key]


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


def _auth_headers(user: User) -> dict[str, str]:
    if not user.gcs_pulse_api_token_encrypted:
        raise GcsPulseError(400, "GCS Pulse API 토큰이 등록되어 있지 않습니다")
    return {"Authorization": f"Bearer {decrypt_secret(user.gcs_pulse_api_token_encrypted)}"}


def _request(
    user: User, method: str, url: str, *, timeout: float = _DEFAULT_TIMEOUT, **kwargs
) -> httpx.Response:
    """Issue a request on the shared pool, as `user`.

    Transport-level failures become GcsPulseError: an unhandled ``httpx``
    exception escapes as a bare 500 from Starlette, which the browser then
    reports as a CORS error instead of the real reason.
    """
    headers = _auth_headers(user)
    try:
        return _pooled_client().request(method, url, headers=headers, timeout=timeout, **kwargs)
    except httpx.TimeoutException:
        raise GcsPulseError(
            504, "GCS Pulse 응답이 너무 오래 걸려 요청이 취소되었습니다. 잠시 후 다시 시도해 주세요."
        ) from None
    except httpx.HTTPError as exc:
        raise GcsPulseError(502, f"GCS Pulse에 연결하지 못했습니다: {exc}") from exc


def _raise_for_status(resp: httpx.Response) -> None:
    if resp.status_code >= 400:
        # GCS Pulse is itself a FastAPI service, so its error bodies are
        # usually `{"detail": "..."}`; unwrap that instead of forwarding raw
        # JSON text as the error message.
        detail = resp.text
        try:
            body = resp.json()
            if isinstance(body, dict) and isinstance(body.get("detail"), str):
                detail = body["detail"]
        except ValueError:
            pass
        raise GcsPulseError(resp.status_code, detail)


def list_all_own_snippets(user: User) -> list[dict]:
    """Every snippet the user wrote on GCS Pulse, for the one-off import.

    Pages until nothing new comes back rather than trusting the page size: the
    server may cap `limit`. An explicit start date is needed because Pulse
    defaults to the last 30 days.
    """
    found: dict[int, dict] = {}
    while True:
        params = {"scope": "own", "from_date": "2000-01-01", "limit": 200, "offset": len(found)}
        resp = _request(user, "GET", "/daily-snippets", params=params)
        _raise_for_status(resp)
        fresh = {i["id"]: i for i in resp.json().get("items", []) if i["id"] not in found}
        if not fresh:
            return list(found.values())
        found.update(fresh)


def get_token_usage(user: User) -> dict:
    resp = _request(user, "GET", "/users/me/token-usage")
    _raise_for_status(resp)
    return resp.json()


def list_meeting_rooms(user: User) -> list[dict]:
    def fetch():
        resp = _request(user, "GET", "/meeting-rooms")
        _raise_for_status(resp)
        return resp.json()

    return _cached((user.id, "rooms"), _ROOMS_TTL, fetch)


def list_room_reservations(user: User, room_id: int, date: str) -> list[dict]:
    def fetch():
        resp = _request(user, "GET", f"/meeting-rooms/{room_id}/reservations", params={"date": date})
        _raise_for_status(resp)
        return resp.json()

    return _cached((user.id, "reservations", room_id, date), _READ_TTL, fetch)


def create_room_reservation(user: User, room_id: int, start_at: str, end_at: str, purpose: str | None) -> dict:
    resp = _request(
        user,
        "POST",
        f"/meeting-rooms/{room_id}/reservations",
        json={"start_at": start_at, "end_at": end_at, "purpose": purpose},
    )
    _invalidate(user, "reservations")
    _raise_for_status(resp)
    return resp.json()


def cancel_room_reservation(user: User, reservation_id: int) -> None:
    # GCS Pulse's DELETE returns no body (204) — it
    # used to be treated as returning JSON here, which raised an unhandled
    # JSON-decode error on every cancel and silently aborted the whole
    # request (including the loop in recurring_reservation_service.cancel_rule,
    # which left the recurring rule stuck "active").
    resp = _request(user, "DELETE", f"/meeting-rooms/reservations/{reservation_id}")
    _invalidate(user, "reservations")
    _raise_for_status(resp)
