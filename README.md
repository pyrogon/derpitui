# Derpitui

A two-pane Derpibooru browser for Linux and macOS terminals. The left pane lists
the current page of results with artist, score, and tags. The right pane shows the selected post's thumbnail,
artist, source, tags, and stats. In Kitty, GIFs play automatically in the preview
pane. GIFs that exceed the preloaded preview limit stream through mpv in a loop.
WebM and MP4 videos stream inline with an mpv build that includes the
Kitty video output driver (`mpv --vo=help`). Preview audio starts muted. Press
`m` to toggle it for the current and subsequent previews until you quit. If streaming fails, the preview can show a still thumbnail.
Press `v` to fill the terminal with the selected media, and press it again to
return to the preview pane. Press `V` to open the media fullscreen on your
display. On Hyprland with an inline-capable terminal, `V` fullscreens the
terminal itself, and `V`, `v`, or Esc returns to the preview. Other sessions
use fullscreen mpv, where `q` returns to Derpitui. Press Enter to open the original in an external
player and mute the inline preview for videos. The external player defaults to mpv. Set `DERPITUI_PLAYER` to use another player,
for example `DERPITUI_PLAYER='vlc --play-and-exit' derpitui`.
Derpitui checks terminal graphics support at startup. It prefers the Kitty
graphics protocol and falls back to Sixel when the terminal advertises it.
Sixel previews use mpv to decode images, GIFs, and video, then Derpitui encodes
the frames for the terminal. This requires mpv with its `kitty` video output
driver even when the terminal uses Sixel. In xterm, enable Sixel before
launching Derpitui, for example with `xterm -ti vt340`. Browsing, downloads,
and external playback also work without inline graphics. The interface
uses your terminal's foreground, background, and opacity settings.

## Run

With Python 3.10 or later, create a virtual environment and install the project.

```sh
python -m venv .venv
. .venv/bin/activate
python -m pip install .
derpitui
```

If Pillow is already installed, you can also run `python derpitui.py` directly.

For an initial query, use the `browse` subcommand.

```sh
derpitui browse 'safe, twilight sparkle, -animated' --sort score --order desc
derpitui filters system
derpitui filters user
```

Press `f` to browse filters by name and Enter to apply one. The picker opens
on saved filters when signed in. Tab switches to site filters, and `/` searches
for filters by name. The first option
restores your account filter or the site default. Derpitui remembers the selected
filter across restarts, separately for your account and guest browsing. Use `--filter-id ID` to start
with a specific filter for one launch. The `filters` command
accepts `--page` to browse additional filter pages. When signed in without an
explicit filter, browsing uses your account's current filter.

## Keys

| Key | Action |
| --- | --- |
| ↑ / ↓ or j / k | Select a result |
| ← / → or p / n | Move between pages |
| / | Edit the last submitted search expression |
| h | Home, newest uploads |
| t | Trending, highest-scoring uploads from the past three days |
| w | Watched, newest posts matching watched tags (requires sign-in) |
| s | Choose a sort field with ↑/↓ and Enter |
| d | Reverse sort order |
| D | Set the download folder |
| S | Save the selected post at full resolution |
| f | Choose a named filter. Tab switches lists and / searches by name |
| Enter | Open the original media in your external player |
| b | Open the selected post on Derpibooru |
| m | Toggle inline video audio |
| l / L | Sign in with an API key / sign out |
| v | Toggle full-terminal media view |
| V | Toggle display fullscreen on Hyprland, or open fullscreen mpv |
| r | Reload or retry |
| ? | Show help |
| q | Quit |

Press Esc to cancel a prompt or Ctrl+U to clear its input. The search prompt
remembers the last submitted query across launches, even if the search failed.
Use Left/Right and Home/End to move the cursor, or Delete to remove a character.

## Download media

Press `D` to set the download folder. The default is `~/Downloads/Derpitui`
and the folder choice is remembered across launches. Press `S` on a selected
post to download its full-resolution image, GIF, or video. Files are saved
as the Derpibooru post ID plus the media extension, for example `12345.png`.
Existing files are kept. You can browse while a download runs. If you quit,
Derpitui waits for the active download to finish.

## Account access

Sign in on Derpibooru in your web browser. Get your API key from
[Account Settings](https://derpibooru.org/registrations/edit)
and enter it at the masked prompt. Press `l` in the browser or run
`derpitui login` from your shell. The command validates
the key and stores it in a user-only file at
`${XDG_CONFIG_HOME:-~/.config}/derpitui/api-key`. You can also supply
`DERPIBOORU_API_KEY` in the environment, which takes precedence over the file.
Press `L` in the browser to switch to guest mode and delete the saved key,
or run `derpitui logout` from your shell. An environment key is used again
when you restart Derpitui. Signed-in searches can use expressions
such as `my:faves`.

[Derpibooru API documentation](https://derpibooru.org/pages/api)
