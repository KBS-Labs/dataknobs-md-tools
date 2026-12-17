"""Tests for python.html_to_pdf: finding a browser and printing HTML to PDF.

The lookup tests use real executable files in a temporary directory as
stand-ins for browsers: lookup only asks whether a path exists and is
executable, so a real file answers that question exactly as a browser would.

The rendering tests run a real Chromium-family browser. They skip on a machine
that has none, and fail in CI, where ubuntu-latest ships Google Chrome: a
missing browser there means the tests are proving nothing.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

from python.html_to_pdf import (
    BROWSER_ENV_VAR,
    BrowserNotFoundError,
    PdfRenderError,
    PrintOptions,
    build_command,
    find_browser,
    load_browser_args,
    render_pdf,
)


def make_executable(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def lookup(tmp_path: Path, **overrides):
    """find_browser with every source pointed at an empty place unless overridden."""
    kwargs = {
        "env": {},
        "puppeteer_config": tmp_path / "no-config.json",
        "puppeteer_cache": tmp_path / "no-cache",
        "search_path": str(tmp_path / "no-bin"),
        "app_paths": (),
    }
    kwargs.update(overrides)
    return find_browser(**kwargs)


class TestFindBrowser:
    def test_explicit_path_wins_over_every_other_source(self, tmp_path):
        explicit = make_executable(tmp_path / "mine" / "chrome")
        env_browser = make_executable(tmp_path / "env" / "chrome")
        result = lookup(
            tmp_path,
            explicit=str(explicit),
            env={BROWSER_ENV_VAR: str(env_browser)},
        )
        assert result == explicit

    def test_explicit_path_that_is_not_executable_is_an_error(self, tmp_path):
        not_exec = tmp_path / "chrome"
        not_exec.write_text("")
        installed = make_executable(tmp_path / "bin" / "chromium")
        with pytest.raises(BrowserNotFoundError, match="not an executable"):
            lookup(tmp_path, explicit=str(not_exec), search_path=str(installed.parent))

    def test_env_var_names_the_browser(self, tmp_path):
        browser = make_executable(tmp_path / "env" / "chrome")
        assert lookup(tmp_path, env={BROWSER_ENV_VAR: str(browser)}) == browser

    def test_env_var_that_is_missing_is_an_error_not_a_fallthrough(self, tmp_path):
        installed = make_executable(tmp_path / "bin" / "chromium")
        with pytest.raises(BrowserNotFoundError, match=BROWSER_ENV_VAR):
            lookup(
                tmp_path,
                env={BROWSER_ENV_VAR: str(tmp_path / "gone")},
                search_path=str(installed.parent),
            )

    def test_puppeteer_executable_path_env_is_used(self, tmp_path):
        browser = make_executable(tmp_path / "usr" / "bin" / "chromium")
        result = lookup(tmp_path, env={"PUPPETEER_EXECUTABLE_PATH": str(browser)})
        assert result == browser

    def test_puppeteer_config_executable_path_is_used(self, tmp_path):
        browser = make_executable(tmp_path / "cfg" / "chromium")
        config = tmp_path / "puppeteer-config.json"
        config.write_text(json.dumps({"executablePath": str(browser), "args": []}))
        assert lookup(tmp_path, puppeteer_config=config) == browser

    def test_puppeteer_config_path_absent_on_this_machine_is_skipped(self, tmp_path):
        config = tmp_path / "puppeteer-config.json"
        config.write_text(json.dumps({"executablePath": "/usr/bin/not-here"}))
        installed = make_executable(tmp_path / "bin" / "chromium")
        result = lookup(tmp_path, puppeteer_config=config, search_path=str(installed.parent))
        assert result == installed

    def test_installed_app_path_is_preferred_over_path_search(self, tmp_path):
        app = make_executable(tmp_path / "Applications" / "Google Chrome")
        on_path = make_executable(tmp_path / "bin" / "chromium")
        result = lookup(tmp_path, app_paths=(app,), search_path=str(on_path.parent))
        assert result == app

    def test_browser_on_path_is_found(self, tmp_path):
        on_path = make_executable(tmp_path / "bin" / "google-chrome")
        assert lookup(tmp_path, search_path=str(on_path.parent)) == on_path

    def test_puppeteer_cache_newest_version_is_chosen(self, tmp_path):
        cache = tmp_path / "puppeteer"
        shell = "chrome-headless-shell"
        for version in ("99.0.1.2", "131.0.6778.204", "153.0.8010.36"):
            make_executable(cache / shell / f"mac_arm-{version}" / f"{shell}-mac-arm64" / shell)
        result = lookup(tmp_path, puppeteer_cache=cache)
        assert "153.0.8010.36" in str(result)

    def test_nothing_found_names_every_place_looked(self, tmp_path):
        with pytest.raises(BrowserNotFoundError) as excinfo:
            lookup(tmp_path)
        message = str(excinfo.value)
        assert BROWSER_ENV_VAR in message
        assert "PUPPETEER_EXECUTABLE_PATH" in message
        assert "puppeteer" in message


class TestBrowserArgs:
    def test_args_come_from_the_puppeteer_config(self, tmp_path):
        config = tmp_path / "puppeteer-config.json"
        config.write_text(json.dumps({"args": ["--no-sandbox", "--disable-gpu"]}))
        assert load_browser_args(config) == ("--no-sandbox", "--disable-gpu")

    def test_missing_config_gives_no_args(self, tmp_path):
        assert load_browser_args(tmp_path / "absent.json") == ()

    def test_command_prints_the_file_to_the_output_with_its_own_profile(self, tmp_path):
        page = tmp_path / "page.html"
        out = tmp_path / "out.pdf"
        profile = tmp_path / "profile"
        cmd = build_command(
            Path("/bin/chrome"), page, out, profile, PrintOptions(wait_ms=500), ("--no-sandbox",)
        )
        assert cmd[0] == "/bin/chrome"
        assert "--no-sandbox" in cmd
        assert f"--print-to-pdf={out}" in cmd
        assert f"--user-data-dir={profile}" in cmd
        assert "--virtual-time-budget=500" in cmd
        assert cmd[-1] == page.as_uri()


def _available_browser() -> Path | None:
    try:
        return find_browser()
    except BrowserNotFoundError:
        return None


@pytest.fixture
def browser() -> Path:
    found = _available_browser()
    if found is None:
        if os.environ.get("CI"):
            pytest.fail("No Chromium-family browser found in CI; HTML-to-PDF is untested")
        pytest.skip("No Chromium-family browser on this machine")
    return found


# A page using the CSS WeasyPrint cannot render: light-dark() colours (which it
# draws as black) and a repeat(auto-fit, ...) grid. The claret box is the probe.
MODERN_CSS_PAGE = """<!doctype html>
<html lang="en"><meta charset="utf-8"><title>probe</title>
<style>
:root{color-scheme:light dark;--claret:light-dark(#8a2a3c,#ea8f9f);--bg:light-dark(#fff,#000)}
body{margin:0;background:var(--bg)}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(10em,1fr));gap:8px}
</style>
<h1>Probe heading</h1>
<svg width="400" height="200" viewBox="0 0 400 200">
  <rect x="0" y="0" width="400" height="200" style="fill:var(--claret)"/>
</svg>
<div class="grid"><div>one</div><div>two</div><div>three</div></div>
</html>
"""


class TestRenderPdf:
    def test_modern_css_page_renders_in_its_light_colours(self, browser, tmp_path):
        pdfium = pytest.importorskip("pypdfium2")
        page = tmp_path / "probe.html"
        page.write_text(MODERN_CSS_PAGE, encoding="utf-8")
        out = tmp_path / "probe.pdf"

        render_pdf(page, out, browser=browser, options=PrintOptions(wait_ms=2000))

        assert out.read_bytes().startswith(b"%PDF")
        doc = pdfium.PdfDocument(str(out))
        text = doc[0].get_textpage().get_text_range()
        assert "Probe heading" in text
        assert "three" in text

        image = doc[0].render(scale=1).to_pil().convert("RGB")
        # Sample the middle of the claret box. The heading sits above it, so
        # look below the first ~70pt of the page, at the box's horizontal middle.
        width, height = image.size
        samples = [image.getpixel((x, y)) for x in (60, 120, 180) for y in range(80, 220, 10)]
        claret = (0x8A, 0x2A, 0x3C)
        assert any(
            all(abs(c - t) <= 12 for c, t in zip(px, claret, strict=True)) for px in samples
        ), f"no claret pixel in the box; sampled {sorted(set(samples))[:6]} on {width}x{height}"

    def test_missing_input_is_an_error(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            render_pdf(tmp_path / "absent.html", tmp_path / "out.pdf", browser=Path("/bin/true"))

    def test_a_browser_that_fails_is_reported_with_its_exit_code(self, tmp_path):
        # A real executable that exits 3 and writes nothing: the same outcome
        # as a browser that crashes before printing.
        failing = tmp_path / "failing-browser"
        failing.write_text("#!/bin/sh\necho 'it broke' >&2\nexit 3\n")
        failing.chmod(0o755)
        page = tmp_path / "page.html"
        page.write_text("<p>hi</p>")
        with pytest.raises(PdfRenderError, match="exit code 3") as excinfo:
            render_pdf(page, tmp_path / "out.pdf", browser=failing)
        assert "it broke" in str(excinfo.value)


NATIVE_SCRIPT = Path(__file__).parent.parent / "native" / "dk-md2pdf"


def run_native(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(NATIVE_SCRIPT), *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )


class TestNativeScriptHtmlInput:
    """native/dk-md2pdf given an .html file, end to end."""

    def test_html_input_becomes_a_pdf_beside_it(self, browser, tmp_path):
        page = tmp_path / "page.html"
        page.write_text(MODERN_CSS_PAGE, encoding="utf-8")

        result = run_native("--browser", str(browser), "page.html", cwd=tmp_path)

        assert result.returncode == 0, result.stdout + result.stderr
        assert (tmp_path / "page.pdf").read_bytes().startswith(b"%PDF")

    def test_markdown_only_options_are_named_as_ignored(self, browser, tmp_path):
        page = tmp_path / "page.html"
        page.write_text(MODERN_CSS_PAGE, encoding="utf-8")

        result = run_native(
            "--browser",
            str(browser),
            "-t",
            "business",
            "--toc",
            "page.html",
            "out/p.pdf",
            cwd=tmp_path,
        )

        assert result.returncode == 0, result.stdout + result.stderr
        assert "Ignored for HTML input" in result.stdout
        assert "--theme" in result.stdout and "--toc" in result.stdout
        assert (tmp_path / "out" / "p.pdf").is_file()

    def test_html_to_html_is_refused(self, tmp_path):
        (tmp_path / "page.html").write_text("<p>hi</p>")
        result = run_native("page.html", "copy.html", cwd=tmp_path)
        assert result.returncode != 0
        assert "already HTML" in result.stderr
        assert not (tmp_path / "copy.html").exists()

    def test_existing_output_needs_overwrite(self, tmp_path):
        (tmp_path / "page.html").write_text("<p>hi</p>")
        (tmp_path / "page.pdf").write_text("earlier")
        result = run_native("page.html", cwd=tmp_path)
        assert result.returncode != 0
        assert "already exists" in result.stderr
        assert (tmp_path / "page.pdf").read_text() == "earlier"
