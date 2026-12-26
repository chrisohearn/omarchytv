"""Exercise the launcher in a fresh interpreter, before any TV has been paired."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROBE = """
import runpy, sys
sys.argv = sys.argv[1:]
try:
    runpy.run_path(sys.argv[0], run_name="__main__")
finally:
    unused = {"http.server", "omarchy_tv.webos", "omarchy_tv.themes", "omarchy_tv.banners",
              "omarchy_tv.update", "omarchy_link.client"}
    loaded = unused.intersection(sys.modules)
    if loaded:
        raise AssertionError(sorted(loaded))
"""


class StdioStartupTest(unittest.TestCase):
    def test_discovery_leaves_desktop_and_http_modules_unloaded(self):
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize"},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "unknown"}},
            {"jsonrpc": "2.0", "id": 4, "method": "ping"},
        ]
        modes = [[], ["--stdio"]]
        if (ROOT / "lib/omarchy_tv/bridge_client.py").is_file():
            modes.append(["--stdio", "--bridge", "--scope", "read"])
        for flags in modes:
            with self.subTest(flags=flags), tempfile.TemporaryDirectory() as home:
                result = subprocess.run(
                    [sys.executable, "-I", "-B", "-c", PROBE, str(ROOT / "bin/omarchy-tv"), "mcp", *flags],
                    input="".join(json.dumps(r) + "\n" for r in requests), capture_output=True, text=True,
                    env={"HOME": home, "PATH": home, "LANG": "C"}, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)
                replies = [json.loads(line) for line in result.stdout.splitlines()]
                self.assertEqual([r["id"] for r in replies], [1, 2, 3, 4])
                self.assertEqual(replies[0]["result"]["serverInfo"]["name"], "omarchy-tv-mcp")
                self.assertIn("tv_status", [t["name"] for t in replies[1]["result"]["tools"]])
                self.assertEqual(replies[2]["error"]["code"], -32601)
                self.assertEqual(replies[3]["result"], {})
