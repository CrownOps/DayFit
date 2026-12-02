"""GCS Pulse 클라이언트: 커넥션 풀, 자격 증명, 오류 변환."""
from types import SimpleNamespace

import httpx
import pytest

from app.core.security import encrypt_secret
from app.services import gcs_pulse_client as gcs


class FakeClient:
    """공유 커넥션 풀(`_pooled_client()`) 자리."""

    def __init__(self, response: httpx.Response | Exception):
        self._response = response
        self.calls: list[tuple[str, str, dict]] = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if isinstance(self._response, Exception):
            raise self._response
        return self._response


@pytest.fixture
def pulse_user():
    """GCS Pulse 토큰이 등록된 사용자."""
    return SimpleNamespace(gcs_pulse_api_token_encrypted=encrypt_secret("test-token"))


@pytest.fixture
def fake_pulse(monkeypatch):
    def _install(response):
        client = FakeClient(response)
        monkeypatch.setattr(gcs, "_pooled_client", lambda: client)
        return client

    return _install


# ---- 커넥션 풀 --------------------------------------------------------------


def test_connections_are_pooled_across_calls():
    """호출마다 클라이언트를 새로 만들면 매번 TLS 핸드셰이크를 다시 한다."""
    gcs.close_client()
    try:
        first = gcs._pooled_client()
        assert gcs._pooled_client() is first, "커넥션 풀을 재사용해야 한다"
    finally:
        gcs.close_client()


def test_close_client_releases_the_pool():
    gcs._pooled_client()
    gcs.close_client()
    assert gcs._pool is None


def test_credentials_go_per_request_not_on_the_shared_client(fake_pulse, pulse_user):
    """풀은 사용자 간에 공유되므로 토큰이 클라이언트에 붙으면 안 된다."""
    client = fake_pulse(httpx.Response(200, json={}))

    gcs.get_token_usage(pulse_user)

    _, _, kwargs = client.calls[0]
    assert kwargs["headers"] == {"Authorization": "Bearer test-token"}


def test_missing_token_fails_before_any_request(fake_pulse):
    client = fake_pulse(httpx.Response(200, json={}))
    tokenless = SimpleNamespace(gcs_pulse_api_token_encrypted=None)

    with pytest.raises(gcs.GcsPulseError) as excinfo:
        gcs.get_token_usage(tokenless)

    assert excinfo.value.status_code == 400
    assert client.calls == [], "토큰이 없으면 요청을 보내지 않아야 한다"


def test_timeout_becomes_a_readable_error(fake_pulse, pulse_user):
    """처리 안 된 httpx 예외는 500이 되고, 브라우저에는 CORS 오류로 보인다."""
    fake_pulse(httpx.ReadTimeout("too slow"))

    with pytest.raises(gcs.GcsPulseError) as excinfo:
        gcs.get_token_usage(pulse_user)

    assert excinfo.value.status_code == 504


def test_connection_failure_becomes_a_readable_error(fake_pulse, pulse_user):
    fake_pulse(httpx.ConnectError("no route"))

    with pytest.raises(gcs.GcsPulseError) as excinfo:
        gcs.get_token_usage(pulse_user)

    assert excinfo.value.status_code == 502


def test_upstream_error_detail_is_unwrapped(fake_pulse, pulse_user):
    fake_pulse(httpx.Response(400, json={"detail": "토큰이 만료되었습니다"}))

    with pytest.raises(gcs.GcsPulseError) as excinfo:
        gcs.get_token_usage(pulse_user)

    assert excinfo.value.status_code == 400
    assert excinfo.value.detail == "토큰이 만료되었습니다"
