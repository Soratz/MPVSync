-- MPVSync: watch videos in sync with other people through an MPVSync server.
--
-- Install: copy this file to mpv's "scripts" folder. Press Tab in mpv.
-- Settings: script-opts/mpvsync.conf. Documentation: README.md.
--
-- mpv's Lua has no sockets, so the script talks HTTP through curl, which is part
-- of Windows 10+, macOS and nearly every Linux. One request (/poll) is always
-- open and returns when something in the room changes; another (/action) is made
-- whenever this user does something. Each reply is a full snapshot of the room.

local VERSION = "1.0.16"   -- set by .githooks/pre-commit

local mp = require "mp"
local msg = require "mp.msg"
local utils = require "mp.utils"
local has_input, input = pcall(require, "mp.input")   -- mpv 0.38+

local opts = {
    server = "",          -- host:port or https://host
    room = "",
    name = "",
    password = "",
    remember_password = true, -- save a key for the server, never the password
    autoconnect = false,  -- join at startup (needs server, room and name)
    menu_key = "TAB",
    bookmark_button = true,   -- button in mpv's control bar
    panel = "auto",       -- user list: auto (while paused), always, never
    notify = true,        -- show who paused, jumped, joined, ...
    notify_seconds = 5,
    font_size = 20,
    soft_sync = true,     -- fix small differences by changing speed up to 5%
    hard_sync = 1,        -- jump if further off than this many seconds
    ignore_name = false,  -- follow the room whatever the file is called
    offset = 0,           -- seconds this video is ahead of the room's
    curl = "curl",
}
require("mp.options").read_options(opts, "mpvsync")

-- Given just a name, Windows would also run a curl.exe that lies in the current
-- folder, which is often that of the video. Use the one that comes with Windows.
local on_windows = package.config:sub(1, 1) == "\\"
if on_windows and not opts.curl:find("[/\\]") then
    opts.curl = (os.getenv("SystemRoot") or "C:\\Windows") .. "\\System32\\"
        .. opts.curl:gsub("%.[eE][xX][eE]$", "") .. ".exe"
end

local HEARTBEAT = 5
local LOST_AFTER = 10     -- as in the server: the others pause after this much silence

-- Connection
local status = "off"      -- off, connecting, on, lost
local gen = 0             -- grows on every (dis)connect; replies to older ones are dropped
local token               -- session on the server
local snap                -- latest snapshot of the room
local queue = {}          -- actions to send, oldest first
local inflight            -- action being sent
local requests = {}       -- running curl processes
local retry_timer
local retry_delay = 1
local clock = {}          -- measurements of the server's clock
local last_event = 0
local server_version      -- the one the user was told about
local beats = 0
local last_reply = 0      -- when the server was last heard from
local gave_notice = false -- told the user that playback paused because of that

-- Player. `want_*` is what the room asked for, so a property that changes to
-- anything else was changed by the user.
local loaded = false      -- a video is open and shows its first frame
local reported = false    -- the server knows about it
local want_pause
local want_speed
local seen_pause, seen_speed   -- as last reported to, or set by, this script
local on_pause, on_speed
local paused_before = false
local correction = 1      -- factor on the room's speed to fix small differences
local applied_rev
local own_seek            -- target of a seek made by this script
local seek_seen           -- when a seek started that hasn't landed yet
local last_hard = 0
local early = false       -- waiting for the room to reach the start of this video
local far_off = 0         -- checks in a row that found the player too far off
local buffering = false
local warned_file
local pause_timer = nil

-- Display
local overlay = mp.create_osd_overlay("ass-events")
local toasts = {}
local panel = opts.panel
local render

-------------------------------------------------------------------- helpers

local function toast(text, color, seconds)
    toasts[#toasts + 1] = {text = text, color = color,
        ends = mp.get_time() + (seconds or opts.notify_seconds)}
    if #toasts > 8 then table.remove(toasts, 1) end
    render()
end

-- curl for Windows converts arguments to the system codepage, so everything
-- outside ASCII is sent as \uXXXX.
local function to_json(value)
    local s = utils.format_json(value)
    s = s:gsub("[\194-\244][\128-\191]+", function(c)
        local lead, code, size = c:byte(1)
        if lead < 224 then code, size = lead - 192, 2
        elseif lead < 240 then code, size = lead - 224, 3
        else code, size = lead - 240, 4 end
        if #c ~= size then return "?" end
        for i = 2, size do code = code * 64 + c:byte(i) - 128 end
        if code < 0x10000 then return ("\\u%04x"):format(code) end
        code = code - 0x10000
        return ("\\u%04x\\u%04x"):format(0xD800 + math.floor(code / 1024), 0xDC00 + code % 1024)
    end)
    return (s:gsub("[\128-\255]", "?"))
end

local function base_url(server)
    local url = server:gsub("%s", ""):gsub("/+$", "")
    if not url:find("^https?://") then url = "http://" .. url end
    return url
end

local function curl_args(server, path, body, timeout, discard_output)
    local args = {
        opts.curl, "-q", "-g", discard_output and "-s" or "-sS", "--proto", "=http,https",
        "--connect-timeout", "8", "--max-time", tostring(timeout),
        "-H", "Content-Type: application/json", "--data-raw", to_json(body),
        base_url(server) .. path,
    }
    if discard_output then
        args[#args + 1] = "-o"
        args[#args + 1] = on_windows and "NUL" or "/dev/null"
    else
        args[#args + 1] = "-w"
        args[#args + 1] = "\\n%{http_code} %{time_pretransfer} %{time_starttransfer} %{time_total}"
    end
    return args
end

-- Replies come from another computer, so nothing about them is taken for granted.

-- Without control characters, which could do things in a terminal.
local function clean(value)
    if type(value) == "string" then return (value:gsub("%c", " ")) end
    if type(value) ~= "table" then return value end
    local copy = {}
    for k, v in pairs(value) do copy[k] = clean(v) end
    return copy
end

local function all(list, check)
    if type(list) ~= "table" then return false end
    for _, item in ipairs(list) do
        if type(item) ~= "table" or not check(item) then return false end
    end
    return true
end

local function is(kind, ...)
    for i = 1, select("#", ...) do
        if type((select(i, ...))) ~= kind then return false end
    end
    return true
end

local function is_snapshot(s)
    local play, file = s.play, s.file
    return is("number", s.v, s.now, s.me) and is("string", s.room) and is("table", play)
        and is("number", play.rev, play.pos, play.at, play.speed)
        and play.speed >= 0.01 and play.speed <= 100
        and is("boolean", play.paused, play.held, play.gate, play.waiting)
        and (file == nil or is("table", file) and is("string", file.name))
        and (s.settings == nil or is("table", s.settings))
        and (s.bookmarks == nil or is("number", s.bookmarks))
        and all(s.users, function(u)
            return is("number", u.id) and is("string", u.name) and (u.file == nil or is("string", u.file))
        end)
        and all(s.events, function(e)
            return is("number", e.id) and is("string", e.kind, e.name, e.text)
        end)
end

local valid_reply = {
    ["/join"] = function(r)
        return is("string", r.token) and (r.key == nil or is("string", r.key)) and is_snapshot(r)
    end,
    ["/action"] = is_snapshot,
    ["/poll"] = is_snapshot,
    ["/rooms"] = function(r)
        return all(r.rooms, function(room) return is("string", room.name) and is("number", room.users) end)
    end,
    ["/bookmarks"] = function(r)
        return all(r.bookmarks, function(b)
            return is("number", b.id, b.pos) and is("string", b.text, b.name, b.file)
        end)
    end,
}

-- callback(reply, nil, timing) or callback(nil, error, http_code)
-- With `server` it is a question to that server, apart from the current session.
local function request(path, body, timeout, callback, server)
    local started_in = gen
    local handle
    handle = mp.command_native_async({
        name = "subprocess", args = curl_args(server or opts.server, path, body, timeout),
        playback_only = false, capture_stdout = true, capture_stderr = true,
    }, function(ok, res, err)
        local received = mp.get_time()
        if handle then requests[handle] = nil end
        if not server and started_in ~= gen then return end
        if not ok or not res or res.error_string == "init" then
            callback(nil, "could not run curl" .. (err and (": " .. tostring(err)) or ""))
            return
        end
        local text, code, pre, start, total =
            (res.stdout or ""):match("^(.*)\n(%d+) (%S+) (%S+) (%S+)%s*$")
        code = tonumber(code) or 0
        if res.status ~= 0 or code == 0 then
            local reason = (res.stderr or ""):gsub("^curl: %(%d+%) ", ""):gsub("%s+$", "")
            callback(nil, reason ~= "" and reason or "connection failed")
            return
        end
        if not server then last_reply, gave_notice = received, false end
        local reply = clean(utils.parse_json(text))
        if code ~= 200 or type(reply) ~= "table" or not valid_reply[path](reply) then
            local reason = code ~= 200 and type(reply) == "table" and reply.error
            callback(nil, type(reason) == "string" and reason
                or ("not an MPVSync server (HTTP " .. code .. ")"), code)
            return
        end
        callback(reply, nil, {received = received, pre = tonumber(pre) or 0,
            start = tonumber(start) or 0, total = tonumber(total) or 0})
    end)
    if handle and not server then requests[handle] = true end
end

-- The server puts its clock in every reply. curl reports when the request was
-- sent and when the first byte came back; the reply left halfway in between.
local function measure_clock(reply, timing)
    local rtt = timing.start - timing.pre
    local first_byte = timing.received - (timing.total - timing.start)
    clock[#clock + 1] = {rtt = rtt, offset = reply.now - (first_byte - rtt / 2)}
    if #clock > 12 then table.remove(clock, 1) end
end

local function server_now()
    local best
    for _, sample in ipairs(clock) do
        if not best or sample.rtt < best.rtt then best = sample end
    end
    return best and mp.get_time() + best.offset
end

---------------------------------------------------------------------- state

local function me()
    for _, user in ipairs(snap and snap.users or {}) do
        if user.id == snap.me then return user end
    end
end

local function following()
    if status ~= "on" or not loaded or not reported then return false end
    local user = me()
    return user ~= nil and user.match
end

local function room_paused()
    return snap.play.paused or snap.play.held
end

-- The offset is applied where positions come from and go to the server, so
-- everything else works with positions in this player's video.
local function shared_position()
    local pos = mp.get_property_number("time-pos")
    return pos and math.max(0, pos - opts.offset)
end

-- Where this player should be. Below 0 if its video has yet to start.
local function room_position()
    local play = snap.play
    local pos = play.pos
    if not room_paused() then
        pos = pos + math.max(0, (server_now() or play.at) - play.at) * play.speed
    end
    pos = pos + opts.offset
    local duration = mp.get_property_number("duration")
    if duration then pos = math.min(pos, duration) end
    return pos
end

-- Actions that don't affect playback, and those of which every single one counts.
local passive = {status = true, chat = true, bookmark = true, delete_bookmark = true}
local keep_all = {chat = true, bookmark = true, delete_bookmark = true}

-- True while the server doesn't know the user's latest action yet. Snapshots
-- that arrive meanwhile are out of date and must not undo it.
local function action_pending()
    if pause_timer then return true end
    -- A seek by the user that hasn't landed. Some never do, e.g. past the end.
    if seek_seen and not own_seek and mp.get_time() - seek_seen < 3 then return true end
    if (inflight and not passive[inflight.type]) then return true end
    for _, action in ipairs(queue) do
        if not passive[action.type] then return true end
    end
    return false
end

local function set_pause(value)
    want_pause, seen_pause = value, value
    if mp.get_property_bool("pause") ~= value then
        mp.set_property_bool("pause", value)
    end
end

local function set_speed(value)
    want_speed, seen_speed = value, value
    if math.abs(mp.get_property_number("speed", 1) - value) > 0.001 then
        mp.set_property_number("speed", value)
    end
end

-- mpv reports changes a moment after they happen, and not at all if a property is
-- back at the last reported value by then. True if the user just changed something
-- that this script hasn't heard of; it must not be overwritten.
local function unseen_change()
    local pause, speed = mp.get_property_bool("pause"), mp.get_property_number("speed", 1)
    return pause ~= seen_pause and pause ~= want_pause
        or math.abs(speed - (seen_speed or speed)) > 0.001
            and math.abs(speed - (want_speed or speed)) > 0.001
        or mp.get_property_bool("seeking") and not own_seek and not seek_seen
end

local function jump(pos)
    own_seek = math.max(0, pos)
    mp.commandv("seek", ("%.3f"):format(own_seek), "absolute+exact")
end

local recheck_timer

-- Make the player do what the room does.
local function follow_room()
    if not following() then
        if want_speed and correction ~= 1 and snap then set_speed(snap.play.speed) end
        correction, applied_rev = 1, nil
        return
    end
    if action_pending() then return end
    if unseen_change() then
        if recheck_timer then recheck_timer:kill() end
        recheck_timer = mp.add_timeout(0.02, function()
            on_pause(mp.get_property_bool("pause"))
            on_speed(mp.get_property_number("speed"))
            follow_room()
        end)
        return
    end
    local play = snap.play
    local paused = room_paused()
    if not paused and room_position() < 0 then
        paused = true
        if not early then
            early = true
            toast(("Your video starts in %d s"):format(math.ceil(-room_position() / play.speed)))
        end
    else
        early = false
    end

    if play.rev ~= applied_rev then
        applied_rev = play.rev
        correction = 1
        local pos = mp.get_property_number("time-pos")
        local target = math.max(0, room_position())
        if not pos or math.abs(pos - target) > (paused and 0.1 or 0.3) then jump(target) end
    end
    -- Only touch what isn't right yet: the user may be changing it this very moment.
    local speed = play.speed * correction
    if speed ~= want_speed or speed ~= seen_speed then set_speed(speed) end
    -- With --keep-open mpv pauses itself at the end; leave that alone.
    if (paused ~= want_pause or paused ~= seen_pause)
        and (paused or not mp.get_property_bool("eof-reached")) then
        set_pause(paused)
    end
end

-- Runs twice a second during playback.
local function correct_drift()
    if not following() or action_pending() or room_paused() or own_seek
        or mp.get_property_bool("pause") or mp.get_property_bool("seeking")
        or mp.get_property_bool("paused-for-cache") or mp.get_property_bool("eof-reached")
        or unseen_change() then
        return
    end
    local pos = mp.get_property_number("time-pos")
    if not pos then return end
    local drift = pos - room_position()
    if math.abs(drift) > opts.hard_sync then
        -- Look twice: the user may have started a seek a moment ago.
        far_off = far_off + 1
        if far_off >= 2 and mp.get_time() - last_hard > 4 then
            last_hard = mp.get_time()
            correction = 1
            set_speed(snap.play.speed)
            jump(room_position())
        end
        return
    end
    far_off = 0
    if not opts.soft_sync then return end
    -- Start correcting at 0.1 s, stop below 0.03 s.
    if math.abs(drift) < (correction == 1 and 0.1 or 0.03) then
        correction = 1
    else
        local change = math.min(math.max(math.abs(drift) * 0.3, 0.01), 0.05)
        change = math.floor(change * 100 + 0.5) / 100
        correction = drift > 0 and 1 - change or 1 + change
    end
    set_speed(snap.play.speed * correction)
end

---------------------------------------------------------------- connection

local connect, pump, poll

local function publish()
    -- For other scripts, auto-profiles and tests.
    local ready, total = 0, 0
    for _, user in ipairs(snap and snap.users or {}) do
        total = total + 1
        if user.ready then ready = ready + 1 end
    end
    mp.set_property_native("user-data/mpvsync", {
        status = status, room = snap and snap.room or "", ready = ready, users = total,
        bookmarks = snap and snap.bookmarks or 0,
        following = following(), offset = opts.offset, waiting = snap ~= nil and snap.play.waiting,
    })
end

local function stop_requests()
    gen = gen + 1
    for handle in pairs(requests) do mp.abort_async_command(handle) end
    requests, queue, inflight = {}, {}, nil
    if retry_timer then retry_timer:kill() end
    retry_timer = nil
end

local function connection_lost(reason)
    msg.warn("connection lost: " .. reason)
    if status == "on" then toast("Connection lost, reconnecting…", "error") end
    stop_requests()
    status = "lost"
    retry_timer = mp.add_timeout(retry_delay, function() connect() end)
    retry_delay = math.min(retry_delay * 2, 5)
    render()
end

-- The others stop when they haven't heard from this player for a while. Stop here
-- as well, so that nobody misses anything. The user can still play on alone.
local function pause_if_cut_off()
    if gave_notice or not token or not snap or not (snap.settings or {}).wait_lost
        or mp.get_time() - last_reply < LOST_AFTER then
        return
    end
    gave_notice = true
    local user = me()
    if loaded and user and user.match and not mp.get_property_bool("pause") then
        set_pause(true)
        toast("Paused until the connection is back. Press play to go on alone.", "error")
    end
end

local function describe(event)
    if event.kind == "chat" then return event.name .. ": " .. event.text end
    return event.name .. " " .. event.text
end

local function receive(new)
    if snap and new.v < snap.v then return end
    snap = new
    follow_room()
    for _, event in ipairs(new.events or {}) do
        if event.id > last_event then
            last_event = event.id
            if event.kind == "chat" then
                toast(describe(event), "chat")
            elseif event.uid ~= new.me and opts.notify then
                toast(describe(event))
            end
        end
    end
    local user = me()
    if loaded and reported and user and not user.match and snap.file and not action_pending() then
        if warned_file ~= snap.file.name then
            warned_file = snap.file.name
            toast("The room is watching a different file: " .. snap.file.name, "error")
            toast("Open it, or press " .. opts.menu_key .. " for other options")
        end
    elseif user and user.match then
        warned_file = nil
    end
    render()
end

local function send(action)
    if status ~= "on" then return end
    -- Holding a seek key makes many of these; only the last one matters.
    local last = queue[#queue]
    if last and last.type == action.type and last.name == action.name and not keep_all[action.type] then
        queue[#queue] = action
    else
        queue[#queue + 1] = action
    end
    pump()
end

function pump()
    if inflight or status ~= "on" or #queue == 0 then return end
    inflight = table.remove(queue, 1)
    inflight.token = token
    local sent = inflight
    request("/action", sent, 10, function(reply, err, info)
        inflight = nil
        if reply then
            measure_clock(reply, info)
            receive(reply)
            pump()
        elseif info == 400 and sent.type == "rename" then
            toast("This server is too old for that. Your name changes when you join again.")
            pump()
        elseif info and info >= 400 and info < 500 and info ~= 404 then
            msg.error("the server rejected an action: " .. err)
            if sent.type == "bookmark" then toast("Bookmark not saved: " .. err, "error") end
            pump()
        else
            connection_lost(err)
        end
    end)
end

function poll()
    request("/poll", {token = token, since = snap.v}, 40, function(reply, err)
        if not reply then return connection_lost(err) end
        receive(reply)
        poll()
    end)
end

local function with_position(action)
    action.pos = shared_position()
    action.at = server_now()
    return action
end

local function heartbeat()
    if status == "on" and not inflight and #queue == 0 then
        send({type = "status", pos = shared_position(), buffering = buffering})
    end
end

local function report_file()
    if status ~= "on" or not loaded then return end
    local path = mp.get_property("path", "")
    local name = mp.get_property("filename", path)
    if path:find("://", 1, true) then
        -- Don't send URLs, they may contain access tokens.
        name = mp.get_property("media-title", name):gsub("[?&].*", "")
    end
    reported = true
    local action = with_position({
        type = "file", paused = paused_before, ignore_name = opts.ignore_name,
        file = {name = name, duration = mp.get_property_number("duration"),
                size = mp.get_property_number("file-size")},
    })
    -- A video opened from the start starts the room from the start, with any offset.
    if mp.get_property_number("time-pos", 0) < 1 then action.pos = 0 end
    send(action)
end

local function disconnect(quiet)
    if status == "off" then return end
    if token then
        -- Detached, so that it also gets sent when mpv is closing. The process then
        -- shares mpv's terminal, so it must not print anything.
        mp.command_native({name = "subprocess", detach = true, playback_only = false,
            args = curl_args(opts.server, "/action", {type = "leave", token = token}, 5, true)})
    end
    stop_requests()
    status, token, snap, server_version = "off", nil, nil, nil
    if correction ~= 1 and want_speed then set_speed(want_speed / correction) end
    correction, applied_rev, warned_file = 1, nil, nil
    if not quiet then toast("Left the room") end
    render()
end

-- Below 0 if version a is older than b, 0 if they are the same.
local function compare_versions(a, b)
    local next_a, next_b = a:gmatch("%d+"), b:gmatch("%d+")
    while true do
        local x, y = next_a(), next_b()
        if not x and not y then return 0 end
        local difference = tonumber(x or 0) - tonumber(y or 0)
        if difference ~= 0 then return difference end
    end
end

local function check_version(version)
    -- Servers before 1.0.11 don't say.
    version = type(version) == "string" and version or ""
    if version == server_version then return end
    server_version = version
    local order = version == "" and 1 or compare_versions(VERSION, version)
    if order > 0 then
        toast(("The server has an older version (%s, you have %s). Some things may not work.")
            :format(version ~= "" and version or "before 1.0.11", VERSION), "waiting", 10)
    elseif order < 0 then
        toast(("The server has a newer version (%s, you have %s). Update the addon to get everything.")
            :format(version, VERSION), "waiting", 10)
    end
end

local ask_password, show_button, saved_key, save_key

function connect()
    stop_requests()
    if status ~= "lost" then status = "connecting" end
    render()
    local key = saved_key(opts.server)
    request("/join", {room = opts.room, name = opts.name, token = token,
            key = key, password = not key and opts.password or nil,
            pos = loaded and shared_position() or nil}, 15,
        function(reply, err, info)
            if not reply then
                if info == 401 and key then
                    -- Too old, or the password was changed. Try without it.
                    save_key(opts.server, nil)
                    connect()
                elseif info == 401 then
                    status = "off"
                    token, snap = nil, nil
                    render()
                    ask_password(opts.password ~= "", function(password)
                        opts.password = password
                        connect()
                    end)
                elseif info and info >= 400 and info < 500
                    and not (info == 429 and status == "lost") then
                    status, token, snap = "off", nil, nil
                    toast("Could not join: " .. err, "error")
                elseif status == "connecting" then
                    toast("Could not connect: " .. err, "error")
                    connection_lost(err)
                else
                    connection_lost(err)
                end
                return
            end
            local resumed = token == reply.token
            if not resumed then
                clock, last_event = {}, 0
                for _, event in ipairs(reply.events or {}) do last_event = event.id end
            end
            measure_clock(reply, info)
            if status == "lost" then toast("Reconnected")
            else toast(("Joined “%s” as %s"):format(reply.room, opts.name)) end
            if reply.key then save_key(opts.server, reply.key) end
            check_version(reply.version)
            status, token, snap = "on", reply.token, nil
            retry_delay, beats, applied_rev = 1, 0, nil
            show_button()
            reported = false
            if loaded then
                paused_before = mp.get_property_bool("pause")
                report_file()
            end
            receive(reply)
            poll()
        end)
end

------------------------------------------------------------- player events

mp.register_event("start-file", function()
    loaded, reported, own_seek, seek_seen = false, false, nil, nil
end)

mp.register_event("file-loaded", function()
    paused_before = mp.get_property_bool("pause")
    -- Don't run ahead while the server is asked where the room is.
    if status == "on" then set_pause(true) end
end)

mp.register_event("seek", function() seek_seen = mp.get_time() end)

mp.register_event("playback-restart", function()
    if not loaded then
        loaded, own_seek, seek_seen = true, nil, nil
        report_file()
        return
    end
    if not seek_seen then return end
    seek_seen = nil
    local pos = mp.get_property_number("time-pos")
    local target = own_seek
    own_seek = nil
    if not pos or not following() then return end
    if (target and math.abs(pos - target) < 3) or math.abs(pos - room_position()) < 0.2 then
        follow_room()   -- catch up on what had to wait for the seek
        return
    end
    correction = 1
    send(with_position({type = "seek"}))
end)

mp.observe_property("idle-active", "bool", function(_, idle)
    if not idle then return end
    loaded, reported = false, false
    send({type = "file"})
    render()
end)

local function user_paused(paused)
    if paused or not snap.play.paused then
        -- While the room waits for someone, or for the start of this video, the
        -- player is paused already, so the pause key arrives here as "unpause".
        set_pause(true)
        send(with_position({type = "pause"}))
        return
    end
    local others_ready = true
    for _, user in ipairs(snap.users) do
        if user.id ~= snap.me and not user.ready then others_ready = false end
    end
    set_pause(snap.play.gate and not others_ready)
    send(with_position({type = "play"}))
end

function on_pause(paused)
    seen_pause = paused
    if paused == nil or not following() or paused == want_pause or pause_timer then return end
    -- Frame stepping unpauses for a moment, so look again shortly after.
    pause_timer = mp.add_timeout(0.05, function()
        pause_timer = nil
        local now_paused = mp.get_property_bool("pause")
        if not following() then return end
        if now_paused == want_pause or (now_paused and mp.get_property_bool("eof-reached")) then
            follow_room()
        else
            user_paused(now_paused)
        end
    end)
end
mp.observe_property("pause", "bool", function(_, paused) on_pause(paused) end)

function on_speed(speed)
    seen_speed = speed
    if not speed or not want_speed or not following() then return end
    if math.abs(speed - want_speed) < 0.001 then return end
    -- [ and ] multiply the current speed, which may include our correction.
    speed = math.floor(speed / correction * 100 + 0.5) / 100
    correction = 1
    set_speed(speed)
    send({type = "speed", speed = speed})
end
mp.observe_property("speed", "number", function(_, speed) on_speed(speed) end)

mp.observe_property("paused-for-cache", "bool", function(_, waiting)
    local value = waiting == true
    mp.add_timeout(value and 0.3 or 0, function()
        if (mp.get_property_bool("paused-for-cache") == true) ~= value or buffering == value then return end
        buffering = value
        send({type = "status", pos = shared_position(), buffering = buffering})
    end)
end)

mp.add_periodic_timer(0.5, function()
    for i = #toasts, 1, -1 do
        if toasts[i].ends < mp.get_time() then
            table.remove(toasts, i)
            render()
        end
    end
    pause_if_cut_off()
    if status ~= "on" then return end
    if early then follow_room() end
    correct_drift()
    -- A few quick heartbeats after joining, to measure the server's clock.
    beats = beats + 1
    if beats <= 6 or beats % (HEARTBEAT * 2) == 0 then heartbeat() end
end)

mp.register_event("shutdown", function() disconnect(true) end)

------------------------------------------------------------------- display

local colors = {   -- BGR
    ready = "7FD36B", waiting = "4FB8FF", error = "6B6BFF", chat = "FFD28A", dim = "B0B0B0", text = "FFFFFF",
}

local function shorten(text, limit)
    -- Cut between characters, not in the middle of one.
    if #text <= limit then return text end
    return (text:sub(1, limit):gsub("[\194-\244][\128-\191]*$", "")) .. "…"
end

local function escape(text, limit)
    if limit then text = shorten(text, limit) end
    -- A zero-width character after "\" keeps libass from seeing an escape sequence.
    return (text:gsub("\\", "\\\226\129\160"):gsub("{", "\\{"):gsub("\n", " "))
end

local function colored(color, text)
    return ("{\\1c&H%s&}%s"):format(colors[color], text)
end

local function panel_lines()
    local lines = {}
    if status == "connecting" then return {colored("dim", "MPVSync: connecting…")} end
    if status == "lost" then return {colored("error", "MPVSync: reconnecting…")} end
    if not snap then return lines end
    local ready, missing = 0, {}
    for _, user in ipairs(snap.users) do
        if user.ready then ready = ready + 1 else missing[#missing + 1] = escape(user.name, 32) end
    end
    lines[1] = "{\\b1}" .. colored("text", escape(snap.room, 40)) .. "{\\b0}   "
        .. colored(ready == #snap.users and "ready" or "waiting", ("%d/%d ready"):format(ready, #snap.users))
    for _, user in ipairs(snap.users) do
        local note = ""
        if user.lost then note = "connection lost"
        elseif not user.file then note = "no video"
        elseif not user.match then note = escape(user.file, 40)
        elseif user.buffering then note = "buffering" end
        if note ~= "" then note = colored("dim", "  (" .. note .. ")") end
        lines[#lines + 1] = colored("text", escape(user.name, 32)) .. note
            .. "  " .. (user.ready and colored("ready", "●") or colored("waiting", "○"))
    end
    local play = snap.play
    if play.waiting and #missing > 0 then
        lines[#lines + 1] = colored("waiting", "Waiting for " .. table.concat(missing, ", "))
    elseif play.held and not play.paused then
        local lost, slow = {}, {}
        for _, user in ipairs(snap.users) do
            if user.match and user.lost then lost[#lost + 1] = escape(user.name, 32)
            elseif user.match and user.buffering then slow[#slow + 1] = escape(user.name, 32) end
        end
        if #lost > 0 then
            lines[#lines + 1] = colored("waiting", "Waiting for " .. table.concat(lost, ", ") .. " to reconnect")
        end
        if #slow > 0 then
            lines[#lines + 1] = colored("waiting", "Waiting for " .. table.concat(slow, ", ") .. " to buffer")
        end
    elseif play.paused and following() then
        lines[#lines + 1] = colored("dim", play.gate and "Press play when you are ready" or "Paused")
    end
    return lines
end

local last_osd
function render()
    local lines = {}
    if panel == "always" or status == "connecting" or status == "lost"
        or (panel == "auto" and status == "on" and snap and room_paused()) then
        lines = panel_lines()
    end
    if #toasts > 0 and #lines > 0 then lines[#lines + 1] = "" end
    for _, item in ipairs(toasts) do
        lines[#lines + 1] = colored(item.color or "text", escape(item.text, 160))
    end
    local data = ""
    if #lines > 0 then
        data = ("{\\an9\\fs%d\\bord1.5\\shad0\\3c&H000000&}"):format(opts.font_size)
            .. table.concat(lines, "\\N")
    end
    if data ~= last_osd then
        last_osd = data
        overlay.data = data
        if data == "" then overlay:remove() else overlay:update() end
    end
    publish()
end

------------------------------------------------------------------ controls

-- mpv shows prompts at the bottom left and only lets scripts change the distance
-- from the bottom, so this returns the distance that puts one at the top left.
-- mpv versions that don't know these options keep it at the bottom.
local function at_top()
    local height, font_size = 720, 24   -- a scaled OSD is always 720 units high
    local osc = mp.get_property_native("user-data/osc/margins") or {}
    local top = height * (osc.t or 0) + mp.get_property_number("osd-margin-y", 16)
    return {
        scale_with_window = "yes", font_size = font_size,
        margin_y = math.max(0, math.floor(height * (1 - (osc.b or 0)) - top - font_size)),
    }
end

local ruler = mp.create_osd_overlay("ass-events")
ruler.compute_bounds, ruler.hidden = true, true
ruler.res_x, ruler.res_y = 1280, 720

-- mpv makes a menu as wide as the item with the most characters, and cuts off items
-- that have fewer but wider ones. Trailing spaces, which take no room, make sure that
-- the item with the most characters is the widest one.
local function open_menu(args)
    local function measure(text)
        ruler.data = "{\\fs10\\q2}" .. escape(text)
        local bounds = ruler:update()
        return bounds and bounds.x0 and bounds.x1 - bounds.x0 or 0
    end
    -- If the title is wider than all items, mpv gets it right: it counts it with 9
    -- characters to type in, and a counter like 1/20 for long lists.
    local title = args.prompt .. ("a"):rep(9) .. (#args.items > 9 and "00/00" or "")
    local widest, width, most = nil, measure(title), #title + 10
    for i, item in ipairs(args.items) do
        local item_width = measure(item)
        if item_width > width then widest, width = i, item_width end
        most = math.max(most, #item)
    end
    ruler:remove()
    if widest then args.items[widest] = args.items[widest] .. (" "):rep(most) end
    input.select(args)
end

local function ask(prompt, default, callback, placement)
    if not has_input then
        toast("This needs mpv 0.38 or newer. Use script-opts/mpvsync.conf instead.", "error")
        return
    end
    input.get({
        prompt = prompt, default_text = default,
        cursor_position = default and #default + 1 or nil,
        console_opt_overrides = placement,
        submit = function(text)
            input.terminate()
            -- Opening the next prompt from inside this callback would close it.
            mp.add_timeout(0.05, function() callback((text:gsub("^%s+", ""):gsub("%s+$", ""))) end)
        end,
    })
end

-- With --no-config there is no config folder to remember anything in.
local saved_path = mp.get_property("options/config") ~= "no"
    and mp.command_native({"expand-path", "~~home/mpvsync-last.json"})

local name_known = true   -- false if it's only a guess

local function read_saved()
    local file = saved_path and io.open(saved_path, "r")
    local saved = file and utils.parse_json(file:read("*a") or "")
    if file then file:close() end
    saved = type(saved) == "table" and saved or {}
    if type(saved.keys) ~= "table" then saved.keys = {} end
    return saved
end

-- Reads the file again before writing, as another mpv may have changed it.
local function update_saved(change)
    if not saved_path then return end
    local saved = read_saved()
    change(saved)
    if next(saved.keys) == nil then saved.keys = nil end
    local file = io.open(saved_path, "w")
    if not file then return end
    file:write((utils.format_json(saved)))
    file:close()
    if saved.keys and not on_windows then
        -- On Windows only the user can read this folder anyway.
        mp.command_native({name = "subprocess", args = {"chmod", "600", saved_path},
            playback_only = false, capture_stdout = true, capture_stderr = true})
    end
end

local latest_key = {}     -- in case remembering is turned on later
local refused_keys = {}   -- not to be tried again, even if the file can't be changed

local function remembers()
    return opts.remember_password and read_saved().remember ~= false
end

function saved_key(server)
    local key = read_saved().keys[base_url(server)]
    return type(key) == "string" and not refused_keys[key] and remembers() and key or nil
end

function save_key(server, key)
    if not key then refused_keys[saved_key(server) or ""] = true end
    latest_key = {server = server, key = key}
    if key and not remembers() then return end
    update_saved(function(saved) saved.keys[base_url(server)] = key end)
end

local function set_remember(on)
    update_saved(function(saved)
        saved.remember = on
        saved.keys = {}
    end)
    if on and latest_key.key then save_key(latest_key.server, latest_key.key) end
    toast("Remember password: " .. (on and "on" or "off"))
end

local function load_last()
    local last = read_saved()
    for _, key in ipairs({"server", "room", "name"}) do
        if opts[key] == "" and type(last[key]) == "string" then opts[key] = last[key] end
    end
    if opts.name == "" then
        name_known = false
        opts.name = os.getenv("USERNAME") or os.getenv("USER") or ""
    end
end

local function save_last()
    update_saved(function(saved)
        saved.server, saved.room, saved.name = opts.server, opts.room, opts.name
    end)
end

-- `target` may have a server, password, room and name; the rest stays as it is.
local function join(target)
    target = target or {}
    local server = target.server or opts.server
    local room, name = target.room or opts.room, target.name or opts.name
    if server == "" or room == "" or name == "" then
        toast("Server, room and name are required", "error")
        return
    end
    disconnect(true)   -- before anything changes, so that the old server hears of it
    if target.password then
        opts.password = target.password
    elseif opts.server ~= "" and server ~= opts.server then
        opts.password = ""   -- it belongs to the other server
    end
    opts.server, opts.room, opts.name = server, room, name
    name_known = true
    save_last()
    retry_delay = 1
    connect()
end

function ask_password(was_wrong, callback)
    toast("This server needs a password" .. (was_wrong and " (that one is wrong)" or ""), "error")
    if not has_input then return end
    ask("Password: ", nil, function(password)
        if password ~= "" then callback(password) end
    end, at_top())
end

local choose_server

-- Only asks the first time; later it can be changed in the settings.
local function join_with_name(target)
    if name_known then return join(target) end
    ask("Your name: ", opts.name, function(name)
        target.name = name
        join(target)
    end, at_top())
end

local function ask_room(target)
    ask("Room: ", opts.room, function(room)
        target.room = room
        join_with_name(target)
    end, at_top())
end

local function choose_room(target, rooms)
    local items = {}
    local function add(label, action) items[#items + 1] = {label = label, action = action} end
    for _, room in ipairs(rooms) do
        local here = status == "on" and snap and target.server == opts.server and room.name == snap.room
        if not here then
            add(("%s  (%s)"):format(room.name, room.users == 0 and "empty"
                or room.users == 1 and "1 person" or room.users .. " people"), function()
                target.room = room.name
                join_with_name(target)
            end)
        end
    end
    add("New room", function() ask_room(target) end)
    add("Other server", function() choose_server() end)
    local labels = {}
    for i, item in ipairs(items) do labels[i] = item.label end
    open_menu({
        prompt = "Rooms:", items = labels,
        submit = function(i) mp.add_timeout(0.05, items[i].action) end,
    })
end

local function list_rooms(target)
    local slow = mp.add_timeout(1, function() toast("Connecting to " .. target.server .. "…") end)
    local key = saved_key(target.server)
    local body = {key = key, password = not key and target.password or nil}
    request("/rooms", body, 10, function(reply, err, code)
        slow:kill()
        if reply and input.select then
            choose_room(target, reply.rooms)
        elseif reply or code == 404 then
            ask_room(target)   -- the server or mpv is too old for a list
        elseif code == 401 and key then
            save_key(target.server, nil)
            list_rooms(target)
        elseif code == 401 then
            ask_password(target.password ~= "", function(password)
                target.password = password
                list_rooms(target)
            end)
        else
            toast("Could not connect: " .. err, "error")
            choose_server(target.server)
        end
    end, target.server)
end

function choose_server(default)
    ask("Server (host:port): ", default or opts.server, function(server)
        if server == "" then return end
        local known = opts.server == "" or server == opts.server
        list_rooms({server = server, password = known and opts.password or ""})
    end, at_top())
end

local function join_dialog()
    if opts.server == "" or not has_input then
        choose_server()
    else
        list_rooms({server = opts.server, password = opts.password})
    end
end

local function require_room(action)
    return function(...)
        if status ~= "on" or not snap then
            toast("Not in a room. Press " .. opts.menu_key .. " to join one.")
            return
        end
        action(...)
    end
end

local toggle_ready = require_room(function()
    local user = me()
    if user then send({type = "ready", ready = not user.ready}) end
end)

local say = require_room(function()
    ask("Say: ", nil, function(text)
        if text ~= "" then send({type = "chat", text = text}) end
    end)
end)

local force_play = require_room(function() send({type = "force_play"}) end)

local function toggle_panel()
    local visible = panel == "always" or (panel == "auto" and snap and room_paused())
    panel = visible and "never" or "always"
    render()
end

local menu

------------------------------------------------------------------ bookmarks

local function time_text(seconds)
    seconds = math.floor(math.max(0, seconds))
    local h, m, s = math.floor(seconds / 3600), math.floor(seconds / 60) % 60, seconds % 60
    return h > 0 and ("%d:%02d:%02d"):format(h, m, s) or ("%d:%02d"):format(m, s)
end

local function bookmarks_work()
    if not loaded or not reported then
        toast("Open a video first")
    elseif not snap.bookmarks then
        toast("This server is too old for bookmarks", "error")
    else
        return true
    end
end

local function save_bookmark(pos, text)
    if status ~= "on" then
        toast("Bookmark not saved: no connection", "error")
        return
    end
    send({type = "bookmark", pos = pos, text = text})
    toast("Bookmark saved at " .. time_text(pos + opts.offset))
end

local add_bookmark = require_room(function()
    if not bookmarks_work() then return end
    -- The moment the button was pressed, not when the comment is finished.
    local pos = shared_position()
    if not pos then return end
    ask(("Bookmark %s, comment: "):format(time_text(pos + opts.offset)), nil,
        function(text) save_bookmark(pos, text) end)
end)

local show_bookmarks

local function pick_bookmark(bookmark, same_video, deleting)
    if deleting then
        send({type = "delete_bookmark", id = bookmark.id})
        toast("Bookmark deleted")
    elseif same_video then
        -- Like a seek by the user, so the whole room goes there.
        mp.commandv("seek", ("%.3f"):format(math.max(0, bookmark.pos + opts.offset)), "absolute+exact")
    else
        toast("That bookmark is in another video: " .. bookmark.file, "error")
    end
end

local function choose_bookmark(bookmarks, deleting)
    local user = me()
    local video = user and (user.match and snap.file and snap.file.name or user.file)
    local items, others, labels = {}, {}, {}
    for _, bookmark in ipairs(bookmarks) do
        local list = bookmark.file == video and items or others
        list[#list + 1] = bookmark
    end
    local here = #items
    for _, bookmark in ipairs(others) do items[#items + 1] = bookmark end
    for i, bookmark in ipairs(items) do
        labels[i] = ("%s  %s (%s)"):format(time_text(bookmark.pos + opts.offset),
            shorten(bookmark.text, 80), bookmark.name)
            .. (i > here and "  [" .. shorten(bookmark.file, 40) .. "]" or "")
    end
    local extra = {}
    if deleting then
        extra[1] = {"Back", function() show_bookmarks() end}
    else
        extra[1] = {"Add bookmark", add_bookmark}
        if #items > 0 then
            extra[2] = {"Delete a bookmark", function() choose_bookmark(bookmarks, true) end}
        end
    end
    for _, item in ipairs(extra) do labels[#labels + 1] = item[1] end
    open_menu({
        prompt = deleting and "Delete which one?" or "Go to bookmark (everyone):", items = labels,
        submit = function(i)
            mp.add_timeout(0.05, function()
                if items[i] then
                    pick_bookmark(items[i], i <= here, deleting)
                else
                    extra[i - #items][2]()
                end
            end)
        end,
    })
end

show_bookmarks = require_room(function()
    if not bookmarks_work() then return end
    if not has_input or not input.select then
        toast("The list needs mpv 0.39 or newer", "error")
        return
    end
    request("/bookmarks", {token = token}, 10, function(reply, err)
        if reply then
            choose_bookmark(reply.bookmarks)
        else
            toast("Could not get the bookmarks: " .. err, "error")
        end
    end)
end)

-- Puts a button into the control bar, after the user's own. It stays there, as
-- mpv can't take one away again. Versions before 0.40 ignore it.
local has_button = false

function show_button()
    if has_button or not opts.bookmark_button then return end
    has_button = true
    local script_opts = mp.get_property_native("options/script-opts") or {}
    local taken = {}
    local path = mp.find_config_file("script-opts/osc.conf")
    local file = path and io.open(path, "r")
    if file then
        for line in file:lines() do
            local number = line:match("^custom_button_(%d+)_content=%s*%S")
            if number then taken[tonumber(number)] = true end
        end
        file:close()
    end
    for key, value in pairs(script_opts) do
        local number = key:match("^osc%-custom_button_(%d+)_content$")
        if number then taken[tonumber(number)] = value ~= "" end
    end
    local number = 1
    while taken[number] do number = number + 1 end
    local key = "osc-custom_button_" .. number .. "_"
    local binding = "script-binding " .. mp.get_script_name() .. "/"
    script_opts[key .. "content"] = "{\\p1}m 0 0 l 13 0 13 20 6.5 14 0 20{\\p0}"
    script_opts[key .. "mbtn_left_command"] = binding .. "bookmark"
    script_opts[key .. "mbtn_right_command"] = binding .. "bookmarks"
    mp.set_property_native("options/script-opts", script_opts)
end

local setting_names = {
    {"gate", "Ready check"},
    {"wait_lost", "Wait for lost connections"},
    {"wait_buffering", "Wait for buffering"},
}

local function room_settings(selected)
    if status ~= "on" or not snap or not snap.settings then return end
    local labels = {}
    for i, setting in ipairs(setting_names) do
        labels[i] = setting[2] .. ": " .. (snap.settings[setting[1]] and "on" or "off")
    end
    labels[#labels + 1] = "Back"
    open_menu({
        prompt = "Room settings:", items = labels, default_item = selected or 1,
        submit = function(i)
            local setting = setting_names[i]
            if setting and snap and snap.settings then
                local on = not snap.settings[setting[1]]
                snap.settings[setting[1]] = on     -- the server's reply confirms it
                send({type = "setting", name = setting[1], on = on})
            end
            mp.add_timeout(0.05, function()
                if setting then room_settings(i) else menu() end
            end)
        end,
    })
end

-- "12", "+12.5", "-3,5" or "-1:30" in seconds, nil if it is something else.
local function parse_offset(text)
    local sign, rest = text:gsub("%s", ""):gsub(",", "."):match("^([+-]?)(.*)$")
    if rest == "" and sign == "" then return 0 end
    local seconds, parts = 0, 0
    for part in (rest .. ":"):gmatch("([^:]*):") do
        parts = parts + 1
        if not part:find("^%d*%.?%d*$") or not part:find("%d") then return nil end
        seconds = seconds * 60 + tonumber(part)
    end
    if parts > 3 or seconds > 86400 then return nil end
    return sign == "-" and -seconds or seconds
end

local function offset_text()
    if opts.offset == 0 then return "0 s" end
    return (("%+.3f"):format(opts.offset):gsub("%.?0+$", "")) .. " s"
end

local function set_offset(text)
    local value = parse_offset(text)
    if not value then
        toast("That's not an offset. Type seconds or minutes:seconds, e.g. 12.5 or -1:30", "error")
        return
    end
    opts.offset = value
    toast("Video offset: " .. offset_text())
    applied_rev, early = nil, false
    if following() and not action_pending() then
        -- Also move by less than what is normally left alone.
        applied_rev = snap.play.rev
        jump(room_position())
        follow_room()
    end
end

local function set_ignore_name(on)
    opts.ignore_name = on
    toast("Ignore file name: " .. (on and "on" or "off"))
    local user = me()
    if on and loaded and user and not user.match then report_file() end
end

local function set_name(name)
    if name == "" then return end
    opts.name, name_known = name, true
    save_last()
    toast("Your name: " .. name)
    send({type = "rename", name = name})
end

local function my_settings(selected)
    local items = {
        {"Name: " .. (name_known and opts.name or "not set"), function()
            ask("Your name: ", opts.name, set_name, at_top())
        end},
        {"Ignore file name: " .. (opts.ignore_name and "on" or "off"), function(i)
            set_ignore_name(not opts.ignore_name)
            my_settings(i)
        end},
        {"Video offset: " .. offset_text(), function()
            ask("Offset in seconds, + if your video is ahead (12, -3.5, 1:30): ",
                opts.offset ~= 0 and (offset_text():gsub(" s$", "")) or nil, set_offset, at_top())
        end},
        {"Remember password: " .. (remembers() and "on" or "off"), function(i)
            if opts.remember_password then
                set_remember(not remembers())
            else
                toast("Turned off in mpvsync.conf")
            end
            my_settings(i)
        end},
        {"Back", function() menu() end},
    }
    local labels = {}
    for i, item in ipairs(items) do labels[i] = item[1] end
    open_menu({
        prompt = "My settings:", items = labels, default_item = selected or 1,
        submit = function(i) mp.add_timeout(0.05, function() items[i][2](i) end) end,
    })
end

function menu()
    local items = {}
    local function add(label, action) items[#items + 1] = {label = label, action = action} end
    if status == "off" then
        if opts.server ~= "" and opts.room ~= "" and opts.name ~= "" then
            add(("Join “%s”"):format(opts.room), function() join() end)
            add("Join another room", join_dialog)
        else
            add("Join a room", join_dialog)
        end
        add("My settings", my_settings)
    else
        local user = me()
        if status == "on" and user then
            add(user.ready and "I'm not ready" or "I'm ready", toggle_ready)
            add("Chat", say)
            if snap.bookmarks then
                add("Add bookmark", add_bookmark)
                add(("Bookmarks (%d)"):format(snap.bookmarks), show_bookmarks)
            end
            if room_paused() then add("Play anyway", force_play) end
            if user.file and not user.match then
                add("Sync anyway", function() send({type = "accept"}) end)
            end
            if user.file and snap.file and user.file ~= snap.file.name then
                add("Use my file", function() send(with_position({type = "use_mine"})) end)
            end
            if snap.settings then add("Room settings", room_settings) end
        end
        add("My settings", my_settings)
        add("Switch room", join_dialog)
        add("Leave room", function() disconnect() end)
    end
    if not has_input or not input.select then
        -- The menu needs mpv 0.39; without it, do the most likely thing.
        if status == "off" then items[1].action() else disconnect() end
        return
    end
    local labels = {}
    for i, item in ipairs(items) do labels[i] = item.label end
    open_menu({
        prompt = "MPVSync " .. VERSION .. ":", items = labels,
        submit = function(i) mp.add_timeout(0.05, items[i].action) end,
    })
end

mp.add_key_binding(opts.menu_key, "menu", menu)
mp.add_key_binding("Alt+r", "ready", toggle_ready)
mp.add_key_binding("Alt+c", "chat", say)
mp.add_key_binding("Alt+p", "force-play", force_play)
mp.add_key_binding("Alt+u", "panel", toggle_panel)
mp.add_key_binding("Alt+b", "bookmark", add_bookmark)
mp.add_key_binding("Alt+B", "bookmarks", show_bookmarks)

-- For input.conf and other scripts: script-message mpvsync-join room name server
mp.register_script_message("mpvsync-join", function(room, name, server)
    local function given(text) return text ~= "" and text or nil end
    join({room = given(room), name = given(name), server = given(server)})
end)
mp.register_script_message("mpvsync-leave", function() disconnect() end)
mp.register_script_message("mpvsync-offset", function(text) set_offset(text or "") end)
mp.register_script_message("mpvsync-ignore-name", function(value) set_ignore_name(value ~= "no") end)
mp.register_script_message("mpvsync-chat", require_room(function(text)
    if text and text ~= "" then send({type = "chat", text = text}) end
end))
mp.register_script_message("mpvsync-bookmark", require_room(function(text)
    local pos = shared_position()
    if bookmarks_work() and pos then save_bookmark(pos, text or "") end
end))
mp.register_script_message("mpvsync-ready", require_room(function(value)
    send({type = "ready", ready = value ~= "no"})
end))

load_last()
publish()
if opts.autoconnect then join() end
