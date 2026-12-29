"""Offline regression for DOI traversal (no API keys/network)."""
import asyncio
import contextlib
import io
import unittest
from unittest.mock import patch, AsyncMock

import httpx

import sources
from config import Config
from models import Paper


class CrossrefDepthTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # Speed up offline retries without changing the production defaults.
        patches = patch.multiple(sources, _CROSSREF_LOOKUP_GAP=0.0,
                                 _CROSSREF_QUERY_GAP=0.0, _CROSSREF_BACKOFF=0.0)
        patches.start()
        self.addCleanup(patches.stop)

    def transport(self, handler):
        real_client = httpx.AsyncClient
        return patch("sources.httpx.AsyncClient",
                     side_effect=lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))

    async def test_reference_expansion(self):
        requests = []
        seed = "10.1234/seed"
        child = "10.1234/child"

        def handler(request):
            requests.append(request)
            if request.url.path.endswith(seed):
                return httpx.Response(200, json={"message": {"reference": [{"DOI": child}, {"unstructured": "no DOI"}]}})
            if request.url.path.endswith(child):
                return httpx.Response(200, json={"message": {"DOI": child, "title": ["Child paper"]}})
            return httpx.Response(404)

        real_client = httpx.AsyncClient
        with patch("sources.httpx.AsyncClient", side_effect=lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw)):
            with patch.object(sources, "search_all_sources", new=AsyncMock(return_value={"CrossRef": [Paper(title="Seed paper", authors=[], doi=seed)]})):
                result = await sources.deep_search("test", Config(), depth=2)
        self.assertEqual([r.url.path for r in requests], ["/works/" + seed, "/works/" + child])
        self.assertTrue(all("SearchPapersApp" in r.headers.get("User-Agent", "") for r in requests))
        self.assertEqual([(p.doi, p.depth) for p in result["引用文献 (深度2)"]], [(child, 2)])

    async def test_list_query_keeps_valid_records(self):
        requests = []

        def handler(request):
            requests.append(request)
            return httpx.Response(200, json={"message": {"items": [
                {"title": [], "DOI": "10.1234/bad"},
                {"title": ["<i>Valid</i>"], "DOI": "10.1234/VALID", "abstract": None,
                 "issued": {"date-parts": [[2026]]}, "editor": [{"name": "Research group"}],
                 "series-title": [], "link": None, "is-referenced-by-count": "8"},
            ]}})

        with self.transport(handler), contextlib.redirect_stdout(io.StringIO()) as log:
            result = await sources.CrossRefSource().search("test", max_results=2)
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].url.params["rows"], "2")
        self.assertEqual([(p.title, p.doi, p.year, p.authors, p.citation_count) for p in result],
                         [("Valid", "10.1234/valid", 2026, ["Research group"], 8)])
        self.assertIn("无标题", log.getvalue())

    async def test_depth_three_deduplicates_cycle(self):
        accessed = []
        def handler(request):
            doi = request.url.path.removeprefix("/works/")
            accessed.append(doi)
            messages = {
                "10.1234/seed": {"reference": [{"DOI": "10.1234/child"}]},
                "10.1234/child": {"title": ["Child"], "reference": [{"DOI": "10.1234/SEED"}, {"DOI": "10.1234/grandchild"}]},
                "10.1234/grandchild": {"title": ["Grandchild"]},
            }
            return httpx.Response(200, json={"message": messages[doi]})
        with self.transport(handler), patch.object(sources, "search_all_sources", new=AsyncMock(return_value={"CrossRef": [Paper(title="Seed", authors=[], doi="10.1234/seed")]})):
            result = await sources.deep_search("test", Config(), depth=3)
        self.assertEqual(accessed, ["10.1234/seed", "10.1234/child", "10.1234/child", "10.1234/grandchild"])
        self.assertEqual([p.doi for p in result["引用文献 (深度3)"]], ["10.1234/grandchild"])

    async def test_rate_limit_then_success(self):
        attempts = []

        def handler(request):
            attempts.append(request)
            if len(attempts) == 1:
                return httpx.Response(429, headers={"Retry-After": "0"})
            return httpx.Response(200, json={"message": {"reference": [{"DOI": "10.1234/CHILD"}]}})

        with self.transport(handler):
            result = await sources.fetch_references_by_doi("https://doi.org/10.1234/SEED")
        self.assertEqual(result, ["10.1234/child"])
        self.assertEqual(len(attempts), 2)

    async def test_timeout_then_success(self):
        attempts = []

        def handler(request):
            attempts.append(request)
            if len(attempts) == 1:
                raise httpx.ReadTimeout("simulated timeout", request=request)
            return httpx.Response(200, json={"message": {"DOI": "10.1234/child", "title": ["Child"], "author": None, "abstract": None, "container-title": [], "series-title": []}})

        with self.transport(handler):
            result = await sources.fetch_paper_by_doi("10.1234/child")
        self.assertEqual(result.title, "Child")
        self.assertEqual(len(attempts), 2)

    async def test_repeated_429_retains_successful_branches_with_warning(self):
        requests = []
        failed = "10.1234/failed"
        seed = "10.1234/seed"
        child = "10.1234/child"

        def handler(request):
            doi = request.url.path.removeprefix("/works/")
            requests.append(doi)
            if doi == failed:
                return httpx.Response(429)
            if doi == seed:
                return httpx.Response(200, json={"message": {"reference": [{"DOI": child}, {"DOI": child.upper()}, {"DOI": None}, {"DOI": "not-a-doi"}, {}]}})
            return httpx.Response(200, json={"message": {"DOI": child, "title": ["Child"]}})

        log = io.StringIO()
        with self.transport(handler), contextlib.redirect_stdout(log):
            with patch.object(sources, "search_all_sources", new=AsyncMock(return_value={"CrossRef": [
                Paper(title="Failed seed", authors=[], doi=failed),
                Paper(title="Good seed", authors=[], doi=seed),
            ]})):
                result = await sources.deep_search("test", Config(), depth=2)
        self.assertEqual(requests.count(failed), 3)
        self.assertEqual(requests.count(child), 1)
        self.assertEqual(len(result["CrossRef"]), 2)
        self.assertEqual([p.doi for p in result["引用文献 (深度2)"]], [child])
        self.assertIn("HTTP 429", log.getvalue())
        self.assertIn("部分结果", log.getvalue())

    async def test_long_retry_after_is_honored_without_hanging_queue(self):
        attempts = []

        def handler(request):
            attempts.append(request)
            return httpx.Response(429, headers={"Retry-After": "120"})

        with self.transport(handler), contextlib.redirect_stdout(io.StringIO()) as log:
            result = await asyncio.gather(sources.fetch_references_by_doi("10.1234/a"),
                                          sources.fetch_references_by_doi("10.1234/b"))
        self.assertEqual(result, [[], []])
        self.assertEqual(len(attempts), 1)
        self.assertIn("较长冷却时间", log.getvalue())

    async def test_proxy_dependency_error_keeps_partial_results(self):
        with patch("sources.httpx.AsyncClient", side_effect=ImportError("SOCKS proxy dependency")), contextlib.redirect_stdout(io.StringIO()) as log:
            self.assertEqual(await sources.fetch_references_by_doi("10.1234/seed"), [])
            self.assertIsNone(await sources.fetch_paper_by_doi("10.1234/seed"))
        self.assertIn("ImportError", log.getvalue())

    async def test_403_stops_queued_requests(self):
        attempts = []

        def handler(request):
            attempts.append(request)
            return httpx.Response(403)

        with self.transport(handler), contextlib.redirect_stdout(io.StringIO()) as log:
            result = await asyncio.gather(sources.fetch_references_by_doi("10.1234/a"),
                                          sources.fetch_references_by_doi("10.1234/b"))
        self.assertEqual(result, [[], []])
        self.assertEqual(len(attempts), 1)
        self.assertIn("HTTP 403", log.getvalue())

    async def test_no_references_is_not_an_error(self):
        with self.transport(lambda request: httpx.Response(200, json={"message": {"reference": []}})), contextlib.redirect_stdout(io.StringIO()) as log:
            result = await sources.fetch_references_by_doi("10.1234/seed")
        self.assertEqual(result, [])
        self.assertEqual(log.getvalue(), "")

    async def test_permanent_404_no_retry(self):
        attempts = []

        def handler(request):
            attempts.append(request)
            return httpx.Response(404)

        with self.transport(handler), contextlib.redirect_stdout(io.StringIO()) as log:
            result = await sources.fetch_paper_by_doi("10.1234/missing")
        self.assertIsNone(result)
        self.assertEqual(len(attempts), 1)
        self.assertIn("HTTP 404", log.getvalue())

    async def test_malformed_reference_payload_is_reported(self):
        with self.transport(lambda request: httpx.Response(200, json={"message": {"reference": "bad"}})), contextlib.redirect_stdout(io.StringIO()) as log:
            result = await sources.fetch_references_by_doi("10.1234/seed")
        self.assertEqual(result, [])
        self.assertIn("不是列表", log.getvalue())

    async def test_concurrent_calls_are_serialized_and_paced(self):
        active = 0
        peak = 0
        starts = []

        async def handler(request):
            nonlocal active, peak
            starts.append(asyncio.get_running_loop().time())
            active += 1
            peak = max(active, peak)
            await asyncio.sleep(0.005)
            active -= 1
            return httpx.Response(200, json={"message": {"reference": []}})

        with self.transport(handler), patch.object(sources, "_CROSSREF_LOOKUP_GAP", 0.025):
            await asyncio.gather(*(sources.fetch_references_by_doi(f"10.1234/{i}") for i in range(4)))
        self.assertEqual(peak, 1)
        self.assertEqual(len(starts), 4)
        self.assertTrue(all(b - a >= 0.022 for a, b in zip(starts, starts[1:])))

    async def test_retry_after_http_date_and_header_rate(self):
        from email.utils import formatdate
        with patch.object(sources.time, "time", return_value=100.0):
            self.assertEqual(sources._retry_after_seconds(formatdate(104, usegmt=True)), 4.0)
        self.assertIsNone(sources._retry_after_seconds("bad"))
        self.assertIsNone(sources._retry_after_seconds("nan"))
        response = httpx.Response(200, headers={"X-Rate-Limit-Limit": "2", "X-Rate-Limit-Interval": "1s"})
        self.assertAlmostEqual(sources._crossref_header_gap(response), 0.525)


if __name__ == "__main__":
    unittest.main()
