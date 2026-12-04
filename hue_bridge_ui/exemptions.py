"""The enumerated exemption list: the only files outside `hue_bridge_ui/writer/`
that may send a mutating HTTP request to a bridge. `tests/test_exemptions.py` scans every
bridge-reaching tree and asserts the set of files that do equals this list's present members.
"""

from __future__ import annotations

MUTATOR_EXEMPTIONS: frozenset[str] = frozenset({
    "scripts/mint_identity.py",         # identity mint: cloud link-button PUT + local POST /api
    "hue_bridge_ui/setup.py",                  # first run: local POST /api while the user presses the link button
    "tests/harness/liveness.py",        # PUT lights/<test light>/state only, restored in finally
    "tests/harness/recording_proxy.py",  # forwards BridgeWriter's requests; originates none
    "tests/harness/canary.py",          # hue_bridge_ui#canary key, only resources it created itself
    "hue_bridge_ui/engine/cli.py",             # init / linkbutton / unsuppress; host-side, the engine's own
                                        # state dir only (request files), no network, no Hue access
})
