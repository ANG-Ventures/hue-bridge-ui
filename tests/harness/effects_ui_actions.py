"""Live browser actions shared by the coordinator's effects-ui gate.

No fake engine: caller supplies a browser connected to a scratch product container.
The independent bridge/restore oracle belongs to the coordinator harness.
"""
import json
import re
from pathlib import Path
from typing import Any


def drive(page: Any, out: Path, observe_running: Any, observe_restored: Any) -> dict[str, Any]:
    out.mkdir(parents=True, exist_ok=True)
    shots = []

    def shot(name: str, width: int) -> None:
        overflow = page.overflow()
        assert overflow["sw"] <= overflow["iw"], overflow
        path = out / f"{name}-{width}.png"
        page.shot(path)
        shots.append(path.name)

    base = "https://ui.example"
    page.go(f"{base}/effects?tab=run&room=middle/82", width=1440)
    assert page.js('document.querySelector(\'#fxrun [name=light][value="8"]\').checked')
    page.js("""(() => {
        const original = window.fetch;
        window.__fxStartTrace = [];
        window.fetch = async (...args) => {
            if (args[0] !== '/api/write/effects/run') return original(...args);
            const trace = {stage: 'fetch', at: Date.now() / 1000};
            window.__fxStartTrace.push(trace);
            try {
                const response = await original(...args);
                trace.status = response.status; trace.headers_at = Date.now() / 1000;
                const parse = response.json.bind(response);
                response.json = async () => {
                    const value = await parse(); trace.json_at = Date.now() / 1000;
                    if (response.ok) {
                        window.__fxStartedOp = value.op?.op_id;
                        trace.op_id = window.__fxStartedOp;
                    }
                    return value;
                };
                return response;
            } catch (error) { trace.failed_at = Date.now() / 1000; throw error; }
        };
    })()""")
    page.js("document.querySelector('#fxrun button[type=submit]').click()")
    try:
        page.wait("/Running/.test(document.querySelector('#fxrun .wnote').textContent)")
    except TimeoutError:
        # Preserve the actual UI verdict without accepting a failed/degraded start as success.
        diagnostic = page.js("JSON.stringify({note: document.querySelector('#fxrun .wnote')?.textContent, "
                             "toast: document.querySelector('#toast .msg')?.textContent, "
                             "fetch: window.__fxStartTrace, path: location.pathname + location.search})")
        (out / "start-failure.json").write_text(diagnostic)
        page.shot(out / "start-failure.png")
        raise
    (out / "start-fetch.json").write_text(page.js("JSON.stringify(window.__fxStartTrace)"))
    op_id = page.js("window.__fxStartedOp")
    assert isinstance(op_id, str) and re.fullmatch(r"op_[A-Za-z0-9_]+", op_id), "start response missing op identity"
    row = f'.fxrow[data-op="{op_id}"]'
    observe_running()
    for width in (1440, 390):
        page.go(f"{base}/effects?tab=running", width=width)
        page.wait("document.querySelector('[data-f=fxn]').textContent === '1'")
        assert page.js(f"document.querySelector({json.dumps(row + ' .fxbadge')}).textContent") == "Runs on Hue Bridge UI"
        assert page.js(f"document.querySelector({json.dumps(row + ' [data-f=state]')}).textContent") == "running"
        shot("running", width)
    page.js(f"document.querySelector({json.dumps(row + ' [data-fx=stop]')}).click()")
    page.wait("!document.getElementById('toast').hidden && /Restored 1 light/.test(document.querySelector('#toast .msg').textContent)")
    observe_restored()
    page.go(f"{base}/effects?tab=running")
    page.wait("document.querySelector('[data-f=fxn]').textContent === '0'")
    for width in (1440, 390):
        page.go(f"{base}/effects?tab=bridge&room=middle/90", width=width)
        if width == 1440:
            page.js("""(() => { const pal = [...document.querySelectorAll('#fxseq .fxpal .pal')];
                ['Ember','Teal','Gold'].forEach(n => pal.find(b => b.dataset.n === n).click());
                document.querySelector('#fxseq [name=dwell]').value = '3';
                document.querySelector('#fxseq button[type=submit]').click(); })()""")
            page.wait("/Installed/.test(document.querySelector('#fxseq .wnote').textContent)")
            page.go(f"{base}/effects?tab=bridge&room=middle/90", width=width)
        page.wait("!!document.querySelector('.fxseqs .fxbadge')")
        assert page.js("document.querySelector('.fxseqs .fxbadge').textContent") == "Stored on bridge"
        shot("stored", width)
    page.js("document.querySelector('.fxseqs [data-fx=uninstall]').click()")
    page.wait("/Uninstalled/.test(document.querySelector('.fxseqs .wnote').textContent)")
    page.go(f"{base}/effects?tab=bridge&room=middle/90")
    assert page.js("!document.querySelector('.fxseqs')")
    assert not page.console, page.console
    return {"op_id": op_id, "shots": shots, "console": page.console}
