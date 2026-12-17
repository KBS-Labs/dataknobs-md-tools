"""Print an HTML file to PDF with a headless Chromium-family browser.

The markdown pipeline renders pandoc's HTML with WeasyPrint, which suits that
HTML well. WeasyPrint is not a browser, though: it runs no JavaScript and does
not support parts of modern CSS that hand-written pages use, such as
``light-dark()`` colours (it draws them black) and ``repeat(auto-fit, ...)``
grids. An HTML file given as input is therefore printed by a real browser, so
the PDF matches what the page shows on screen.

The browser is found in this order, first match wins:

1. an explicit path (``--browser``);
2. the ``DK_MD_BROWSER`` environment variable;
3. the ``PUPPETEER_EXECUTABLE_PATH`` environment variable (set in the Docker image);
4. ``executablePath`` in the project's puppeteer config, when it exists here;
5. an installed browser: Chrome or Chromium in its usual install location;
6. a browser on ``PATH`` (google-chrome, chromium, ...);
7. the newest browser in puppeteer's download cache (mermaid-cli puts one there).

A path named in 1 or 2 that is not an executable is an error rather than a
reason to keep looking, so a typo never silently selects a different browser.
The browser's command-line flags come from the same puppeteer config that
Mermaid rendering uses.

A font size, when asked for, scales the whole page so that its body text prints
at that size and everything else (headings, tables, figures, spacing) keeps its
proportion to it. Setting only the body's ``font-size``, as the Markdown path
does, would not work here: hand-written pages fix most of their sizes in pixels,
so only the paragraphs would change. The page is printed from a temporary copy
carrying a ``<base>`` that points at the original folder, so relative images,
styles and links still resolve, and a short script that sets the page's zoom to
the requested size divided by the body's own.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin, urlsplit

logger = logging.getLogger(__name__)

BROWSER_ENV_VAR = "DK_MD_BROWSER"
PUPPETEER_ENV_VAR = "PUPPETEER_EXECUTABLE_PATH"

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PUPPETEER_CONFIG = PROJECT_ROOT / "src" / "config" / "puppeteer-config.json"

DEFAULT_APP_PATHS: tuple[Path, ...] = (
    Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
    Path("/Applications/Chromium.app/Contents/MacOS/Chromium"),
    Path.home() / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
)

PATH_NAMES: tuple[str, ...] = (
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
    "chrome",
)

# Executable names inside a puppeteer cache entry, most suitable first.
CACHE_EXECUTABLES: tuple[str, ...] = (
    "chrome-headless-shell",
    "Google Chrome for Testing",
    "chrome",
)


class BrowserNotFoundError(RuntimeError):
    """No usable Chromium-family browser was found."""


class PdfRenderError(RuntimeError):
    """The browser ran but did not produce a PDF."""


@dataclass(frozen=True)
class PrintOptions:
    """How the browser prints a page.

    Attributes:
        wait_ms: Virtual time the page gets to load before printing, in
            milliseconds. Covers web fonts and images fetched over the network.
        timeout_s: Wall-clock limit for the browser process, in seconds.
        font_size_px: Size the page's body text prints at, in CSS pixels; the
            rest of the page scales with it. ``None`` prints the page as it is.
    """

    wait_ms: int = 10_000
    timeout_s: float = 120.0
    font_size_px: float | None = None


# CSS pixels per unit, for the units a font size may be given in.
_PX_PER_UNIT = {"px": 1.0, "pt": 96.0 / 72.0}
_SIZE_PATTERN = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(px|pt)?\s*$", re.IGNORECASE)


def parse_font_size(value: str, *, default_unit: str) -> float:
    """Convert a font size such as ``14``, ``14px`` or ``11pt`` to CSS pixels.

    A bare number is read in ``default_unit``: pixels for ``--font-size`` and
    points for ``--font-size-print``, matching what each option means for
    Markdown input.

    Raises:
        ValueError: if the value is not a positive size in px or pt.
    """
    match = _SIZE_PATTERN.match(value)
    if not match:
        raise ValueError(f"Not a font size in px or pt: {value!r}")
    unit = (match.group(2) or default_unit).lower()
    pixels = float(match.group(1)) * _PX_PER_UNIT[unit]
    if pixels <= 0:
        raise ValueError(f"A font size must be greater than zero: {value!r}")
    return pixels


_BASE_TAG = re.compile(r"<base\b[^>]*>", re.IGNORECASE)
_BASE_HREF = re.compile(r"""(\bhref\s*=\s*)(["'])(.*?)\2""", re.IGNORECASE | re.DOTALL)
_OPENING_TAG = (
    re.compile(r"<head\b[^>]*>", re.IGNORECASE),
    re.compile(r"<html\b[^>]*>", re.IGNORECASE),
)

# Runs once the body exists: zoom = requested size / the body's computed size.
_ZOOM_SCRIPT = (
    "<script>(function(){{function z(){{var b=document.body;if(!b)return;"
    "var s=parseFloat(getComputedStyle(b).fontSize);"
    "if(s>0)document.documentElement.style.zoom=String({target}/s);}}"
    "if(document.readyState==='loading')"
    "document.addEventListener('DOMContentLoaded',z);else z();}})();</script>"
)


def prepare_scaled_page(input_html: Path, font_size_px: float, work_dir: Path) -> Path:
    """Write a copy of ``input_html`` into ``work_dir`` that prints at a font size.

    The copy resolves relative URLs as the original does: it gains a ``<base>``
    pointing at the original's folder, or, when the page has its own ``<base>``
    with a relative address, that address is made absolute against the
    original's folder. An absolute ``<base>`` is left as it is.

    Returns:
        The path of the copy.
    """
    html = input_html.read_text(encoding="utf-8", errors="surrogateescape")
    folder_uri = input_html.parent.as_uri() + "/"

    existing = _BASE_TAG.search(html)
    if existing:
        tag = existing.group(0)
        href = _BASE_HREF.search(tag)
        if href and not urlsplit(href.group(3)).scheme:
            absolute = urljoin(folder_uri, href.group(3))
            new_tag = tag[: href.start(3)] + absolute + tag[href.end(3) :]
            html = html[: existing.start()] + new_tag + html[existing.end() :]
        injected = ""
    else:
        injected = f'<base href="{folder_uri}">'
    injected += _ZOOM_SCRIPT.format(target=f"{font_size_px:g}")

    for pattern in _OPENING_TAG:
        opening = pattern.search(html)
        if opening:
            html = html[: opening.end()] + injected + html[opening.end() :]
            break
    else:
        html = injected + html

    work_dir.mkdir(parents=True, exist_ok=True)
    copy = work_dir / input_html.name
    copy.write_text(html, encoding="utf-8", errors="surrogateescape")
    return copy


def _is_executable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def _read_config(config_path: Path) -> dict[str, object]:
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Could not read puppeteer config %s: %s", config_path, exc)
        return {}
    return data if isinstance(data, dict) else {}


def load_browser_args(config_path: Path = DEFAULT_PUPPETEER_CONFIG) -> tuple[str, ...]:
    """Return the browser flags listed under ``args`` in a puppeteer config."""
    args = _read_config(config_path).get("args", [])
    if not isinstance(args, list):
        return ()
    return tuple(str(arg) for arg in args)


def _version_key(name: str) -> tuple[int, ...]:
    """Sort key for a cache entry such as ``mac_arm-153.0.8010.36``."""
    match = re.search(r"(\d+(?:\.\d+)*)$", name)
    if not match:
        return ()
    return tuple(int(part) for part in match.group(1).split("."))


def _newest_in_cache(cache_dir: Path) -> Path | None:
    if not cache_dir.is_dir():
        return None
    for exe_name in CACHE_EXECUTABLES:
        candidates: list[tuple[tuple[int, ...], Path]] = []
        for product_dir in cache_dir.iterdir():
            if not product_dir.is_dir():
                continue
            for version_dir in product_dir.iterdir():
                if not version_dir.is_dir():
                    continue
                for found in version_dir.rglob(exe_name):
                    if _is_executable(found):
                        candidates.append((_version_key(version_dir.name), found))
        if candidates:
            return max(candidates, key=lambda item: item[0])[1]
    return None


def _default_cache_dir(env: Mapping[str, str]) -> Path:
    configured = env.get("PUPPETEER_CACHE_DIR")
    return Path(configured) if configured else Path.home() / ".cache" / "puppeteer"


def find_browser(
    explicit: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
    puppeteer_config: Path = DEFAULT_PUPPETEER_CONFIG,
    puppeteer_cache: Path | None = None,
    search_path: str | None = None,
    app_paths: Sequence[Path] = DEFAULT_APP_PATHS,
) -> Path:
    """Find a Chromium-family browser, in the order the module docstring gives.

    Raises:
        BrowserNotFoundError: if a named browser is not executable, or no
            browser is found anywhere.
    """
    env = os.environ if env is None else env

    for source, value in (("--browser", explicit), (BROWSER_ENV_VAR, env.get(BROWSER_ENV_VAR))):
        if value:
            path = Path(value).expanduser()
            if not _is_executable(path):
                raise BrowserNotFoundError(f"{source} names {path}, which is not an executable")
            return path

    from_env = env.get(PUPPETEER_ENV_VAR)
    if from_env and _is_executable(Path(from_env)):
        return Path(from_env)

    from_config = _read_config(puppeteer_config).get("executablePath")
    if isinstance(from_config, str) and _is_executable(Path(from_config)):
        return Path(from_config)

    for app in app_paths:
        if _is_executable(app):
            return app

    for name in PATH_NAMES:
        found = shutil.which(name, path=search_path)
        if found:
            return Path(found)

    cache_dir = puppeteer_cache if puppeteer_cache is not None else _default_cache_dir(env)
    cached = _newest_in_cache(cache_dir)
    if cached is not None:
        return cached

    raise BrowserNotFoundError(
        "No Chromium-family browser found. Looked at: "
        f"{BROWSER_ENV_VAR}, {PUPPETEER_ENV_VAR}, executablePath in {puppeteer_config}, "
        f"{', '.join(str(p) for p in app_paths) or 'no install locations'}, "
        f"{', '.join(PATH_NAMES)} on PATH, and the puppeteer cache at {cache_dir}. "
        f"Install Google Chrome, or set {BROWSER_ENV_VAR} to a Chrome or Chromium executable."
    )


def build_command(
    browser: Path,
    input_html: Path,
    output_pdf: Path,
    profile_dir: Path,
    options: PrintOptions,
    browser_args: Sequence[str],
) -> list[str]:
    """The browser command that prints ``input_html`` to ``output_pdf``.

    A throwaway profile directory keeps the run apart from any browser the
    user already has open, which would otherwise take over the request.
    """
    return [
        str(browser),
        "--headless=new",
        *browser_args,
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--no-pdf-header-footer",
        "--run-all-compositor-stages-before-draw",
        f"--virtual-time-budget={options.wait_ms}",
        f"--print-to-pdf={output_pdf}",
        input_html.as_uri(),
    ]


def render_pdf(
    input_html: Path,
    output_pdf: Path,
    *,
    browser: Path | None = None,
    options: PrintOptions | None = None,
    puppeteer_config: Path = DEFAULT_PUPPETEER_CONFIG,
) -> Path:
    """Print ``input_html`` to ``output_pdf`` and return the output path.

    Raises:
        FileNotFoundError: if the input does not exist.
        BrowserNotFoundError: if no browser is given and none is found.
        PdfRenderError: if the browser fails or writes no PDF.
    """
    options = options or PrintOptions()
    input_html = input_html.resolve()
    if not input_html.is_file():
        raise FileNotFoundError(f"Input file not found: {input_html}")
    output_pdf = output_pdf.resolve()
    output_pdf.parent.mkdir(parents=True, exist_ok=True)

    browser = browser or find_browser(puppeteer_config=puppeteer_config)
    browser_args = load_browser_args(puppeteer_config)

    with tempfile.TemporaryDirectory(prefix="dk-html2pdf-") as profile:
        # Print to a temporary name so a failed run never leaves a partial
        # file, or a stale earlier PDF, looking like a result.
        staged = Path(profile) / "out.pdf"
        page = input_html
        if options.font_size_px is not None:
            page = prepare_scaled_page(input_html, options.font_size_px, Path(profile) / "page")
            logger.info("Scaling the page so its body text prints at %gpx", options.font_size_px)
        cmd = build_command(browser, page, staged, Path(profile), options, browser_args)
        logger.info("Printing %s with %s", input_html.name, browser)
        logger.debug("Browser command: %s", cmd)
        started = time.monotonic()
        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=options.timeout_s, check=False
            )
        except subprocess.TimeoutExpired as exc:
            raise PdfRenderError(
                f"{browser.name} did not finish within {options.timeout_s:.0f}s"
            ) from exc
        elapsed = time.monotonic() - started

        if result.returncode != 0 or not staged.is_file() or staged.stat().st_size == 0:
            detail = (result.stderr or result.stdout).strip()[-2000:]
            raise PdfRenderError(
                f"{browser.name} did not produce a PDF (exit code {result.returncode})"
                + (f":\n{detail}" if detail else "")
            )
        shutil.move(str(staged), output_pdf)

    logger.info("Wrote %s (%d bytes) in %.1fs", output_pdf, output_pdf.stat().st_size, elapsed)
    return output_pdf


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m python.html_to_pdf",
        description="Print an HTML file to PDF with a headless Chromium-family browser.",
    )
    parser.add_argument("input", type=Path, help="HTML file to print")
    parser.add_argument("output", type=Path, help="PDF file to write")
    parser.add_argument(
        "--browser",
        help=f"Browser executable (default: found automatically; also {BROWSER_ENV_VAR})",
    )
    parser.add_argument(
        "--wait-ms",
        type=int,
        default=PrintOptions.wait_ms,
        help="Time the page gets to load fonts and images before printing (default: %(default)s)",
    )
    parser.add_argument(
        "--puppeteer-config",
        type=Path,
        default=DEFAULT_PUPPETEER_CONFIG,
        help="Puppeteer config to read browser flags and executablePath from",
    )
    parser.add_argument(
        "--font-size",
        help="Size the body text prints at, in px (e.g. 14 or 14px); the page scales with it",
    )
    parser.add_argument(
        "--font-size-print",
        help="The same, in pt by default (e.g. 11 or 11pt); takes precedence over --font-size",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Log progress")
    args = parser.parse_args(argv)

    # The PDF is print output, so a print size wins, as @media print does for Markdown.
    try:
        font_size_px = (
            parse_font_size(args.font_size_print, default_unit="pt")
            if args.font_size_print
            else parse_font_size(args.font_size, default_unit="px")
            if args.font_size
            else None
        )
    except ValueError as exc:
        parser.error(str(exc))

    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(levelname)s: %(message)s",
        stream=sys.stderr,
    )

    try:
        browser = find_browser(args.browser, puppeteer_config=args.puppeteer_config)
        render_pdf(
            args.input,
            args.output,
            browser=browser,
            options=PrintOptions(wait_ms=args.wait_ms, font_size_px=font_size_px),
            puppeteer_config=args.puppeteer_config,
        )
    except (FileNotFoundError, BrowserNotFoundError, PdfRenderError) as exc:
        logger.error("%s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
