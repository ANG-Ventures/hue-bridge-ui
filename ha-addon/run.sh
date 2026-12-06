#!/bin/sh
# Start of the Home Assistant add-on image (ha-addon/Dockerfile). The Supervisor mounts /data owned by root:
# hand it to the app user, then run the app as that user. Root is used for nothing else.
set -eu
uid=$(id -u hue-bridge-ui)
gid=$(id -g hue-bridge-ui)
chown -R "$uid:$gid" /data
chmod 0750 /data
export HUE_BRIDGE_UI_INGRESS=1 HUE_BRIDGE_UI_HOME=/data
# Bridges live in /data/settings.json. With none yet the app serves the Pair page; after a pairing it re-execs
# itself (same process, these dropped privileges), so nothing here loops.
exec setpriv --reuid="$uid" --regid="$gid" --clear-groups --inh-caps=-all python -m hue_bridge_ui serve
