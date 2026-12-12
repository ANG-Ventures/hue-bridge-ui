# Changelog

## 0.2.3

- No change to the app. The project README now shows a short animated tour.

## 0.2.2

- Hue Bridge UI now starts when a bridge cannot be reached, for example because it got a new address. That bridge
  shows as unreachable and is tried again every poll; the other bridges work as usual. Before, the app stopped at
  start.
- A bridge that got a new address: open Devices, Pair another bridge and type the new address. The bridge moves to
  the new address and keeps its pairing, with no link-button press, and Hue Bridge UI restarts on it.

## 0.2.1

- README rewritten for a first-time reader, both installs up front: Home Assistant add-on and Docker Compose.
- When pairing times out, the message names the bridge instead of showing its id.
- On a wide screen the status line in the side rail wraps instead of cutting off the last bridge's name.

## 0.2.0

- First version as a Home Assistant add-on: opens from the sidebar, signed in by Home Assistant, with
  ready-built images for amd64 and aarch64; nothing is compiled on your machine.
- Pair a bridge from the page: the first run opens on Pair a bridge, and Devices has Pair another bridge. Type
  the bridge's address, press the round link button on the bridge, and the add-on restarts into your house.
- An address with a port that is not a number from 1 to 65535 is refused with a message on the Pair page.
- Settings and bridge keys live in the add-on's data folder, kept across updates and in Home Assistant backups.
