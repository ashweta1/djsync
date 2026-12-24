"""Make a Deezer playlist of your approved tracks by clicking through deezer.com.

Deezer no longer hands out API keys, so this does what you would do by hand, in
your installed Google Chrome: open each track (the Deezer link research found,
or a Deezer search), open its "..." menu, Add to playlist. The Chrome window uses
its own profile in ~/.djsync/chrome-profile, so you sign in to Deezer there once
and your everyday Chrome isn't touched. Tracks it can't add are reported, and the
rest still go in.
"""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import stores
from .matching import normalize_title


@dataclass
class Item:
    id: str
    artist: str
    title: str
    deezer_url: str = ""


@dataclass
class Job:
    """One run of 'Create Deezer playlist', shown on the board while it works."""
    running: bool = False
    playlist: str = ""
    total: int = 0
    added: list[str] = field(default_factory=list)    # track ids
    missed: list[str] = field(default_factory=list)   # track ids to add by hand
    message: str = ""

    def as_dict(self) -> dict:
        return {"running": self.running, "playlist": self.playlist, "total": self.total,
                "added": self.added, "missed": self.missed, "message": self.message}


class DeezerPlaylist:
    def __init__(self, profile_dir: Path):
        self.profile_dir = profile_dir
        self.job = Job()
        self._lock = threading.Lock()

    def start(self, items: list[Item], name: str, runner=None) -> bool:
        """Start in the background. False if a run is already going or nothing to add."""
        with self._lock:
            if self.job.running or not items:
                return False
            self.job = Job(running=True, playlist=name, total=len(items),
                           message="Opening Deezer in Chrome…")
        threading.Thread(target=self._run, args=(items, name, runner or _browser_run),
                         daemon=True).start()
        return True

    def _run(self, items, name, runner):
        try:
            runner(self.profile_dir, items, name, self.job)
            n = len(self.job.added)
            self.job.message = (f"Added {n} of {len(items)} to '{name}' on Deezer."
                                + (f" Add the other {len(self.job.missed)} by hand." if self.job.missed else ""))
        except Exception as e:
            self.job.message = f"Deezer playlist stopped: {e}"
        finally:
            self.job.running = False


# ---------------------------------------------------------------- browser
def _click_first(loc, timeout=1500) -> bool:
    if loc.count():
        try:
            loc.first.click(timeout=timeout)
            return True
        except Exception:
            return False
    return False


def _signed_in(page) -> bool:
    return page.get_by_role("link", name=re.compile(r"^(log ?in|sign ?in)$", re.I)).count() == 0


def _track_row(page, title):
    """On a search page: the first track row whose text has the song's title."""
    rows = page.locator('[role="row"], [data-testid*="track"], div[aria-rowindex]')
    try:
        rows.first.wait_for(timeout=10000)
    except Exception:
        return None
    want = normalize_title(title)
    first = None
    for row in rows.all()[:15]:
        try:
            text = row.inner_text(timeout=800)
        except Exception:
            continue
        if not text.strip():
            continue
        first = first or row
        if want and want in normalize_title(text):
            return row
    return first


def _open_add_menu(page, scope) -> bool:
    """Open '...' (or right-click) on scope, then 'Add to playlist'."""
    more = scope.get_by_role("button", name=re.compile(r"more|options|\.\.\.|…", re.I))
    try:
        scope.hover(timeout=2000)
    except Exception:
        pass
    if not _click_first(more):
        try:
            scope.click(button="right", timeout=2000)
        except Exception:
            return False
    page.wait_for_timeout(600)
    add = page.get_by_role("menuitem", name=re.compile(r"add to playlist|ajouter à une playlist", re.I))
    if not add.count():
        add = page.get_by_text(re.compile(r"^\s*add to playlist", re.I))
    if not _click_first(add):
        return False
    page.wait_for_timeout(700)
    return True


def _choose_playlist(page, name, create: bool) -> bool:
    if not create:
        opt = page.get_by_role("menuitem", name=re.compile(re.escape(name), re.I))
        if not opt.count():
            opt = page.get_by_text(name, exact=True)
        return _click_first(opt)
    new = page.get_by_role("menuitem", name=re.compile(r"(new|create).*playlist|nouvelle playlist", re.I))
    if not new.count():
        new = page.get_by_text(re.compile(r"(new|create)( a)? playlist", re.I))
    if not _click_first(new):
        return False
    page.wait_for_timeout(800)
    box = page.get_by_role("textbox").first
    box.fill(name)
    if not _click_first(page.get_by_role("button", name=re.compile(r"^(create|save|ok|done|créer)$", re.I))):
        box.press("Enter")
    page.wait_for_timeout(1200)
    return True


def _add_one(page, item: Item, name: str, create: bool) -> bool:
    # The Deezer link research found is the exact track; otherwise search for it.
    if item.deezer_url:
        page.goto(item.deezer_url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(2500)
        scope = page.locator("main")
        if _open_add_menu(page, scope.first if scope.count() else page.locator("body")):
            return _choose_playlist(page, name, create)
        page.keyboard.press("Escape")
    page.goto(stores.url("deezer", item.artist, item.title), wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(2500)
    row = _track_row(page, item.title)
    if row is None or not _open_add_menu(page, row):
        return False
    return _choose_playlist(page, name, create)


def _browser_run(profile_dir: Path, items: list[Item], name: str, job: Job) -> None:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise RuntimeError("Playwright isn't installed. Run the djsync installer again to update.")
    profile_dir.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        try:
            ctx = p.chromium.launch_persistent_context(
                str(profile_dir), channel="chrome", headless=False, viewport={"width": 1280, "height": 860})
        except Exception as e:
            raise RuntimeError(f"Couldn't open Google Chrome ({str(e).splitlines()[0][:80]}). "
                               "Is Chrome installed?")
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto("https://www.deezer.com/", wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(2500)
        _click_first(page.get_by_role("button", name=re.compile(r"^(accept|agree|accepter)", re.I)))
        if not _signed_in(page):
            job.message = "Sign in to Deezer in the Chrome window that opened. Waiting…"
            for _ in range(90):  # 3 minutes
                page.wait_for_timeout(2000)
                if _signed_in(page):
                    break
            else:
                raise RuntimeError("not signed in to Deezer. Click the button again after signing in")
        created = False
        for i, item in enumerate(items, 1):
            job.message = f"Adding {i} of {len(items)}: {item.artist} – {item.title}"
            try:
                ok = _add_one(page, item, name, create=not created)
            except Exception:
                ok = False
            try:
                page.keyboard.press("Escape")
            except Exception:
                pass
            if ok:
                created = True
                job.added.append(item.id)
            else:
                job.missed.append(item.id)
        page.goto("https://www.deezer.com/profile/me/playlists", wait_until="domcontentloaded", timeout=45000)
        while ctx.pages:  # leave it open for you to check; close Chrome when done
            time.sleep(1)
        ctx.close()
