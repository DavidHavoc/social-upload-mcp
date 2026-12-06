import asyncio
import importlib
import importlib.util
import os
import subprocess
import sys
import types
import unittest
from unittest import mock

from support import REPO_ROOT, TempDir, env_for

EXPECTED_TOOLS = {
    "publish_youtube_short",
    "publish_instagram_reel",
    "publish_tiktok_video",
    "check_session",
    "list_accounts",
    "list_submissions",
    "get_submission",
    "doctor",
}
HEAVY_MODULES = ("patchright", "playwright", "uploader", "utils", "conf", "loguru")
HAS_FASTMCP = importlib.util.find_spec("fastmcp") is not None


class FakeFastMCP:
    """Records tool registrations like FastMCP's @mcp.tool / @mcp.tool(...)."""

    def __init__(self, name, instructions=None, **kwargs):
        self.name = name
        self.instructions = instructions
        self.tools = {}
        self.run_calls = 0

    def tool(self, fn=None, **kwargs):
        def register(func):
            self.tools[func.__name__] = (func, kwargs)
            return func
        if callable(fn):
            return register(fn)
        return register

    def run(self, *args, **kwargs):
        self.run_calls += 1


def _loaded_heavy():
    return {m for m in sys.modules if m.split(".")[0] in HEAVY_MODULES}


class FakeFastMCPServerTests(unittest.TestCase):
    """Runs offline: server.py is imported against a stand-in fastmcp module."""

    def setUp(self):
        self._saved_fastmcp = sys.modules.get("fastmcp")
        fake = types.ModuleType("fastmcp")
        fake.FastMCP = FakeFastMCP
        sys.modules["fastmcp"] = fake
        self.heavy_before = _loaded_heavy()
        # Execute a private module so the fake never enters the package's import cache.
        spec = importlib.util.find_spec("social_upload_mcp.server")
        self.server = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.server)
        self._tmp = TempDir()
        self.tmp = self._tmp.__enter__()

    def tearDown(self):
        self._tmp.__exit__(None, None, None)
        if self._saved_fastmcp is None:
            sys.modules.pop("fastmcp", None)
        else:
            sys.modules["fastmcp"] = self._saved_fastmcp

    def test_exact_tool_set(self):
        self.assertEqual(set(self.server.mcp.tools), EXPECTED_TOOLS)
        self.assertEqual(set(self.server.TOOL_NAMES), EXPECTED_TOOLS)
        self.assertEqual(self.server.mcp.name, "social-upload")
        for forbidden in ("login", "resolve", "resolve_submission", "login_platform"):
            self.assertNotIn(forbidden, self.server.mcp.tools)

    def test_instructions(self):
        text = self.server.mcp.instructions
        self.assertIn("NEVER retry an 'unconfirmed' result", text)
        self.assertIn("social-upload login", text)
        self.assertIn("post_url", text)

    def test_annotations(self):
        for name in ("publish_youtube_short", "publish_instagram_reel", "publish_tiktok_video"):
            annotations = self.server.mcp.tools[name][1]["annotations"]
            self.assertEqual(annotations, {"readOnlyHint": False, "destructiveHint": False,
                                           "idempotentHint": False, "openWorldHint": True})
        for name in EXPECTED_TOOLS - {"publish_youtube_short", "publish_instagram_reel", "publish_tiktok_video"}:
            self.assertTrue(self.server.mcp.tools[name][1]["annotations"]["readOnlyHint"], name)

    def test_import_is_cheap(self):
        self.assertEqual(_loaded_heavy() - self.heavy_before, set())

    def test_docstrings_have_args_sections(self):
        for name in ("publish_youtube_short", "publish_instagram_reel", "publish_tiktok_video",
                     "check_session", "list_submissions", "get_submission"):
            self.assertIn("Args:", self.server.mcp.tools[name][0].__doc__, name)

    def test_publish_tools_map_to_publisher(self):
        from social_upload_mcp import publisher

        expected = {
            "publish_youtube_short": "youtube",
            "publish_instagram_reel": "instagram",
            "publish_tiktok_video": "tiktok",
        }
        env = env_for(self.tmp / "home")
        for tool, platform in expected.items():
            with self.subTest(tool=tool), mock.patch.dict(os.environ, env), \
                    mock.patch.object(publisher, "publish", new=mock.AsyncMock(return_value={"status": "x"})) as pub:
                func = self.server.mcp.tools[tool][0]
                result = asyncio.run(func("/v.mp4", "Title", "Desc", ["a"], "brand"))
                self.assertEqual(result, {"status": "x"})
                args, kwargs = pub.call_args
                self.assertEqual(args[1:], (platform, "brand", "/v.mp4", "Title"))
                self.assertEqual(kwargs, {"description": "Desc", "hashtags": ["a"]})
                self.assertEqual(args[0].home, (self.tmp / "home").resolve())

    def test_read_tools(self):
        env = env_for(self.tmp / "home", self.tmp / "no-upstream")
        with mock.patch.dict(os.environ, env):
            self.assertEqual(asyncio.run(self.server.mcp.tools["list_accounts"][0]()), [])
            self.assertEqual(asyncio.run(self.server.mcp.tools["list_submissions"][0](5)), [])
            with self.assertRaises(ValueError):
                asyncio.run(self.server.mcp.tools["get_submission"][0]("../x"))
            report = asyncio.run(self.server.mcp.tools["doctor"][0]())
            self.assertIn("items", report)
            check = asyncio.run(self.server.mcp.tools["check_session"][0]("youtube", "default"))
            self.assertFalse(check["exists"])

    def test_main_runs_stdio(self):
        with mock.patch.object(self.server.logging, "basicConfig") as basic:
            self.server.main()
        self.assertIs(basic.call_args.kwargs["stream"], sys.stderr)
        self.assertEqual(self.server.mcp.run_calls, 1)


@unittest.skipUnless(HAS_FASTMCP, "fastmcp is not installed (run `uv sync`)")
class RealFastMCPServerTests(unittest.TestCase):
    def test_tool_names_via_client(self):
        from fastmcp import Client

        from social_upload_mcp import server

        async def go():
            async with Client(server.mcp) as client:
                return await client.list_tools()

        tools = asyncio.run(go())
        self.assertEqual({t.name for t in tools}, EXPECTED_TOOLS)
        by_name = {t.name: t for t in tools}
        self.assertFalse(by_name["publish_tiktok_video"].annotations.readOnlyHint)
        self.assertTrue(by_name["list_submissions"].annotations.readOnlyHint)
        schema = by_name["publish_youtube_short"].inputSchema
        self.assertEqual(set(schema["required"]), {"video_path", "title"})

    def test_publish_tool_calls_publisher(self):
        from fastmcp import Client

        from social_upload_mcp import publisher, server

        async def go():
            async with Client(server.mcp) as client:
                return await client.call_tool(
                    "publish_tiktok_video", {"video_path": "/v.mp4", "title": "T", "hashtags": ["a"]})

        with TempDir() as tmp, mock.patch.dict(os.environ, env_for(tmp / "home")), \
                mock.patch.object(publisher, "publish", new=mock.AsyncMock(return_value={"status": "rejected"})) as pub:
            asyncio.run(go())
        args, kwargs = pub.call_args
        self.assertEqual(args[1:], ("tiktok", "default", "/v.mp4", "T"))
        self.assertEqual(kwargs["hashtags"], ["a"])

    def test_import_does_not_load_browser_modules(self):
        code = (
            "import sys, social_upload_mcp.server\n"
            f"heavy = [m for m in sys.modules if m.split('.')[0] in {HEAVY_MODULES!r}]\n"
            "print(heavy)\n"
            "sys.exit(1 if heavy else 0)\n"
        )
        env = dict(os.environ, PYTHONPATH=str(REPO_ROOT / "src"))
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env,
                              timeout=120, check=False)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
