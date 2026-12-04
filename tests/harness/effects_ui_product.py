"""Scratch-container entrypoint for effects-ui. Only test seam: writes use the recording proxy."""
from __future__ import annotations

import os
import logging
from pathlib import Path

import uvicorn

from hue_bridge_ui.bridge.client import keyfile_from_env
from hue_bridge_ui.config import load
from hue_bridge_ui.runtime import Runtime, build_app
from hue_bridge_ui.stream.service import open_engine
from hue_bridge_ui.writer.allowlist import Allowlist
from hue_bridge_ui.writer.writer import BridgeWriter


def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    logging.getLogger("hue_bridge_ui.stream").setLevel(logging.INFO)
    settings = load()
    with Runtime(settings) as rt:
        rt.start_live()
        for spec in settings.bridges:
            bid = spec.bridge_id
            writer = BridgeWriter.open(spec.ip, bid, keyfile_from_env(bid, settings.env),
                journal=settings.journal_dir / bid / "journal.jsonl",
                db=settings.journal_dir / bid / "receipts.db", allowlist=Allowlist.from_env(settings.env),
                write_via=("127.0.0.1", int(os.environ["HUE_BRIDGE_UI_UI_PROXY_PORT"]), Path(os.environ["HUE_BRIDGE_UI_UI_PROXY_CA"])))
            rt.writers[bid] = writer
            pair = open_engine(writer, settings.journal_dir / bid, settings.journal_dir / bid / "receipts.db",
                               settings.env, alert=rt.alert)
            assert pair is not None
            rt.effects[bid] = pair
        app = build_app(rt)
        uvicorn.run(app, host="127.0.0.1", port=int(os.environ["HUE_BRIDGE_UI_UI_PORT"]),
                    log_level="warning", timeout_graceful_shutdown=2)


if __name__ == "__main__":
    main()
