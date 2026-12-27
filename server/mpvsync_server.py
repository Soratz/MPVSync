#!/usr/bin/env python3
"""MPVSync server: keeps mpv players in the same room in sync.

One file, standard library only, Python 3.8+.

    python mpvsync_server.py --port 8765 --password choose-your-own

The server owns the state of each room (position, paused, speed, who is ready).
Clients send JSON over HTTP:

    POST /join    enter a room, or resume a session after a dropped connection
    POST /action  play, pause, seek, ready, chat, ...
    POST /poll    wait until the room changes (long poll)
    POST /rooms   list the rooms
    POST /bookmarks  list the bookmarks in the room

Every reply but the lists is a full snapshot of the room, so a client that misses
an update only has to ask again.
"""

import argparse
import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
import math
import os
import secrets
import ssl
import time
from collections import deque

VERSION = "1.0.16"         # set by .githooks/pre-commit

POLL_SECONDS = 25        # how long /poll waits before it answers "nothing new"
LOST_AFTER = 10          # clients send a heartbeat every 5 s
USER_TIMEOUT = 20        # a silent user is removed after this long ...
LOST_TIMEOUT = 300       # ... or this long if the room waits for them
EMPTY_ROOM_TTL = 15 * 60 # an empty room is deleted after this long
MAX_HOLD = 30            # longest time one buffering user can hold up a room
MAX_BODY = 64 * 1024
MAX_HEADERS = 16 * 1024
MAX_ROOMS = 1000
MAX_LISTED = 200
MAX_USERS = 50
MAX_EVENTS = 50
MAX_BOOKMARKS = 200
MAX_CONNECTIONS = 4000   # in total, less if the system allows fewer open files
MAX_PER_ADDRESS = 100    # connections; a user needs two
# (how many, in how many seconds)
WRONG_PASSWORDS = (10, 600)      # per address
JOINS = (30, 60)                 # per address
ACTIONS = (250, 5)               # per user
KEY_DAYS = 90            # how long an addon may stay away without the password

log = logging.getLogger("mpvsync")


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


# --------------------------------------------------------------------- input

def number(value, low, high, default=None):
    """A finite float clamped to [low, high], or default if it isn't a number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    try:
        value = float(value)
    except OverflowError:
        return default
    if not math.isfinite(value):
        return default
    return min(max(value, low), high)


def text(value, limit):
    """A trimmed single-line string without control characters."""
    if not isinstance(value, str):
        return ""
    value = "".join(c if c.isprintable() else " " for c in value)
    # Unpaired surrogates are valid JSON but cannot be encoded as UTF-8.
    value = value.encode("utf-8", "replace").decode("utf-8")
    return value.strip()[:limit].strip()


def clean_file(value):
    if not isinstance(value, dict):
        return None
    return {
        "name": text(value.get("name"), 300) or "unknown",
        "duration": number(value.get("duration"), 0, 1e7, 0.0),
        "size": number(value.get("size"), 0, 1e15, 0.0),
    }


def same_file(a, b, by_duration):
    """Whether two users have the same video.

    Copies of one video often have different names, so a matching length also
    counts, but only if by_duration is set: episodes of a series often have the
    same length too, and moving on to the next one must not count as a match.
    """
    def stem(name):
        return os.path.splitext(name)[0].casefold()

    if stem(a["name"]) == stem(b["name"]):
        return True
    if a["size"] and a["size"] == b["size"]:
        return True
    return bool(by_duration and a["duration"] and b["duration"]
                and abs(a["duration"] - b["duration"]) <= 2)


def clock(seconds):
    seconds = int(seconds)
    h, m, s = seconds // 3600, seconds // 60 % 60, seconds % 60
    return "%d:%02d:%02d" % (h, m, s) if h else "%d:%02d" % (m, s)


# -------------------------------------------------------------------- limits

LOCAL = "local"


def network(address):
    """What counts as one address: an IPv4 address or an IPv6 /64 network."""
    try:
        ip = ipaddress.ip_address(address.partition("%")[0])
    except ValueError:
        return None
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if ip.is_loopback:
        return LOCAL
    return str(ip) if ip.version == 4 else str(ipaddress.ip_network((ip, 64), strict=False))


def sender(peer, headers):
    """Who sent a request. A reverse proxy on this machine says so in a header."""
    if peer == LOCAL:
        return network(headers.get("x-forwarded-for", "").split(",")[-1].strip()) or LOCAL
    return peer


class Limiter:
    """Counts events per key in time windows."""

    def __init__(self, limit, seconds):
        self.limit = limit
        self.seconds = seconds
        self.windows = {}             # key -> [count, end]

    def wait(self, key, now):
        """Seconds until `key` may go on, 0 if it may now."""
        count, end = self.windows.get(key, (0, 0))
        return end - now if count >= self.limit and now < end else 0

    def hit(self, key, now):
        window = self.windows.get(key)
        if window is None or now >= window[1]:
            window = self.windows[key] = [0, now + self.seconds]
        window[0] += 1

    def sweep(self, now):
        for key in [k for k, w in self.windows.items() if now >= w[1]]:
            del self.windows[key]


class Keys:
    """Keys that addons save instead of the password.

    A key is a random number and a date, signed with a secret made from the
    password. The server stores nothing: keys survive a restart, and all of them
    stop working when the password changes. Making the secret is slow on purpose,
    so that a stolen key is of little use for guessing the password.
    """

    def __init__(self, password):
        self.secret = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8", "replace"), b"mpvsync key", 600000)

    def sign(self, text):
        return hmac.new(self.secret, text.encode("ascii"), hashlib.sha256).hexdigest()

    def make(self, today):
        text = "%d.%s" % (today + KEY_DAYS * 86400, secrets.token_hex(8))
        return text + "." + self.sign(text)

    def valid(self, key, today):
        if not isinstance(key, str) or len(key) > 200 or not key.isascii():
            return False
        text, _, signature = key.rpartition(".")
        if not hmac.compare_digest(signature, self.sign(text)):
            return False
        return int(text.partition(".")[0]) > today


# --------------------------------------------------------------------- rooms

class User:
    def __init__(self, uid, name, now):
        self.id = uid
        self.name = name              # unique in the room, e.g. "Bob (2)"
        self.asked_name = name
        self.joined = now
        self.token = secrets.token_urlsafe(24)
        self.last_seen = now
        self.ready = False
        self.file = None
        self.match = False            # has the room's video open and follows it
        self.pos = None               # last reported position
        self.buffering_since = None
        self.lost = False             # hasn't been heard from for a while
        self.skipped = False          # the others chose to go on without them


class Room:
    """State of one room. Every method takes the current time as `now`."""

    def __init__(self, name, now):
        self.name = name
        self.users = {}
        self.next_uid = 1
        self.version = 1              # grows with every visible change
        self.rev = 1                  # grows when clients must adopt the position
        self.file = None
        self.paused = True
        self.held = False             # paused until someone is back or has buffered
        self.pos = 0.0                # position at time `at`
        self.at = now
        self.speed = 1.0
        self.gate = True              # play only starts when everyone is ready
        self.wait_lost = True         # pause while someone's connection is lost
        self.wait_buffering = True    # pause while someone's video is buffering
        self.waiting = False          # someone pressed play, not everyone is ready
        self.carry = set()            # users watching when the video changed
        self.events = deque(maxlen=MAX_EVENTS)
        self.next_event = 1
        self.bookmarks = []           # they go when the room goes
        self.next_bookmark = 1
        self.empty_since = now
        self.changed = asyncio.Event()

    # -- basics

    def bump(self):
        self.version += 1
        event, self.changed = self.changed, asyncio.Event()
        event.set()

    def say(self, user, kind, message):
        self.events.append({"id": self.next_event, "kind": kind, "uid": user.id,
                            "name": user.name, "text": message})
        self.next_event += 1
        self.bump()

    def position(self, now):
        pos = self.pos
        if not (self.paused or self.held):
            pos += max(0.0, now - self.at) * self.speed
        if self.file and self.file["duration"]:
            pos = min(pos, self.file["duration"])
        return pos

    def rebase(self, now, pos=None):
        """Anchor the position at `now`, before anything that affects it changes."""
        self.pos = self.position(now) if pos is None else pos
        self.at = now

    def ready_count(self):
        return "%d/%d" % (sum(u.ready for u in self.users.values()), len(self.users))

    def refresh(self, now):
        """Re-evaluate whatever depends on the set of users and their state."""
        if not self.paused and not any(u.match for u in self.users.values()):
            self.rebase(now)
            self.paused = True
            self.bump()
        held = not self.paused and any(
            self.waits_for(u, now) for u in self.users.values())
        if held != self.held:
            self.rebase(now)
            self.held = held
            self.bump()
        self.try_start(now)

    def waits_for(self, user, now):
        """Whether `user` is a reason to interrupt playback."""
        if not user.match or user.skipped:
            return False
        if user.lost:
            return self.wait_lost
        return (self.wait_buffering and user.buffering_since is not None
                and now - user.buffering_since < MAX_HOLD)

    def try_start(self, now):
        if not self.waiting or not self.users:
            return
        if self.gate and not all(u.ready for u in self.users.values()):
            return
        self.rebase(now)
        self.waiting = False
        self.paused = False
        self.rev += 1
        self.bump()
        self.refresh(now)

    # -- membership

    def unique_name(self, name, user=None):
        taken = {u.name.casefold() for u in self.users.values() if u is not user}
        unique, n = name, 2
        while unique.casefold() in taken:
            unique, n = "%s (%d)" % (name, n), n + 1
        return unique

    def rename(self, user, data, now):
        name = text(data.get("name"), 32)
        if not name:
            raise ApiError(400, "A name is required")
        user.asked_name, unique = name, self.unique_name(name, user)
        if unique != user.name:
            self.say(user, "info", "is now called " + unique)
            user.name = unique

    def join(self, name, now):
        # Someone whose player crashed comes back as a new session. They take their
        # old place, or the room would go on waiting for the player that crashed.
        for user in self.users.values():
            if user.lost and user.asked_name.casefold() == name.casefold():
                user.token = secrets.token_urlsafe(24)
                user.last_seen = user.joined = now
                user.lost = user.skipped = user.match = user.ready = False
                user.file = None
                self.say(user, "info", "is back")
                self.refresh(now)
                return user
        if len(self.users) >= MAX_USERS:
            raise ApiError(403, "This room is full")
        user = User(self.next_uid, self.unique_name(name), now)
        user.asked_name = name
        self.next_uid += 1
        self.users[user.id] = user
        self.say(user, "info", "joined")
        return user

    def leave(self, user, now, reason="left"):
        if self.users.pop(user.id, None) is None:
            return
        self.carry.discard(user.id)
        if not self.users:
            self.waiting = False
            self.empty_since = now
        self.say(user, "info", reason)
        self.refresh(now)

    def lose(self, user, now):
        """Nothing was heard from `user` for LOST_AFTER seconds."""
        for other in self.users.values():
            if other.joined > user.last_seen and not other.lost \
                    and other.asked_name.casefold() == user.asked_name.casefold():
                # They came back before the old player was noticed to be gone.
                del self.users[user.id]
                self.carry.discard(user.id)
                other.name = user.name
                self.bump()
                self.refresh(now)
                return
        user.lost = True
        user.buffering_since = None
        self.say(user, "info", "lost connection")
        self.refresh(now)

    def seen(self, user, data, now):
        """`user` sent a request."""
        user.last_seen = now
        if not user.lost:
            return
        pos = number(data.get("pos"), 0, 1e7)
        if self.held and user.match and pos is not None \
                and self.pos - 15 < pos < self.pos:
            self.pos = pos            # go back to where they got stuck
            self.rev += 1
        user.lost = user.skipped = False
        self.say(user, "info", "is back")
        self.refresh(now)

    def give_up(self, user, now):
        """`user` didn't come back. Don't start playing all of a sudden."""
        if user.match and user.lost and self.wait_lost and not user.skipped \
                and (self.waiting or not self.paused):
            self.stop(now)
        self.leave(user, now, "didn't come back")

    # -- playback

    def nearby(self, user, data, now):
        """The position to use when `user` pauses or resumes.

        Their own position, so their picture doesn't jump, unless they were out
        of sync: then the room's position wins.
        """
        here = self.position(now)
        pos = number(data.get("pos"), 0, 1e7)
        if pos is None or not user.match:
            return here
        if not self.paused:
            pos += self.age(data, now) * self.speed
        return pos if abs(pos - here) < 3 else here

    @staticmethod
    def age(data, now):
        """Seconds since the client measured the position it sent."""
        return now - number(data.get("at"), now - 5, now, now)

    def play(self, user, data, now):
        self.rebase(now, self.nearby(user, data, now) if self.paused else None)
        if not self.paused:
            return
        user.ready = True
        self.waiting = True
        self.try_start(now)
        if self.paused:
            self.say(user, "info", "wants to play (%s ready)" % self.ready_count())
        else:
            self.pos += self.age(data, now) * self.speed
            self.say(user, "info", "started playback")

    def force_play(self, user, data, now):
        if not self.paused and not self.held:
            return
        for u in self.users.values():
            u.skipped = u.lost or u.buffering_since is not None
        if self.paused:
            self.rebase(now)
            self.paused = False
            self.waiting = False
            self.rev += 1
        self.say(user, "info", "started playback without waiting")
        self.refresh(now)

    def pause(self, user, data, now):
        if self.paused:
            self.waiting = False
            self.bump()
            return
        # The client measured this after it paused, so it doesn't age.
        here = self.position(now)
        pos = number(data.get("pos"), 0, 1e7)
        self.stop(now, pos if user.match and pos is not None
                  and abs(pos - here) < 3 else here)
        user.ready = False
        self.say(user, "info", "paused at " + clock(self.pos))

    def stop(self, now, pos=None):
        self.rebase(now, pos)
        self.paused = True
        self.held = False
        self.waiting = False
        self.carry.clear()
        self.rev += 1

    def seek(self, user, data, now):
        pos = number(data.get("pos"), 0, 1e7)
        if pos is None:
            raise ApiError(400, "seek needs a position")
        if not user.match:
            return
        if not (self.paused or self.held):
            pos += self.age(data, now) * self.speed
        self.rebase(now, pos)
        self.rev += 1
        self.say(user, "info", "jumped to " + clock(self.position(now)))

    def set_speed(self, user, data, now):
        speed = number(data.get("speed"), 0.1, 10)
        if speed is None:
            raise ApiError(400, "speed needs a number")
        if not user.match or abs(speed - self.speed) < 0.001:
            return
        self.rebase(now)
        self.speed = speed
        self.say(user, "info", "set speed to %gx" % round(speed, 2))

    # -- the video

    def set_file(self, user, data, now):
        new = clean_file(data.get("file"))
        previous, was_synced = user.file, user.match
        user.file = new
        user.buffering_since = None
        if new is None:
            user.match = user.ready = False
            self.bump()
            self.refresh(now)
            return
        others = any(u.match for u in self.users.values() if u is not user)
        length = self.file["duration"] if self.file else 0
        # With "ignore file name" any file counts as the room's video, except when it
        # was nearly over: then this is the next one.
        ignore_name = data.get("ignore_name") is True and not (
            was_synced and length and self.position(now) > length * 0.9)
        if self.file and (ignore_name or (was_synced and new == previous)
                          or same_file(new, self.file, by_duration=not was_synced)):
            ended = (was_synced and self.file["duration"] > 10
                     and self.position(now) >= self.file["duration"] - 1)
            if ended:                 # opened again after it finished
                self.switch(user, data, now)
            else:
                self.follow(user, now)
        elif self.file is None or was_synced or not others:
            self.switch(user, data, now)
        else:
            user.match = user.ready = False
            self.say(user, "info", "opened a different file: " + new["name"])
            self.refresh(now)

    def follow(self, user, now):
        """`user` has the room's video open."""
        user.match = True
        if not self.paused or user.id in self.carry:
            user.ready = True
        self.bump()
        self.refresh(now)

    def switch(self, user, data, now):
        """Make `user`'s video the one the room watches."""
        first = self.file is None
        playing = not self.paused
        watching = {u.id for u in self.users.values() if u.match} | {user.id}
        self.file = user.file
        self.rebase(now, number(data.get("pos"), 0, 1e7, 0.0))
        self.held = False
        self.waiting = False
        self.carry = watching if playing else set()
        self.rev += 1
        for u in self.users.values():
            u.match = u is user or bool(
                u.file and same_file(u.file, self.file, by_duration=False))
            u.ready = playing and u.match
            u.buffering_since = None
        if self.gate:
            # When one video runs into the next, carry on as soon as everyone who
            # was watching has it open.
            self.paused = True
            self.waiting = playing
        elif first:
            self.paused = bool(data.get("paused", True))
        self.say(user, "info", "opened " + self.file["name"])
        self.refresh(now)

    def accept(self, user, data, now):
        """Follow the room although the files look different."""
        if user.file and self.file and not user.match:
            self.follow(user, now)

    def use_mine(self, user, data, now):
        if user.file and not (user.match and self.file
                              and same_file(user.file, self.file, by_duration=False)):
            self.switch(user, data, now)

    # -- everything else

    def set_ready(self, user, data, now):
        ready = bool(data.get("ready"))
        if ready == user.ready:
            return
        user.ready = ready
        if self.gate and not ready and not self.paused:
            self.stop(now)
            self.waiting = True       # continue as soon as they are ready again
        self.say(user, "info", "is %s (%s)" % (
            "ready" if ready else "not ready", self.ready_count()))
        self.refresh(now)

    SETTINGS = {
        "gate": "ready check",
        "wait_lost": "waiting for lost connections",
        "wait_buffering": "waiting for buffering",
    }

    def set_setting(self, user, data, now):
        name, on = data.get("name"), bool(data.get("on"))
        if not isinstance(name, str) or name not in self.SETTINGS:
            raise ApiError(400, "Unknown setting")
        if getattr(self, name) == on:
            return
        setattr(self, name, on)
        self.say(user, "info", "turned %s %s" % (self.SETTINGS[name], "on" if on else "off"))
        self.refresh(now)

    def set_gate(self, user, data, now):
        """What addons before 1.0.6 send."""
        self.set_setting(user, {"name": "gate", "on": data.get("gate")}, now)

    def chat(self, user, data, now):
        message = text(data.get("text"), 500)
        if message:
            self.say(user, "chat", message)

    def add_bookmark(self, user, data, now):
        pos = number(data.get("pos"), 0, 1e7)
        if pos is None or user.file is None:
            raise ApiError(400, "A bookmark needs an open video")
        if len(self.bookmarks) >= MAX_BOOKMARKS:
            raise ApiError(403, "This room has too many bookmarks")
        self.bookmarks.append({
            "id": self.next_bookmark, "pos": pos, "name": user.name,
            "text": text(data.get("text"), 200),
            "file": (self.file if user.match else user.file)["name"]})
        self.next_bookmark += 1
        self.bump()                   # updates the count, without a message

    def delete_bookmark(self, user, data, now):
        for bookmark in self.bookmarks:
            if bookmark["id"] == data.get("id"):
                self.bookmarks.remove(bookmark)
                self.say(user, "info", "deleted the bookmark at " + clock(bookmark["pos"]))
                return

    def status(self, user, data, now):
        """Heartbeat. Only wakes the other clients if buffering changed."""
        user.pos = number(data.get("pos"), 0, 1e7)
        buffering = bool(data.get("buffering"))
        if buffering == (user.buffering_since is not None):
            return
        user.buffering_since = now if buffering else None
        user.skipped = False
        self.bump()
        was_held = self.held
        self.refresh(now)
        if self.held and not was_held and user.pos is not None \
                and self.pos - 5 < user.pos < self.pos:
            self.pos = user.pos       # wait where the buffering user got stuck

    ACTIONS = {
        "play": play, "force_play": force_play, "pause": pause, "seek": seek,
        "speed": set_speed, "file": set_file, "accept": accept,
        "use_mine": use_mine, "ready": set_ready, "gate": set_gate,
        "setting": set_setting, "rename": rename,
        "chat": chat, "status": status,
        "bookmark": add_bookmark, "delete_bookmark": delete_bookmark,
    }

    def snapshot(self, user, now):
        return {
            "v": self.version,
            "now": now,
            "room": self.name,
            "me": user.id,
            "play": {
                "rev": self.rev,
                "paused": self.paused,
                "held": self.held,
                "pos": self.pos,
                "at": self.at,
                "speed": self.speed,
                "gate": self.gate,
                "waiting": self.waiting,
            },
            "settings": {name: getattr(self, name) for name in self.SETTINGS},
            "bookmarks": len(self.bookmarks),
            "file": self.file,
            "users": [{
                "id": u.id, "name": u.name, "ready": u.ready, "match": u.match,
                "file": u.file and u.file["name"],
                "buffering": u.buffering_since is not None, "lost": u.lost,
            } for u in self.users.values()],
            "events": list(self.events),
        }


# -------------------------------------------------------------------- server

class Server:
    def __init__(self, password="", room_ttl=EMPTY_ROOM_TTL):
        self.password = password
        self.keys = Keys(password) if password else None
        self.room_ttl = room_ttl
        self.rooms = {}
        self.sessions = {}            # token -> (room, user)
        self.wrong_passwords = Limiter(*WRONG_PASSWORDS)
        self.joins = Limiter(*JOINS)
        self.actions = Limiter(*ACTIONS)
        self.connections = {}         # address -> open connections
        self.max_connections = MAX_CONNECTIONS

    def session(self, data):
        token = data.get("token")
        found = self.sessions.get(token) if isinstance(token, str) else None
        if not found:
            raise ApiError(404, "Unknown session")
        found[0].seen(found[1], data, time.monotonic())
        return found

    def check_password(self, data, address):
        if not self.password or self.keys.valid(data.get("key"), time.time()):
            return
        now = time.monotonic()
        wait = self.wrong_passwords.wait(address, now)
        if wait:
            raise ApiError(429, "Too many wrong passwords. Try again in %d minutes."
                           % math.ceil(wait / 60))
        password = data.get("password")
        password = password if isinstance(password, str) else ""
        if not hmac.compare_digest(
                password.encode("utf-8", "replace"), self.password.encode("utf-8")):
            if password:              # the addon first asks without one
                self.wrong_passwords.hit(address, now)
            raise ApiError(401, "Wrong password")

    async def list_rooms(self, data, address):
        self.check_password(data, address)
        rooms = [{"name": r.name, "users": len(r.users)} for r in self.rooms.values()]
        rooms.sort(key=lambda r: (-r["users"], r["name"].casefold()))
        return {"rooms": rooms[:MAX_LISTED]}

    async def join(self, data, address):
        name, room_name = text(data.get("name"), 32), text(data.get("room"), 64)
        now = time.monotonic()
        room_key = room_name.casefold()
        room = self.rooms.get(room_key)
        reply = {"version": VERSION}

        old = data.get("token")
        found = self.sessions.get(old) if isinstance(old, str) else None
        if found and found[0] is room:
            # Back in the same room. They gave the password before, and the limits
            # don't apply, so a bad connection or a new address locks nobody out.
            user = found[1]
            room.seen(user, data, now)
        else:
            self.check_password(data, address)
            if not name or not room_name:
                raise ApiError(400, "A room and a name are required")
            if address != LOCAL:
                if self.joins.wait(address, now):
                    raise ApiError(429, "Too many attempts. Try again in a minute.")
                self.joins.hit(address, now)
            if room is None:
                if len(self.rooms) >= MAX_ROOMS:
                    raise ApiError(503, "The server is full")
                room = self.rooms[room_key] = Room(room_name, now)
            user = room.join(name, now)
            # Their session from before a crash, if they had one.
            for token in [t for t, (_, u) in self.sessions.items() if u is user]:
                del self.sessions[token]
            self.sessions[user.token] = (room, user)
            log.info("%s joined %s", user.name, room.name)
            if self.keys:
                reply["key"] = self.keys.make(time.time())
        return dict(room.snapshot(user, now), token=user.token, **reply)

    async def action(self, data, address):
        room, user = self.session(data)
        now = time.monotonic()
        if self.actions.wait(user.token, now):
            raise ApiError(429, "Too fast")
        self.actions.hit(user.token, now)
        kind = data.get("type")
        if kind == "leave":
            self.drop(room, user, now)
            return {}
        handler = Room.ACTIONS.get(kind) if isinstance(kind, str) else None
        if handler is None:
            raise ApiError(400, "Unknown action")
        handler(room, user, data, now)
        return room.snapshot(user, now)

    async def list_bookmarks(self, data, address):
        room, _ = self.session(data)
        return {"bookmarks": sorted(room.bookmarks, key=lambda b: b["pos"])}

    async def poll(self, data, address):
        room, user = self.session(data)
        if data.get("since") == room.version:
            try:
                await asyncio.wait_for(room.changed.wait(), POLL_SECONDS)
            except asyncio.TimeoutError:
                pass
            if user.token not in self.sessions:
                raise ApiError(404, "Unknown session")
        return room.snapshot(user, time.monotonic())

    def drop(self, room, user, now, timed_out=False):
        self.sessions.pop(user.token, None)
        (room.give_up if timed_out else room.leave)(user, now)
        log.info("%s %s %s", user.name, "timed out in" if timed_out else "left", room.name)

    async def housekeeping(self):
        while True:
            await asyncio.sleep(1)
            try:
                self.sweep(time.monotonic())
            except Exception:
                log.exception("housekeeping failed")

    def sweep(self, now):
        for limiter in (self.wrong_passwords, self.joins, self.actions):
            limiter.sweep(now)
        for key, room in list(self.rooms.items()):
            for user in list(room.users.values()):
                silent = now - user.last_seen
                waited_for = room.wait_lost and user.match and not user.skipped
                if silent > (LOST_TIMEOUT if waited_for else USER_TIMEOUT):
                    self.drop(room, user, now, timed_out=True)
                elif silent > LOST_AFTER and not user.lost:
                    room.lose(user, now)
                    if user.id not in room.users:
                        del self.sessions[user.token]
            room.refresh(now)
            if not room.users and now - room.empty_since > self.room_ttl:
                del self.rooms[key]
                log.info("deleted empty room %s", room.name)

    # -- HTTP

    async def respond(self, method, path, headers, reader, address):
        """Read the rest of one request. Returns (status, body)."""
        if path == "/" and method == "GET":
            return 200, {"mpvsync": VERSION}
        handler = {"/join": self.join, "/action": self.action,
                   "/poll": self.poll, "/rooms": self.list_rooms,
                   "/bookmarks": self.list_bookmarks}.get(path)
        if handler is None:
            raise ApiError(404, "Not found")
        if method != "POST":
            raise ApiError(405, "Use POST")
        # Browsers can't send this type to another site without asking first, so
        # web pages can't talk to a server on the visitor's network.
        if not headers.get("content-type", "").startswith("application/json"):
            raise ApiError(415, "Send application/json")
        length = headers.get("content-length", "")
        if not (length.isascii() and length.isdigit()):
            raise ApiError(411, "Content-Length is required")
        if len(length) > 9 or int(length) > MAX_BODY:
            raise ApiError(413, "Request too large")
        body = await asyncio.wait_for(reader.readexactly(int(length)), 10)
        try:
            data = json.loads(body)
        except (ValueError, RecursionError):
            raise ApiError(400, "Invalid JSON")
        if not isinstance(data, dict):
            raise ApiError(400, "Expected a JSON object")
        return 200, await handler(data, address)

    async def handle(self, reader, writer):
        peer = network((writer.get_extra_info("peername") or ("",))[0])
        if sum(self.connections.values()) >= self.max_connections or (
                peer != LOCAL and self.connections.get(peer, 0) >= MAX_PER_ADDRESS):
            writer.transport.abort()
            return
        self.connections[peer] = self.connections.get(peer, 0) + 1
        try:
            await self.serve(reader, writer, peer)
        finally:
            self.connections[peer] -= 1
            if not self.connections[peer]:
                del self.connections[peer]

    async def serve(self, reader, writer, peer):
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
            lines = head.decode("latin-1").split("\r\n")
            headers = {}
            for line in lines[1:]:
                key, _, value = line.partition(":")
                headers[key.strip().lower()] = value.strip()
            try:
                parts = lines[0].split(" ")
                if len(parts) != 3:
                    raise ApiError(400, "Bad request")
                status, reply = await self.respond(
                    parts[0], parts[1].partition("?")[0], headers, reader,
                    sender(peer, headers))
            except ApiError as e:
                status, reply = e.status, {"error": e.message}
            except (asyncio.IncompleteReadError, asyncio.TimeoutError):
                raise
            except Exception:
                log.exception("request failed")
                status, reply = 500, {"error": "Internal error"}
            body = json.dumps(reply).encode("ascii")
            writer.write((
                "HTTP/1.1 %d %s\r\nContent-Type: application/json\r\n"
                "Content-Length: %d\r\nCache-Control: no-store\r\n"
                "Connection: close\r\n\r\n" % (
                    status, "OK" if status == 200 else "Error", len(body))
            ).encode("ascii") + body)
            await asyncio.wait_for(writer.drain(), 10)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError,
                asyncio.TimeoutError, OSError):
            pass                      # the client went away or isn't speaking HTTP
        finally:
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), 10)
            except (OSError, asyncio.TimeoutError):
                writer.transport.abort()

    async def start(self, host=None, port=8765, tls=None):
        return await asyncio.start_server(
            self.handle, host, port, ssl=tls, limit=MAX_HEADERS)


def open_files():
    """Raise the limit on open files as far as allowed. Returns it."""
    try:
        import resource
    except ImportError:               # Windows has no such limit
        return MAX_CONNECTIONS * 2
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    wanted = MAX_CONNECTIONS + 100
    if hard != resource.RLIM_INFINITY:
        wanted = min(wanted, hard)
    if soft != resource.RLIM_INFINITY and soft < wanted:
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (wanted, hard))
        except (ValueError, OSError):
            wanted = soft
    return wanted


async def run(args):
    tls = None
    if args.cert:
        tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        tls.load_cert_chain(args.cert, args.key)
    server = Server(args.password, args.room_timeout * 60)
    server.max_connections = max(10, min(MAX_CONNECTIONS, open_files() - 50))
    listener = await server.start(args.host or None, args.port, tls)
    log.info("MPVSync %s listening on port %d (%s, %s)", VERSION, args.port,
             "TLS" if tls else "no TLS",
             "password set" if args.password else "no password")
    if not args.password:
        log.warning("Anyone who can reach this server can see and join every room. "
                    "Set a password with --password or MPVSYNC_PASSWORD.")
    cleaner = asyncio.ensure_future(server.housekeeping())
    try:
        async with listener:
            await listener.serve_forever()
    finally:
        cleaner.cancel()


def main():
    parser = argparse.ArgumentParser(description="MPVSync server")
    parser.add_argument("--host", default="", help="address to listen on (default: all)")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--password", default=os.environ.get("MPVSYNC_PASSWORD", ""),
                        help="required to join (or set MPVSYNC_PASSWORD)")
    parser.add_argument("--room-timeout", type=float, metavar="MINUTES",
                        default=EMPTY_ROOM_TTL / 60,
                        help="delete a room this long after the last person left (default: 15)")
    parser.add_argument("--cert", help="TLS certificate chain (PEM)")
    parser.add_argument("--key", help="TLS private key (PEM)")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S")
    try:
        asyncio.run(run(parser.parse_args()))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
