from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest

from bot.api_client import (
    ApiError,
    ApiIngestionRequiredError,
    ApiProcessingError,
    OjApiClient,
)


class _FakeResponseContext:
    def __init__(self, response):
        self._response = response

    async def __aenter__(self):
        return self._response

    async def __aexit__(self, exc_type, exc, tb):
        return False


def _make_response(status: int, payload=None, *, json_exc: Exception | None = None, headers: dict | None = None):
    resp = MagicMock()
    resp.status = status
    resp.headers = headers or {}
    if json_exc is not None:
        resp.json = AsyncMock(side_effect=json_exc)
    else:
        resp.json = AsyncMock(return_value=payload)
    return resp


def _make_client_with_response(resp) -> OjApiClient:
    api = OjApiClient("http://test")
    session = MagicMock()
    session.closed = False
    session.request = MagicMock(return_value=_FakeResponseContext(resp))
    api._session = session
    return api


@pytest.mark.asyncio
async def test_get_daily_by_source_without_date_returns_raw_envelope():
    envelope = {
        "date": "2026-06-03",
        "source": "sheep",
        "problems": [
            {"id": "CF2000A", "source": "codeforces", "title": "Problem A"},
            {"id": "CF2000B", "source": "codeforces", "title": "Problem B"},
        ],
    }
    resp = _make_response(200, envelope)
    api = _make_client_with_response(resp)

    with patch.object(api, "_normalize_daily_response") as normalize_mock:
        result = await api.get_daily_by_source("sheep")

    assert result == envelope
    normalize_mock.assert_not_called()
    api._session.request.assert_called_once_with(
        "GET",
        "daily",
        params={"source": "sheep"},
    )


@pytest.mark.asyncio
async def test_get_daily_by_source_with_date_passes_date_param():
    envelope = {
        "date": "2026-06-02",
        "source": "0x3f",
        "problems": [{"id": "CF1999C", "source": "codeforces", "title": "Showering"}],
    }
    resp = _make_response(200, envelope)
    api = _make_client_with_response(resp)

    result = await api.get_daily_by_source("0x3f", "2026-06-02")

    assert result == envelope
    api._session.request.assert_called_once_with(
        "GET",
        "daily",
        params={"source": "0x3f", "date": "2026-06-02"},
    )


@pytest.mark.asyncio
async def test_get_daily_by_source_returns_none_on_404():
    resp = _make_response(404, {"title": "Not Found", "detail": "No daily challenge for date"})
    api = _make_client_with_response(resp)

    result = await api.get_daily_by_source("0x3f", "2026-06-06")

    assert result is None
    api._session.request.assert_called_once_with(
        "GET",
        "daily",
        params={"source": "0x3f", "date": "2026-06-06"},
    )


@pytest.mark.asyncio
async def test_get_daily_by_source_raises_api_error_on_400():
    resp = _make_response(400, {"title": "Bad Request", "detail": "invalid source"})
    api = _make_client_with_response(resp)

    with pytest.raises(ApiError) as exc_info:
        await api.get_daily_by_source("unknown")

    assert exc_info.value.status == 400
    assert exc_info.value.detail == "invalid source"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"detail": "detail msg", "title": "title msg", "message": "message msg"}, "detail msg"),
        ({"detail": None, "title": "title msg", "message": "message msg"}, "title msg"),
        ({"detail": "", "title": None, "message": "message msg"}, "message msg"),
        (
            {
                "status": "ingestion_required",
                "message": "additional daily source requires scheduled or manual ingestion",
            },
            "additional daily source requires scheduled or manual ingestion",
        ),
        ({"status": "fetching", "retry_after": 30}, "{'status': 'fetching', 'retry_after': 30}"),
        (["unexpected"], "['unexpected']"),
    ],
)
async def test_parse_detail_fallback_chain(payload, expected):
    resp = _make_response(400, payload)

    detail = await OjApiClient._parse_detail(resp)

    assert detail == expected


@pytest.mark.asyncio
async def test_parse_detail_invalid_json():
    resp = _make_response(500, json_exc=ValueError("invalid json"))

    detail = await OjApiClient._parse_detail(resp)

    assert detail == "Invalid response body"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "expected_detail"),
    [
        ({"status": "fetching", "retry_after": 30}, "{'status': 'fetching', 'retry_after': 30}"),
        ({"detail": "Fetching daily problem"}, "Fetching daily problem"),
        ({"status": "fetching", "job_started": False, "message": "still fetching"}, "still fetching"),
    ],
)
async def test_http_202_fetching_or_legacy_raises_processing_error(payload, expected_detail):
    resp = _make_response(202, payload)
    api = _make_client_with_response(resp)

    with pytest.raises(ApiProcessingError) as exc_info:
        await api.get_daily_by_source("sheep")

    assert exc_info.value.detail == expected_detail
    assert resp.json.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "expected_detail"),
    [
        (
            {
                "status": "ingestion_required",
                "retry_after": 30,
                "job_started": False,
                "message": "additional daily source requires scheduled or manual ingestion",
            },
            "additional daily source requires scheduled or manual ingestion",
        ),
        ({"status": "ingestion_required"}, "{'status': 'ingestion_required'}"),
        ({"job_started": False, "message": "missing tencent docs token"}, "missing tencent docs token"),
    ],
)
async def test_http_202_ingestion_required_raises_ingestion_required_error(payload, expected_detail):
    resp = _make_response(202, payload)
    api = _make_client_with_response(resp)

    with pytest.raises(ApiIngestionRequiredError) as exc_info:
        await api.get_daily_by_source("0x3f")

    assert exc_info.value.detail == expected_detail
    assert str(exc_info.value) == expected_detail
    assert resp.json.await_count == 1


@pytest.mark.asyncio
async def test_http_202_invalid_json_raises_processing_error():
    resp = _make_response(202, json_exc=ValueError("bad json"))
    api = _make_client_with_response(resp)

    with pytest.raises(ApiProcessingError) as exc_info:
        await api.get_daily_by_source("0x3f")

    assert exc_info.value.detail == "Invalid response body"
    assert resp.json.await_count == 1


@pytest.mark.asyncio
async def test_manual_source_daily_requests_preserve_session_timeout():
    api = OjApiClient("https://example.test/api/v1", timeout=10)
    api._do_request = AsyncMock(return_value={"date": "2026-06-09", "source": "sheep", "problems": []})

    await api.get_daily(source="sheep")

    assert api._do_request.await_count == 1
    assert "timeout" not in api._do_request.await_args.kwargs


@pytest.mark.asyncio
async def test_explicit_source_daily_timeout_override_is_forwarded():
    api = OjApiClient("https://example.test/api/v1", timeout=10)
    api._do_request = AsyncMock(return_value={"date": "2026-06-09", "source": "sheep", "problems": []})

    await api.get_daily(source="sheep", timeout=25)

    assert api._do_request.await_count == 1
    timeout = api._do_request.await_args.kwargs["timeout"]
    assert isinstance(timeout, aiohttp.ClientTimeout)
    assert timeout.total == 25


@pytest.mark.asyncio
async def test_http_202_extracts_retry_after_from_body_or_header():
    resp_body = _make_response(
        202,
        {"status": "fetching", "job_started": True, "retry_after": 30, "detail": "fetching upstream"},
    )
    api = _make_client_with_response(resp_body)
    with pytest.raises(ApiProcessingError) as exc_info:
        await api.get_daily_by_source("sheep")
    assert exc_info.value.retry_after == 30.0

    resp_header = _make_response(
        202,
        {"status": "fetching", "detail": "fetching upstream"},
        headers={"Retry-After": "45"},
    )
    api_header = _make_client_with_response(resp_header)
    with pytest.raises(ApiProcessingError) as exc_header:
        await api_header.get_daily_by_source("0x3f")
    assert exc_header.value.retry_after == 45.0
