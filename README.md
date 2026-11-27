# Derpitui

I wanted to browse derpibooru on a command line like a true sperg, so I slopped this together with AI


Derpitui is a keyboard-driven command-line interface for Derpibooru on Linux and
macOS(untested by theoretically possible)

##Features##
-Watch animated GIFs and WebM post with sound! WOW! (See compatible browsers)
-Search and browse derpibooru's entire library
-Log into your derpibooru account to view your favorite and select your saved filters (optional)
-Switch between Home, Trending, and Watched results easily
-Watch media in either your terminal window or send it to your chosen default media player
-Read comments for some reason

<AGENT>

## Tested terminals

| Terminal | Live test result |
| --- | --- |
| Kitty | Inline previews and the thumbnail grid worked. |
| Ghostty | Inline previews and the thumbnail grid worked. |
| WezTerm | Inline previews and the thumbnail grid worked after the redraw fix. |
| Konsole | Inline previews worked after the graphics detection fix. |
| xterm | Inline Sixel previews did not render in our test. |

## Terminal compatibility

Derpitui checks your terminal for Kitty graphics and falls back to Sixel when
the terminal advertises it. Sixel support is experimental. If inline graphics
are unavailable, you can still browse the list, save media, and press Enter to
open media in an external player.

## Dependencies

- **Python 3.10+** on Linux or macOS.
- **Pillow 10+** for image decoding. The installation command below installs it
  automatically.
- **mpv** for inline video, streamed GIFs, and the Sixel fallback. Run
  `mpv --vo=help` and check for the `kitty` video output driver. mpv is also the
  default external player.

## Install and run

Install [pipx](https://pipx.pypa.io/latest/how-to/install-pipx.html), then run
these commands from the Derpitui project directory.

```sh
pipx install .
derpitui
```

After installation, run `derpitui` from any directory. If your shell cannot
find it, run `pipx ensurepath` and open a new terminal. If you already have
Python and Pillow, you can also run `python3 derpitui.py` from the project
directory.

### Test your terminal

Run this inside the terminal you want to test.

```sh
derpitui browse 'safe' --per-page 20
```
