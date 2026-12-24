"""Make a Deezer playlist of your approved tracks by clicking through deezer.com.

Deezer no longer hands out API keys, so this does what you would do by hand, in
your installed Google Chrome: open each track (the Deezer link research found,
or a Deezer search), open its "..." menu, Add to playlist. The Chrome window uses
its own profile in ~/.djsync/chrome-profile, so you sign in to Deezer there once
and your everyday Chrome isn't touched. Tracks it can't add are reported, and the
rest still go in.
"""

from __future__ import annotations

import json
import re
import threading
import time
from datetime import datetime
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
    playlist_url: str = ""   # the Deezer playlist, once djsync has found it
    where: list[str] = field(default_factory=list)    # "Artist – Title: what Deezer said"
    finished_at: str = ""
    stop: bool = False

    def as_dict(self) -> dict:
        return {"running": self.running, "playlist": self.playlist, "total": self.total,
                "added": self.added, "missed": self.missed, "message": self.message,
                "playlist_url": self.playlist_url, "where": self.where,
                "finished_at": self.finished_at}


class DeezerPlaylist:
    def __init__(self, profile_dir: Path, record_path: Path | None = None):
        self.profile_dir = profile_dir
        self.record_path = record_path   # the last run, so its link survives a restart
        self.job = Job()
        self._lock = threading.Lock()
        if record_path and record_path.exists():
            try:
                raw = json.loads(record_path.read_text())
                known = set(Job.__dataclass_fields__) - {"running", "stop"}
                self.job = Job(**{k: v for k, v in raw.items() if k in known})
            except (ValueError, TypeError):
                pass

    def _save(self) -> None:
        if self.record_path:
            self.record_path.parent.mkdir(parents=True, exist_ok=True)
            d = self.job.as_dict()
            d.pop("running")
            self.record_path.write_text(json.dumps(d, indent=2))

    def reset(self) -> None:
        """Forget the last run (Deezer itself isn't touched). Stops a run that's going."""
        with self._lock:
            if self.job.running:
                self.job.stop = True
                self.job.message = "Stopping after the current track…"
                return
            self.job = Job()
            if self.record_path and self.record_path.exists():
                self.record_path.unlink()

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
            self.job.message = (("Stopped. " if self.job.stop else "")
                                + f"Added {n} of {len(items)} to '{name}' on Deezer."
                                + (f" Add the other {len(self.job.missed)} by hand." if self.job.missed else ""))
        except Exception as e:
            self.job.message = f"Deezer playlist stopped: {e}"
        finally:
            self.job.running = False
            self.job.finished_at = datetime.now().isoformat(timespec="minutes")
            self._save()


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
    """Signed in to Deezer: its session cookie is set, and no Log in button shows."""
    try:
        if not any(c["name"] == "arl" for c in page.context.cookies("https://www.deezer.com")):
            return False
    except Exception:
        pass
    login = re.compile(r"^\s*(log ?in|sign ?in|se connecter)\s*$", re.I)
    return not (page.get_by_role("link", name=login).count() or page.get_by_role("button", name=login).count())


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
    dialog = page.get_by_role("dialog")
    box = dialog.get_by_role("textbox") if dialog.count() else page.locator("[role=dialog] input, form input")
    if not box.count():
        return False   # no name box: don't guess, or the track ends up in some other playlist
    box = box.first
    box.fill(name)
    if not _click_first(page.get_by_role("button", name=re.compile(r"^(create|save|ok|done|créer)$", re.I))):
        box.press("Enter")
    page.wait_for_timeout(1200)
    return True


def _toast(page) -> str:
    """The confirmation Deezer shows after adding, e.g. 'Added to <playlist>'."""
    loc = page.locator('[role="alert"], [role="status"], [class*="toast" i], [class*="snackbar" i]')
    for _ in range(6):
        for el in loc.all()[:5]:
            try:
                text = " ".join(el.inner_text(timeout=300).split())
            except Exception:
                continue
            if text:
                return text[:120]
        page.wait_for_timeout(300)
    return ""


def _find_playlist_url(page, name) -> str:
    """Your Deezer playlists page: the link of the playlist with this name."""
    try:
        page.goto("https://www.deezer.com/profile/me/playlists", wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(3000)
        link = page.locator(f'a[href*="/playlist/"]:has-text("{name}")')
        if not link.count():
            link = page.get_by_role("link", name=re.compile(re.escape(name), re.I))
        href = link.first.get_attribute("href", timeout=3000) if link.count() else ""
    except Exception:
        return ""
    if href and href.startswith("/"):
        href = "https://www.deezer.com" + href
    return href if href and "/playlist/" in href else ""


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
            # This window has its own Chrome profile, so the first time it isn't signed in.
            # Sign in once here; it stays signed in for next time.
            page.goto("https://www.deezer.com/login", wait_until="domcontentloaded", timeout=45000)
            job.message = ("Sign in to Deezer in the Chrome window that opened (only needed the first "
                           "time; it remembers you). Use your email and password: Google sign-in "
                           "may be refused in this window. Waiting…")
            for _ in range(150):  # 5 minutes
                page.wait_for_timeout(2000)
                if _signed_in(page):
                    break
            else:
                raise RuntimeError("not signed in to Deezer. Click the button again after signing in")
            page.goto("https://www.deezer.com/", wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(2000)
        created = False
        for i, item in enumerate(items, 1):
            if job.stop:
                break
            job.message = f"Adding {i} of {len(items)}: {item.artist} – {item.title}"
            try:
                ok = _add_one(page, item, name, create=not created)
            except Exception:
                ok = False
            said = _toast(page) if ok else ""
            job.where.append(f"{item.artist} – {item.title}: "
                             + (said or ("added" if ok else "not added")))
            try:
                page.keyboard.press("Escape")
            except Exception:
                pass
            if ok:
                created = True
                job.added.append(item.id)
            else:
                job.missed.append(item.id)
        job.message = "Finding the playlist on Deezer…"
        job.playlist_url = _find_playlist_url(page, name) if created else ""
        if job.playlist_url:
            page.goto(job.playlist_url, wait_until="domcontentloaded", timeout=45000)
        while ctx.pages:  # leave it open for you to check; close Chrome when done
            time.sleep(1)
        ctx.close()
