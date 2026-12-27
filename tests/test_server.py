"""Room rules and HTTP handling. Run: python -m unittest discover tests"""

import asyncio
import json
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "server"))
import mpvsync_server as srv  # noqa: E402


def video(name="Movie.mkv", duration=6000, size=0):
    return {"name": name, "duration": duration, "size": size}


class RoomTest(unittest.TestCase):
    def setUp(self):
        self.room = srv.Room("r", 0)
        self.a = self.room.join("Ann", 0)
        self.b = self.room.join("Bob", 0)

    def open(self, user, now=0, pos=0, **kw):
        self.room.set_file(user, {"file": video(**kw), "pos": pos}, now)

    def start(self, now=0):
        self.open(self.a, now)
        self.open(self.b, now)
        self.room.play(self.a, {}, now)
        self.room.play(self.b, {}, now)
        self.assertFalse(self.room.paused)

    def test_waits_until_everyone_is_ready(self):
        self.open(self.a)
        self.open(self.b)
        self.assertTrue(self.room.paused)
        self.room.play(self.a, {}, 1)
        self.assertTrue(self.room.paused and self.room.waiting)
        self.room.set_ready(self.b, {"ready": True}, 5)
        self.assertFalse(self.room.paused)
        self.assertEqual(self.room.position(7), 2)

    def test_ready_alone_does_not_start(self):
        self.open(self.a)
        self.open(self.b)
        self.room.set_ready(self.a, {"ready": True}, 1)
        self.room.set_ready(self.b, {"ready": True}, 1)
        self.assertTrue(self.room.paused)
        self.room.play(self.b, {}, 2)
        self.assertFalse(self.room.paused)

    def test_not_ready_pauses_until_ready_again(self):
        self.start()
        self.room.set_ready(self.b, {"ready": False}, 10)
        self.assertTrue(self.room.paused and self.room.waiting)
        self.assertEqual(self.room.position(50), 10)
        self.room.set_ready(self.b, {"ready": True}, 50)
        self.assertFalse(self.room.paused)
        self.assertEqual(self.room.position(51), 11)
        self.room.set_gate(self.a, {"gate": False}, 60)
        self.room.set_ready(self.b, {"ready": False}, 60)
        self.assertFalse(self.room.paused)

    def test_starts_when_the_last_unready_user_leaves(self):
        self.open(self.a)
        self.room.play(self.a, {}, 1)
        self.room.leave(self.b, 2)
        self.assertFalse(self.room.paused)

    def test_force_and_no_gate(self):
        self.open(self.a)
        self.room.force_play(self.a, {}, 0)
        self.assertFalse(self.room.paused)
        self.room.pause(self.a, {}, 1)
        self.room.set_gate(self.a, {"gate": False}, 1)
        self.room.play(self.a, {}, 1)
        self.assertFalse(self.room.paused)

    def test_pause_uses_the_users_position_unless_out_of_sync(self):
        self.start()
        self.room.pause(self.a, {"pos": 9.8}, 10)
        self.assertEqual(self.room.position(99), 9.8)
        self.assertFalse(self.a.ready)
        self.assertTrue(self.b.ready)
        self.room.play(self.a, {"pos": 500}, 100)
        self.room.pause(self.a, {"pos": 500}, 101)
        self.assertAlmostEqual(self.room.position(101), 10.8)

    def test_seek_compensates_for_the_age_of_the_message(self):
        self.start()
        self.room.seek(self.a, {"pos": 100, "at": 9.5}, 10)
        self.assertAlmostEqual(self.room.position(10), 100.5)
        self.room.seek(self.a, {"pos": 100, "at": -1000}, 10)
        self.assertAlmostEqual(self.room.position(10), 105)
        self.room.seek(self.a, {"pos": 99999}, 10)
        self.assertEqual(self.room.position(10), 6000)

    def test_speed_change_keeps_the_position(self):
        self.start()
        self.room.set_speed(self.a, {"speed": 2}, 10)
        self.assertEqual(self.room.position(10), 10)
        self.assertEqual(self.room.position(15), 20)

    def test_buffering_holds_the_room_for_a_limited_time(self):
        self.start()
        self.room.status(self.b, {"pos": 9.5, "buffering": True}, 10)
        self.assertTrue(self.room.held)
        self.assertFalse(self.room.paused)
        self.assertEqual(self.room.position(20), 9.5)
        self.room.status(self.b, {"buffering": False}, 20)
        self.assertEqual(self.room.position(21), 10.5)
        self.room.status(self.b, {"buffering": True}, 21)
        self.room.refresh(21 + srv.MAX_HOLD)
        self.assertFalse(self.room.held)

    def test_waits_for_a_lost_connection(self):
        self.start()
        self.room.lose(self.b, 20)
        self.assertTrue(self.room.held and not self.room.paused)
        self.assertEqual(self.room.position(100), 20)
        self.room.seen(self.b, {"pos": 14}, 100)       # goes back to where Bob was
        self.assertFalse(self.room.held)
        self.assertEqual(self.room.position(101), 15)
        self.room.lose(self.b, 111)
        self.room.seen(self.b, {"pos": 900}, 200)      # Bob went on alone
        self.assertEqual(self.room.position(200), 25)

    def test_coming_back_after_a_crash(self):
        self.start()
        self.room.lose(self.b, 20)
        self.assertTrue(self.room.held)
        back = self.room.join("bob", 30)
        self.assertEqual([u.name for u in self.room.users.values()], ["Ann", "Bob"])
        self.open(back, 30)
        self.assertTrue(back.match and back.ready)
        self.assertFalse(self.room.held or self.room.paused)
        self.assertEqual(self.room.position(31), 21)

    def test_coming_back_before_the_crash_is_noticed(self):
        self.start()
        self.a.last_seen, self.b.last_seen = 25, 15
        back = self.room.join("Bob", 20)
        self.assertEqual(back.name, "Bob (2)")
        self.open(back, 20)
        self.room.lose(self.b, 26)
        self.assertEqual([u.name for u in self.room.users.values()], ["Ann", "Bob"])
        self.assertFalse(self.room.held)

    def test_two_people_with_the_same_name(self):
        other = self.room.join("Bob", 0)
        self.start_all(other)
        self.b.last_seen = 15                          # both were there at the time
        self.room.lose(self.b, 26)
        self.assertEqual(len(self.room.users), 3)
        self.assertTrue(self.room.held)

    def start_all(self, *others):
        for user in others:
            self.open(user)
            self.room.set_ready(user, {"ready": True}, 0)
        self.start()

    def test_going_on_without_a_lost_user(self):
        self.start()
        self.room.lose(self.b, 20)
        self.room.force_play(self.a, {}, 30)
        self.assertFalse(self.room.held)
        self.assertEqual(self.room.position(31), 21)
        self.room.seen(self.b, {"pos": 15}, 40)        # doesn't pull the others back
        self.assertEqual(self.room.position(40), 30)
        self.room.lose(self.b, 50)                     # waits again the next time
        self.assertTrue(self.room.held)

    def test_settings(self):
        self.start()
        self.room.set_setting(self.a, {"name": "wait_lost", "on": False}, 1)
        self.room.set_setting(self.a, {"name": "wait_buffering", "on": False}, 1)
        self.room.lose(self.b, 20)
        self.room.status(self.a, {"buffering": True}, 20)
        self.assertFalse(self.room.held)
        self.room.set_setting(self.a, {"name": "wait_lost", "on": True}, 21)
        self.assertTrue(self.room.held)
        self.room.set_setting(self.a, {"name": "wait_lost", "on": False}, 22)
        self.assertFalse(self.room.held)
        for name in ("users", "__class__", None, []):
            with self.assertRaises(srv.ApiError):
                self.room.set_setting(self.a, {"name": name, "on": True}, 1)

    def test_late_joiner_follows_and_counts_as_ready(self):
        self.start()
        c = self.room.join("Cem", 30)
        self.open(c, 30, name="movie.MP4")
        self.assertTrue(c.match and c.ready)
        self.assertEqual(self.room.position(30), 30)

    def test_different_file_does_not_take_over_the_room(self):
        self.start()
        c = self.room.join("Cem", 30)
        self.open(c, 30, name="other.mkv", duration=100)
        self.assertFalse(c.match)
        self.room.seek(c, {"pos": 5}, 30)
        self.assertEqual(self.room.position(30), 30)
        self.room.accept(c, {}, 30)
        self.assertTrue(c.match)

    def test_same_length_counts_as_the_same_video_for_a_newcomer(self):
        self.start()
        c = self.room.join("Cem", 30)
        self.open(c, 30, name="film.1080p.mkv", duration=6001)
        self.assertTrue(c.match)

    def test_ignoring_the_file_name(self):
        def load(user, name, now):
            self.room.set_file(user, {"file": video(name, 5000), "ignore_name": True}, now)
        self.start()
        c = self.room.join("Cem", 30)
        load(c, "other.mkv", 30)
        self.assertTrue(c.match and c.ready)
        load(c, "better copy.mkv", 40)                 # doesn't switch the room
        self.assertEqual((self.room.file["name"], self.room.position(40)), ("Movie.mkv", 40))
        load(c, "part 2.mkv", 5900)                    # nearly over: the next video
        self.assertEqual(self.room.file["name"], "part 2.mkv")

    def test_reconnecting_with_an_accepted_file_does_not_switch_the_room(self):
        self.start()
        c = self.room.join("Cem", 30)
        self.open(c, 30, name="other.mkv", duration=100)
        self.room.accept(c, {}, 30)
        self.open(c, 40, name="other.mkv", duration=100)
        self.assertTrue(c.match and self.a.match)
        self.assertEqual(self.room.file["name"], "Movie.mkv")
        self.room.use_mine(c, {}, 50)
        self.assertEqual(self.room.file["name"], "other.mkv")

    def test_next_episode_continues_when_everyone_has_it(self):
        self.start()
        self.open(self.a, 5999, name="ep2.mkv")        # same length as before
        self.assertFalse(self.b.match)
        self.assertTrue(self.room.paused and self.room.waiting)
        self.open(self.b, 6001, name="ep2.mkv")
        self.assertFalse(self.room.paused)
        self.assertEqual(self.room.position(6001), 0)

    def test_same_file_opened_again_after_the_end(self):
        self.start()
        self.open(self.a, 6000)
        self.open(self.b, 6000)
        self.assertFalse(self.room.paused)
        self.assertEqual(self.room.position(6000), 0)

    def test_room_stops_when_nobody_watches(self):
        self.start()
        self.room.set_file(self.a, {}, 10)
        self.room.set_file(self.b, {}, 20)
        self.assertEqual(self.room.position(500), 20)

    def test_names_are_unique(self):
        self.assertEqual(self.room.join("ann", 0).name, "ann (2)")

    def test_rename(self):
        self.room.rename(self.b, {"name": " Can "}, 0)
        self.assertEqual((self.b.name, self.b.asked_name), ("Can", "Can"))
        self.assertEqual(self.room.events[-1]["name"], "Bob")
        self.room.rename(self.b, {"name": "ann"}, 0)
        self.assertEqual(self.b.name, "ann (2)")
        self.room.rename(self.a, {"name": "ANN"}, 0)
        self.assertEqual(self.a.name, "ANN")

    def test_garbage_does_not_break_anything(self):
        junk = [None, True, "x", float("nan"), float("inf"), 10**400, [], {}, -5]
        for name, handler in srv.Room.ACTIONS.items():
            for j in junk:
                data = dict.fromkeys(
                    ["pos", "at", "speed", "file", "ready", "gate", "text", "buffering",
                     "name", "on", "id"], j)
                for d in (data, dict(data, file={"name": j, "duration": j, "size": j})):
                    try:
                        handler(self.room, self.a, d, 1)
                    except srv.ApiError:
                        pass
                    json.dumps(self.room.snapshot(self.a, 1), allow_nan=False)


class HttpTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.server = srv.Server("pässword")
        self.listener = await self.server.start("127.0.0.1", 0)
        self.port = self.listener.sockets[0].getsockname()[1]

    async def asyncTearDown(self):
        self.listener.close()

    async def raw(self, data):
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        writer.write(data)
        reply = await reader.read()
        writer.close()
        return reply

    async def post(self, path, body, content_type="application/json"):
        body = json.dumps(body).encode()
        reply = await self.raw(
            b"POST %s HTTP/1.1\r\nContent-Type: %s\r\nContent-Length: %d\r\n\r\n%s"
            % (path.encode(), content_type.encode(), len(body), body))
        head, _, body = reply.partition(b"\r\n\r\n")
        return int(head.split()[1]), json.loads(body)

    async def join(self, name):
        status, reply = await self.post(
            "/join", {"room": "R", "name": name, "password": "pässword"})
        self.assertEqual(status, 200)
        return reply

    async def test_password(self):
        for password in ("no", None, 5):
            status, _ = await self.post("/join", {"room": "R", "name": "A", "password": password})
            self.assertEqual(status, 401)

    async def test_password_guessing_is_limited(self):
        async def guess(password, sender="203.0.113.7"):
            body = json.dumps({"password": password}).encode()
            reply = await self.raw(
                b"POST /rooms HTTP/1.1\r\nContent-Type: application/json\r\n"
                b"X-Forwarded-For: 1.1.1.1, %s\r\nContent-Length: %d\r\n\r\n%s"
                % (sender.encode(), len(body), body))
            return int(reply.split()[1])
        for _ in range(20):
            self.assertEqual(await guess(""), 401)     # asking isn't guessing
        for _ in range(srv.WRONG_PASSWORDS[0]):
            self.assertEqual(await guess("no"), 401)
        self.assertEqual(await guess("pässword"), 429)
        self.assertEqual(await guess("pässword", "203.0.113.8"), 200)
        self.server.sweep(time.monotonic() + srv.WRONG_PASSWORDS[1] + 1)
        self.assertEqual(await guess("pässword"), 200)

    async def test_key_instead_of_the_password(self):
        join = {"room": "R", "name": "A"}
        reply = await self.server.join(dict(join, password="pässword"), "1.1.1.1")
        key = reply["key"]
        self.assertNotIn("key", await self.server.join(dict(join, token=reply["token"]), "1.1.1.1"))
        self.assertNotIn(key, json.dumps(self.server.rooms["r"].snapshot(
            self.server.sessions[reply["token"]][1], 0)))
        self.assertNotEqual((await self.server.join(dict(join, key=key), "1.1.1.1"))["key"], key)
        await self.server.list_rooms({"key": key}, "1.1.1.1")

        again = srv.Server("pässword")                 # after a restart
        await again.join(dict(join, key=key), "1.1.1.1")
        date, number, signature = key.split(".")
        later = "%d" % (int(date) + 1)
        for bad in (key[:-1], key + "0", ".".join([later, number, signature]), signature, "", "ş",
                    "..", ".", "x" * 9999, None, 5, [], srv.Keys("other").make(time.time()),
                    self.server.keys.make(time.time() - srv.KEY_DAYS * 86400 - 1)):
            with self.assertRaises(srv.ApiError) as caught:
                await self.server.join(dict(join, key=bad), "1.1.1.1")
            self.assertEqual(caught.exception.status, 401)
        with self.assertRaises(srv.ApiError):          # after the password changed
            await srv.Server("new").join(dict(join, key=key), "1.1.1.1")
        self.assertNotIn("key", await srv.Server("").join(join, "1.1.1.1"))

    async def test_flooding_is_limited(self):
        self.server.actions.seconds = self.server.joins.seconds = 3600   # however slow this is
        a = await self.join("A")
        codes = [(await self.post("/action", {"token": a["token"], "type": "chat", "text": "x"}))[0]
                 for _ in range(srv.ACTIONS[0] + 1)]
        self.assertEqual((codes[-2], codes[-1]), (200, 429))
        with self.assertRaises(srv.ApiError):
            for i in range(srv.JOINS[0] + 1):
                await self.server.join({"room": "r%d" % i, "name": "x", "password": "pässword"}, "9.9.9.9")
        self.assertLessEqual(len(self.server.rooms), srv.JOINS[0] + 1)

    async def test_limits_do_not_affect_reconnecting(self):
        join = {"room": "R", "name": "A", "password": "pässword"}
        token = (await self.server.join(join, "1.1.1.1"))["token"]
        for _ in range(srv.JOINS[0] * 2):              # a very bad connection
            reply = await self.server.join(dict(join, token=token), "1.1.1.1")
            self.assertEqual((reply["token"], len(reply["users"])), (token, 1))
        for _ in range(srv.WRONG_PASSWORDS[0]):        # someone else on the new network
            with self.assertRaises(srv.ApiError):
                await self.server.join(dict(join, password="no"), "2.2.2.2")
        reply = await self.server.join(dict(join, token=token), "2.2.2.2")
        self.assertEqual((reply["token"], len(reply["users"])), (token, 1))
        with self.assertRaises(srv.ApiError):          # a made up session doesn't help
            await self.server.join(dict(join, token="x"), "2.2.2.2")
        with self.assertRaises(srv.ApiError):          # nor a real one in another room
            await self.server.join(dict(join, token=token, room="S"), "2.2.2.2")
        with self.assertRaises(srv.ApiError):
            for i in range(srv.JOINS[0] + 1):
                await self.server.join(dict(join, token=token, room="S%d" % i), "3.3.3.3")

    async def test_connections_are_limited(self):
        self.server.max_connections = 5
        idle = [await asyncio.open_connection("127.0.0.1", self.port) for _ in range(5)]
        await asyncio.sleep(0.1)
        with self.assertRaises((OSError, IndexError)):
            (await self.raw(b"GET / HTTP/1.1\r\n\r\n")).split()[1]
        for _, writer in idle:
            writer.close()
        await asyncio.sleep(0.2)
        self.assertIn(b" 200 ", await self.raw(b"GET / HTTP/1.1\r\n\r\n"))
        self.assertEqual(self.server.connections, {})

    def test_addresses(self):
        self.assertEqual(srv.network("::ffff:9.8.7.6"), "9.8.7.6")
        self.assertEqual(srv.network("2001:db8::1"), srv.network("2001:db8::2"))
        self.assertNotEqual(srv.network("2001:db8::1"), srv.network("2001:db8:0:1::1"))
        self.assertEqual(srv.network("::1"), srv.LOCAL)
        # Only a proxy on this machine is believed.
        self.assertEqual(srv.sender("9.8.7.6", {"x-forwarded-for": "1.2.3.4"}), "9.8.7.6")

    async def test_poll_returns_when_something_happens(self):
        a = await self.join("A")
        poll = asyncio.ensure_future(self.post("/poll", {"token": a["token"], "since": a["v"]}))
        await asyncio.sleep(0.1)
        self.assertFalse(poll.done())
        b = await self.join("B")
        await self.post("/action", {"token": b["token"], "type": "chat", "text": "şğı 😀"})
        status, reply = await asyncio.wait_for(poll, 2)
        self.assertEqual((status, len(reply["users"])), (200, 2))
        _, reply = await self.post("/poll", {"token": a["token"], "since": reply["v"] - 1})
        self.assertEqual(reply["events"][-1]["text"], "şğı 😀")
        self.assertNotIn(b["token"], json.dumps(reply))

    async def test_session_can_be_resumed_and_expires(self):
        a = await self.join("A")
        _, again = await self.post("/join", {
            "room": "R", "name": "A", "password": "pässword", "token": a["token"]})
        self.assertEqual((again["token"], len(again["users"])), (a["token"], 1))
        self.assertEqual(again["version"], srv.VERSION)
        user = self.server.sessions[a["token"]][1]
        self.server.sweep(user.last_seen + srv.USER_TIMEOUT + 1)
        status, _ = await self.post("/action", {"token": a["token"], "type": "play"})
        self.assertEqual(status, 404)
        self.server.sweep(user.last_seen + 2 * srv.EMPTY_ROOM_TTL + 60)
        self.assertEqual(self.server.rooms, {})

    async def test_old_session_ends_when_someone_comes_back(self):
        old = await self.join("A")
        user = self.server.sessions[old["token"]][1]
        user.lost = True
        new = await self.join("A")
        self.assertEqual((len(new["users"]), len(self.server.sessions)), (1, 1))
        self.assertEqual((await self.post("/action", {"token": old["token"], "type": "play"}))[0], 404)
        self.assertEqual((await self.post("/action", {"token": new["token"], "type": "play"}))[0], 200)
        user.last_seen -= srv.LOST_AFTER - 1           # crashes, back before it's noticed
        again = await self.join("A")
        self.assertEqual(len(again["users"]), 2)
        self.server.sweep(user.last_seen + srv.LOST_AFTER + 0.5)
        self.assertEqual(list(self.server.sessions), [again["token"]])

    async def test_lost_user_is_waited_for_and_then_removed(self):
        users = []
        for name in "AB":
            token = (await self.join(name))["token"]
            await self.post("/action", {"token": token, "type": "file", "file": video()})
            await self.post("/action", {"token": token, "type": "play"})
            users.append(self.server.sessions[token][1])
        room = self.server.rooms["r"]
        a, b = users
        self.assertFalse(room.paused)
        seen = b.last_seen
        a.last_seen = seen + 1000
        self.server.sweep(seen + srv.LOST_AFTER + 1)
        self.assertTrue(b.lost and room.held)
        self.server.sweep(seen + srv.LOST_TIMEOUT - 1)
        self.assertEqual(len(room.users), 2)
        self.server.sweep(seen + srv.LOST_TIMEOUT + 1)
        self.assertEqual(len(room.users), 1)
        self.assertTrue(room.paused)               # doesn't start by surprise

    async def test_bookmarks(self):
        a, b = (await self.join("A"))["token"], (await self.join("B"))["token"]

        async def act(token, **data):
            return await self.post("/action", dict(data, token=token))
        self.assertEqual((await act(a, type="bookmark", pos=5, text="no video"))[0], 400)
        await act(a, type="file", file=video())
        await act(b, type="file", file=video("Other.mkv", 99))
        self.assertEqual((await act(a, type="bookmark", pos=None, text="x"))[0], 400)
        await act(a, type="bookmark", pos=75.5, text=" iyi sahne ğ ")
        await act(b, type="bookmark", pos=3)
        _, reply = await act(a, type="status")
        self.assertEqual(reply["bookmarks"], 2)
        self.assertNotIn("bookmark", json.dumps(reply["events"]))       # nobody is told
        _, reply = await self.post("/bookmarks", {"token": b})
        self.assertEqual(reply["bookmarks"], [
            {"id": 2, "pos": 3.0, "text": "", "name": "B", "file": "Other.mkv"},
            {"id": 1, "pos": 75.5, "text": "iyi sahne ğ", "name": "A", "file": "Movie.mkv"}])
        for wrong in (99, None, [], "1"):
            await act(b, type="delete_bookmark", id=wrong)
        _, reply = await act(b, type="delete_bookmark", id=1)
        self.assertEqual(reply["bookmarks"], 1)
        self.assertEqual((await self.post("/bookmarks", {"token": "x"}))[0], 404)
        for _ in range(srv.MAX_BOOKMARKS):
            status, _ = await act(a, type="bookmark", pos=1)
        self.assertEqual(status, 403)

    async def test_listing_rooms(self):
        self.assertEqual((await self.post("/rooms", {"password": "no"}))[0], 401)
        ask = {"password": "pässword"}
        self.assertEqual(await self.post("/rooms", ask), (200, {"rooms": []}))
        for room, name in (("Kino ğ", "A"), ("busy", "A"), ("busy", "B")):
            await self.post("/join", dict(ask, room=room, name=name))
        a = await self.join("A")
        await self.post("/action", {"token": a["token"], "type": "leave"})
        self.assertEqual((await self.post("/rooms", ask))[1]["rooms"], [
            {"name": "busy", "users": 2}, {"name": "Kino ğ", "users": 1}, {"name": "R", "users": 0}])
        empty_since = self.server.rooms["r"].empty_since
        for room, user in self.server.sessions.values():
            user.last_seen = empty_since + srv.EMPTY_ROOM_TTL
        self.server.sweep(empty_since + srv.EMPTY_ROOM_TTL - 1)
        self.assertEqual(len(self.server.rooms), 3)
        self.server.sweep(empty_since + srv.EMPTY_ROOM_TTL + 1)
        self.assertEqual(sorted(self.server.rooms), ["busy", "kino ğ"])

    async def test_bad_requests(self):
        self.assertIn(b" 200 ", await self.raw(b"GET / HTTP/1.1\r\n\r\n"))
        self.assertIn(b" 400 ", await self.raw(b"nonsense\r\n\r\n"))
        self.assertIn(b" 405 ", await self.raw(b"GET /poll HTTP/1.1\r\n\r\n"))
        self.assertIn(b" 413 ", await self.raw(
            b"POST /join HTTP/1.1\r\nContent-Type: application/json\r\nContent-Length: 99999999\r\n\r\n"))
        self.assertEqual((await self.post("/join", {}, "text/plain"))[0], 415)
        self.assertEqual((await self.post("/join", [1]))[0], 400)
        for body in ({}, {"token": []}, {"token": "x"}):
            self.assertEqual((await self.post("/action", body))[0], 404)
        a = await self.join("A")
        for kind in (None, [], "nope", "__init__"):
            self.assertEqual((await self.post("/action", {"token": a["token"], "type": kind}))[0], 400)


if __name__ == "__main__":
    unittest.main()
