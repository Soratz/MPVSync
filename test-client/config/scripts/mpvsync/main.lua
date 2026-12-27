-- MPVSync test client: the real addon plus menu entries that break its connection.
--
-- This loads client/mpvsync.lua unchanged and gets in between it and curl. While
-- the connection is cut, requests hang and then time out, as they do when a
-- network goes down, and nothing reaches the server.

local mp = require "mp"
local has_input, input = pcall(require, "mp.input")

local ADDON = mp.get_script_directory() .. "/../../../../client/mpvsync.lua"
local CONNECT_TIMEOUT = 8            -- what the addon passes to curl

local cut_since                      -- time the connection was cut, nil while it works
local restore_timer
local running = {}                   -- requests that haven't been answered

------------------------------------------------------------ fake connection

local real_async, real_abort, real_command =
    mp.command_native_async, mp.abort_async_command, mp.command_native

local function is_request(command)
    return type(command) == "table" and command.name == "subprocess"
        and type(command.args) == "table" and table.concat(command.args, " "):find("https?://") ~= nil
end

local function max_time(args)
    for i, arg in ipairs(args) do
        if arg == "--max-time" then return tonumber(args[i + 1]) end
    end
    return 10
end

local function time_out(request, seconds)
    request.timer = mp.add_timeout(math.max(seconds, 0), function()
        running[request] = nil
        request.callback(true, {status = 28, stdout = "\n000 0 0 0",
            stderr = "curl: (28) Connection timed out (simulated)"})
    end)
end

function mp.command_native_async(command, callback)
    if not is_request(command) then return real_async(command, callback) end
    local request = {callback = callback, ends = mp.get_time() + max_time(command.args)}
    running[request] = true
    if cut_since then
        time_out(request, math.min(CONNECT_TIMEOUT, max_time(command.args)))
    else
        request.handle = real_async(command, function(...)
            if not running[request] or request.timer then return end
            running[request] = nil
            callback(...)
        end)
    end
    return request
end

function mp.abort_async_command(request)
    if not running[request] then return real_abort(request) end
    running[request] = nil
    if request.timer then request.timer:kill() end
    if request.handle then real_abort(request.handle) end
end

function mp.command_native(command, ...)
    -- The goodbye when leaving a room.
    if cut_since and is_request(command) then return {status = 0} end
    return real_command(command, ...)
end

---------------------------------------------------------------- test options

local overlay = mp.create_osd_overlay("ass-events")

local function show()
    overlay.data = "{\\an8\\fs18\\bord1.5\\1c&H6B6BFF&}" .. (cut_since
        and ("TEST CLIENT: connection cut for %d s"):format(mp.get_time() - cut_since)
        or "{\\1c&HB0B0B0&}TEST CLIENT")
    overlay:update()
end

local function restore()
    if restore_timer then restore_timer:kill() end
    restore_timer, cut_since = nil, nil
    show()
end

local function cut(seconds)
    if restore_timer then restore_timer:kill() end
    restore_timer = seconds and mp.add_timeout(seconds, restore) or nil
    if cut_since then return end
    cut_since = mp.get_time()
    -- Open requests never get an answer.
    for request in pairs(running) do
        time_out(request, request.ends - mp.get_time())
        real_abort(request.handle)
    end
    show()
end

local function crash()
    cut()
    mp.command("quit")
end

if has_input and input.select then
    local real_select = input.select
    function input.select(args)
        if not (args.prompt or ""):find("^MPVSync ") then return real_select(args) end
        local own = {}
        local function add(label, action) own[#own + 1] = {label = label, action = action} end
        if cut_since then
            add("TEST: Restore connection", restore)
        else
            add("TEST: Lose connection", function() cut() end)
            add("TEST: Lose connection for 5 seconds", function() cut(5) end)
            add("TEST: Lose connection for 20 seconds", function() cut(20) end)
        end
        -- The spaces make mpv fit the menu to this item, see open_menu in the addon.
        add("TEST: Crash (close without saying goodbye)" .. (" "):rep(100), crash)

        local count, submit = #args.items, args.submit
        for i, item in ipairs(args.items) do args.items[i] = item:gsub("%s+$", "") end
        for _, item in ipairs(own) do args.items[#args.items + 1] = item.label end
        args.submit = function(i)
            if i > count then own[i - count].action() else submit(i) end
        end
        return real_select(args)
    end
end

mp.register_script_message("mpvsync-test-cut", function(seconds) cut(tonumber(seconds)) end)
mp.register_script_message("mpvsync-test-restore", restore)
mp.register_script_message("mpvsync-test-crash", crash)
mp.add_periodic_timer(1, function() if cut_since then show() end end)
show()

dofile(ADDON)
