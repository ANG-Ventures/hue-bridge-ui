# Changelog

## 0.2.3

- README: a short animated tour of the app now plays inline under the screenshot, and links to the full video.

## 0.2.2

- Hue Bridge UI now starts when a bridge cannot be reached, for example because it got a new address. That bridge
  shows as unreachable and is tried again every poll; the other bridges work as usual. Before, the app stopped at
  start.
- A bridge that got a new address: in the Home Assistant add-on, open Devices, Pair another bridge and type the new
  address; with Docker Compose, run setup with the new address, then restart. The bridge moves to the new address
  and keeps its pairing, with no link-button press.

## 0.2.1

- README rewritten for a first-time reader, both installs up front: Home Assistant add-on and Docker Compose.
- When pairing times out, the message names the bridge instead of showing its id.
- On a wide screen the status line in the side rail wraps instead of cutting off the last bridge's name.

## 0.2.0

- Hue Bridge UI is now also a Home Assistant add-on. Add this repository in Home Assistant's add-on store
  (Settings, Apps, Install app, Repositories), install Hue Bridge UI and open it from the sidebar; Home Assistant
  signs you in. Ready-built images for Intel/AMD 64-bit and 64-bit ARM, nothing is compiled on your machine.
  The add-on's own notes are in `ha-addon/DOCS.md`.
- In the add-on you pair a bridge from the page: the first run opens on Pair a bridge, and Devices has Pair
  another bridge. Type the bridge's address, press the link button, and the app restarts into your house.
- Docker Compose installs: nothing to do. The add-on parts stay off unless Home Assistant starts the app, and
  your `.env`, keys and front door work as before.
- A bridge address with a port that is not a number from 1 to 65535 is refused with a message, in `setup` and on
  the Pair page, instead of failing.
- The source editor refuses an id the bridge does not have (such as the example's `SENSOR_ID`) with a message
  instead of an error page.
- The generic editor's preview and the plan page's "Open it in the generic editor" work behind the Caddy front
  door again (they were refused as cross-site).

## 0.1.1

- The demo house ("Try it without a bridge") has readable room, light and scene names.
- The demo paints scene colours from its snapshot, says "Demo house" in the header, and a control you tap
  explains in place that nothing is changed.
- Scene cards pack into columns with no gaps under a short card.
- README: a hero image and a link to a 24-second tour.

## 0.1.0

- First public release.
