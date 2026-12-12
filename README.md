[![Hue Bridge UI: three screens of the demo house lit in their own colours. In the middle the Home page with its rooms and zones; on the left the Pendants room with its brightness and scenes; on the right the switch programmer for a wall switch.](assets/hero.png)](https://github.com/ANG-Ventures/hue-bridge-ui/releases/download/v0.1.1/hue-bridge-ui-tour.mp4)

The 24-second tour plays below ([full-size video](https://github.com/ANG-Ventures/hue-bridge-ui/releases/download/v0.1.1/hue-bridge-ui-tour.mp4)):

[![The 24-second tour of Hue Bridge UI on the demo house: a room and its scenes, the scenes list, the switch programmer, and the end card.](assets/tour.webp)](https://github.com/ANG-Ventures/hue-bridge-ui/releases/download/v0.1.1/hue-bridge-ui-tour.mp4)

# Hue Bridge UI

A self-hosted web UI for Philips Hue bridges.

- Rooms and zones from all your bridges on one Home page.
- Control lights, rooms and zones; create and edit scenes. Effects are included as an experimental feature.
- Program switches and motion sensors. What you set up is compiled into rules that run on the bridge itself,
  so they keep working when Hue Bridge UI is not running.
- Before you press Install it shows everything it will create on the bridge, and Undo removes it again.
- Local only: it talks to the bridge on your network. No Hue account and no internet access are needed.

**Status: alpha.** It is used every day on one house with four bridges, all on the same firmware, and has not
been run against other firmware, other bridge models or a bridge shared with many other automation apps.
Expect rough edges.

You need a Hue bridge v2 (the square one), reached over its local API v1.

## Install

There are two ways to run it. Pick one.

### A. Home Assistant add-on

For Home Assistant OS or Home Assistant Supervised. It runs inside Home Assistant (no separate machine) and
opens from the sidebar. Ready-built images for Intel/AMD 64-bit (amd64) and 64-bit ARM (aarch64).

1. In Home Assistant open **Settings**, **Apps**, **Install app** (the **App store**). Older versions call these
   **Add-ons** and **Add-on store**.
2. Open the three-dot menu, **Repositories**, and add `https://github.com/ANG-Ventures/hue-bridge-ui`.
3. Find **Hue Bridge UI** in the store, open it and press **Install**.
4. Press **Start**, turn on **Show in sidebar**, and open **Hue Bridge UI** from the sidebar.

On first open it asks for your bridge's address (in the Hue app: **Settings**, **My Hue system**, then the **i**
beside the bridge); press **Pair this bridge**, then the round link button on top of the bridge within 30
seconds. To add a second bridge, open **Devices** and press **Pair another bridge**.

It is an add-on, not an integration: it creates no entities. If you want Hue lights as Home Assistant
entities, use Home Assistant's own Philips Hue integration; the two can run side by side. Network, data and
proxy notes are in [ha-addon/DOCS.md](ha-addon/DOCS.md).

### B. Docker Compose

For any machine on the same network as the bridge with Docker and Docker Compose; no Home Assistant needed
(this is also the way for Home Assistant run as a plain container, which has no add-on store). About ten
minutes. The examples use `192.168.0.50` for the bridge and `192.168.0.20` for this machine; use yours.
Run everything in a checkout of this repository.

1. **Configure and build.** Put these two lines in a file named `.env` in the checkout (create it, or add them
   if it exists). `HUE_BRIDGE_UI_HOST` is the address (or a name that resolves to it) you will open in the
   browser:

   ```
   COMPOSE_FILE=compose.example.yaml
   HUE_BRIDGE_UI_HOST=192.168.0.20
   ```

   then run `docker compose build`.

2. **Pair with the bridge.** Find its IP address in the Hue app (Settings, My Hue system, the bridge, the `i`
   button) or on your router, then run the line below and press the round link button on top of the bridge
   when it says so (it waits 30 seconds):

   ```sh
   docker compose run --rm hue-bridge-ui setup 192.168.0.50
   ```

   It writes the bridge key, a shared secret for the front door and a password into the `hue-bridge-ui-data`
   volume, and prints the password once.

3. **Start it.**

   ```sh
   docker compose up -d
   docker compose logs -f hue-bridge-ui     # wait for "Uvicorn running", then Ctrl-C
   ```

4. **Open `https://192.168.0.20`** (your `HUE_BRIDGE_UI_HOST`) and sign in as `owner` with the password from
   step 2. The browser warns about the certificate the first time, because Caddy made its own; accept it (or
   see [Front door and certificate](#front-door-and-certificate)).

More for this install: [Docker Compose details](#docker-compose-details) (another bridge, lost password, other
port, running without Docker).

## Try it without a bridge

The image carries an invented demo house. Do step 1 of the Docker Compose install, then:

```sh
docker compose run --rm hue-bridge-ui setup --offline /app/fixtures/house-a
docker compose up -d
```

and sign in as in step 4. The pages say "Demo house": nothing is sent to any bridge, and a control you tap says
so in place. Pairing a bridge later (step 2) ends the demo; then run `docker compose restart hue-bridge-ui`.

## What it changes on your bridge

**With nothing else configured, every bridge listed in `HUE_BRIDGE_UI_BRIDGES` is writable.** To make Hue
Bridge UI read-only, set `HUE_BRIDGE_UI_WRITABLE_BRIDGES: "none"`. To allow writes on some bridges only, list
their ids: `HUE_BRIDGE_UI_WRITABLE_BRIDGES: "001788FFFE123456"`. The top of every page says which bridges it
may write to, or "read-only".

When writes are on, Hue Bridge UI can:

- turn lights, rooms and zones on and off, set brightness and colour, recall scenes, and blink a light to find
  it;
- create, edit, duplicate and delete scenes (deleting asks you to type the name);
- change device settings: light names, what a light does after a power cut, motion sensitivity and light-level
  thresholds, wall-module mode, sensor names;
- install and remove switch and motion-sensor programs. A program becomes rules, links, helper sensors and
  schedules on the bridge; the page shows the full list of what it will create before you press Install.

Apart from light state and the device settings you change on purpose, it only changes or deletes things it
created itself, which it marks with its own tag. Rules, scenes and sensors made by the Hue app or other apps are
shown but left alone. It keeps a few free slots on every bridge (5 rules, 2 schedules, 5 sensors, 2 links, 5
scenes), so the bridge never fills up because of Hue Bridge UI and your other apps can still save; the Capacity
page shows how full each bridge is.

**Undo.** After most changes a toast offers Undo for about 9 seconds: light, room and zone changes, saving or
duplicating a scene, device settings and program installs (Undo removes the program). Trying a scene on the
real lights offers Discard, which puts the lights back; if some cannot be put back, it names them. There is no
Undo for deleting a scene, or for blinking a light.

## Experimental: effects and sequences

Effects stream colours to a room through the bridge's entertainment API, from the machine Hue Bridge UI runs
on; sequences chain effects. Both are experimental. They need the bridge's client key, which setup saves and
names in `HUE_BRIDGE_UI_CLIENTKEYFILE_<ID>`. They run on every writable bridge unless
`HUE_BRIDGE_UI_EFFECTS_BRIDGES` lists fewer. The bridge receives the stream over UDP port 2100, so the container
must be able to reach the bridge on that port.

Effects such as candle and palette cycle change the light quickly and repeatedly, which can affect people with
photosensitive epilepsy. No effect runs until someone starts it.

## Docker Compose details

**Setup output.** Step 2 prints something like this:

```
found Hue Bridge (001788FFFE123456) at 192.168.0.50, API version 1.78.0
press the round link button on Hue Bridge now; waiting up to 30 s ...
paired: wrote /data/keys/001788FFFE123456.key and /data/keys/001788FFFE123456.clientkey
wrote /data/frontdoor.secret (the shared secret the front door sends)
front-door sign-in: user owner, password ... (shown once; saved in /data/frontdoor.password)
wrote /data/hue_bridge_ui.env
done: 5 file(s) written
```

Running it again is safe: it keeps a key the bridge still accepts and writes nothing that already exists.

**Another bridge:** run step 2 with its address, then `docker compose restart hue-bridge-ui`.

**A bridge got a new address:** run step 2 with the new address (the bridge keeps its pairing, no button
press), then `docker compose restart hue-bridge-ui`. Until then the app shows that bridge as unreachable.

**Lost the password:** `docker compose run --rm --entrypoint cat hue-bridge-ui /data/frontdoor.password`.
To make a new one: `docker compose run --rm --entrypoint rm hue-bridge-ui /data/frontdoor.password`,
then `docker compose run --rm hue-bridge-ui setup` and `docker compose restart caddy`.

### Front door and certificate

Only Caddy is reachable from the network, on port 443 of this machine; Hue Bridge UI itself publishes no port.
To use another port, add `HUE_BRIDGE_UI_PORT=8443` to `.env`, run `docker compose up -d` again and open
`https://192.168.0.20:8443`. To stop the certificate warning, install Caddy's root certificate on your devices
(`docker compose cp caddy:/data/caddy/pki/authorities/local/root.crt .`).

### Without Docker

Install the versions the image uses, then the package:
`pip install --require-hashes -r requirements.lock && pip install --no-deps .`
(see [Dependency versions](#dependency-versions)). `python -m hue_bridge_ui setup --data DIR [IP]` writes the
same files under `DIR`; with no address it looks for bridges on the network (mDNS) first.
`DIR/hue_bridge_ui.env` then holds the settings `python -m hue_bridge_ui serve` needs, and you put your own
front door in front of it (`deploy/public/Caddyfile` is the one the example uses).

**By hand,** if you cannot run setup: `curl -sk https://192.168.0.50/api/0/config` shows `bridgeid`; press the
link button and within 30 seconds run
`curl -sk -X POST https://192.168.0.50/api -d '{"devicetype":"hue_bridge_ui#web","generateclientkey":true}'`;
the `username` in the answer is the key and `clientkey` the client key. Store each in a file readable only by
Hue Bridge UI and set the settings below.

## Settings

Everything is set with environment variables. Setup writes the bridge, key and secret settings into
`/data/hue_bridge_ui.env`; put any other under `environment:` of the `hue-bridge-ui` service in
`compose.example.yaml` and run `docker compose up -d`. These are the ones meant for you:

| setting | default | what it does |
|---|---|---|
| `HUE_BRIDGE_UI_BRIDGES` | (required) | Bridges to use, `ID@IP[:PORT]`, comma-separated. |
| `HUE_BRIDGE_UI_KEYFILE_<ID>` | (required per bridge) | File holding that bridge's key (setup writes it). |
| `HUE_BRIDGE_UI_SECRET_FILE` | (required) | File holding the shared secret, 16 bytes or more (setup writes it). |
| `HUE_BRIDGE_UI_OWNER` | `owner` | The user name that owns the house: the only one allowed to install, import and clean up. The example front door signs in as `owner`. |
| `HUE_BRIDGE_UI_PRINCIPALS` | `HUE_BRIDGE_UI_OWNER` alone | User names the front door may send, comma-separated. |
| `HUE_BRIDGE_UI_ALLOWED_HOSTS` | `localhost,127.0.0.1` | Host names the app answers to. The example front door forwards every request as `localhost`, so you can open it under any name. |
| `HUE_BRIDGE_UI_API_PIN` | `>=1.78.0` | Bridge API version Hue Bridge UI expects: `>=1.78.0` takes any 1.x from 1.78.0 up; a prefix such as `1.78.` pins one. It refuses to start on any other. |
| `HUE_BRIDGE_UI_WRITABLE_BRIDGES` | every bridge | Bridges Hue Bridge UI may change; `none` = read-only. |
| `HUE_BRIDGE_UI_EFFECTS_BRIDGES` | every writable bridge | Bridges that may run effects (experimental). |
| `HUE_BRIDGE_UI_CLIENTKEYFILE_<ID>` | none | File holding that bridge's client key (setup writes it); needed for effects. |
| `HUE_BRIDGE_UI_SCHED_KEYFILES_<ID>` | none | File holding a second key, paired with devicetype `hue_bridge_ui#sched` (see below); needed for programs that run at a time of day. |
| `HUE_BRIDGE_UI_POLL_S` | `30` | Seconds between full reads of each bridge (live changes arrive sooner over the bridge's event stream). |
| `HUE_BRIDGE_UI_SSE` | on | `0` turns off the bridge event stream and relies on polling. |
| `HUE_BRIDGE_UI_DB` | `/data/state.db` | Hue Bridge UI's cache of the bridges, plus your pinned rooms. Deleting it rebuilds the cache from the bridges but loses the pins. |
| `HUE_BRIDGE_UI_JOURNAL_DIR` | `/data/journal` | Record of every change Hue Bridge UI made, used by Undo and recovery. Keep it. |
| `HUE_BRIDGE_UI_CA` | the bundled Hue root certificates | Certificates the bridge's TLS certificate must chain to. |
| `HUE_BRIDGE_UI_TOKEN_SALT_FILE` | none | Optional salt for the short tokens that stand in for other apps' keys on the page. |
| `HUE_BRIDGE_UI_LISTEN` | `0.0.0.0:8791` in the image | Where the app listens. Outside the image only a loopback address or `unix:/path` is accepted. |

The image sets `HUE_BRIDGE_UI_LISTEN`, `HUE_BRIDGE_UI_CONTAINER` and `HUE_BRIDGE_UI_DB` itself.

**Second key for timed programs.** Press the link button and within 30 seconds run (it saves the new key in the
volume and leaves the others alone; if pairing fails it writes nothing):

```sh
BRIDGE_ID=001788FFFE123456      # this bridge's id (setup printed it)
curl -sk -X POST https://192.168.0.50/api -d '{"devicetype":"hue_bridge_ui#sched"}' \
  | python3 -c 'import json, sys; print(json.load(sys.stdin)[0]["success"]["username"])' \
  | docker compose run --rm -T -e BRIDGE_ID=$BRIDGE_ID --entrypoint sh hue-bridge-ui -c \
      'umask 077; f=/data/keys/$BRIDGE_ID.sched.key; read -r k && [ -n "$k" ] && printf "%s\n" "$k" > $f.new && mv $f.new $f'
```

then add `HUE_BRIDGE_UI_SCHED_KEYFILES_<ID>: /data/keys/<ID>.sched.key` under `environment:` and run
`docker compose up -d`.

## Security

Hue Bridge UI trusts the front door to sign people in. It refuses a request without the shared secret or without
a known user name, and a request for a name it was not told to serve. Anyone who can sign in can do everything
the writable bridges allow. See [SECURITY.md](SECURITY.md) for the trust model and how to report a
vulnerability.

## Dependency versions

`requirements.lock` fixes every Python package the app needs, direct and indirect, to one version with its
hashes; the image installs exactly that (`pip install --require-hashes`), so a new release of a dependency
cannot change what a build contains. `pyproject.toml` keeps open ranges, plus an upper bound where a known newer
release breaks the app, so a plain `pip install .` still works but is not locked.

To regenerate the lock after changing the dependencies in `pyproject.toml` (it keeps every version it can and
moves only what the change needs):

```sh
uv pip compile pyproject.toml --universal --python-version 3.12 --generate-hashes -o requirements.lock
```

Add `--upgrade` to move everything to the newest allowed versions, or `--upgrade-package NAME` for one. Then
build the image and open a page before committing the new lock.

## Not affiliated

Hue Bridge UI is an independent project. It is not affiliated with, endorsed by or sponsored by Signify N.V., Philips Hue or iConnectHue. Philips and Hue are trademarks of Signify Holding; iConnectHue is a trademark of its owner. These names are used only to say what this software works with.

## Licence

MIT, see [LICENSE](LICENSE). The bundled fonts (SIL Open Font License 1.1), the Hue
root certificates (no licence stated) and two icons that match Feather's (MIT) are
third-party material, listed in [NOTICE](NOTICE). The Docker image also contains
third-party packages under their own licences.
