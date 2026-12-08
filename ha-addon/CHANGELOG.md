# Changelog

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
