# Security

## Reporting a vulnerability

Please report it privately through GitHub: on
[ANG-Ventures/hue-bridge-ui](https://github.com/ANG-Ventures/hue-bridge-ui), open the
**Security** tab and choose **Report a vulnerability**. Do not open a public issue.
Include what you found, how to reproduce it, and the version or commit you tested.

## Trust model

Hue Bridge UI controls your lights and can change or remove what it created on your Hue
bridges, so it is built to sit behind a front door and trust nothing else.

- **The app is never exposed on its own.** Inside its container it listens on port
  8791; the example `compose.example.yaml` publishes no port for it, only for the
  front door (Caddy, `deploy/public/Caddyfile`). Outside a container it accepts only a loopback address or a unix socket.
- **The front door signs people in.** It removes any `X-Hue-Bridge-UI-Secret` and
  `X-Hue-Bridge-UI-Principal` header the browser sent, checks the user's password, then adds
  the shared secret and the signed-in user name.
- **The app checks every request.** No shared secret, a wrong one, or a user name not
  in `HUE_BRIDGE_UI_PRINCIPALS`: 401. A `Host` not in `HUE_BRIDGE_UI_ALLOWED_HOSTS`: 400. A change
  (POST) must also come from `https://<an allowed host>` and carry the page's
  anti-forgery token; anything else is refused. The example front door forwards
  every request as `localhost` and rewrites a change's `Origin` to
  `https://localhost` only when it is the page's own origin; any other `Origin`
  is replaced by `null`, so the app refuses the change. The secret is compared in constant
  time and must be at least 16 bytes.
- **Everyone who signs in is the owner.** There are no roles: a signed-in user can do
  everything the writable bridges allow. Give the password only to people you would
  hand the Hue app to. `HUE_BRIDGE_UI_WRITABLE_BRIDGES: "none"` makes the whole app
  read-only.
- **Bridge keys stay on the server.** They are read from files only by the bridge
  client and never sent to the browser. Keys belonging to
  other apps on the bridge are shown as short tokens, not in full.
- **The bridge is verified.** Hue Bridge UI talks to the bridge over HTTPS and checks the
  bridge's certificate against the Hue root certificates bundled in
  `hue_bridge_ui/bridge/ca/` (see NOTICE), with the bridge id as the certificate name, and
  refuses a bridge whose API version is not the one it expects (`HUE_BRIDGE_UI_API_PIN`).
  `hue-bridge-ui setup` reads the bridge id from the bridge's public `/api/0/config`
  without checking the certificate (nothing secret is sent), then pairs only over a
  connection checked against that id.
- **It changes only its own automations.** Apart from light state and the device
  settings a user changes on purpose, it modifies or deletes only rules, scenes,
  sensors, links and schedules carrying its own tag, and it never takes a bridge's
  last free slots.

Things outside this model: anyone with access to the machine, the Docker daemon,
the `hue-bridge-ui-data` volume or the bridge's network can control the lights without Hue Bridge UI.
The Hue local API itself has no per-app permissions: a key can do anything on its
bridge.
