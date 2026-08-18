"""Chart rendering prerequisites — the browser kaleido drives.

Chart routines (``routines/ta_chart.py``, ``routines/pool_report.py``) and any
report built with ``fig.write_image`` render PNGs through Plotly's kaleido
backend, which drives a real Chromium-family browser. kaleido never fetches one
on its own: it looks for a system browser, then for the copy
``kaleido_get_chrome`` unpacks into its cache. With neither, ``write_image``
fails deep inside a routine run — so ``make install`` fetches one when the box
has none, and ``hagent doctor`` reports the same check with the remedy.

This is a CLI/harness dependency, not a dashboard one: chart routines run
headlessly with no frontend involved.
"""

from __future__ import annotations

from typing import Optional

CHROME_REMEDY = "uv run kaleido_get_chrome"


def find_chrome() -> Optional[str]:
    """Path to the browser kaleido would use, or ``None`` if it would find none.

    Same resolution order kaleido itself uses at render time: its own download
    cache first, then a system Chrome/Chromium on PATH or in a typical location.
    """
    from choreographer.browsers.chromium import Chromium

    return Chromium.find_browser(skip_local=False)


def ensure_chrome() -> str:
    """Return the browser path, downloading Chrome for kaleido if there is none."""
    import kaleido

    return find_chrome() or str(kaleido.get_chrome_sync())


if __name__ == "__main__":
    existing = find_chrome()
    if existing:
        print(f"Chart rendering: using {existing}")
    else:
        print("Chart rendering: no browser found — downloading Chrome for kaleido")
        print(f"Chart rendering: using {ensure_chrome()}")
