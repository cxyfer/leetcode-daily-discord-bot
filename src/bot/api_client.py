import asyncio
import json
import logging
import math
import time
from urllib.parse import quote

import aiohttp

logger = logging.getLogger("api_client")


class ApiError(Exception):
    def __init__(self, status: int, detail: str):
        self.status = status
        self.detail = detail
        super().__init__(f"HTTP {status}: {detail}")


class ApiDailyNotFoundError(ApiError):
    def __init__(self, source: str, date: str | None = None):
        detail = f"No daily challenge found for source {source}"
        if date:
            detail += f" on {date}"
        super().__init__(404, detail)
        self.source = source
        self.date = date


class ApiProcessingError(Exception):
    def __init__(self, detail: str = "Resource is being processed", retry_after: float | None = None):
        self.detail = detail
        self.retry_after = retry_after
        super().__init__(detail)


class ApiIngestionRequiredError(Exception):
    def __init__(self, detail: str = "Resource requires scheduled or manual ingestion"):
        self.detail = detail
        super().__init__(detail)


class ApiNetworkError(Exception):
    def __init__(self, detail: str, *, is_timeout: bool = False):
        self.detail = detail
        self.is_timeout = is_timeout
        super().__init__(detail)


class ApiRateLimitError(Exception):
    def __init__(self, retry_after: float):
        self.retry_after = retry_after
        super().__init__(f"Rate limited, retry after {retry_after}s")


class ApiEmbeddingError(Exception):
    """HTTP 502 — embedding service unavailable."""

    def __init__(self, detail: str):
        self.detail = detail
        super().__init__(detail)


class ApiEmbeddingTimeoutError(Exception):
    """HTTP 504 — embedding computation timed out on the server."""

    def __init__(self, detail: str):
        self.detail = detail
        super().__init__(detail)


class OjApiClient:
    _TAGS_CACHE_TTL = 86400

    def __init__(self, base_url: str, token: str | None = None, timeout: int = 10):
        self._base_url = base_url.rstrip("/")
        self._token = token if token else None
        self._timeout = timeout
        self._session: aiohttp.ClientSession | None = None
        self._inflight: dict[str, asyncio.Future] = {}
        self._tags_cache: dict[str, tuple[float, list[str]]] = {}

    async def start(self):
        if self._session and not self._session.closed:
            return
        headers = {"Accept": "application/json"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        connector = aiohttp.TCPConnector(limit=50, limit_per_host=10, keepalive_timeout=30)
        base_url = self._base_url.rstrip("/") + "/"
        self._session = aiohttp.ClientSession(
            base_url=base_url,
            headers=headers,
            connector=connector,
            timeout=aiohttp.ClientTimeout(total=self._timeout),
        )
        logger.info("API client session started (base_url=%s)", self._base_url)

    async def close(self):
        if self._session and not self._session.closed:
            await self._session.close()
            logger.info("API client session closed")

    # -- HTTP layer --

    async def _do_request(self, method: str, path: str, **kwargs) -> dict | None:
        assert self._session, "Call start() before making requests"
        try:
            async with self._session.request(method, path, **kwargs) as resp:
                if resp.status == 200:
                    return await resp.json()
                if resp.status == 429:
                    retry_after = float(resp.headers.get("Retry-After", 5))
                    await asyncio.sleep(retry_after)
                    async with self._session.request(method, path, **kwargs) as retry_resp:
                        if retry_resp.status == 200:
                            return await retry_resp.json()
                        return await self._handle_error_response(retry_resp, path)
                return await self._handle_error_response(resp, path)
        except asyncio.TimeoutError as e:
            raise ApiNetworkError(str(e), is_timeout=True) from e
        except aiohttp.ClientError as e:
            raise ApiNetworkError(str(e)) from e

    async def _handle_error_response(self, resp: aiohttp.ClientResponse, path: str) -> None:
        status = resp.status
        is_similar_path = path == "similar" or path.startswith("similar/")
        if status == 404 and not is_similar_path:
            return None
        if status == 202:
            try:
                body = await resp.json()
            except Exception:
                raise ApiProcessingError("Invalid response body")
            detail = self._detail_from_body(body)
            retry_after: float | None = None
            raw_retry_after = body.get("retry_after") if isinstance(body, dict) else None
            if raw_retry_after is None:
                raw_retry_after = resp.headers.get("Retry-After")
            if raw_retry_after is not None and not isinstance(raw_retry_after, bool):
                try:
                    parsed_retry_after = float(raw_retry_after)
                    if math.isfinite(parsed_retry_after) and parsed_retry_after > 0:
                        retry_after = parsed_retry_after
                except (TypeError, ValueError):
                    retry_after = None
            if isinstance(body, dict):
                resp_status = body.get("status")
                job_started = body.get("job_started")
                if resp_status == "ingestion_required" or (job_started is False and resp_status != "fetching"):
                    raise ApiIngestionRequiredError(detail)
            raise ApiProcessingError(detail, retry_after=retry_after)
        if status == 429:
            retry_after = float(resp.headers.get("Retry-After", 5))
            raise ApiRateLimitError(retry_after)
        if status == 502 and is_similar_path:
            detail = await self._parse_detail(resp)
            raise ApiEmbeddingError(detail)
        if status == 504 and is_similar_path:
            detail = await self._parse_detail(resp)
            raise ApiEmbeddingTimeoutError(detail)
        detail = await self._parse_detail(resp)
        raise ApiError(status, detail)

    @staticmethod
    def _detail_from_body(body: object) -> str:
        if isinstance(body, dict):
            for key in ("detail", "title", "message"):
                value = body.get(key)
                if value is not None and value != "":
                    return str(value)
        return str(body)

    @staticmethod
    async def _parse_detail(resp: aiohttp.ClientResponse) -> str:
        try:
            body = await resp.json()
            return OjApiClient._detail_from_body(body)
        except Exception:
            return "Invalid response body"

    async def _request(self, method: str, path: str, *, timeout=None, **kwargs) -> dict | None:
        params = kwargs.get("params")
        json_body = kwargs.get("json")
        key = f"{method}:{path}"
        if params:
            sorted_params = "&".join(f"{k}={v}" for k, v in sorted(params.items()) if v is not None)
            key = f"{key}?{sorted_params}"
        if json_body is not None:
            key = f"{key}|{json.dumps(json_body, sort_keys=True)}"
        if timeout is not None:
            key = f"{key}|timeout={timeout.total}"

        if key in self._inflight:
            return await self._inflight[key]

        future: asyncio.Future = asyncio.get_event_loop().create_future()
        self._inflight[key] = future
        try:
            request_kwargs = kwargs.copy()
            if timeout is not None:
                request_kwargs["timeout"] = timeout
            result = await self._do_request(method, path, **request_kwargs)
            future.set_result(result)
            return result
        except BaseException as exc:
            future.set_exception(exc)
            raise
        finally:
            self._inflight.pop(key, None)

    # -- Public API --

    async def get_problem(self, source: str, id: str) -> dict | None:
        return await self._request("GET", f"problems/{quote(source)}/{quote(id)}")

    @staticmethod
    def _normalize_daily_response(response: dict, domain: str) -> dict:
        if isinstance(response.get("problems"), list) or "id" not in response:
            return response

        legacy_problem = {key: value for key, value in response.items() if key not in {"date", "domain"}}
        legacy_problem.setdefault("source", "leetcode")
        legacy_domain = response.get("domain") or domain
        logger.info("Normalizing oj-api-rs v0.4 daily response for domain %s", legacy_domain)
        return {
            "date": response.get("date"),
            "source": "leetcode.cn" if legacy_domain == "cn" else "leetcode.com",
            "problems": [legacy_problem],
        }

    async def get_daily(
        self,
        domain: str = "com",
        date: str | None = None,
        *,
        source: str | None = None,
        timeout: int | float | None = None,
    ) -> dict | None:
        params = {"source": source} if source else {"domain": domain}
        if date:
            params["date"] = date
        request_kwargs = {"timeout": aiohttp.ClientTimeout(total=timeout)} if timeout is not None else {}
        response = await self._request("GET", "daily", params=params, **request_kwargs)
        if source:
            if response is None:
                raise ApiDailyNotFoundError(source, date)
            if source in {"leetcode.com", "leetcode.cn"}:
                lc_domain = "cn" if source == "leetcode.cn" else "com"
                return self._normalize_daily_response(response, lc_domain)
            return response
        if response is None:
            return None
        return self._normalize_daily_response(response, domain)

    async def get_daily_by_source(
        self, source: str, date: str | None = None, *, timeout: int | float | None = None
    ) -> dict | None:
        params = {"source": source}
        if date:
            params["date"] = date
        request_kwargs = {"timeout": aiohttp.ClientTimeout(total=timeout)} if timeout is not None else {}
        return await self._request("GET", "daily", params=params, **request_kwargs)

    async def resolve(self, query: str) -> dict | None:
        return await self._request("GET", f"resolve/{quote(query, safe='')}")

    async def search_similar_by_id(
        self, source: str, id: str, top_k: int = 5, min_similarity: float = 0.7, timeout: int | None = None
    ) -> dict | None:
        params = {"limit": str(top_k), "threshold": str(min_similarity)}
        client_timeout = aiohttp.ClientTimeout(total=timeout) if timeout is not None else None
        return await self._request(
            "GET",
            f"similar/{quote(source)}/{quote(id)}",
            params=params,
            timeout=client_timeout,
        )

    async def search_similar_by_text(
        self,
        query: str,
        source: str | None = None,
        top_k: int = 5,
        min_similarity: float = 0.7,
        timeout: int | None = None,
    ) -> dict | None:
        payload: dict[str, str | int | float] = {"query": query, "limit": top_k, "threshold": min_similarity}
        if source:
            payload["source"] = source
        client_timeout = aiohttp.ClientTimeout(total=timeout) if timeout is not None else None
        return await self._request("POST", "similar", json=payload, timeout=client_timeout)

    @staticmethod
    def _list_total(response: dict) -> int:
        total = response.get("total")
        if total is None:
            total = (response.get("meta") or {}).get("total")
        return int(total or 0)

    @staticmethod
    def _list_items(response: dict) -> list:
        for key in ("results", "items", "data"):
            items = response.get(key)
            if isinstance(items, list):
                return items
        return []

    async def get_random_problem(
        self,
        *,
        source: str | None = None,
        difficulty: str | None = None,
        tags: str | None = None,
        rating_min: int | None = None,
        rating_max: int | None = None,
    ) -> dict | None:
        """Fetch a random problem via the native random endpoint."""
        if rating_min is not None and rating_max is not None and rating_min > rating_max:
            rating_min, rating_max = rating_max, rating_min

        params: dict[str, str | int] = {"count": 1}
        if source and source != "all":
            params["source"] = source
        if difficulty:
            params["difficulty"] = difficulty.lower() if difficulty in {"Easy", "Medium", "Hard"} else difficulty
        if tags:
            params["tags"] = tags
        if rating_min is not None:
            params["rating_min"] = rating_min
        if rating_max is not None:
            params["rating_max"] = rating_max

        response = await self._request("GET", "random", params=params)
        if not response:
            return None

        items = self._list_items(response)
        return items[0] if items else None

    async def get_tags(self, source: str) -> list[str]:
        """Fetch valid tags for a problem source using the current metadata route."""
        encoded_source = quote(source)
        try:
            response = await self._request("GET", f"problems/tags/{encoded_source}")
        except ApiError as e:
            if e.status == 400 and e.detail != "invalid source: tags":
                return []
            if e.status not in {400, 404}:
                raise
            response = None

        if response is None:
            logger.info("Falling back to oj-api-rs v0.4 tags endpoint for source %s", source)
            try:
                response = await self._request("GET", f"tags/{encoded_source}")
            except ApiError as e:
                if e.status in {400, 404}:
                    return []
                raise

        if not response or not isinstance(response, list):
            return []
        return response

    async def get_tags_cached(self, source: str) -> list[str]:
        """Return cached tags within TTL; on cache miss or expiry, call API with stale fallback."""
        now = time.time()
        cached = self._tags_cache.get(source)
        if cached is not None:
            ts, tags = cached
            if now - ts < self._TAGS_CACHE_TTL:
                return tags
        try:
            tags = await self.get_tags(source)
            self._tags_cache[source] = (now, tags)
            return tags
        except Exception as e:
            if cached is not None:
                logger.warning("Tags cache refresh failed for %s, using stale cache: %s", source, e)
                return cached[1]
            logger.warning("Tags cache miss and API failure for %s: %s", source, e)
            return []
