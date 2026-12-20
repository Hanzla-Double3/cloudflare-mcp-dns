"""Runs the real MCP tools against an in-memory Cloudflare. No network, no token."""

import json
import os
import sys
import unittest

import httpx

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import main  # noqa: E402
from cloudflare import CloudflareClient  # noqa: E402
from config import Config  # noqa: E402
from mcp.client import Client  # noqa: E402

ZONES = {"example.com": "z1", "example.org": "z2", "private.test": "z3"}


class FakeCloudflare:
    def __init__(self):
        self.records = {z: [] for z in ZONES.values()}
        self.writes = 0
        self.next_id = 1

    def add(self, zone, **fields):
        record = {"id": f"r{self.next_id}", "ttl": 1, "proxied": False, **fields}
        self.next_id += 1
        self.records[zone].append(record)
        return record

    def __call__(self, request):
        assert request.headers["authorization"] == "Bearer token"
        path = request.url.path.removeprefix("/client/v4").strip("/").split("/")
        query = request.url.params
        if path == ["zones"]:
            return self.ok([{"id": i, "name": n} for n, i in ZONES.items() if n == query["name"]])
        rows = self.records[path[1]]
        if request.method == "GET":
            found = [r for r in rows if query.get("name", r["name"]) == r["name"] and query.get("type", r["type"]) == r["type"]]
            size, page = int(query.get("per_page", 100)), int(query.get("page", 1))
            return self.ok(found[(page - 1) * size : page * size], pages=-(-len(found) // size))
        self.writes += 1
        if request.method == "POST":
            return self.ok(self.add(path[1], **json.loads(request.content)))
        record = next(r for r in rows if r["id"] == path[3])
        if request.method == "DELETE":
            rows.remove(record)
        else:
            record.update(json.loads(request.content))
        return self.ok(record)

    @staticmethod
    def ok(result, pages=1):
        return httpx.Response(200, json={"success": True, "result": result, "result_info": {"total_pages": pages}})


class RecordTools(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.fake = FakeCloudflare()
        config = Config("token", "z1", "example.com", "https://cf.test/client/v4", ("example.com", "example.org"))
        original = main.CloudflareClient
        main.CloudflareClient = lambda c: CloudflareClient(c, transport=httpx.MockTransport(self.fake))
        self.addCleanup(setattr, main, "CloudflareClient", original)
        self.server = main.build_server(config)

    async def call(self, tool, **args):
        async with Client(self.server) as client:
            result = await client.call_tool(tool, args)
        if result.is_error:
            return {"success": False, "error": result.content[0].text}
        return result.structured_content or json.loads(result.content[0].text)

    async def refused(self, tool, text, **args):
        before = self.fake.writes
        result = await self.call(tool, **args)
        self.assertFalse(result["success"], result)
        self.assertIn(text, result["error"])
        self.assertEqual(self.fake.writes, before, "a refused call must not write")

    async def test_creates_every_type(self):
        for kind, name, content, extra in [
            ("a", "www", "192.0.2.1", {"proxied": True}),
            ("AAAA", "v6", "2001:DB8::1", {}),
            ("CNAME", "docs", "Target.example.net.", {}),
            ("MX", "@", "mx.example.net", {"priority": 10}),
            ("TXT", "_dmarc", "v=DMARC1; p=none", {}),
        ]:
            result = await self.call("create_dns_record", domain="example.com", record_type=kind, name=name, content=content, **extra)
            self.assertTrue(result["success"], result)
        by_type = {r["type"]: r for r in self.fake.records["z1"]}
        self.assertTrue(by_type["A"]["proxied"])
        self.assertEqual(by_type["AAAA"]["content"], "2001:db8::1")
        self.assertEqual(by_type["CNAME"]["content"], "target.example.net")
        self.assertEqual((by_type["MX"]["name"], by_type["MX"]["priority"]), ("example.com", 10))
        self.assertEqual((by_type["TXT"]["name"], by_type["TXT"]["content"]), ("_dmarc.example.com", '"v=DMARC1; p=none"'))

    async def test_other_domain_uses_its_own_zone(self):
        await self.call("create_dns_record", domain="Example.ORG", record_type="TXT", name="t.example.org", content="hi")
        self.assertEqual([r["name"] for r in self.fake.records["z2"]], ["t.example.org"])
        self.assertEqual(self.fake.records["z1"], [])

    async def test_domain_that_is_not_allowed(self):
        self.fake.add("z3", type="A", name="private.test", content="192.0.2.9")
        await self.refused("list_dns_records", "not allowed", domain="private.test")
        await self.refused("create_dns_record", "not allowed", domain="private.test", record_type="TXT", name="@", content="x")
        await self.refused("delete_dns_record", "not allowed", domain="private.test", record_type="A", name="@", current_content="192.0.2.9")

    async def test_bad_input(self):
        base = {"domain": "example.com", "name": "x"}
        for text, args in [
            ("IPv4", {"record_type": "A", "content": "2001:db8::1"}),
            ("IPv4", {"record_type": "A", "content": "host.example.net"}),
            ("priority", {"record_type": "MX", "content": "mx.example.net"}),
            ("priority", {"record_type": "A", "content": "192.0.2.1", "priority": 1}),
            ("not an IP", {"record_type": "MX", "content": "192.0.2.1", "priority": 1}),
            ("cannot be proxied", {"record_type": "TXT", "content": "x", "proxied": True}),
            ("ttl", {"record_type": "TXT", "content": "x", "ttl": 5}),
            ("unsupported", {"record_type": "NS", "content": "ns.example.net"}),
            ("one non-empty line", {"record_type": "TXT", "content": "a\nb"}),
        ]:
            with self.subTest(args):
                await self.refused("create_dns_record", text, **base, **args)
        await self.refused("create_dns_record", "invalid record name", domain="example.com", record_type="TXT", name="a..b", content="x")

    async def test_create_protects_existing_records(self):
        self.fake.add("z1", type="MX", name="example.com", content="mx.old.net", priority=10)
        self.fake.add("z1", type="TXT", name="example.com", content='"v=spf1 -all"')
        self.fake.add("z1", type="CNAME", name="docs.example.com", content="a.example.net")
        mx = {"domain": "example.com", "record_type": "MX", "name": "@", "content": "mx.new.net", "priority": 5}
        await self.refused("create_dns_record", "allow_additional", **mx)
        await self.refused("create_dns_record", "already exists", **{**mx, "content": "MX.old.net."})
        await self.refused("create_dns_record", "only have one", domain="example.com", record_type="TXT", name="@", content="v=spf1 mx -all")
        await self.refused("create_dns_record", "CNAME", domain="example.com", record_type="TXT", name="docs", content="x")
        await self.refused("create_dns_record", "CNAME", domain="example.com", record_type="CNAME", name="@", content="b.example.net")
        self.assertTrue((await self.call("create_dns_record", **mx, allow_additional=True))["success"])
        self.assertTrue((await self.call("create_dns_record", domain="example.com", record_type="TXT", name="@", content="site-check=1"))["success"])

    async def test_update_and_delete_need_the_current_content(self):
        self.fake.add("z1", type="MX", name="example.com", content="mx1.old.net", priority=10)
        self.fake.add("z1", type="MX", name="example.com", content="mx2.old.net", priority=20)
        at = {"domain": "example.com", "record_type": "MX", "name": "@"}
        await self.refused("update_dns_record", "nothing changed", **at, current_content="wrong.net", new_content="mx.new.net")
        await self.refused("update_dns_record", "nothing changed", **at, current_content="mx1.old.net", new_content="mx2.old.net")
        await self.refused("update_dns_record", "nothing to change", **at, current_content="mx1.old.net")
        await self.refused("delete_dns_record", "nothing deleted", **at, current_content="wrong.net")
        result = await self.call("update_dns_record", **at, current_content="mx1.old.net", new_content="mx.new.net", priority=5)
        self.assertEqual((result["before"]["content"], result["after"]["content"], result["after"]["priority"]), ("mx1.old.net", "mx.new.net", 5))
        self.assertTrue((await self.call("delete_dns_record", **at, current_content="mx2.old.net"))["success"])
        self.assertEqual([r["content"] for r in self.fake.records["z1"]], ["mx.new.net"])

    async def test_txt_matches_with_or_without_quotes(self):
        self.fake.add("z1", type="TXT", name="t.example.com", content='"hello world"')
        self.assertEqual((await self.call("list_dns_records", domain="example.com"))["records"][0]["content"], "hello world")
        self.assertTrue((await self.call("delete_dns_record", domain="example.com", record_type="TXT", name="t", current_content="hello world"))["success"])

    async def test_turning_the_proxy_on_resets_the_ttl(self):
        self.fake.add("z1", type="A", name="www.example.com", content="192.0.2.1", ttl=300)
        at = {"domain": "example.com", "record_type": "A", "name": "www", "current_content": "192.0.2.1"}
        self.assertEqual((await self.call("update_dns_record", **at, proxied=True))["after"]["ttl"], 1)
        await self.refused("update_dns_record", "ttl 1", **at, ttl=300)

    async def test_list_reads_every_page(self):
        for i in range(250):
            self.fake.add("z1", type="A", name=f"h{i}.example.com", content="192.0.2.1")
        self.assertEqual((await self.call("list_dns_records", domain="example.com"))["count"], 250)

    async def test_original_tools(self):
        self.assertTrue((await self.call("request_domain", subdomain="pos", ip_address="192.0.2.1"))["success"])
        self.assertFalse((await self.call("check_subdomain_availability", subdomain="pos"))["available"])
        self.assertEqual((await self.call("list_subdomains"))["count"], 1)
        self.fake.add("z1", type="TXT", name="pos.example.com", content='"keep"')
        await self.refused("release_subdomain", "delete_dns_record", subdomain="pos")
        self.fake.records["z1"].pop()
        self.assertTrue((await self.call("release_subdomain", subdomain="pos"))["success"])
        self.assertEqual(self.fake.records["z1"], [])


if __name__ == "__main__":
    unittest.main()
