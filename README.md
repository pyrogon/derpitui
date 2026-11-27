# Derpitui

Derpitui is a keyboard-driven command-line interface for Derpibooru on Linux and
macOS. Search, filter, and sort posts, then browse results in a list or thumbnail
grid. Sign in to your Derpibooru account for saved filters and watched tags.
Play GIFs and WebM videos directly in supported terminals, and press `s` to save
the original media.

## Install and run

Install [pipx](https://pipx.pypa.io/latest/how-to/install-pipx.html), then run
these commands from the Derpitui project directory.

```sh
pipx install .
derpitui
```

After installation, run `derpitui` from any directory. If your shell cannot find
it, run `pipx ensurepath` and open a new terminal.

If you already have Python 3.10+ and Pillow installed, you can also run
`python3 derpitui.py` directly from the project directory.

## Terminal support

- **Fully supported** — Kitty and Ghostty 1.4 or newer support inline images,
  the thumbnail grid, and native GIF animation. Both have been tested.
- **Partially supported** — Konsole supports still thumbnails and Viewer
  playback. WezTerm can show inline images. foot, iTerm2, and xterm can use
  the Sixel fallback when enabled. For xterm, try `xterm -ti vt340`.
- **Text only** — Alacritty, Ptyxis, and Cool Retro Term used the list in
  testing. Text mode also works on macOS Terminal and supports browsing,
  saving posts, and opening media in an external player.

Inline video and streamed GIFs require mpv with the Kitty video output driver.
Run `mpv --vo=help` and look for `kitty`.

## Controls

| Key | Action |
| --- | --- |
| `/` | Search |
| ↑ / ↓ | Select a result |
| ← / → | Change pages in the list, move through thumbnails or fullscreen images |
| `p` | Jump to a page by number |
| `h` / `t` / `w` | Home / Trending / Watched (sign in for Watched) |
| `o` | Open Options |
| `d` / `D` | Toggle post details below the media |
| `c` in Details | Show or close comments. Use ↑ and ↓ to scroll |
| `s` | Save the original |
| Enter | Open media in an external player |
| `f` / `F` | Full-terminal view / display fullscreen |
| `m` / `v` | Mute / adjust video volume with ↑ and ↓ |
| `?` / `q` | Show help / quit |

In fullscreen, press `z` to zoom. Use `=` and `-` to zoom in and out and the
arrow keys to pan. Press `z` or Esc to exit zoom mode. The bottom-right bar
shows progress while media loads, buffers, or saves.

## Options

Sort, order, page item limit, results view, video looping, GIF thumbnail
animation, and download folder are remembered across launches. The default is
50 items per page. Choose **Page item limit** to enter any number from 1 to 50.
Videos loop by default. **Animate GIF thumbnails** is off by default and works
in terminals with native GIF animation support. Downloads go to
`~/Downloads/Derpitui` unless you choose another folder.

To sign in, get your Derpibooru API key from
[Account Settings](https://derpibooru.org/registrations/edit) and enter it under
**Options → Sign in**. Filter choices are saved separately for your account
and guest browsing.

Run `derpitui browse --help` for launch-time search and filter options.

## Debugging

The thumbnail grid shows `load` while a tile is waiting for an image. If a
request fails, the tile shows the HTTP status, such as `404` or `429`.
Other labels include `timeout`, `network`, and `decode`.

Derpitui writes a rotating debug log to
`${XDG_CONFIG_HOME:-~/.config}/derpitui/debug.log`. It records the detected
terminal and graphics capabilities, search requests, thumbnail attempts and
retries, decoding, and graphics sent to the terminal. API keys and search text
are omitted.
