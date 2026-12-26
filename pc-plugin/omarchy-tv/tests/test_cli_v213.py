"""2.13.0-beta CLI checks: snippets and iptv (no TV needed; the link client is faked)."""
import contextlib, importlib.machinery, importlib.util, io, os, unittest
from unittest import mock

BIN = os.path.join(os.path.dirname(__file__), "..", "bin", "omarchy-tv")
loader = importlib.machinery.SourceFileLoader("omarchy_tv_cli", BIN)
spec = importlib.util.spec_from_loader("omarchy_tv_cli", loader)
cli = importlib.util.module_from_spec(spec)
loader.exec_module(cli)


class FakeClient:
    def __init__(self, state):
        self.state, self.puts = state, []
    def request(self, method, path, body=None):
        if method == "PUT":
            self.puts.append(body); self.state = body
        return self.state


class TestCliV213(unittest.TestCase):
    def setUp(self):
        self.out = []
        self._say, cli.ui.say = cli.ui.say, self.out.append
    def tearDown(self):
        cli.ui.say = self._say

    def use(self, state):
        fc = FakeClient(state); cli.client = lambda: fc; return fc

    def test_desktop_commands_still_reach_their_handlers(self):
        tv = self.use({})
        with mock.patch("omarchy_tv.themes.list_tv", return_value={}) as themes:
            self.assertEqual(cli.cmd_themes(["list"]), 0)
            themes.assert_called_once_with(tv)
        with mock.patch("omarchy_tv.banners.list_tv", return_value={}) as banners:
            self.assertEqual(cli.cmd_icons(["list"]), 0)
            banners.assert_called_once_with(tv)
        with mock.patch("omarchy_tv.webos.serve", return_value=0) as serve:
            self.assertEqual(cli.cmd_webos_serve(["--bind", "127.0.0.1", "--once"]), 0)
            serve.assert_called_once_with(bind="127.0.0.1", port=8765, once=True)
        with mock.patch("omarchy_tv.update.update", return_value=0) as update:
            self.assertEqual(cli.main(["omarchy-tv", "update", "sample.apk", "--dry-run"]), 0)
            update.assert_called_once_with("sample.apk", None, dry_run=True, yes=False)

    def test_snippets_lists_chapters(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(cli.cmd_snippets([]), 0)
        lines = buf.getvalue().strip().splitlines()
        self.assertEqual(len(lines), 5)
        self.assertTrue(lines[0].startswith("01:15"))

    def test_iptv_add_dedupes_and_names(self):
        fc = self.use({"playlists": [{"name": "a", "url": "https://x/a.m3u"}], "epg": ""})
        self.assertEqual(cli.cmd_iptv(["add", "https://x/a.m3u", "--name", "A2"]), 0)
        self.assertEqual(fc.puts[-1]["playlists"], [{"name": "A2", "url": "https://x/a.m3u"}])
        cli.cmd_iptv(["add", "https://host.tv/b.m3u8"])
        self.assertEqual(fc.puts[-1]["playlists"][-1]["name"], "host.tv")

    def test_iptv_epg_only_and_remove(self):
        fc = self.use({"playlists": [{"name": "A", "url": "https://x/a"}], "epg": ""})
        cli.cmd_iptv(["add", "--epg", "https://x/epg.xml"])
        self.assertEqual(fc.puts[-1]["epg"], "https://x/epg.xml")
        cli.cmd_iptv(["remove", "A"])
        self.assertEqual(fc.puts[-1]["playlists"], [])

    def test_iptv_add_without_url_fails(self):
        self.use({"playlists": [], "epg": ""})
        self.assertEqual(cli.cmd_iptv(["add"]), 1)


if __name__ == "__main__":
    unittest.main()
