"""Share to TV: classify, route choice, Google Cast via a catt stub, the Link cast messages with the mock TV."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock
import urllib.error
import urllib.request

import helpers
from helpers import cli
from mock_tv import MockTV
from omarchy_link import cast, client, config, session
from omarchy_link import cli as cli_mod

BIN = helpers.TMP / "castbin"
CATT_LOG = helpers.TMP / "catt.log"


def stub(name, body):
    BIN.mkdir(parents=True, exist_ok=True)
    p = BIN / name
    p.write_text(body)
    p.chmod(0o755)


def fake_catt(exit_code=0, stderr="", scan="192.168.1.30 - Living Room TV - Sony BRAVIA 4K\n"):
    stub("catt", f"""#!/usr/bin/env python3
import sys
open({str(CATT_LOG)!r}, "a").write(" ".join(sys.argv[1:]) + "\\n")
if sys.argv[1:] == ["scan"]:
    print({scan!r}, end="")
    sys.exit(0)
sys.stderr.write({stderr!r})
sys.exit({exit_code})
""")


class Classify(unittest.TestCase):
    def test_closed_stream_never_starts_recorder(self):
        with mock.patch.object(cast, "local_ip_for", return_value="127.0.0.1"), \
                mock.patch.object(cast.netcheck, "is_lan_address", return_value=True), \
                mock.patch.object(cast.config, "load_config", return_value={"castPort": 0}):
            server = cast.FileServer("127.0.0.1", "test.ts", "video/mp2t", live_argv=["unused"])
            server.close()
            with mock.patch.object(cast.subprocess, "Popen") as spawn:
                with self.assertRaises(cast.CastError):
                    server.start_live()
                spawn.assert_not_called()

    def test_fixed_port_reopens_after_stream_closes(self):
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        with mock.patch.object(cast, "local_ip_for", return_value="127.0.0.1"), \
                mock.patch.object(cast.netcheck, "is_lan_address", return_value=True), \
                mock.patch.object(cast.config, "load_config", return_value={"castPort": port}):
            first = cast.FileServer("127.0.0.1", "test.ts", "video/mp2t", live_argv=["unused"])
            try:
                with urllib.request.urlopen(urllib.request.Request(first.url, method="HEAD")) as response:
                    self.assertEqual(response.status, 200)
                with self.assertRaises(OSError):
                    cast.FileServer("127.0.0.1", "busy.ts", "video/mp2t", live_argv=["unused"])
            finally:
                first.close()
            second = cast.FileServer("127.0.0.1", "test.ts", "video/mp2t", live_argv=["unused"])
            second.close()

    def test_kinds(self):
        y = cast.classify("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=1m30s")
        self.assertEqual((y["kind"], y["videoId"], y["position"]), ("youtube", "dQw4w9WgXcQ", 90.0))
        self.assertEqual(cast.classify("https://youtu.be/dQw4w9WgXcQ?t=42")["position"], 42.0)
        self.assertEqual(cast.classify("https://youtube.com/shorts/dQw4w9WgXcQ")["kind"], "youtube")
        v = cast.classify("https://cdn.example.org/films/Big%20Buck.mp4")
        self.assertEqual((v["kind"], v["mime"], v["title"]), ("video", "video/mp4", "Big Buck.mp4"))
        self.assertEqual(cast.classify("https://live.example.org/s/index.m3u8")["kind"], "video")
        self.assertEqual(cast.classify("https://example.org/cover.jpg")["kind"], "image")
        self.assertEqual(cast.classify("https://example.org/a/page")["kind"], "url")
        for bad in ("javascript:alert(1)", "intent://x#Intent;end", "content://x", "ftp://h/x.mp4"):
            with self.assertRaises(cast.CastError):
                cast.classify(bad)
        d = helpers.TMP / "files"
        d.mkdir(exist_ok=True)
        (d / "clip.mkv").write_bytes(b"\x1a\x45\xdf\xa3" + b"0" * 100)
        (d / "notes.md").write_text("# Shopping\nmilk\n")
        (d / "x.zip").write_bytes(b"PK")
        f = cast.classify(f"file://{d}/clip.mkv")
        self.assertEqual((f["kind"], f["mime"], f["size"], f["title"]), ("video", "video/x-matroska", 104, "clip"))
        t = cast.classify(str(d / "notes.md"))
        self.assertEqual((t["kind"], t["text"], t["title"]), ("text", "# Shopping\nmilk\n", "notes.md"))
        with self.assertRaises(cast.CastError) as e:
            cast.classify(str(d / "x.zip"))
        self.assertEqual(e.exception.code, "unsupported_kind")
        self.assertEqual(cast.classify("hello there", allow_text=True)["kind"], "text")
        self.assertEqual([cast.seconds(x) for x in ("90", "1m30s", "1:30", "1:02:03", "2h")], [90, 90, 90, 3723, 7200])

    def test_routes(self):
        os.environ["PATH"], old = f"{BIN}:{os.environ['PATH']}", os.environ["PATH"]
        try:
            shutil.rmtree(BIN, ignore_errors=True)
            y = cast.classify("https://youtu.be/dQw4w9WgXcQ")
            self.assertEqual(cast.choose(y, "auto", {}, False), ["link"])  # no catt: Link only
            fake_catt()
            self.assertEqual(cast.choose(y, "auto", {}, False), ["cast", "link"])
            self.assertEqual(cast.choose(y, "auto", {"castPrefer": "link"}, False), ["link", "cast"])
            self.assertEqual(cast.choose(cast.text_item("hi"), "auto", {}, False), ["link"])
            f = {"kind": "video", "path": "/x.mp4", "size": 1}
            self.assertEqual(cast.choose(f, "auto", {}, False), ["link", "cast"])  # upload, no port
            self.assertEqual(cast.choose(f, "auto", {}, True), ["cast", "link"])
            self.assertEqual(cast.catt_argv(dict(y, position=90), "Living Room TV"),
                             ["catt", "-d", "Living Room TV", "cast", "-t", "90", y["url"]])
            self.assertEqual(cast.catt_argv(cast.classify("https://example.org/page"), None),
                             ["catt", "cast_site", "https://example.org/page"])
        finally:
            os.environ["PATH"] = old
            shutil.rmtree(BIN, ignore_errors=True)


class ScreenMirrorLifecycle(unittest.TestCase):
    def test_immediate_restart_waits_for_cleanup_and_coalesces_concurrent_starts(self):
        companion = session.Session()
        companion.cfg = {"screenMirrorFromTv": "allow"}
        start = {"type": "screen_mirror", "data": {"action": "start"}}
        cleaning_up = threading.Event()
        exited = threading.Event()
        repeats = threading.Barrier(4)

        def wait(timeout):
            cleaning_up.set()
            if not exited.wait(timeout):
                raise subprocess.TimeoutExpired("cast", timeout)
            return 0

        def repeat_start(_):
            repeats.wait(timeout=2)
            companion.handle_event(start)

        first = mock.Mock()
        first.poll.side_effect = lambda: 0 if exited.is_set() else None
        first.wait.side_effect = wait
        second = mock.Mock()
        with mock.patch.object(session.subprocess, "Popen", side_effect=[first, second]) as spawn:
            companion.handle_event(start)
            companion.handle_event(start)  # Back has ended playback, but the caster is still cleaning up.
            try:
                self.assertTrue(cleaning_up.wait(2))
                with ThreadPoolExecutor(max_workers=4) as callers:
                    list(callers.map(repeat_start, range(4)))
                self.assertIs(companion._mirror, first)
                spawn.assert_called_once()
            finally:
                exited.set()
                if cleaning_up.is_set():
                    companion._mirror_waiter.join(2)

        self.assertFalse(companion._mirror_waiter.is_alive())
        self.assertEqual(spawn.call_count, 2)
        self.assertIs(companion._mirror, second)
        first.wait.assert_called_once_with(timeout=6)
        first.terminate.assert_not_called()
        first.kill.assert_not_called()

    def test_restart_timeout_keeps_current_process_and_allows_a_fresh_start(self):
        output = io.StringIO()
        companion = session.Session(out=output)
        companion.cfg = {"screenMirrorFromTv": "allow"}
        first = mock.Mock()
        first.poll.side_effect = [None, 0]
        first.wait.side_effect = subprocess.TimeoutExpired("cast", 6)
        second = mock.Mock()
        with mock.patch.object(session.subprocess, "Popen", side_effect=[first, second]) as spawn:
            companion.handle_screen_mirror("start")
            companion.handle_screen_mirror("start")
            companion._mirror_waiter.join(2)
            self.assertFalse(companion._mirror_waiter.is_alive())
            self.assertIs(companion._mirror, first)
            spawn.assert_called_once()
            self.assertIn("timed out", output.getvalue())
            companion.handle_screen_mirror("start")

        self.assertEqual(spawn.call_count, 2)
        first.terminate.assert_not_called()
        first.kill.assert_not_called()
        self.assertIs(companion._mirror, second)

    def test_restart_is_discarded_when_its_request_context_changes(self):
        changes = {
            "off": lambda companion: companion.cfg.update(screenMirrorFromTv="off"),
            "confirm": lambda companion: companion.cfg.clear(),
            "caster replaced": lambda companion: setattr(companion, "_mirror", mock.Mock()),
            "pairing changed": lambda companion: companion.pairing.data.update(tv={"id": "other"}),
            "stream disconnected": lambda companion: setattr(companion, "stream", None),
            "session stopped": lambda companion: companion.stop.set(),
        }
        for reason, change in changes.items():
            with self.subTest(reason=reason):
                companion = session.Session()
                companion.cfg = {"screenMirrorFromTv": "allow"}
                companion.stream = mock.Mock()
                first = mock.Mock()
                first.poll.return_value = None
                first.wait.side_effect = lambda timeout: change(companion)
                with mock.patch.object(session.subprocess, "Popen", return_value=first) as spawn:
                    companion.handle_screen_mirror("start")
                    companion.handle_screen_mirror("start")
                    companion._mirror_waiter.join(2)
                    self.assertFalse(companion._mirror_waiter.is_alive())
                    spawn.assert_called_once()
                first.terminate.assert_not_called()
                first.kill.assert_not_called()

    def test_confirmation_requires_a_prompt_and_off_refuses_to_spawn(self):
        companion = session.Session(out=io.StringIO())
        companion.cfg = {"screenMirrorFromTv": "off"}
        with mock.patch.object(session.subprocess, "Popen") as spawn, \
                mock.patch.object(session.shutil, "which", return_value="/fake/omarchy-notification-send"):
            companion.handle_screen_mirror("start")
            spawn.assert_not_called()
            companion.cfg = {}  # Confirmation is the default.
            spawn.return_value.poll.return_value = None
            companion.handle_screen_mirror("start")
            companion.handle_screen_mirror("start")  # The asynchronous sender owns no cast to wait for.
            spawn.assert_called_once()
            argv = spawn.call_args.args[0]
            self.assertEqual(argv[0], "omarchy-notification-send")
            self.assertEqual(argv[-7], "--exec")
            self.assertEqual(argv[-5:], ["cast", "--screen", "--via", "link", "--notify"])
            self.assertIs(companion._mirror, spawn.return_value)
            self.assertIsNone(companion._mirror_waiter)

    def test_confirmed_restart_prompts_again_but_declined_request_does_not(self):
        for prior_exit in (0, 1):
            with self.subTest(prior_exit=prior_exit):
                companion = session.Session()
                companion.cfg = {}
                first, second = mock.Mock(), mock.Mock()
                first.poll.return_value = None
                first.wait.return_value = prior_exit
                with mock.patch.object(session.subprocess, "Popen", side_effect=[first, second]) as spawn, \
                        mock.patch.object(session.shutil, "which", side_effect=lambda n: "/fake/notify-send" if n == "notify-send" else None):
                    companion.handle_screen_mirror("start")
                    companion.handle_screen_mirror("start")
                    companion._mirror_waiter.join(2)
                    self.assertFalse(companion._mirror_waiter.is_alive())
                    self.assertEqual(spawn.call_count, 2 if prior_exit == 0 else 1)
                    self.assertTrue(all(call.args[0][:2] == ["sh", "-c"] and "notify-send" in call.args[0][2]
                                        for call in spawn.call_args_list))
                first.terminate.assert_not_called()

    def test_legacy_stop_cannot_kill_the_current_process_or_launch_cast_stop(self):
        companion = session.Session()
        companion.cfg = {"screenMirrorFromTv": "allow"}
        first = mock.Mock()
        first.poll.return_value = 0
        second = mock.Mock()
        second.poll.return_value = None
        start = {"type": "screen_mirror", "data": {"action": "start"}}
        legacy_stop = {"type": "screen_mirror", "data": {"action": "stop"}}
        with mock.patch.object(session.subprocess, "Popen", side_effect=[first, second]) as spawn:
            companion.handle_event(start)
            companion.handle_event(start)  # The first streamer has now exited.
            companion.handle_event(legacy_stop)
            companion.handle_event(legacy_stop)
            companion.handle_screen_mirror("stop")
        self.assertEqual(spawn.call_count, 2)
        for call in spawn.call_args_list:
            self.assertEqual(call.args[0][1:], ["cast", "--screen", "--via", "link", "--notify"])
        self.assertIs(companion._mirror, second)
        first.terminate.assert_not_called()
        second.terminate.assert_not_called()

    def test_legacy_stop_is_filtered_before_a_custom_handler(self):
        companion = session.Session()
        with mock.patch.object(companion, "handle_screen_mirror") as handle:
            for action in ("start", "stop", "stop"):
                companion.handle_event({"type": "screen_mirror", "data": {"action": action}})
        handle.assert_called_once_with("start")

    def test_streamer_waits_for_its_own_terminal_state(self):
        link = mock.Mock(host="paired-tv")
        link.status.return_value = {"capabilities": ["cast"]}
        link.request.return_value = {"state": "opening"}
        item = {"kind": "video", "mime": "video/mp2t", "live": True, "title": "Desktop", "screen": ["unused"]}
        for rid in ("A", "B"):
            with self.subTest(rid=rid), mock.patch.object(cast, "FileServer") as files, \
                    mock.patch.object(cast.secrets, "token_hex", return_value=rid):
                listener = files.return_value
                listener.closed.is_set.return_value = False
                listener.url = "http://test.invalid/stream.ts"
                events = mock.Mock()
                link.events.return_value = events
                events.recv.side_effect = [
                    {"type": "cast_state", "data": {"id": "A", "state": "stopped"}},
                    {"type": "screen_mirror", "data": {"action": "stop"}},
                    {"type": "cast_state", "data": {"id": "A", "state": "stopped"}},
                    {"type": "cast_state", "data": {"id": "B", "state": "playing"}},
                    {"type": "cast_state", "data": {"id": "B", "state": "stopped"}},
                ]
                output = []
                result = cast.via_link(link, item, wait=True, out=output.append)
                method, path, body = link.request.call_args.args
                self.assertEqual((method, path, body["id"]), ("POST", "/v1/cast", rid))
                self.assertEqual((result["id"], result["state"]), (rid, "stopped"))
                self.assertEqual(output[1:], ["TV: stopped"] if rid == "A" else ["TV: playing", "TV: stopped"])
                listener.close.assert_called_once_with()
                events.close.assert_called_once_with()
        self.assertEqual(link.request.call_count, 2)


class CastE2E(unittest.TestCase):
    def setUp(self):
        helpers.reset_pc_state()
        shutil.rmtree(BIN, ignore_errors=True)
        CATT_LOG.unlink(missing_ok=True)
        self.old_path = os.environ["PATH"]
        os.environ["PATH"] = f"{BIN}:{self.old_path}"
        self.files = helpers.TMP / "castfiles"
        self.files.mkdir(exist_ok=True)

    def tearDown(self):
        os.environ["PATH"] = self.old_path
        shutil.rmtree(BIN, ignore_errors=True)
        helpers.reset_pc_state()

    def tv(self, **kw):
        tv = MockTV(helpers.TMP / f"tv-{self.id().rsplit('.', 1)[-1]}", code="123456", **kw).start()
        self.addCleanup(tv.close)
        cli("pair", f"127.0.0.1:{tv.port}", "--code", tv.code)
        return tv

    def jcast(self, *args, check=True):
        r = cli("cast", "--json", *args, check=check)
        return json.loads(r.stdout.strip().splitlines()[-1]) if r.stdout.strip() else {"rc": r.returncode, "err": r.stderr}

    def test_google_cast_only(self):
        """No launcher at all: YouTube and links go to the Cast device via catt."""
        fake_catt()
        r = self.jcast("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "--at", "1:30")
        self.assertEqual((r["via"], r["device"]), ("cast", "Living Room TV"))  # the one device found
        self.assertIn("-d Living Room TV cast -t 90 https://www.youtube.com/watch?v=dQw4w9WgXcQ", CATT_LOG.read_text())
        cli("cast", "--to", "Kitchen", "https://example.org/page")
        self.assertIn("-d Kitchen cast_site https://example.org/page", CATT_LOG.read_text())
        # local file: catt would open a port, so only with --serve
        (self.files / "a.mp4").write_bytes(b"x" * 10)
        r = cli("cast", "--via", "cast", str(self.files / "a.mp4"), check=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("--serve", r.stderr)
        cli("cast", "--via", "cast", "--serve", str(self.files / "a.mp4"))
        self.assertIn(f"cast {self.files / 'a.mp4'}", CATT_LOG.read_text())
        r = cli("cast", "--text", "hi", check=False)  # text needs the launcher
        self.assertEqual(r.returncode, 1)
        self.assertIn("OmarchyTV", r.stderr)
        cli("cast", "--stop")
        self.assertTrue(CATT_LOG.read_text().strip().endswith("stop"))

    def test_cast_falls_back_to_link(self):
        tv = self.tv()
        fake_catt(exit_code=1, stderr="Error: No devices found\n", scan="")
        r = self.jcast("https://youtu.be/dQw4w9WgXcQ")
        self.assertEqual((r["via"], r["app"]), ("link", "youtube"))
        self.assertEqual(tv.casts[-1]["videoId"], "dQw4w9WgXcQ")

    def test_link_kinds_and_upload(self):
        tv = self.tv()
        r = self.jcast("--via", "link", "https://example.org/page", "--title", "Docs")
        self.assertEqual((r["via"], r["app"], r["state"]), ("link", "browser", "opening"))
        c = tv.casts[-1]
        self.assertEqual((c["kind"], c["url"], c["title"]), ("url", "https://example.org/page", "Docs"))
        self.assertEqual(len(c["id"]), 16)
        self.assertEqual(self.jcast("--text", "Dinner is ready 🍝")["app"], "text")
        self.assertEqual(tv.casts[-1]["text"], "Dinner is ready 🍝")
        img = self.files / "photo.png"
        img.write_bytes(b"\x89PNG\r\n\x1a\n" + os.urandom(3000))
        r = self.jcast(str(img), "--wait")  # small file: uploaded over the signed channel, no port opened
        self.assertEqual((r["app"], r["state"]), ("viewer", "ended"))
        sha = hashlib.sha256(img.read_bytes()).hexdigest()
        self.assertEqual(tv.casts[-1]["file"], sha)
        self.assertNotIn("url", tv.casts[-1])
        self.assertEqual((tv.data_dir / "internal/cast" / sha).read_bytes(), img.read_bytes())
        cli("cast", "--control", "pause")
        cli("cast", "--stop")
        self.assertEqual([x["action"] for x in tv.cast_controls], ["pause", "stop"])

    def test_link_serves_big_file_only_with_consent(self):
        tv = self.tv(cast_upload_max=1024)
        big = self.files / "movie.mp4"
        big.write_bytes(os.urandom(300_000))
        r = cli("cast", "--via", "link", str(big), check=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("--serve", r.stderr)
        self.assertEqual(tv.casts, [])
        t0 = time.time()
        r = self.jcast("--via", "link", "--serve", str(big))
        self.assertEqual((r["app"], r["state"]), ("player", "ended"))  # the CLI waited, then closed the server
        self.assertLess(time.time() - t0, 20)
        c = tv.casts[-1]
        self.assertRegex(c["url"], r"^http://127\.0\.0\.1:\d+/cast/[A-Za-z0-9_-]{32}/movie\.mp4$")
        self.assertEqual(tv.cast_fetched[c["id"]], big.read_bytes())
        with self.assertRaises(OSError):  # gone after playback
            urllib.request.urlopen(c["url"], timeout=2)

    def test_file_server_rules(self):
        f = self.files / "song.mp3"
        f.write_bytes(bytes(range(256)) * 4)
        srv = cast.FileServer("127.0.0.1", "song.mp3", "audio/mpeg", path=str(f))
        self.addCleanup(srv.close)
        req = urllib.request.Request(srv.url, headers={"Range": "bytes=10-19"})
        with urllib.request.urlopen(req, timeout=5) as r:
            self.assertEqual((r.status, r.read(), r.headers["Content-Range"]), (206, f.read_bytes()[10:20], "bytes 10-19/1024"))
        with urllib.request.urlopen(srv.url, timeout=5) as r:
            self.assertEqual(r.read(), f.read_bytes())
        for bad in (srv.url.replace(srv.token, "x" * 32), srv.url.rsplit("/", 1)[0] + "/other.mp3"):
            with self.assertRaises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(bad, timeout=5)
            with e.exception:
                self.assertEqual(e.exception.code, 404)
        other = cast.FileServer("127.0.0.1", "song.mp3", "audio/mpeg", path=str(f))
        other.allow = "192.168.1.99"  # only the TV's address may fetch
        self.addCleanup(other.close)
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(other.url, timeout=5)
        with e.exception:
            self.assertEqual(e.exception.code, 403)
        short = cast.FileServer("127.0.0.1", "song.mp3", "audio/mpeg", path=str(f), idle=1)
        self.addCleanup(short.close)
        self.assertTrue(short.closed.wait(2.5))  # idle: closed by itself

    def test_file_server_configured_port(self):
        f = self.files / "photo.png"
        f.write_bytes(b"image fixture")
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        with mock.patch.object(cast.config, "load_config", return_value={"castPort": port}):
            srv = cast.FileServer("127.0.0.1", f.name, "image/png", path=str(f))
        self.addCleanup(srv.close)
        self.assertEqual(srv.httpd.server_address[1], port)
        with urllib.request.urlopen(srv.url, timeout=5) as response:
            self.assertEqual(response.read(), f.read_bytes())
        for bad in (-1, 1, 1023, 65536, "47800", None, True):
            with self.subTest(port=bad), mock.patch.object(cast.config, "load_config", return_value={"castPort": bad}):
                with self.assertRaises(cast.CastError):
                    cast.FileServer("127.0.0.1", f.name, "image/png", path=str(f))

    def test_encrypted_link_streams_small_file_only_with_serve(self):
        tv = self.tv()
        pairing = config.Pairing.load()
        pc = client.Client(pairing.tv, pairing.pc_id)
        # The mock TV speaks plaintext. This facade tests routing for an encrypted
        # client while the existing mock still proves actual HTTP byte delivery.
        encrypted = mock.Mock(wraps=pc, host=pc.host, encrypt=True)
        image = self.files / "small.png"
        image.write_bytes(b"\x89PNG\r\n\x1a\n" + os.urandom(1000))
        item = cast.classify(str(image))
        result = cast.via_link(encrypted, item, serve_ok=True, out=lambda _: None)
        sent = tv.casts[-1]
        self.assertIn("url", sent)
        self.assertNotIn("file", sent)
        self.assertEqual(tv.cast_fetched[result["id"]], image.read_bytes())
        self.assertFalse(any(call.args[:2] == ("PUT", "/v1/cast/file") for call in encrypted.request.call_args_list))
        # Without consent to serve, keep the original upload path and open no port.
        cast.via_link(encrypted, item, serve_ok=False)
        self.assertIn("file", tv.casts[-1])
        self.assertNotIn("url", tv.casts[-1])

    def test_screen_experimental(self):
        tv = self.tv()
        rec = helpers.TMP / "fake-recorder.py"
        rec.write_text("import sys, time\nwhile True:\n    sys.stdout.buffer.write(b'G' * 188 * 8); sys.stdout.flush(); time.sleep(0.01)\n")
        helpers.HOME.joinpath(".config/omarchy-link").mkdir(parents=True, exist_ok=True)
        helpers.HOME.joinpath(".config/omarchy-link/config.json").write_text(
            json.dumps({"screenCommand": [sys.executable, str(rec)]}))
        r = self.jcast("--screen")
        self.assertEqual((r["app"], r["state"]), ("player", "stopped"))
        c = tv.casts[-1]
        self.assertEqual((c["kind"], c["mime"], c["live"]), ("video", "video/mp2t", True))
        self.assertGreaterEqual(len(tv.cast_fetched[c["id"]]), tv.cast_live_bytes)
        self.assertEqual(set(tv.cast_fetched[c["id"]]), {ord("G")})
        time.sleep(0.5)
        self.assertEqual(subprocess.run(["pgrep", "-f", str(rec)], capture_output=True).returncode, 1)  # recorder stopped

    def test_old_launcher_and_clipboard(self):
        tv = self.tv(cast=False)
        r = cli("cast", "--via", "link", "https://example.org/x", check=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("cannot receive casts yet", r.stderr)
        tv.cast_enabled = True
        stub("wl-paste", "#!/bin/sh\nprintf 'https://youtu.be/dQw4w9WgXcQ'\n")
        self.assertEqual(self.jcast("--clipboard")["app"], "youtube")
        stub("wl-paste", "#!/bin/sh\nprintf 'Wi-Fi: casa / pass: 1234\\nsecond line'\n")
        self.assertEqual(self.jcast("--clipboard")["kind"], "text")
        self.assertEqual(tv.casts[-1]["text"], "Wi-Fi: casa / pass: 1234\nsecond line")
        d = json.loads(cli("cast", "--devices", "--json").stdout)
        self.assertEqual((d["catt"], d["link"]["cast"]), (False, True))

    def test_macos_clipboard(self):
        # pbpaste is macOS's clipboard reader; it is only tried when wl-paste and xclip are missing
        tv = self.tv()
        stub("pbpaste", "#!/bin/sh\nprintf 'https://youtu.be/dQw4w9WgXcQ'\n")
        self.assertEqual(self.jcast("--clipboard")["app"], "youtube")
        stub("pbpaste", "#!/bin/sh\nprintf 'Wi-Fi: casa / pass: 1234\\nsecond line'\n")
        self.assertEqual(self.jcast("--clipboard")["kind"], "text")
        self.assertEqual(tv.casts[-1]["text"], "Wi-Fi: casa / pass: 1234\nsecond line")

    def test_macos_notification(self):
        # --notify on macOS: osascript "display notification", with title and text passed as arguments
        log = helpers.TMP / "osascript.log"
        log.unlink(missing_ok=True)
        stub("osascript", f"#!/bin/sh\nprintf '%s\\n' \"$@\" > {log}\n")
        with mock.patch.object(sys, "platform", "darwin"):
            cli_mod._notify('it\'s "quoted"', "Sent to TV")
        self.assertEqual(log.read_text().splitlines()[-2:], ["Sent to TV", 'it\'s "quoted"'])
        log.unlink()
        with mock.patch.object(sys, "platform", "linux"):
            cli_mod._notify("x")
        self.assertFalse(log.exists())  # never tried off macOS

    def test_desktop_entries(self):
        cli("desktop")
        apps = helpers.HOME / ".local/share/applications"
        share = (apps / "omarchy-link-share.desktop").read_text()
        self.assertIn("cast --notify %u", share)
        self.assertIn("video/mp4;", share)
        self.assertIn("cast --clipboard --notify", (apps / "omarchy-link-share-clipboard.desktop").read_text())
        cli("desktop", "--remove")
        self.assertFalse(list(apps.glob("omarchy-link-*.desktop")))



class UfwHintTests(unittest.TestCase):
    """#82: a served cast that fails while ufw is on gets the one-line fix, with the TV's address."""

    def test_hint_only_when_ufw_is_active_and_a_served_cast_failed(self):
        ok = mock.Mock(return_value=mock.Mock(returncode=0))
        off = mock.Mock(return_value=mock.Mock(returncode=3))
        has = lambda n: "/usr/bin/ufw"
        h = cli_mod._ufw_hint("disconnected", True, "192.168.1.50", run=ok, which=has)
        self.assertIn("sudo ufw allow from 192.168.1.50 proto tcp", h)
        self.assertIn("<tv-ip>", cli_mod._ufw_hint("timeout", True, None, run=ok, which=has))
        self.assertEqual(cli_mod._ufw_hint("playing", True, "x", run=ok, which=has), "")      # it worked
        self.assertEqual(cli_mod._ufw_hint("error", False, "x", run=ok, which=has), "")       # nothing was served
        self.assertEqual(cli_mod._ufw_hint("error", True, "x", run=off, which=has), "")       # ufw not active
        self.assertEqual(cli_mod._ufw_hint("error", True, "x", run=ok, which=lambda n: None), "")   # no ufw

if __name__ == "__main__":
    unittest.main()
