# Hue Bridge UI (Home Assistant add-on)

Hue Bridge UI is a web UI for Philips Hue bridges. It shows your rooms, zones, lights and devices, lets you
control lights and edit scenes, and programs switches and motion sensors into rules that run on the bridge
itself. As an add-on it runs inside Home Assistant and opens from the sidebar.

## What it is, and what it is not

- **It is an add-on, not an integration.** Home Assistant runs the app and signs you in. Your lights and
  switches do **not** become Home Assistant entities through it, and it adds no automations or services. If
  you want Hue lights as entities, use Home Assistant's own Philips Hue integration; the two can run side by
  side.
- Only Home Assistant administrators see the panel, and each of them acts as the owner of the house.
- It needs Home Assistant OS or Home Assistant Supervised. Home Assistant run as a plain container has no
  add-on store: use the Docker Compose install from the repository's README instead.

## Install

1. In Home Assistant open **Settings**, **Apps**, **Install app** (the **App store**). Older versions call these
   **Add-ons** and **Add-on store**.
2. Open the three-dot menu, **Repositories**, and add `https://github.com/ANG-Ventures/hue-bridge-ui`.
3. Find **Hue Bridge UI** in the store, open it and press **Install**. Home Assistant downloads a ready-built
   image for your machine (Intel/AMD 64-bit or 64-bit ARM); nothing is compiled on your machine.
4. Press **Start**, turn on **Show in sidebar**, and open **Hue Bridge UI** from the sidebar.

The first time it opens on **Pair a bridge**. Type your bridge's address (in the Hue app: **Settings**, **My
Hue system**, then the **i** beside the bridge), press **Pair this bridge**, then press the round link button on
top of the bridge within 30 seconds. Hue Bridge UI restarts by itself and opens on your house. To add a second
bridge, open **Devices** and press **Pair another bridge**. Only an address on your own network is accepted.

## A bridge got a new address

Open **Devices**, **Pair another bridge**, and type the new address. The bridge keeps its pairing (no button
press) and Hue Bridge UI restarts on it. Until then it shows that bridge as unreachable and serves the others.

## Network and data

- The add-on publishes no port and does not use the host network. It is reachable only through Home
  Assistant, and it refuses any request that does not come from Home Assistant's Supervisor.
- Its settings and data live in the add-on's data folder, which Home Assistant keeps across updates and
  includes in its backups. Uninstalling the add-on deletes that folder.

## Changes are refused behind a proxy that rewrites the Host header

Every change to a light or a rule is checked to come from the same site as the page. If you reach Home
Assistant through a reverse proxy that rewrites the `Host` header (so the address in your browser is not the
address Home Assistant sees), pages still load but every change is refused. Configure the proxy to pass the
original `Host` header through.

## Support

Issues: https://github.com/ANG-Ventures/hue-bridge-ui/issues
