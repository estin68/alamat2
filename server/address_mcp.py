"""Expose the Alamat HTTP resolver as a read-only MCP stdio tool."""

import asyncio
import json
import os
from pathlib import Path

import httpx
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import Tool, ToolAnnotations

from address_checker import CHECK_ROUTE
from address_resolver import ROUTE

CONTRACT = Path(__file__).resolve().parent.parent / "docs" / "address-resolver.openapi.json"
TOOL_NAME = "resolve_address"


def service_url(endpoint):
    url = httpx.URL(endpoint)
    local = url.host in {"127.0.0.1", "localhost", "::1"}
    if url.username or url.password or not url.host or (url.scheme != "https" and not (local and url.scheme == "http")):
        raise ValueError("Use an HTTPS resolver URL or a loopback HTTP URL.")
    return url


def create_server(endpoint, token, checker_endpoint=None):
    url = service_url(endpoint)
    checker = service_url(checker_endpoint) if checker_endpoint else url.copy_with(
        path=url.path.removesuffix(ROUTE) + CHECK_ROUTE if url.path.endswith(ROUTE) else CHECK_ROUTE,
    )
    contract = json.loads(CONTRACT.read_text(encoding="utf-8"))
    schemas = contract["components"]["schemas"]
    server = Server("alamat")
    tools = {
        TOOL_NAME: (url, ROUTE, "ResolveRequest", "ResolveResult"),
        "check_address": (checker, CHECK_ROUTE, "CheckRequest", "CheckResult"),
    }

    @server.list_tools()
    async def list_tools():
        return [Tool(
            name=name,
            description=contract["paths"][route]["post"]["description"],
            inputSchema=schemas[request],
            outputSchema=schemas[result],
            annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=route == CHECK_ROUTE),
        ) for name, (_, route, request, result) in tools.items()]

    @server.call_tool()
    async def call_tool(name, arguments):
        if name not in tools:
            raise ValueError("Unknown tool.")
        try:
            async with httpx.AsyncClient(timeout=10, trust_env=False, follow_redirects=False) as client:
                response = await client.post(tools[name][0], headers={"Authorization": f"Bearer {token}"}, json=arguments)
                response.raise_for_status()
                return response.json()
        except httpx.HTTPStatusError as error:
            raise RuntimeError(f"Alamat resolver returned HTTP {error.response.status_code}.") from None
        except (httpx.RequestError, ValueError):
            raise RuntimeError("Alamat resolver is unavailable.") from None

    return server


async def main():
    token = os.environ.get("ALAMAT_RESOLVER_TOKEN", "").strip()
    if not token:
        raise SystemExit("Set ALAMAT_RESOLVER_TOKEN before starting the MCP server.")
    endpoint = os.environ.get("ALAMAT_RESOLVER_URL") or f"http://127.0.0.1:8101{ROUTE}"
    server = create_server(endpoint, token, os.environ.get("ALAMAT_CHECKER_URL"))
    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())
