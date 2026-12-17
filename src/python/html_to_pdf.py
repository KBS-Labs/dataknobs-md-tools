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
    """

    wait_ms: int = 10_000
    timeout_s: float = 120.0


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
        cmd = build_command(browser, input_html, staged, Path(profile), options, browser_args)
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
    parser.add_argument("-v", "--verbose", action="store_true", help="Log progress")
    args = parser.parse_args(argv)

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
            options=PrintOptions(wait_ms=args.wait_ms),
            puppeteer_config=args.puppeteer_config,
        )
    except (FileNotFoundError, BrowserNotFoundError, PdfRenderError) as exc:
        logger.error("%s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
