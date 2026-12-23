# MPVSync

Watch videos together in [mpv](https://mpv.io). Everyone opens their own copy of
the video and joins the same room; play, pause, seek and speed then apply to
everyone, and playback starts once everyone is ready.

- `client/mpvsync.lua`: the mpv script. Needs mpv 0.39+ for the menu and `curl`,
  which Windows 10+, macOS and most Linux systems include.
- `server/mpvsync_server.py`: the server. One file, Python 3.8+, no packages.

## Server

One person runs it, on a PC or any small VPS:

    python mpvsync_server.py --port 8765 --password secret

The others must be able to reach that port: over the internet (open the port in
the firewall and forward it on the router), or over a VPN such as ZeroTier,
Tailscale or WireGuard.

Without TLS, the password, chat and file names travel unencrypted. On the open
internet use `--cert fullchain.pem --key privkey.pem`, or put the server behind a
reverse proxy with HTTPS. The proxy must allow requests to stay open for 30
seconds. Clients then enter `https://your.host` as the server.

Rooms are created when someone joins and are kept in memory only. An empty room
remembers its position for an hour.

## Client

On Windows, download [install.bat](https://raw.githubusercontent.com/Soratz/MPVSync/main/install.bat)
(right-click, *Save link as*) and double-click it. It works on its own or from a
copy of this repo, and running it again updates the addon. If your mpv has a
`portable_config` folder, drag `mpv.exe` onto `install.bat` instead.

To install by hand, copy `mpvsync.lua` into mpv's `scripts` folder:

| System | Folder |
| --- | --- |
| Windows | `%APPDATA%\mpv\scripts\` |
| Windows, portable mpv | `portable_config\scripts\` next to `mpv.exe` |
| Linux, macOS | `~/.config/mpv/scripts/` |

Open a video, press **Alt+s** and choose *Join a room*. The server, room and name
are remembered. To set them permanently or join at startup, edit `mpvsync.conf` in
the `script-opts` folder next to `scripts` (copy it there if you installed by hand).

| Key | |
| --- | --- |
| Alt+s | Menu: join, leave and everything below |
| Alt+r | Ready / not ready |
| Alt+c | Chat |
| Alt+p | Play without waiting for the others |
| Alt+u | Show or hide the user list |

Pause, seek and speed keys work as usual. To change a key, add for example
`F8 script-binding mpvsync/ready` to `input.conf`. The names are `menu`, `ready`,
`chat`, `force-play` and `panel`.

## How it behaves

- **Ready.** Pressing play marks you as ready; the video starts when everyone is.
  Pausing marks only you as not ready, so the room waits for you to come back.
  The menu can turn this off for the room, and then anyone can start playback.
- **Joining late.** You jump to where the others are and start right away.
- **Buffering.** If someone's stream stalls, the room waits, up to 30 seconds.
- **Next episode.** When the video changes during playback, the room continues
  once everyone who was watching has the new one open.
- **Different files.** Files match by name or size. Someone who just opened a file
  also matches by length, so different releases usually work. Otherwise you are
  not synced, and the menu offers *Sync anyway* or *Switch the room to my file*.
- **Privacy.** The server and the room see your chosen name, the file's name,
  length and size, and your position. For streams the title is sent, not the URL.

## Scripting

    script-message mpvsync-join <room> [name] [server]
    script-message mpvsync-leave
    script-message mpvsync-ready [no]
    script-message mpvsync-chat <text>

The `user-data/mpvsync` property holds `status`, `room`, `ready`, `users`,
`following` and `waiting`.

## Tests

    python -m unittest tests.test_server
    MPV=/path/to/mpv python -m unittest tests.test_mpv

The second one runs real mpv players (without a window) against a real server.
