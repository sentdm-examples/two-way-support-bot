from __future__ import annotations

import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path
from typing import cast

import pytest
from fastapi import FastAPI

from support_bot.main import STATIC_DIR

from .apphelp import client_for
from .conftest import Env

PAGES = {"index.html": "app.js", "login.html": "login.js"}
IMPORT = re.compile(r"""(?:^|\n)\s*import\s[^;]*?from\s+['"]([^'"]+)['"]""")
ID_LOOKUP = re.compile(r"""\$\(\s*['"]#([A-Za-z0-9_-]+)['"]""")
API_PATH = re.compile(r"""['"`](/api/[^'"`\s]*)['"`]""")


class Page(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tags: list[tuple[str, dict[str, str | None]]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, dict(attrs)))


def parse(name: str) -> Page:
    page = Page()
    page.feed((STATIC_DIR / name).read_text())
    return page


def all_text_files() -> list[Path]:
    return [path for path in STATIC_DIR.rglob("*") if path.suffix in {".html", ".css", ".js"}]


def resolve(reference: str) -> Path:
    assert reference.startswith("/static/"), reference
    return STATIC_DIR / reference.removeprefix("/static/")


def modules_from(entry: str) -> list[Path]:
    """The entry script and every module it imports, found by following the import lines."""
    seen: list[Path] = []
    queue = [STATIC_DIR / "js" / entry]
    while queue:
        path = queue.pop()
        if path in seen:
            continue
        seen.append(path)
        for target in IMPORT.findall(path.read_text()):
            assert target.startswith("./"), f"{path.name} imports {target}"
            queue.append((path.parent / target).resolve())
    return seen


@pytest.mark.parametrize("name", PAGES)
def test_every_script_stylesheet_and_link_in_a_page_exists(name: str) -> None:
    references = []
    for tag, attrs in parse(name).tags:
        for key in ("src", "href"):
            value = attrs.get(key)
            if value and tag in {"script", "link"} and not value.startswith("data:"):
                references.append(value)
    assert references, "the page loads nothing"
    for reference in references:
        assert resolve(reference).is_file(), f"{name} points at {reference}, which does not exist"


@pytest.mark.parametrize("name", PAGES)
def test_a_page_has_no_inline_script_no_inline_style_and_no_event_attribute(name: str) -> None:
    html = (STATIC_DIR / name).read_text()
    for tag, attrs in parse(name).tags:
        if tag == "script":
            assert attrs.get("src"), f"{name} has an inline script"
            assert attrs.get("type") == "module"
        assert "style" not in attrs, f"{name} has an inline style on <{tag}>"
        assert not [key for key in attrs if key.startswith("on")], f"{name} has an event attribute on <{tag}>"
        assert not (attrs.get("href") or "").lower().startswith("javascript:")
    assert "<style" not in html


def test_nothing_loads_from_another_site() -> None:
    for path in all_text_files():
        text = path.read_text()
        assert not re.search(r"https?://", text), f"{path.relative_to(STATIC_DIR)} names another address"
        assert "//cdn" not in text
        assert "@import" not in text


def test_no_script_builds_markup_from_strings_or_evaluates_text() -> None:
    for path in (STATIC_DIR / "js").glob("*.js"):
        text = path.read_text()
        for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"):
            assert banned not in text, f"{path.name} uses {banned}"


@pytest.mark.parametrize(("name", "entry"), PAGES.items())
def test_every_module_a_page_loads_exists_and_every_id_it_looks_up_is_in_the_page(name: str, entry: str) -> None:
    ids = {attrs["id"] for _, attrs in parse(name).tags if attrs.get("id")}
    for module in modules_from(entry):
        assert module.is_file()
        for wanted in ID_LOOKUP.findall(module.read_text()):
            assert wanted in ids, f"{module.name} looks for #{wanted}, which {name} does not have"


def test_every_module_in_the_folder_is_used_by_some_page() -> None:
    used = {path.name for entry in PAGES.values() for path in modules_from(entry)}
    assert {path.name for path in (STATIC_DIR / "js").glob("*.js")} == used


def test_every_api_path_the_console_calls_is_a_route_of_the_app(env: Env) -> None:
    app = client_for(env).app
    paths = cast(FastAPI, app).openapi()["paths"]
    patterns = [re.compile("^" + re.sub(r"\{[^}]+\}", "[^/]+", route) + "$") for route in paths]
    called = set()
    for path in (STATIC_DIR / "js").glob("*.js"):
        text = path.read_text()
        for found in API_PATH.findall(text):
            called.add(re.sub(r"\$\{[^}]*\}", "x", found.split("?")[0]))
        # The thread page runs its buttons through one helper that appends the action to the thread path.
        called.update(f"/api/threads/x/{action}" for action in re.findall(r"change\('(\w+)'", text))
    called.discard("/api/threads/x/x")
    assert len(called) >= 10
    for route in sorted(called):
        assert any(pattern.match(route) for pattern in patterns), f"the console calls {route}, which is not a route"


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_every_script_parses_as_a_module() -> None:
    for path in (STATIC_DIR / "js").glob("*.js"):
        result = subprocess.run(
            [shutil.which("node") or "node", "--input-type=module", "--check"],
            input=path.read_text(),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert result.returncode == 0, f"{path.name}: {result.stderr}"


# ---- what a browser can rely on -------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", PAGES)
def test_pages_are_accessible_documents(name: str) -> None:
    page = parse(name)
    tags = page.tags
    html = next(attrs for tag, attrs in tags if tag == "html")
    assert html.get("lang") == "en"
    assert any(tag == "meta" and attrs.get("name") == "viewport" for tag, attrs in tags)
    assert any(tag == "main" for tag, _ in tags)
    ids = {attrs["id"] for _, attrs in tags if attrs.get("id")}
    skip = next(attrs for tag, attrs in tags if tag == "a" and "skip-link" in (attrs.get("class") or ""))
    assert (skip["href"] or "").removeprefix("#") in ids
    labelled = {attrs.get("for") for tag, attrs in tags if tag == "label"}
    for tag, attrs in tags:
        if tag in {"input", "textarea", "select"} and attrs.get("type") not in {"hidden", "submit"}:
            assert attrs.get("id") in labelled or attrs.get("aria-label"), f"a <{tag}> in {name} has no label"
        if tag == "dialog":
            assert attrs.get("aria-labelledby") in ids
    assert any(attrs.get("aria-live") for _, attrs in tags), "no live region for messages"


def test_the_stylesheet_has_focus_states_and_honors_reduced_motion() -> None:
    css = (STATIC_DIR / "css" / "app.css").read_text()
    assert ":focus-visible" in css
    assert "prefers-reduced-motion: reduce" in css
    assert "[hidden]" in css


def test_the_console_uses_the_fictional_brand_with_a_text_logo() -> None:
    html = (STATIC_DIR / "index.html").read_text()
    assert "Harbor Coffee Roasters" in html
    assert 'class="logo"' in html
    assert not list(STATIC_DIR.rglob("*.png"))
    assert not list(STATIC_DIR.rglob("*.svg"))


def test_the_stylesheet_files_the_font_and_its_license_ship_together() -> None:
    assert (STATIC_DIR / "fonts" / "inter-latin-wght-normal.woff2").stat().st_size > 10_000
    assert "SIL Open Font License" in (STATIC_DIR / "fonts" / "Inter-LICENSE.txt").read_text()
    css = (STATIC_DIR / "css" / "app.css").read_text()
    assert "../fonts/inter-latin-wght-normal.woff2" in css


def test_the_package_data_glob_covers_the_static_folder() -> None:
    pyproject = (STATIC_DIR.parents[1] / "pyproject.toml").read_text()
    assert 'support_bot = ["static/**/*"' in pyproject
    assert any(STATIC_DIR.rglob("*.woff2"))


# ---- served -------------------------------------------------------------------------------------------------------


def test_the_pages_and_assets_are_served_with_the_right_types(env: Env) -> None:
    client = client_for(env)
    page = client.get("/")
    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/html")
    assert "Support console" in page.text
    assert client.get("/login").status_code == 200
    script = client.get("/static/js/app.js")
    assert script.status_code == 200
    assert "javascript" in script.headers["content-type"]
    assert client.get("/static/css/app.css").headers["content-type"].startswith("text/css")
    assert client.get("/static/fonts/inter-latin-wght-normal.woff2").status_code == 200


def test_a_page_never_shows_threads_without_the_api_and_the_api_needs_a_login(env: Env) -> None:
    env.inbound("hours")
    client = client_for(env)
    assert "+1415" not in client.get("/").text
    assert client.get("/api/threads").status_code == 401


@pytest.mark.parametrize(
    "path",
    [
        "/static/../pyproject.toml",
        "/static/%2e%2e/pyproject.toml",
        "/static/..%2fpyproject.toml",
        "/static/js/",
        "/static/nope.js",
    ],
)
def test_static_files_cannot_be_escaped(env: Env, path: str) -> None:
    response = client_for(env).get(path)
    assert response.status_code in {400, 404}
    assert "two-way-support-bot" not in response.text
