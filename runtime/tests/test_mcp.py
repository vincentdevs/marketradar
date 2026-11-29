import json
import os
import sys

import jsonschema
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def test_real_stdio_protocol_and_agent_flow(tmp_path):
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "marketradar.cli", "--db", str(tmp_path / "test.sqlite3"), "serve"],
        env=dict(os.environ),
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as client:
            init = await client.initialize()
            assert init.serverInfo.name == "MarketRadar" and "untrusted" in init.instructions
            tools = (await client.list_tools()).tools
            assert len(tools) == 19
            schemas = {t.name: t.outputSchema for t in tools}
            assert all(t.inputSchema and t.outputSchema for t in tools)
            assert all(len("mcp__marketradar__" + t.name) <= 64 for t in tools)

            async def call(name, args=None):
                result = await client.call_tool(name, args or {})
                assert result.structuredContent is not None
                assert json.loads(result.content[0].text) == result.structuredContent
                jsonschema.validate(result.structuredContent, schemas[name])
                return result

            status = await call("radar_status")
            assert status.structuredContent["data"]["database_ready"]
            assert status.structuredContent["data"]["accounts"] == 0
            empty = await call("radar_list_accounts")
            assert empty.structuredContent["data"] == []
            assert "radar_upsert_account" in empty.structuredContent["warnings"][0]
            source_input = {
                "name": "News",
                "kind": "rss",
                "account_id": "missing",
                "url": "https://example.com/feed",
            }
            no_account = await call("radar_add_source", {"source": source_input})
            assert no_account.isError
            assert no_account.structuredContent["error"]["code"] == "NOT_FOUND"
            assert "radar_upsert_account" in no_account.structuredContent["error"]["next_action"]
            await call("radar_get_profile")
            await call(
                "radar_configure", {"profile": {"offering": "Growth consulting", "include_terms": ["growth"]}}
            )
            result = await call(
                "radar_upsert_account", {"account": {"domain": "example.com", "name": "Example"}}
            )
            account_id = result.structuredContent["data"]["id"]
            accounts = await call("radar_list_accounts")
            assert accounts.structuredContent["data"][0]["id"] == account_id
            assert not accounts.structuredContent["warnings"]
            source = await call(
                "radar_add_source",
                {"source": {**source_input, "account_id": account_id}},
            )
            assert not source.isError
            source_id = source.structuredContent["data"]["id"]
            updated_source = source.structuredContent["data"]
            await call(
                "radar_update_source",
                {
                    "source_id": source_id,
                    "source": {
                        k: v
                        for k, v in updated_source.items()
                        if k in {"name", "kind", "account_id", "url", "signal_type"}
                    },
                },
            )
            scheduled = await call(
                "radar_set_schedule", {"source_id": source_id, "schedule": {"enabled": False}}
            )
            assert scheduled.structuredContent["warnings"]
            await call("radar_list_sources")
            await call("radar_run_due")
            await call("radar_list_runs")
            evidence = {
                "account_id": account_id,
                "signal_type": "hiring",
                "title": "Hiring growth lead",
                "summary": "Company job listing",
                "evidence_url": "https://example.com/job/1",
                "external_id": "1",
                "provider": "test",
            }
            imported = await call("radar_import_signals", {"signals": [evidence]})
            assert imported.structuredContent["data"]["inserted"] == 1
            listed = await call("radar_list_signals")
            sig = listed.structuredContent["data"][0]
            await call("radar_get_signal", {"signal_id": sig["id"]})
            reviewed = await call(
                "radar_review_signal", {"signal_id": sig["id"], "status": "qualified", "expected_version": 1}
            )
            assert reviewed.structuredContent["data"]["version"] == 2
            conflict = await call(
                "radar_review_signal", {"signal_id": sig["id"], "status": "dismissed", "expected_version": 1}
            )
            assert conflict.isError and conflict.structuredContent["error"]["code"] == "VERSION_CONFLICT"
            await call("radar_rank_accounts")
            await call("radar_account_brief", {"account_id": account_id})
            exported = await call("radar_export_signals")
            assert json.loads(exported.structuredContent["data"]["jsonl"])["id"] == sig["id"]
            missing = await call("radar_run_source", {"source_id": "missing"})
            assert missing.isError and missing.structuredContent["error"]["code"] == "NOT_FOUND"
            invalid = await client.call_tool("radar_list_signals", {"limit": 1000})
            assert invalid.isError
            assert invalid.structuredContent["error"]["code"] == "INVALID_ARGUMENTS"
            resources = (await client.list_resources()).resources
            assert {str(r.uri) for r in resources} == {"marketradar://guide", "marketradar://schemas"}
            guide = await client.read_resource("marketradar://guide")
            assert "MarketRadar" in guide.contents[0].text
            assert (await client.get_prompt("signal_triage")).messages
