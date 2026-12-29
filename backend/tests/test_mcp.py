import asyncio
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

import pytest
import httpx
from mcp import Client, StdioServerParameters
from mcp.types import ImageContent

from mcp_server import server


def test_mcp_protocol_tools_are_typed_and_operational(monkeypatch: pytest.MonkeyPatch) -> None:
    job_id, render_id, project_id = uuid4(), uuid4(), uuid4()
    calls: list[tuple] = []

    def fake_api(method, path, *, params=None, payload=None, image=False):
        calls.append((method, path, payload, image))
        if image:
            from mcp.server.mcpserver import Image
            return Image(data=b"\xff\xd8\xff\xd9", format="jpeg")
        if path == "/api/health":
            return {"status": "ok", "database": "ready"}
        return {"id": str(job_id), "state": "QUEUED"}

    monkeypatch.setattr(server, "_api", fake_api)

    async def run() -> None:
        async with Client(server.mcp) as client:
            tools = (await client.list_tools()).tools
            names = {tool.name for tool in tools}
            assert {"clipforge_health", "clipforge_start_stream_job", "clipforge_save_edit_plan",
                    "clipforge_get_clip_contact_sheet"}.issubset(names)
            assert next(tool for tool in tools if tool.name == "clipforge_save_edit_plan").input_schema["properties"]["expected_version"]["minimum"] == 0
            result = await client.call_tool("clipforge_health")
            assert not result.is_error
            assert result.structured_content["status"] == "ok"
            rejected = await client.call_tool("clipforge_start_stream_job", {"source_uri": "C:/owned.mp4"})
            assert rejected.is_error and "Confirm rights" in rejected.content[0].text
            created = await client.call_tool("clipforge_start_stream_job", {
                "source_uri": "C:/owned.mp4", "rights_confirmed": True,
            })
            assert not created.is_error
            paused = await client.call_tool("clipforge_pause_stream_job", {"job_id": str(job_id)})
            assert not paused.is_error
            sheet = await client.call_tool("clipforge_get_clip_contact_sheet", {"render_id": str(render_id)})
            assert not sheet.is_error and any(isinstance(item, ImageContent) for item in sheet.content)
            edited = await client.call_tool("clipforge_apply_edit_patch", {
                "project_id": str(project_id), "expected_version": 1,
                "operations": [{"operation": "set_caption_style", "font_size": 42}],
                "reason": "Reduce captions",
            })
            assert not edited.is_error

    asyncio.run(run())
    assert ("POST", "/api/jobs", {"source_uri": "C:/owned.mp4", "rights_confirmed": True,
                                   "candidate_min_seconds": 25, "candidate_max_seconds": 60}, False) in calls
    assert ("POST", f"/api/jobs/{job_id}/pause", None, False) in calls
    assert ("POST", f"/api/projects/{project_id}/patch", {
        "expected_version": 1, "operations": [{"operation": "set_caption_style",
                                                 "font_size": 42, "max_lines": None,
                                                 "position": None}],
        "reason": "Reduce captions"}, False) in calls


def test_mcp_stdio_launch_lists_tools() -> None:
    project = Path(__file__).resolve().parents[2]

    async def run() -> None:
        params = StdioServerParameters(command=sys.executable, args=["-m", "mcp_server.server"],
                                       cwd=str(project))
        async with Client(params) as client:
            tools = (await client.list_tools()).tools
            assert any(tool.name == "clipforge_get_clip_review_bundle" for tool in tools)

    asyncio.run(run())


@pytest.mark.skipif(os.environ.get("CLIPFORGE_RUN_NETWORK_TESTS") != "1",
                    reason="Local socket integration test is opt-in")
def test_mcp_stdio_reaches_running_local_api(tmp_path: Path) -> None:
    project = Path(__file__).resolve().parents[2]
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    env = dict(os.environ, CLIPFORGE_DATABASE_URL=f"sqlite:///{tmp_path / 'mcp_api.db'}",
               CLIPFORGE_API_URL=f"http://127.0.0.1:{port}")
    migration = subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"],
                               cwd=project, env=env, capture_output=True, text=True, timeout=30)
    assert migration.returncode == 0, migration.stderr
    api = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
                            "--port", str(port)], cwd=project, env=env, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            if api.poll() is not None:
                raise AssertionError("API terminated before becoming ready")
            try:
                response = httpx.get(f"http://127.0.0.1:{port}/api/health", trust_env=False, timeout=0.5)
                if response.status_code == 200:
                    break
            except httpx.RequestError:
                pass
            time.sleep(0.1)
        else:
            raise AssertionError("API did not become ready")

        async def run() -> None:
            params = StdioServerParameters(command=sys.executable, args=["-m", "mcp_server.server"],
                                           cwd=str(project), env=env)
            async with Client(params) as client:
                result = await client.call_tool("clipforge_health")
                assert not result.is_error
                assert result.structured_content["status"] == "ok"
                jobs = await client.call_tool("clipforge_list_stream_jobs")
                assert not jobs.is_error and jobs.structured_content["items"] == []

        asyncio.run(run())
    finally:
        api.terminate()
        api.wait(timeout=10)


@pytest.mark.parametrize("url", ["http://example.com:8765", "https://127.0.0.1:8765",
                                     "http://127.0.0.1:8765/api", "http://user@127.0.0.1:8765",
                                     "http://127.0.0.1:8765?x=1"])
def test_mcp_api_url_requires_plain_loopback_origin(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    monkeypatch.setenv("CLIPFORGE_API_URL", url)
    with pytest.raises(ValueError, match="loopback"):
        server._base_url()
