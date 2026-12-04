"""rollback-drill rollback drill helper: run INSIDE the previous release's code tree (cwd = that tree), on the
current product's state directory. Opens the runtime's writers exactly as the previous image does at boot, reads
/health, and reports whether the main journal's projection head equals the journal head.

    cd <previous release tree> && python <this file> <state dir> <bridge id>

Prints one JSON line {serves, health_ok, bridges_reachable, head_equal, journal_seq, projection_seq, host_ops_present}.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def main() -> int:
    sys.path.insert(0, os.getcwd())  # the PREVIOUS release, never the current tree
    state, bid = Path(sys.argv[1]), sys.argv[2]
    import hue_bridge_ui
    from hue_bridge_ui.config import load
    from hue_bridge_ui.runtime import Runtime
    env = dict(os.environ, HUE_BRIDGE_UI_JOURNAL_DIR=str(state), HUE_BRIDGE_UI_DB=str(state / "prev-cache.db"), HUE_BRIDGE_UI_SSE="0")
    out: dict[str, object] = {"code": os.getcwd(), "imported_from": str(Path(hue_bridge_ui.__file__).parent),
                              "has_stream_pkg": (Path(hue_bridge_ui.__file__).parent / "stream").is_dir(), "host_ops_present": (state / bid / "host_ops.jsonl").exists()}
    rt = Runtime(load(env))
    try:
        rt.start_live(threads=False)
        rt.open_writers()  # the previous image's boot: roll forward + reconcile on the SAME journal + db
        w = rt.writers[bid]
        recs = list(w.journal.records())
        jseq = recs[-1].seq if recs else -1
        pseq = w.store.head[0] if hasattr(w.store, "head") else None
        h = rt.health()
        out.update(serves=Path(hue_bridge_ui.__file__).resolve().is_relative_to(Path.cwd().resolve()), health_ok=bool(h.get("ok")), bridges_reachable=all(
            b.get("reachable") for b in h["bridges"].values()), journal_seq=jseq, projection_seq=pseq,
            head_equal=pseq == jseq)
    except Exception as e:  # noqa: BLE001  the drill reports, the gate judges
        out.update(serves=False, error=f"{type(e).__name__}: {e}"[:300])
    finally:
        rt.close()
    print(json.dumps(out), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
