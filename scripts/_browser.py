"""Shared Chromium startup for the browser smoke scripts.

Five smoke scripts drive a real browser. They each used to import Playwright at
module scope and call ``p.chromium.launch()`` with no executable path, which
fails two ways that are needlessly hard to read:

* Playwright is not installed at all, and the script dies on a bare
  ``ModuleNotFoundError`` traceback that says nothing about what to install.
  The dependency was declared in no manifest, so this was the default state of
  a fresh checkout.
* Playwright is installed but manages no browser build, which is normal in CI
  images and containers that ship Chromium already. The error then names an
  internal path like ``chromium_headless_shell-1260`` and leaves the reader to
  work out that a perfectly good browser sits elsewhere on disk.

Both now produce one actionable line instead. Set ``CHROMIUM_PATH`` to use a
browser that is already on the machine; otherwise Playwright's own managed
build is used, which is what a developer gets from ``playwright install``.
"""

from __future__ import annotations

import os
import sys

INSTALL_HINT = (
    "Playwright is not installed. The browser smoke scripts need it:\n"
    '    pip install -e ".[browser]"\n'
    "    playwright install chromium\n"
    "If this machine already has a Chromium build, point at it instead:\n"
    "    export CHROMIUM_PATH=/path/to/chromium"
)


def require_playwright():
    """Return ``sync_playwright``, or exit 2 with instructions.

    Imported lazily so that ``--help`` and argument errors still work on a
    machine without Playwright.
    """
    try:
        from playwright.sync_api import sync_playwright
    except ModuleNotFoundError:
        print(INSTALL_HINT, file=sys.stderr)
        raise SystemExit(2) from None
    return sync_playwright


def launch_chromium(playwright, *, args: list[str] | None = None, **kwargs):
    """Launch headless Chromium, preferring a browser the machine already has.

    ``CHROMIUM_PATH`` wins when set. Otherwise Playwright's managed build is
    tried, and a failure is re-raised with the env var named, because the
    underlying message does not mention it.
    """
    launch_args = ["--no-sandbox"] if args is None else args
    explicit = os.environ.get("CHROMIUM_PATH")
    if explicit:
        if not os.path.exists(explicit):
            print(
                f"CHROMIUM_PATH is set to {explicit}, which does not exist.",
                file=sys.stderr,
            )
            raise SystemExit(2)
        return playwright.chromium.launch(
            headless=True, args=launch_args, executable_path=explicit, **kwargs
        )

    try:
        return playwright.chromium.launch(headless=True, args=launch_args, **kwargs)
    except Exception as exc:  # noqa: BLE001 - re-raised below with guidance
        raise RuntimeError(
            f"Could not start Playwright's managed Chromium: {exc}\n"
            "Run 'playwright install chromium', or set CHROMIUM_PATH to a "
            "Chromium already on this machine."
        ) from exc
