"""AnySearch unified search REST API engine.

Hits the public AnySearch endpoint (POST https://api.anysearch.com/v1/search)
exposed by the anysearch-ai/anysearch-mcp-server project. We send NO
Authorization header, which selects the anonymous, IP-rate-limited tier — no
API key or credentials of any kind are used.

Request:
  POST https://api.anysearch.com/v1/search
  Content-Type: application/json
  body: {"query": <q>, "max_results": <n clamped to 1..100>}

Response (200) JSON — the live API nests the list under ``data.results``:
  {"code": 0, "message": "success",
   "data": {"results": [{"title", "url", "description", "content", "score",
                         "quality_score", "signal_scores": {...}}]}}
We also tolerate a flat ``{"results": [...]}`` shape, and read ``published_at``
when the item carries it (the live payload often omits it).

Strategy:
  * This is a JSON POST API, so we OVERRIDE search() (the base class only
    knows how to GET an HTML page) and mirror the searx.py override idioms.
  * snippet is the longer of ``description`` / ``content`` (non-empty wins).
  * published_age is the ``YYYY-MM-DD`` date portion of ``published_at`` when
    present, else "".
  * supports_browser_fallback is False — a JSON API that returns nothing or
    malformed data is genuinely empty, so a headless re-render is pointless.

Caveats: the anonymous tier is IP rate-limited. Quota/auth failures
(HTTP 401/402/403/429) raise ``EngineKeyError`` with an actionable message so
a dead key or exhausted quota is not reported as a silent empty. Transport
errors, malformed JSON, and 5xx responses still return ``[]`` (5xx records
``diagnostics["http_status"]`` so the aggregator can report a refusal), so a
flaky endpoint never poisons the aggregator.
"""

from __future__ import annotations

from typing import Any

from curl_cffi.requests import AsyncSession
from curl_cffi.requests.exceptions import RequestException

from ..config import settings
from ..httpfetch import IMPERSONATE
from ..keystore import get_secret
from ..net import curl_proxy_kwargs
from .base import (
    Engine,
    EngineKeyError,
    SearchFilters,
    SearchResult,
)

_ENDPOINT = "https://api.anysearch.com/v1/search"

# Cap on the content-blob snippet fallback (chars). A SERP snippet is a teaser,
# not the page body; without a cap a single result can dump multiple KB.
_SNIPPET_CAP = 400


class AnySearchEngine(Engine):
    """AnySearch unified search REST API — anonymous (keyless), JSON POST."""

    name = "anysearch"
    needs_browser = False
    # JSON API: an empty/malformed response is genuinely empty, so don't waste
    # a Playwright render trying to "recover" it (see Engine.search fallback).
    supports_browser_fallback = False

    # Kept so the abstract contract is satisfied and so callers that compute a
    # cache key from build_url() get a stable string. The endpoint is constant;
    # the query/filters travel in the POST body, not the URL.
    def build_url(
        self, query: str, max_results: int, filters: SearchFilters | None = None
    ) -> str:
        return _ENDPOINT

    def parse(self, html: str) -> list[SearchResult]:
        # Unused on the POST/JSON path (search() is overridden), but the ABC
        # requires it. Never raises: an HTML/JSON blob arriving here can't be
        # mapped to AnySearch results, so we simply yield nothing.
        return []

    def _map_results(self, payload: Any) -> list[SearchResult]:
        """Map an AnySearch JSON payload into SearchResults. Never raises:
        any structural surprise yields ``[]`` so a malformed response can't
        poison the engine."""
        if not isinstance(payload, dict):
            return []
        # Live API nests results under data.results; tolerate a flat
        # {"results": [...]} as a fallback so a future API change can't break us.
        items = payload.get("results")
        if not isinstance(items, list):
            data = payload.get("data")
            if isinstance(data, dict):
                items = data.get("results")
        if not isinstance(items, list):
            return []

        results: list[SearchResult] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            title = (item.get("title") or "").strip()
            url = (item.get("url") or "").strip()
            if not title or not url:
                continue
            # snippet: prefer the API's dedicated short ``snippet``/``description``
            # summary; only fall back to the (often multi-KB) full-page ``content``
            # blob when neither is present, and cap that fallback so a single
            # result can't dump thousands of chars into the SERP list. The live
            # payload frequently omits ``description`` entirely, so the old
            # "longer of description/content" rule degenerated to dumping the
            # whole content blob as the snippet.
            snippet = (item.get("snippet") or item.get("description") or "").strip()
            if not snippet:
                snippet = (item.get("content") or "").strip()
                if len(snippet) > _SNIPPET_CAP:
                    snippet = snippet[:_SNIPPET_CAP].rstrip() + " …"
            published_age = self._date_portion(item.get("published_at"))
            results.append(
                SearchResult(
                    title=title,
                    url=url,
                    snippet=snippet,
                    engine=self.name,
                    rank=0,
                    published_age=published_age,
                    # published_at is a structured API date field.
                    published_age_confident=bool(published_age),
                )
            )
        return results

    @staticmethod
    def _date_portion(published_at: Any) -> str:
        """Return the ``YYYY-MM-DD`` prefix of an ISO ``published_at`` string,
        or "" when it's missing/empty/not a string."""
        if not isinstance(published_at, str):
            return ""
        s = published_at.strip()
        if not s:
            return ""
        # "2024-02-06T00:00:00Z" -> "2024-02-06"; tolerate a bare date too.
        return s.split("T", 1)[0]

    async def search(
        self,
        query: str,
        max_results: int,
        filters: SearchFilters | None = None,
        diagnostics: dict[str, Any] | None = None,
    ) -> list[SearchResult]:
        # AnySearch caps max_results at 100 and rejects < 1; clamp defensively.
        clamped = max(1, min(max_results, 100))

        # Optional key: anonymous works keyless (lower limits); a configured key
        # (admin UI / SEARCH_MCP_ANYSEARCH_API_KEY) raises the rate limit/quota.
        headers = {"Content-Type": "application/json"}
        key = get_secret("anysearch_api_key")
        if key:
            headers["Authorization"] = f"Bearer {key}"

        results: list[SearchResult] = []
        status: int | None = None
        try:
            async with AsyncSession(
                impersonate=IMPERSONATE,
                timeout=settings.request_timeout,
                allow_redirects=True,
                headers=headers,
                **curl_proxy_kwargs(self.name),
            ) as client:
                resp = await client.post(
                    _ENDPOINT,
                    json={"query": query, "max_results": clamped},
                )
                status = resp.status_code
                if status == 200:
                    try:
                        payload = resp.json()
                    except Exception:
                        # Malformed JSON: never-raise contract -> empty.
                        payload = None
                    if payload is not None:
                        results = self._map_results(payload)
        except RequestException:
            results = []
        except Exception:
            results = []

        # A quota/auth refusal is a different signal from "no matches": raise
        # it into the aggregator's errors map instead of silently returning an
        # empty list. 5xx still returns [] but leaves the status for the
        # aggregator's refused-engine report; transport errors stay silent.
        if not results and status is not None and status >= 400:
            if diagnostics is not None:
                diagnostics.setdefault("http_status", {})[self.name] = status
            if status == 402:
                raise EngineKeyError(
                    "anysearch: free quota exhausted (HTTP 402). Register an API "
                    "key at https://anysearch.com/console/api-keys and set "
                    "SEARCH_MCP_ANYSEARCH_API_KEY."
                )
            if status in (401, 403, 429):
                raise EngineKeyError(
                    f"anysearch: the API refused the request (HTTP {status}). "
                    "Check the configured key or retry later."
                )

        # We override search(), so the shared tail contract (post-filter +
        # diagnostics + rank) must be applied explicitly — see
        # Engine.finalize_results.
        return self.finalize_results(results, filters, max_results, diagnostics)
