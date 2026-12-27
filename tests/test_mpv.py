"""End-to-end test with real mpv players.

Set MPV to the mpv binary (default: mpv on the PATH), then
    python -m unittest tests.test_mpv -v
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "client", "mpvsync.lua")
TEST_CLIENT = os.path.join(ROOT, "test-client", "config", "scripts", "mpvsync")
SERVER = os.path.join(ROOT, "server", "mpvsync_server.py")
MPV = os.environ.get("MPV") or shutil.which("mpv")
WINDOWS = os.name == "nt"


class Network:
    """Forwards connections to the server until it is cut."""

    def __init__(self, port):
        self.port = port
        self.up = threading.Event()
        self.up.set()
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.address = self.listener.getsockname()[1]
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            try:
                client = self.listener.accept()[0]
            except OSError:
                return
            threading.Thread(target=self.connect, args=(client,), daemon=True).start()

    def connect(self, client):
        self.up.wait()
        server = socket.create_connection(("127.0.0.1", self.port))
        threading.Thread(target=self.forward, args=(client, server), daemon=True).start()
        self.forward(server, client)

    def forward(self, source, target):
        try:
            while data := source.recv(65536):
                self.up.wait()                    # packets get lost, nobody is told
                target.sendall(data)
            target.shutdown(socket.SHUT_WR)
        except OSError:
            pass


class Player:
    """An mpv process controlled through its JSON IPC."""

    count = 0

    def __init__(self, folder, port, name, *args, room="Oda ğ", script=SCRIPT, config=None):
        Player.count += 1
        path = "mpvsync-test-%d-%d" % (os.getpid(), Player.count)
        path = r"\\.\pipe\%s" % path if WINDOWS else os.path.join(folder, path)
        self.log = os.path.join(folder, "%s-%d.log" % (name, Player.count))
        self.process = subprocess.Popen([
            MPV, "--config-dir=" + config if config else "--no-config", "--vo=null", "--ao=null", "--idle", "--no-terminal",
            "--load-scripts=no", "--script=" + script, "--log-file=" + self.log,
            "--script-opts=mpvsync-server=127.0.0.1:%d,mpvsync-room=%s,"
            "mpvsync-name=%s,mpvsync-autoconnect=yes" % (port, room, name),
            "--input-ipc-server=" + path, *args], stdin=subprocess.DEVNULL)
        deadline = time.time() + 15
        while True:
            try:
                if WINDOWS:
                    self.pipe = open(path, "r+b", buffering=0)
                else:
                    sock = socket.socket(socket.AF_UNIX)
                    sock.connect(path)
                    self.pipe = sock.makefile("rwb", buffering=0)
                break
            except OSError:
                if time.time() > deadline:
                    raise
                time.sleep(0.05)
        self.buffer = b""
        self.request = 0

    def command(self, *args):
        self.request += 1
        self.pipe.write(json.dumps(
            {"command": args, "request_id": self.request}).encode() + b"\n")
        while True:
            while b"\n" not in self.buffer:
                self.buffer += self.pipe.read(65536)
            line, self.buffer = self.buffer.split(b"\n", 1)
            reply = json.loads(line)
            if reply.get("request_id") == self.request and "error" in reply:
                return reply.get("data")

    def get(self, name):
        return self.command("get_property", name)

    def set(self, name, value):
        self.command("set_property", name, value)

    @property
    def pos(self):
        return self.get("time-pos")

    @property
    def state(self):
        return self.get("user-data/mpvsync") or {}

    def close(self):
        if self.process.poll() is None:
            try:
                self.command("quit")
            except OSError:
                pass
            try:
                self.process.wait(5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                raise AssertionError("mpv did not quit")
        self.pipe.close()


@unittest.skipUnless(MPV, "mpv not found; set MPV to its path")
class MpvTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.mkdtemp(prefix="mpvsync-")
        cls.videos = {}
        for name, seconds in (("one", 120), ("two", 120), ("short", 6), ("other", 90)):
            path = cls.videos[name] = os.path.join(cls.folder, "vidéo %s.mkv" % name)
            subprocess.run([
                MPV, "--no-config", "--no-terminal", "--ovc=mpeg4", "--o=" + path,
                "av://lavfi:testsrc=duration=%d:size=160x90:rate=25" % seconds,
            ], check=True, timeout=30, stdin=subprocess.DEVNULL)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.folder, ignore_errors=True)

    def setUp(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.start_server()
        self.addCleanup(lambda: self.server.kill() or self.server.wait())

    def start_server(self, *args):
        self.server = subprocess.Popen(
            [sys.executable, SERVER, "--port", str(self.port), "--host", "127.0.0.1", *args],
            stderr=subprocess.DEVNULL)

    def player(self, name, *args, port=None, **kw):
        player = Player(self.folder, port or self.port, name, *args, **kw)
        self.addCleanup(player.close)
        return player

    def until(self, condition, message, timeout=10):
        deadline = time.time() + timeout
        while not condition():
            if time.time() > deadline:
                self.fail("timed out: " + message)
            time.sleep(0.05)

    def assertTogether(self, a, b, tolerance, timeout=10):
        def difference():
            before = a.pos or 0
            other = b.pos or 0
            return (before + (a.pos or 0)) / 2 - other
        self.until(lambda: abs(difference()) < tolerance, "players in sync", timeout)

    def pair(self, *args):
        a = self.player("Ayşe", self.videos["one"], *args)
        self.until(lambda: a.state.get("following"), "first player follows")
        b = self.player("Bob", self.videos["one"], *args)
        self.until(lambda: b.state.get("following"), "second player follows")
        self.until(lambda: a.state["users"] == 2, "both in the room")
        return a, b

    def play(self, a, b):
        a.set("pause", False)
        self.until(lambda: a.state["waiting"], "room waits for the second player")
        time.sleep(0.3)
        self.assertTrue(a.get("pause") and b.get("pause"))
        self.assertEqual(b.state["ready"], 1)
        b.set("pause", False)
        self.until(lambda: not a.get("pause") and not b.get("pause"), "both play")

    def test_play_pause_seek_speed(self):
        a, b = self.pair()
        self.play(a, b)
        time.sleep(3)
        self.assertTogether(a, b, 0.1)

        b.command("seek", 60, "absolute")
        self.until(lambda: a.pos > 59, "seek arrives")
        self.assertTogether(a, b, 0.1)

        a.set("speed", 1.5)
        self.until(lambda: abs(b.get("speed") - 1.5) < 0.1, "speed arrives")
        time.sleep(2)
        self.assertTogether(a, b, 0.15)

        a.set("pause", True)
        self.until(lambda: b.get("pause"), "pause arrives")
        # Up to 0.1 s is left alone, and one more frame may be shown after that check.
        self.until(lambda: abs(a.pos - b.pos) < 0.17, "same position while paused")
        paused_at = a.pos
        time.sleep(1)
        self.assertEqual(a.pos, paused_at)

        a.command("seek", 10, "absolute+exact")          # while paused
        self.until(lambda: abs(b.pos - 10) < 0.12, "seek while paused arrives")

    def test_not_ready_pauses_everyone(self):
        a, b = self.pair()
        self.play(a, b)
        b.command("script-message", "mpvsync-ready", "no")
        self.until(lambda: a.get("pause") and b.get("pause"), "both pause")
        self.assertEqual(a.state["ready"], 1)
        b.command("script-message", "mpvsync-ready", "yes")
        self.until(lambda: not a.get("pause") and not b.get("pause"), "both continue")
        self.assertTogether(a, b, 0.1)

    def test_frame_step_is_not_play(self):
        a, b = self.pair()
        for _ in range(5):
            a.command("frame-step")
            time.sleep(0.1)
        time.sleep(0.5)
        self.assertFalse(a.state["waiting"])
        self.assertTrue(a.get("pause") and b.get("pause"))

    def test_quick_toggles_settle(self):
        a, b = self.pair()
        self.play(a, b)
        for _ in range(4):
            a.set("pause", True)
            time.sleep(0.08)
            a.set("pause", False)
            time.sleep(0.08)
        time.sleep(1.5)
        self.assertEqual(a.get("pause"), b.get("pause"))
        self.assertFalse(a.get("pause"))
        for _ in range(10):
            a.command("seek", 5)
        time.sleep(1)
        self.assertGreater(a.pos, 45)
        self.assertTogether(a, b, 0.1)

    def test_late_joiner_and_leaving(self):
        a = self.player("Ann", self.videos["one"])
        self.until(lambda: a.state.get("following"), "follows")
        a.set("pause", False)
        a.command("seek", 40, "absolute")
        time.sleep(1)
        b = self.player("Bob", self.videos["one"])
        self.until(lambda: b.state.get("following") and (b.pos or 0) > 40, "joins at the right place")
        self.until(lambda: not b.get("pause"), "starts by itself")
        self.assertTogether(a, b, 0.1)
        b.close()
        self.until(lambda: a.state["users"] == 1, "leaving is noticed at once", 3)

    def test_drift_is_corrected(self):
        a, b = self.pair()
        self.play(a, b)
        time.sleep(3)
        b.command("script-message", "mpvsync-ready", "yes")
        # Move b without a "seek" that the script would report as the user's.
        b.command("frame-back-step")
        time.sleep(1)
        a.set("pause", False)
        b.set("pause", False)
        self.assertTogether(a, b, 0.1)

    def test_next_playlist_entry(self):
        both = [self.videos["short"], self.videos["two"]]
        a = self.player("Ann", *both)
        self.until(lambda: a.state.get("following"), "follows")
        b = self.player("Bob", *both)
        self.until(lambda: b.state.get("following") and a.state["users"] == 2, "follows")
        self.play(a, b)
        self.until(lambda: "two" in (a.get("filename") or "") and "two" in (b.get("filename") or ""),
                   "both reach the next file", 15)
        self.until(lambda: not a.get("pause") and not b.get("pause"), "both continue")
        self.assertTogether(a, b, 0.1)
        self.assertLess(a.pos, 8)

    def test_offset_and_ignored_file_name(self):
        a = self.player("Ann", self.videos["one"])
        self.until(lambda: a.state.get("following"), "follows")
        b = self.player("Bob", self.videos["other"],
                        "--script-opts-append=mpvsync-ignore_name=yes",
                        "--script-opts-append=mpvsync-offset=10")
        self.until(lambda: b.state.get("following") and a.state["users"] == 2, "follows")
        self.until(lambda: abs(b.pos - a.pos - 10) < 0.15, "starts at the offset")
        self.play(a, b)

        def off_by(seconds, tolerance=0.1):
            self.until(lambda: abs(b.pos - a.pos - seconds) < tolerance, "offset %s" % seconds)
        time.sleep(1)
        off_by(10)
        a.command("seek", 40, "absolute+exact")
        self.until(lambda: b.pos > 49, "seek arrives with the offset")
        off_by(10)
        b.command("seek", 30, "absolute+exact")
        self.until(lambda: a.pos < 25, "seek is sent without the offset")
        off_by(10)
        for typed, seconds in (("-3,5", -3.5), ("+0:05", 5), ("nonsense", 5), ("1:2:x", 5), ("", 0)):
            b.command("script-message", "mpvsync-offset", typed)
            time.sleep(0.4)
            self.assertEqual(b.state["offset"], seconds)
            off_by(seconds)

        # A video without the intro waits until the others have seen it.
        a.set("pause", True)
        self.until(lambda: b.get("pause"), "pause arrives")
        b.command("script-message", "mpvsync-offset", "-4")
        a.command("seek", 1, "absolute+exact")
        self.until(lambda: b.pos < 0.1, "waits at the start")
        a.set("pause", False)
        time.sleep(1.5)
        self.assertGreater(a.pos, 2)
        self.assertTrue(b.get("pause"))
        self.until(lambda: not b.get("pause"), "starts later")
        off_by(-4)

    def test_bookmarks(self):
        a, b = self.pair()
        a.command("seek", 50, "absolute+exact")
        self.until(lambda: abs(b.pos - 50) < 0.15, "seek arrives")
        for text in ("first ğ", "second"):              # none may get lost
            a.command("script-message", "mpvsync-bookmark", text)
        self.until(lambda: b.state["bookmarks"] == 2, "the other player knows")
        b.command("script-message", "mpvsync-offset", "5")
        self.until(lambda: abs(b.pos - 55) < 0.15, "offset")
        b.command("script-message", "mpvsync-bookmark")
        self.until(lambda: a.state["bookmarks"] == 3, "the first player knows")
        opts = a.get("options/script-opts")
        self.assertEqual(opts["osc-custom_button_1_mbtn_left_command"],
                         "script-binding mpvsync/bookmark")

    def test_end_of_file_with_keep_open(self):
        a, b = self.pair("--keep-open=yes")
        self.play(a, b)
        a.command("seek", 118, "absolute+exact")
        self.until(lambda: a.get("eof-reached") and b.get("eof-reached"), "both reach the end")
        time.sleep(1)
        b.command("seek", 30, "absolute+exact")
        self.until(lambda: 29 < a.pos < 40 and not a.get("pause"), "going back works")
        self.assertTogether(a, b, 0.1)

    def test_different_file_is_left_alone(self):
        a = self.player("Ann", self.videos["one"])
        self.until(lambda: a.state.get("following"), "follows")
        a.set("pause", False)
        self.until(lambda: a.state["ready"] == 1, "server started playback")
        b = self.player("Bob", self.videos["short"])
        self.until(lambda: b.state.get("users") == 2, "joined")
        time.sleep(0.5)
        self.assertFalse(b.state["following"])
        b.command("seek", 3, "absolute")
        time.sleep(0.5)
        self.assertFalse(a.get("pause"))
        self.assertGreater(a.pos, 0.5)

    def lose_connection(self):
        """Two players in sync, then the second one's network goes down."""
        network = Network(self.port)
        self.addCleanup(network.listener.close)
        self.addCleanup(network.up.set)
        a = self.player("Ann", self.videos["one"])
        self.until(lambda: a.state.get("following"), "follows")
        b = self.player("Bob", self.videos["one"], port=network.address)
        self.until(lambda: b.state.get("following") and a.state["users"] == 2, "follows")
        self.play(a, b)
        time.sleep(1)
        network.up.clear()
        self.until(lambda: a.get("pause"), "the room waits", 16)
        self.until(lambda: b.get("pause"), "the lost player stops too", 6)
        self.assertLess(abs(a.pos - b.pos), 4)
        return a, b, network

    def test_waits_for_a_lost_connection(self):
        a, b, network = self.lose_connection()
        stopped = min(a.pos, b.pos)
        time.sleep(2)
        self.assertTrue(a.get("pause"))
        network.up.set()
        self.until(lambda: not a.get("pause") and not b.get("pause"), "both continue", 20)
        self.assertLess(a.pos, stopped + 3)
        self.assertTogether(a, b, 0.1)

    def test_the_test_client(self):
        a = self.player("Ann", self.videos["one"])
        self.until(lambda: a.state.get("following"), "follows")
        b = self.player("Test", self.videos["one"], script=TEST_CLIENT)
        self.until(lambda: b.state.get("following") and a.state["users"] == 2, "follows")
        self.play(a, b)
        b.command("script-message", "mpvsync-test-cut")
        time.sleep(6)
        self.assertFalse(a.get("pause"))
        self.until(lambda: a.get("pause") and b.get("pause"), "both wait", 12)
        b.command("script-message", "mpvsync-test-restore")
        self.until(lambda: not a.get("pause") and not b.get("pause"), "both continue", 15)
        self.assertTogether(a, b, 0.1)
        b.command("script-message", "mpvsync-test-crash")
        b.process.wait(5)
        time.sleep(1)
        self.assertEqual(a.state["users"], 2)       # nobody told the server
        self.until(lambda: a.get("pause"), "waits after a crash", 15)
        b = self.player("Test", self.videos["one"], script=TEST_CLIENT)
        self.until(lambda: b.state.get("following") and not a.get("pause")
                   and not b.get("pause"), "both continue after it was opened again")
        self.assertEqual(a.state["users"], 2)
        self.assertTogether(a, b, 0.1)

    def test_goes_on_without_a_lost_connection(self):
        a, b, network = self.lose_connection()
        a.command("script-binding", "mpvsync/force-play")
        self.until(lambda: not a.get("pause"), "goes on")
        time.sleep(2)
        self.assertFalse(a.get("pause"))
        network.up.set()
        self.until(lambda: not b.get("pause"), "the lost player is back", 20)
        self.assertTogether(a, b, 0.1)

    def test_password_is_remembered_without_saving_it(self):
        def restart_server(password):
            self.server.kill()
            self.server.wait()
            self.start_server("--password", password)
            time.sleep(1.5)

        def join(*args):
            return self.player("Ann", self.videos["one"], *args, config=config)

        def saved():
            with open(os.path.join(config, "mpvsync-last.json"), encoding="utf-8") as file:
                return file.read()
        config = tempfile.mkdtemp(dir=self.folder)
        restart_server("correct-horse")
        a = join("--script-opts-append=mpvsync-password=correct-horse")
        self.until(lambda: a.state.get("following"), "joins with the password")
        a.close()
        self.assertIn('"keys"', saved())
        self.assertNotIn("correct-horse", saved())

        restart_server("correct-horse")
        a = join()
        self.until(lambda: a.state.get("following"), "joins without the password")
        a.close()

        restart_server("changed")
        a = join()
        self.until(lambda: a.state.get("status") == "off", "is asked for the new password")
        self.assertNotIn('"keys"', saved())
        a.close()

        a = join("--script-opts-append=mpvsync-password=changed",
                 "--script-opts-append=mpvsync-remember_password=no")
        self.until(lambda: a.state.get("following"), "joins")
        a.close()
        self.assertNotIn('"keys"', saved())

    def test_server_restart(self):
        a, b = self.pair()
        self.play(a, b)
        a.command("seek", 50, "absolute")
        time.sleep(1)
        self.server.kill()
        self.server.wait()
        self.until(lambda: a.state["status"] == "lost" and b.state["status"] == "lost", "noticed")
        self.start_server()
        self.until(lambda: a.state["following"] and b.state["following"], "reconnected", 25)
        self.until(lambda: a.state["users"] == 2 and b.state["users"] == 2, "both back")
        self.assertGreater(a.pos, 49)
        self.assertTogether(a, b, 0.2)


if __name__ == "__main__":
    unittest.main()
