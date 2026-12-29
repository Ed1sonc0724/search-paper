"""Offline regression for DOI traversal (no API keys/network)."""
import unittest
from unittest.mock import patch, AsyncMock

import httpx

import sources
from config import Config
from models import Paper


class CrossrefDepthTest(unittest.IsolatedAsyncioTestCase):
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


if __name__ == "__main__":
    unittest.main()
