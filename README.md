<div align="center">

<img src="assets/logo.svg" width="150" alt="MPVSync logo">

# MPVSync

**Movie night in [mpv](https://mpv.io), wherever everyone is.**

Everyone opens their own copy of the video and joins the same room.<br>
Play, pause, seek and speed are shared, and it starts when everyone is ready.

![mpv 0.39+](https://img.shields.io/badge/mpv-0.39+-6d28d9?style=flat-square)
![Python 3.8+](https://img.shields.io/badge/server-Python_3.8+-0ea5e9?style=flat-square)
![No dependencies](https://img.shields.io/badge/dependencies-none-ec4899?style=flat-square)

[Quick start](#-quick-start) · [Keys](#%EF%B8%8F-keys) · [How it behaves](#-how-it-behaves) · [Server](#%EF%B8%8F-server) · [Scripting](#-scripting)

<img src="assets/screenshot.jpg" width="800" alt="mpv paused in a room, with the user list showing 2/3 ready, Waiting for Bob, and chat messages">

</div>

## ✨ Features

- 🎬 **In sync.** Small differences are evened out by playing slightly faster or
  slower, bigger ones by jumping.
- ✅ **Ready check.** See who is ready and who everyone is waiting for.
- 💬 **Chat** on top of the video.
- 🔖 **Bookmarks.** Save a moment with a comment, for everyone in the room.
- 🏃 **Join late** and land where the others are.
- ⏳ **Buffering or connection lost?** The room waits for whoever got stuck.
- 📺 **Next episode** starts once everyone has it open.
- 🔌 **Reconnects** by itself.
- 🎯 **Different copy?** Ignore the file name and set an offset for a longer or
  shorter intro.
- 🎛️ **Room settings** to turn each kind of waiting on or off.
- 🪶 **Small.** One script for mpv, one Python file for the server.

## 🚀 Quick start

**1. One person starts the server** ([server/mpvsync_server.py](server/mpvsync_server.py)):

```sh
python mpvsync_server.py --port 8765 --password choose-your-own
```

**2. Everyone installs the addon.** On Windows, download
[install.bat](https://raw.githubusercontent.com/Soratz/MPVSync/main/install.bat)
(right-click, *Save link as*) and double-click it. For other systems, see
[installing by hand](#installing-by-hand).

**3. Everyone opens the video**, presses <kbd>Tab</kbd> and chooses
*Join a room*. Enter the server as `address:8765`, then pick a room from the list or
make a new one.

Press play when you're ready. 🍿

## ⌨️ Keys

| Key | |
| --- | --- |
| <kbd>Tab</kbd> | Menu: join, leave and everything below |
| <kbd>Alt</kbd>+<kbd>r</kbd> | Ready / not ready |
| <kbd>Alt</kbd>+<kbd>c</kbd> | Chat |
| <kbd>Alt</kbd>+<kbd>p</kbd> | Play without waiting for the others |
| <kbd>Alt</kbd>+<kbd>u</kbd> | Show or hide the user list |
| <kbd>Alt</kbd>+<kbd>b</kbd> | Add a bookmark |
| <kbd>Alt</kbd>+<kbd>Shift</kbd>+<kbd>b</kbd> | Show the bookmarks |

Pause, seek and speed keys work as usual. To use another key for the menu, set
`menu_key` in `mpvsync.conf`. For the others, add for example
`F8 script-binding mpvsync/ready` to `input.conf`. The names are `ready`, `chat`,
`force-play`, `panel`, `bookmark` and `bookmarks`.

## 🍿 How it behaves

- **Ready.** Pressing play marks you as ready; the video starts when everyone is.
  Pausing marks only you as not ready, so the room waits for you to come back.
  Saying you're not ready during playback pauses the video until you are again.
- **Joining late.** You jump to where the others are and start right away.
- **Buffering.** If someone's stream stalls, the room waits, up to 30 seconds.
- **Lost connections.** If someone's connection drops, the room pauses after 10
  seconds and continues when they are back, from where they got stuck. After 5
  minutes they are removed and the room stays paused. After a crash, join again
  with the same name to get your place back.
- **Not waiting.** <kbd>Alt</kbd>+<kbd>p</kbd> goes on without whoever is missing.
- **Next episode.** When the video changes during playback, the room continues
  once everyone who was watching has the new one open.
- **Different files.** Files match by name or size. Someone who just opened a file
  also matches by length, so different releases usually work. Otherwise you are
  not synced, and the menu offers *Sync anyway* or *Use my file* (for the whole room).
  See also [my settings](#my-settings).
- **Privacy.** The server and the room see your chosen name, the file's name,
  length and size, and your position. For streams the title is sent, not the URL.

## 🔖 Bookmarks

A bookmark is a moment in the video with a comment. Click the bookmark button in
mpv's control bar (or press <kbd>Alt</kbd>+<kbd>b</kbd>), type a comment if you like
and press Enter. It marks the moment you clicked, however long you type.

Right-click the button to see everyone's bookmarks, or use the menu. Picking one takes
the whole room there. Type to search the list.

They are kept on the server only as long as the room exists, up to 200 per room.
`bookmark_button=no` in `mpvsync.conf` removes the button.

## 🎛️ Room settings

<kbd>Tab</kbd> → *Room settings*. They apply to everyone in the room,
anyone can change them, and they all start out on.

| Setting | When it's off |
| --- | --- |
| Ready check | Anyone can start playback right away |
| Wait for lost connections | The others keep watching when someone's connection drops |
| Wait for buffering | The others keep watching when someone's stream stalls |

### My settings

<kbd>Tab</kbd> → *My settings*. These only affect you. The name is
remembered, and so is whether to remember passwords; the others last until you close mpv, unless you set `ignore_name` and
`offset` in `mpvsync.conf`.

- **Name.** What the others see. You can change it while you are in a room.
- **Ignore file name.** Follow the room whatever your file is called.
- **Video offset.** For a copy with a longer or shorter intro. Type how many seconds
  your video is ahead of the others': `12`, `-3.5` or `1:30`. Only yours moves.
- **Remember password.** After you joined once, the server doesn't ask again. What gets
  saved is a key for that server, not the password. The key can't be turned back into the
  password, but whoever copies it can join until the password is changed. It expires if you
  don't use it for 90 days. Turning this off deletes all saved keys.

## 📦 The addon

It needs mpv 0.39+ for the menu, and `curl`, which Windows 10+, macOS and most
Linux systems include.

`install.bat` works on its own or from a copy of this repo, and running it again
updates the addon. If your mpv has a `portable_config` folder, drag `mpv.exe` onto
`install.bat` instead of double-clicking it.

### Installing by hand

Copy [mpvsync.lua](client/mpvsync.lua) into mpv's `scripts` folder:

| System | Folder |
| --- | --- |
| Windows | `%APPDATA%\mpv\scripts\` |
| Windows, portable mpv | `portable_config\scripts\` next to `mpv.exe` |
| Linux, macOS | `~/.config/mpv/scripts/` |

### Settings

The server, room and name are remembered. To set them permanently, join at startup
or change how things look, edit `mpvsync.conf` in the `script-opts` folder next to
`scripts`. If you installed by hand, copy [it](client/mpvsync.conf) there first.

## 🖥️ Server

It runs on a PC or any small VPS. The others must be able to reach its port: over
the internet (open the port in the firewall and forward it on the router), or over
a VPN such as ZeroTier, Tailscale or WireGuard.

> [!WARNING]
> Without TLS, the password, chat and file names travel unencrypted. On the open
> internet use `--cert fullchain.pem --key privkey.pem`, or put the server behind a
> reverse proxy with HTTPS that allows requests to stay open for 30 seconds.
> Everyone then enters `https://your.host` as the server.

Without a password, anyone who finds the server can see, join and control every room.
Use a long one. `MPVSYNC_PASSWORD` keeps it out of the list of running programs. Everyone
who knows it has the same rights in every room. Changing the password also locks out
everyone whose addon remembered the old one.

To make attacks harder, the server blocks an address for 10 minutes after 10 wrong
passwords, and limits connections, joins and actions. Behind a reverse proxy it needs
the `X-Forwarded-For` header for that, and the proxy has to run on the same machine.

Rooms are created when someone joins and are kept in memory only. An empty room
remembers its position and is deleted 15 minutes after the last person left; change
that with `--room-timeout <minutes>`.

Everyone who knows the password can see the names of all rooms and how many people
are in them. Without a password, that is anyone who can reach the server.

### Updating

Download the server file again and restart it. New features often need the new
version on the server as well as in mpv, and the menu leaves out *Room settings* if
the server is too old for them.

```sh
curl -fLO https://raw.githubusercontent.com/Soratz/MPVSync/main/server/mpvsync_server.py
```

To update the addon, run `install.bat` again or replace `mpvsync.lua`, then restart
mpv. GitHub can take a few minutes to offer a new version.

## 🧩 Scripting

For `input.conf` and other scripts:

```
script-message mpvsync-join <room> [name] [server]
script-message mpvsync-leave
script-message mpvsync-ready [no]
script-message mpvsync-chat <text>
script-message mpvsync-bookmark [text]
script-message mpvsync-offset <seconds>
script-message mpvsync-ignore-name [no]
```

The `user-data/mpvsync` property holds `status`, `room`, `ready`, `users`,
`following`, `waiting`, `offset` and `bookmarks`.

## 🏷️ Versions

The menu and the server's log show the version. If they differ, the addon says so for
a few seconds when you join. A git hook sets it on every commit
to `1.0.<number of commits>`. Turn it on once after cloning:

```sh
git config core.hooksPath .githooks
```

## 🔧 Test client

To try what happens when someone's connection drops, drag a video onto
[test-client.bat](test-client/test-client.bat) (Windows, needs a copy of this repo).
It opens a second, muted mpv with the same addon and extra entries in the
<kbd>Tab</kbd> menu to lose the connection, get it back or crash. Join
the same room with it and with your normal mpv. It works with any server.

## 🧪 Tests

```sh
python -m unittest tests.test_server
MPV=/path/to/mpv python -m unittest tests.test_mpv
```

The second one runs real mpv players (without a window) against a real server.
