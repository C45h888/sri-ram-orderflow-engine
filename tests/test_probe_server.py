"""Probe HTTP host contract after the raw/tooling path was retired."""

from __future__ import annotations

import unittest

from aiohttp.test_utils import TestClient, TestServer

from market_service.commands import probe_server
from market_service.runtime import probe


class RawRouteRemovalTests(unittest.IsolatedAsyncioTestCase):
    def test_raw_read_implementation_is_gone(self):
        self.assertFalse(hasattr(probe, "raw_read"))

    async def test_raw_http_route_is_not_registered(self):
        app = probe_server.create_app()
        async with TestClient(TestServer(app)) as client:
            response = await client.post(
                "/raw/ns.read", json={"namespace": "substrate.tape"})
            self.assertEqual(response.status, 404)

    async def test_bounded_tool_route_remains_registered(self):
        app = probe_server.create_app()
        async with TestClient(TestServer(app)) as client:
            response = await client.post(
                "/tool/ns.read", json={"namespace": "inference.latest"})
            self.assertEqual(response.status, 200)
            self.assertEqual((await response.json())["status"], "refused")


if __name__ == "__main__":
    unittest.main()
