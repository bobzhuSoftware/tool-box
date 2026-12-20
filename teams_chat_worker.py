"""
Teams Chat History Export Worker — run as a subprocess from server.py.

Approach A: drive the *web* version of Teams (teams.microsoft.com) using the
user's already-signed-in Edge profile (reused from teams_transcript_worker), then
scrape the chat DOM. This gets the *complete* history (Teams loads older messages
from the server as you scroll up), unlike the local LevelDB cache which is partial.

Usage:
    python teams_chat_worker.py list
    python teams_chat_worker.py export <chat_id> <chat_name> <output_path> <start_date> <end_date> <format>

    start_date / end_date are "YYYY-MM-DD" or "" (no filter).
    format is "html" or "txt".

Progress is written to stdout as:
    STATUS:<message>
    DONE:<json_data>
    ERROR:<message>
"""
import asyncio
import html as html_mod
import io
import json
import os
import re
import sys
from datetime import datetime

# Force UTF-8 stdout so the server can decode our STATUS/DONE/ERROR lines correctly
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace", line_buffering=True)

# Reuse the authenticated-Edge-profile machinery (works on any machine with Edge).
# Modern Edge holds its live cookie DB under an exclusive lock, so the old
# "copy the running profile" trick no longer works. We share the dedicated,
# persistent Edge automation profile with teams_transcript_worker — the user
# signs in once and the session is reused across both features.
from browser_utils import ensure_automation_profile, automation_profile_signed_in  # noqa: E402

TEAMS_URL = "https://teams.microsoft.com/v2/"

# ---------------------------------------------------------------------------
# Selector configuration
# ---------------------------------------------------------------------------
# All CSS selectors are stored in teams_chat_selectors.json (same directory).
# When Microsoft changes the Teams web UI and a selector breaks, update ONLY
# the JSON file — no Python code changes required.
# Run:  python teams_chat_worker.py diagnose   to check which ones still work.

_SELECTOR_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "teams_chat_selectors.json")

_DEFAULT_SELECTORS: dict = {
    "app_bar_wrapper":       '[data-tid="app-bar-wrapper"]',
    "chat_keyboard_shortcut": "Control+Shift+2",
    "chat_nav_selectors": [
        '[data-tid="app-bar-wrapper"] button[aria-label*="Chat" i]',
        'button[aria-label^="Chat" i]',
        'button[aria-label*="Chat" i]',
        '[aria-label*="\u804a\u5929"]',
    ],
    "chat_rail":      '[data-tid="simple-collab-dnd-rail"]',
    "chat_item_role": "treeitem",
    "message":        '[data-tid="chat-pane-message"]',
    "message_author": '[data-tid="message-author-name"]',
    "reaction_summary": '[data-tid="diverse-reaction-summary"]',
    "reaction_pill":    '[data-tid="diverse-reaction-pill-button"]',
    "attachment_grid":  '[data-tid="file-attachment-grid"]',
    "scroll_cands": [
        '[data-tid="message-pane-list-viewport"]',
        '[data-tid="message-pane-list-runway"]',
        '[data-tid="message-pane-body"]',
    ],
}


def _load_selectors() -> dict:
    """Load selector overrides from teams_chat_selectors.json, merged with defaults."""
    merged = dict(_DEFAULT_SELECTORS)
    try:
        with open(_SELECTOR_FILE, encoding="utf-8") as f:
            overrides = json.load(f)
        for k, v in overrides.items():
            if k.startswith("_"):
                merged[k] = v  # preserve _verified / _comment for display
            else:
                merged[k] = v
    except (OSError, json.JSONDecodeError):
        pass  # silently use built-in defaults
    return merged


SEL: dict = _load_selectors()


def status(msg: str) -> None:
    print(f"STATUS:{msg}", flush=True)


def error(msg: str) -> None:
    print(f"ERROR:{msg}", flush=True)


def done(data: dict) -> None:
    print(f"DONE:{json.dumps(data, ensure_ascii=False)}", flush=True)


# ---------------------------------------------------------------------------
# Browser helpers
# ---------------------------------------------------------------------------
async def _open_teams(p):
    """Launch the dedicated Edge automation profile (shared with the transcript
    worker, signed into once) and open the Teams web app.

    Returns (ctx, page, ok). ``ok`` is True when the Teams app shell loaded, i.e.
    the user is signed in. Tries headless first (silent SSO) and only opens a
    visible window when an interactive sign-in is actually required."""
    automation_dir = ensure_automation_profile()

    async def _launch(headless: bool):
        # Edge's legacy --headless crashes persistent contexts, so request the
        # modern headless engine via an arg and keep Playwright's flag off.
        # --profile-directory=Default forces Edge into the automation profile's
        # Default dir — the SAME dir the transcript worker signs into — so the
        # session is actually shared. Without it Edge may open a different
        # profile sub-dir and fail to reuse the transcript worker's login,
        # forcing a redundant sign-in (and it also bypasses the profile chooser).
        args = ["--no-first-run", "--no-default-browser-check", "--profile-directory=Default"]
        if headless:
            args.append("--headless=new")
        c = await p.chromium.launch_persistent_context(
            user_data_dir=automation_dir,
            channel="msedge",
            headless=False,
            args=args,
        )
        pg = c.pages[0] if c.pages else await c.new_page()
        try:
            await pg.goto(TEAMS_URL, wait_until="domcontentloaded", timeout=45000)
        except Exception:
            pass
        return c, pg

    async def _interactive_login_visible(pg) -> bool:
        for sel in ('input[type="password"]', 'input[name="loginfmt"]',
                    'input[name="passwd"]', '#i0116', '#i0118'):
            try:
                if await pg.locator(sel).first.is_visible(timeout=400):
                    return True
            except Exception:
                continue
        return False

    async def _wait_ready(pg, secs: int) -> str:
        """Poll until the Teams app shell is ready. Returns 'ok'|'needlogin'|'timeout'.

        A transient login.* redirect is part of silent SSO, so it only counts as
        needlogin when a real sign-in field is actually visible."""
        for _ in range(secs):
            current = (pg.url or "").lower()
            if ("login.microsoftonline" in current or "login.live" in current
                    or "login.windows" in current):
                if await _interactive_login_visible(pg):
                    return "needlogin"
                await asyncio.sleep(1)
                continue
            try:
                shell = await pg.evaluate(
                    """() => {
                        const wrapper = document.querySelector('[data-tid="app-bar-wrapper"]');
                        if (!wrapper) return false;
                        // Also require nav buttons to be rendered (not just the wrapper shell)
                        return wrapper.querySelectorAll('button').length > 0;
                    }"""
                )
            except Exception:
                shell = False
            if shell:
                return "ok"
            await asyncio.sleep(1)
        return "timeout"

    status("① 正在启动浏览器…")
    ctx, page = await _launch(headless=True)
    status("② 正在打开 Teams 网页版…")
    status("③ 等待 Teams 加载（约需 10–20 秒）…")
    state = await _wait_ready(page, 40)
    if state == "ok":
        return ctx, page, True

    # First time, expired, or silent SSO didn't complete → open a visible window
    # so the user can sign in once (then it's remembered for both workers).
    try:
        await ctx.close()
    except Exception:
        pass
    status("需要登录：正在打开 Edge 窗口，请在该窗口登录 Teams（之后会自动记住）…")
    ctx, page = await _launch(headless=False)
    state = await _wait_ready(page, 300)
    if state == "ok":
        status("登录成功，继续…")
        return ctx, page, True
    return ctx, page, False


async def _goto_chat_list(page) -> None:
    """Make sure the Chat list rail is visible by clicking the Chat app-bar button.

    Teams web v2 (2026+) removed the stable [data-tid="app-bar-chat"] selector;
    nav buttons now carry GUID-based data-tids.  We locate the Chat button by
    aria-label, scoped to [data-tid="app-bar-wrapper"] to avoid false matches on
    buttons like "Find in chat" or "More chat options" inside the chat pane.
    is_visible() is deliberately NOT used because it returns False in --headless=new
    mode even for interactive elements, causing the click to be silently skipped.
    """
    clicked = False
    # CSS selectors tried in order — most specific first.
    chat_nav_selectors = [
        '[data-tid="app-bar-wrapper"] button[aria-label*="Chat" i]',  # scoped, preferred
        'button[aria-label^="Chat" i]',   # starts-with "Chat" → avoids "Find in chat"
        'button[aria-label*="Chat" i]',   # broader fallback
        '[aria-label*="聊天"]',            # Chinese locale
    ]
    for sel in chat_nav_selectors:
        try:
            btn = page.locator(sel).first
            if await btn.count():
                await btn.click()
                clicked = True
                break
        except Exception:
            continue

    if not clicked:
        # Final fallback: JS-based click bypasses all visibility / interaction
        # guards and works even when the element has not been painted yet.
        try:
            await page.evaluate("""
                () => {
                    const wrapper = document.querySelector('[data-tid="app-bar-wrapper"]');
                    if (!wrapper) return;
                    const btn = [...wrapper.querySelectorAll('button')]
                        .find(b => /chat/i.test(b.getAttribute('aria-label') || ''));
                    if (btn) btn.click();
                }
            """)
        except Exception:
            pass

    # Wait for the chat rail (a Fluent v9 tree) to render.
    try:
        await page.wait_for_selector(
            '[data-tid="simple-collab-dnd-rail"] [role="treeitem"]',
            timeout=15000,
        )
    except Exception:
        pass
    await asyncio.sleep(2)


async def _wait_for_rail(page) -> int:
    """Resiliently wait for the chat rail to populate. Polls up to ~50 s and
    re-clicks Chat nav periodically. Returns the treeitem count found.
    Selectors come from SEL (teams_chat_selectors.json)."""
    rail_sel  = SEL.get("chat_rail", '[data-tid="simple-collab-dnd-rail"]')
    item_role = SEL.get("chat_item_role", "treeitem")

    async def _count() -> int:
        try:
            return await page.evaluate(
                """([s, role]) => {
                    const rail = document.querySelector(s);
                    return rail ? rail.querySelectorAll('[role="' + role + '"]').length : 0;
                }""",
                [rail_sel, item_role],
            )
        except Exception:
            return 0

    count = 0
    for attempt in range(50):
        count = await _count()
        if count > 0:
            break
        if attempt and attempt % 8 == 0:
            await _goto_chat_list(page)
        await asyncio.sleep(1)
    return count


# ---------------------------------------------------------------------------
# list: enumerate recent chats
# ---------------------------------------------------------------------------
async def list_chats() -> None:
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        ctx, page, ok = await _open_teams(p)
        try:
            if not ok:
                error("Authentication required — 未能登录 Teams。请重试并在弹出的 Edge 窗口中完成登录。")
                return

            status("⑤ 正在打开聊天列表…")
            await _goto_chat_list(page)
            status("⑥ 正在等待聊天列表出现…")

            # Wait resiliently for the chat rail to populate (slow under load).
            count = await _wait_for_rail(page)
            if count == 0:
                error("已登录 Teams，但未能加载到聊天列表。请确认 Edge 中的 Teams 已打开"
                      "并显示聊天，然后重试；若仍为 0，可尝试在 Edge 里切到“聊天”页后再连接。")
                return

            status("⑦ 正在读取聊天列表…")

            # The rail is a Fluent v9 tree (virtualized). Read the visible chat
            # names, scroll down, repeat until no new ones appear. Quick-view
            # entries (Copilot/Mentions/Drafts) are filtered out.
            collected: list[str] = []
            seen: set[str] = set()
            stale = 0
            for _ in range(40):
                names = await page.evaluate(
                    """
                    () => {
                        const rail = document.querySelector('[data-tid="simple-collab-dnd-rail"]');
                        if (!rail) return [];
                        const skip = new Set(['Copilot','Mentions','Drafts','Favorites',
                            'Recent','Pinned','Quick views','收藏','最近','置顶']);
                        const out = [];
                        rail.querySelectorAll('[role="treeitem"]').forEach(el => {
                            const nameEl = el.querySelector('.fui-TreeItemLayout__main span, span[role="text"]');
                            let name = nameEl ? nameEl.textContent.trim() : '';
                            if (!name) name = (el.getAttribute('aria-label') || '').trim();
                            if (!name) return;
                            name = name.slice(0, 100);
                            if (skip.has(name)) return;
                            out.push(name);
                        });
                        return out;
                    }
                    """
                )
                before = len(collected)
                for name in names:
                    if name not in seen:
                        seen.add(name)
                        collected.append(name)
                if len(collected) == before:
                    stale += 1
                    if stale >= 3:
                        break
                else:
                    stale = 0
                    status(f"⑦ 已发现 {len(collected)} 个聊天，继续加载…")
                # Scroll the rail down to reveal more (virtualized) items.
                await page.evaluate(
                    """
                    () => {
                        const rail = document.querySelector('[data-tid="simple-collab-dnd-rail"]');
                        if (!rail) return;
                        let sc = rail;
                        while (sc && sc.scrollHeight <= sc.clientHeight) sc = sc.parentElement;
                        if (sc) sc.scrollTop = sc.scrollHeight;
                    }
                    """
                )
                await asyncio.sleep(0.8)

            # id == name: the rail exposes no stable conversation id, so we open
            # chats later by matching their displayed name.
            chats = [{"id": n, "name": n} for n in collected]
            status(f"✓ 共找到 {len(chats)} 个聊天")
            done({"chats": chats})
        finally:
            await ctx.close()


# ---------------------------------------------------------------------------
# export: scrape one chat's full history
# ---------------------------------------------------------------------------
async def _open_chat(page, chat_id: str, chat_name: str) -> bool:
    """Open a chat by clicking the rail tree item whose name matches chat_name.

    The rail is virtualized, so a target far down the list is not in the DOM until
    scrolled into view. We scroll from the top, progressively rendering items, and
    click the match as soon as it appears (atomic text locator, so indices can't
    drift).
    """
    await _goto_chat_list(page)
    # Resiliently wait for the rail to populate before searching it.
    if await _wait_for_rail(page) == 0:
        return False

    target = chat_name or chat_id
    rail = page.locator('[data-tid="simple-collab-dnd-rail"]')

    async def _find_and_click() -> bool:
        for loc in (
            rail.get_by_text(target, exact=True).first,
            rail.get_by_text(target).first,
        ):
            try:
                if await loc.count():
                    await loc.scroll_into_view_if_needed(timeout=5000)
                    await loc.click()
                    return True
            except Exception:
                continue
        return False

    # Reset to the top of the rail first.
    try:
        await page.evaluate(
            """() => {
                const rail = document.querySelector('[data-tid="simple-collab-dnd-rail"]');
                if (!rail) return;
                let sc = rail;
                while (sc && sc.scrollHeight <= sc.clientHeight) sc = sc.parentElement;
                if (sc) sc.scrollTop = 0;
            }"""
        )
    except Exception:
        pass
    await asyncio.sleep(0.4)

    # Scroll from the top, progressively rendering virtualized items, clicking the
    # target as soon as it appears. Stop when the scroll position stops advancing
    # (we've hit the bottom) rather than on a one-shot "atBottom" guess, which
    # mis-fires while the list is still loading.
    clicked = False
    prev_top = -1
    stalls = 0
    for _ in range(120):
        if await _find_and_click():
            clicked = True
            break
        info = await page.evaluate(
            """() => {
                const rail = document.querySelector('[data-tid="simple-collab-dnd-rail"]');
                if (!rail) return {top: -1};
                let sc = rail;
                while (sc && sc.scrollHeight <= sc.clientHeight) sc = sc.parentElement;
                if (!sc) return {top: -1};
                sc.scrollTop = sc.scrollTop + sc.clientHeight * 0.7;
                return {top: sc.scrollTop};
            }"""
        )
        top = info.get("top", -1)
        if top <= prev_top + 2:
            stalls += 1
        else:
            stalls = 0
        prev_top = top
        await asyncio.sleep(0.4)
        if stalls >= 4:
            # Reached the bottom; final attempt then give up.
            clicked = await _find_and_click()
            break

    if not clicked:
        return False

    # Wait for actual message elements to appear — NOT the layout container
    # ([data-tid="message-pane-layout"]) which shows up immediately even when
    # the chat history hasn't loaded yet, giving a false "ready" signal that
    # causes the first scrape to collect 0 messages.
    # External / cross-tenant chats can be slow on first load, so allow 30 s.
    for _ in range(30):
        try:
            n = await page.evaluate(
                '() => document.querySelectorAll(\'[data-tid="chat-pane-message"]\').length'
            )
            if n:
                break
        except Exception:
            pass
        await asyncio.sleep(1)
    await asyncio.sleep(1)  # brief settle after first message appears
    return True


async def _scrape_messages(page, stop_before: str = "", end_before: str = "") -> list[dict]:
    """Scroll the message pane upward to load history, collecting
    messages as we go (the pane virtualizes, so we merge by signature).

    If ``stop_before`` (a 'YYYY-MM-DD' or 'YYYY-MM-DDTHH:mm' local bound) is
    given, stop scrolling once we've loaded a message OLDER than that bound —
    since we scroll newest→oldest, everything on/after it is already loaded, so
    there's no need to keep scrolling through the entire (possibly huge) history.

    If ``end_before`` (the end of the requested range) is given and the range is
    far in the past, first fast-forward to it with big, collection-free scroll
    steps, then collect gradually from there. Images are only downloaded for
    messages inside the requested range."""
    stop_dt = _parse_bound(stop_before, is_end=False)
    end_dt = _parse_bound(end_before, is_end=True)
    # Range as epoch-ms (local time), matching how message ids encode send time.
    lo_ms = stop_dt.timestamp() * 1000 if stop_dt else 0
    hi_ms = end_dt.timestamp() * 1000 if end_dt else 0
    collected: dict[str, dict] = {}
    order = 0

    def in_range(ts: str) -> bool:
        dt = _msg_dt(ts)
        if dt is None:
            return True
        if stop_dt and dt < stop_dt:
            return False
        if end_dt and dt > end_dt:
            return False
        return True

    async def grab():
        nonlocal order
        # Give lazily-loaded inline images a moment to finish decoding before we
        # read them — otherwise their src is still a placeholder and naturalWidth
        # is 0, so they'd be filtered out and lost once we scroll past them.
        # Images of messages outside the requested range are skipped.
        try:
            await page.evaluate(
                r"""
                async (rng) => {
                    const pending = [];
                    document.querySelectorAll('[data-tid="chat-pane-message"] img').forEach(im => {
                        const tidEl = im.closest('[data-tid]');
                        const tid = tidEl ? tidEl.getAttribute('data-tid') : '';
                        if (tid === 'emoticon-renderer') return;
                        const alt = (im.getAttribute('alt') || '').toLowerCase();
                        if (alt.includes('avatar') || alt.includes('profile')) return;
                        const host = im.closest('[data-tid="chat-pane-message"]');
                        const b = host && host.querySelector('[data-tid="message-body-content"], [id^="content-"]');
                        const mm = b ? ((b.id || host.id || '') + '').match(/(\d{12,})/) : null;
                        if (mm) {
                            const mid = Number(mm[1]);
                            if ((rng.lo && mid < rng.lo) || (rng.hi && mid > rng.hi)) return;
                        }
                        const rect = im.getBoundingClientRect();
                        const w = im.naturalWidth || rect.width || 0;
                        const h = im.naturalHeight || rect.height || 0;
                        if (w <= 40 && h <= 40) return;
                        if (!im.complete || im.naturalWidth === 0) pending.push(im);
                    });
                    await Promise.all(pending.map(im => new Promise(res => {
                        const done = () => res();
                        im.addEventListener('load', done, { once: true });
                        im.addEventListener('error', done, { once: true });
                        setTimeout(done, 4000);
                    })));
                }
                """,
                {"lo": lo_ms, "hi": hi_ms},
            )
        except Exception:
            pass
        rows = await page.evaluate(
            r"""
            () => {
                const out = [];
                const containers = document.querySelectorAll('[data-tid="chat-pane-message"]');
                const list = containers.length ? containers
                    : document.querySelectorAll('[data-tid="message-pane"] [role="listitem"]');
                const PLACEHOLDER = 'data:image/gif;base64,R0lGOD';
                list.forEach(el => {
                    // The author name lives on the parent chat-pane-item (shown
                    // once per group), not inside each chat-pane-message.
                    const item = el.closest('[data-tid="chat-pane-item"]') || el;
                    let author = '';
                    const a = el.querySelector('[data-tid="message-author-name"]') ||
                              item.querySelector('[data-tid="message-author-name"]');
                    if (a) author = a.textContent.trim();
                    // Prefer the <time datetime> (full ISO, UTC) when present.
                    let ts = '';
                    const t = el.querySelector('time') || item.querySelector('time');
                    if (t) ts = t.getAttribute('datetime') || '';
                    const b = el.querySelector('[data-tid="message-body-content"], [id^="content-"]');
                    if (!b) return;
                    // Every message's body/id encodes its send time in epoch ms,
                    // e.g. id="content-1781876502020". This is far more reliable
                    // than the lazily-rendered <time> element, so use it as the
                    // stable identity AND the timestamp source.
                    let mid = 0;
                    const idm = ((b.id || el.id || '') + '').match(/(\d{12,})/);
                    if (idm) mid = Number(idm[1]);
                    let body = (b.innerText || '').trim();
                    // Reaction summary — the 👍/❤️ chips attached BELOW a message.
                    // Verified DOM: container data-tid="diverse-reaction-summary";
                    // each reaction is a data-tid="diverse-reaction-pill-button"
                    // holding an emoticon <img alt="👍"> plus a leading count in its
                    // text (e.g. "3 Like reactions. 3"). We collect these separately
                    // AND exclude their imgs from the body emoji scan below, or the
                    // reaction emoji would leak into the message text.
                    const rxEl = el.querySelector('[data-tid="diverse-reaction-summary"]');
                    const reactions = [];
                    if (rxEl) {
                        rxEl.querySelectorAll('[data-tid="diverse-reaction-pill-button"]').forEach(pill => {
                            const eimg = pill.querySelector('[data-tid="emoticon-renderer"] img[alt], img[alt]');
                            const emo = eimg ? (eimg.getAttribute('alt') || '').trim() : '';
                            if (!emo) return;
                            const m = (pill.innerText || pill.textContent || '').trim().match(/^(\d+)/);
                            const cnt = m ? Number(m[1]) : 1;
                            reactions.push(cnt > 1 ? (emo + '×' + cnt) : emo);
                        });
                    }
                    // File attachments render as data-tid="file-attachment-grid".
                    // The cards load lazily (filenames aren't reliably in the DOM),
                    // but the aria-label always carries the count.
                    let attachCount = 0;
                    const atEl = el.querySelector('[data-tid="file-attachment-grid"]');
                    if (atEl) {
                        const al = atEl.getAttribute('aria-label') || '';
                        const am = al.match(/(\d+)\s+attachment/i);
                        attachCount = am ? Number(am[1]) : 1;
                    }
                    // Classify <img> elements: emoji (emoticon-renderer) → keep as
                    // their alt char; real pasted images/GIFs → collect src so we
                    // can fetch the bytes; avatars/placeholders → ignore.
                    // imgTotal counts EVERY content image (loaded or still a lazy
                    // placeholder) so the caller knows how many to expect; imgSrcs
                    // holds only the ones that have actually finished loading.
                    const emojis = [];
                    const imgSrcs = [];
                    let imgTotal = 0;
                    el.querySelectorAll('img').forEach(im => {
                        if (rxEl && rxEl.contains(im)) return;  // belongs to a reaction chip
                        if (atEl && atEl.contains(im)) return;  // attachment thumbnail
                        const tidEl = im.closest('[data-tid]');
                        const tid = tidEl ? tidEl.getAttribute('data-tid') : '';
                        const alt = (im.getAttribute('alt') || '');
                        const altL = alt.toLowerCase();
                        if (tid === 'emoticon-renderer') {
                            if (alt) emojis.push(alt);
                            return;
                        }
                        if (altL.includes('avatar') || altL.includes('profile')) return;
                        const src = im.src || '';
                        // Size via natural dims when loaded, else the reserved
                        // layout box — lets us tell a real content image that is
                        // still lazy-loading apart from a tiny UI icon.
                        const rect = im.getBoundingClientRect();
                        const w = im.naturalWidth || rect.width || 0;
                        const h = im.naturalHeight || rect.height || 0;
                        if (w <= 40 && h <= 40) return; // tiny icon
                        imgTotal += 1;
                        const loaded = src && !src.startsWith(PLACEHOLDER) && im.naturalWidth > 40;
                        if (loaded) imgSrcs.push(src);
                    });
                    if (emojis.length) {
                        body = (body + ' ' + emojis.join('')).trim();
                    }
                    out.push({ author, ts, mid, body, imgSrcs, imgTotal, reactions, attachCount });
                });
                return out;
            }
            """
        )
        last_author = ""
        new_fetch = []  # (key, src) pairs for images not yet downloaded
        seen_ts = []    # timestamps of the messages currently rendered
        for r in rows:
            author = r.get("author") or last_author
            last_author = author or last_author
            body = r.get("body") or ""
            # Resolve a local-time timestamp: the epoch-ms message id is the most
            # reliable source; fall back to the <time datetime> (UTC ISO).
            mid = r.get("mid") or 0
            ts = _ts_from_mid(mid) or _ts_to_local(r.get("ts") or "")
            if ts:
                seen_ts.append(ts)
            # Dedupe by the stable message id when available (avoids the same
            # message being stored twice — once timed, once untimed — which would
            # otherwise bypass date filtering).
            reactions = r.get("reactions") or []
            attach = int(r.get("attachCount") or 0)
            key = f"id:{mid}" if mid else f"{author}|{ts}|{body}"
            if key not in collected:
                collected[key] = {"author": author, "ts": ts, "body": body,
                                  "reactions": reactions, "attach": attach,
                                  "imgs": [], "imgmiss": 0, "_imgseen": set(),
                                  "_imgexpect": 0, "_o": order}
                order += 1
            else:
                # Reactions/attachments can render late (after the message fully
                # hydrates), so backfill them on a later pass if we missed them.
                if reactions and not collected[key].get("reactions"):
                    collected[key]["reactions"] = reactions
                if attach and not collected[key].get("attach"):
                    collected[key]["attach"] = attach
            msg = collected[key]
            # How many content images this message has (loaded + lazy). Inline
            # images load lazily, so a message may show 0 loaded on the first
            # pass and N later — track the MAX so we know the true expected count.
            total = int(r.get("imgTotal") or 0)
            if total > msg.get("_imgexpect", 0):
                msg["_imgexpect"] = total
            # Queue newly-loaded image srcs we haven't fetched yet. Dedupe by src
            # (not a one-shot flag) so images that finish loading on a LATER
            # scroll pass are still captured instead of being lost forever.
            for s in (r.get("imgSrcs") or []):
                if s and s not in msg["_imgseen"] and in_range(msg["ts"]):
                    msg["_imgseen"].add(s)
                    new_fetch.append((key, s))

        # Download newly-seen images to base64 inside the authenticated page
        # (carries the Teams session, so blob:/CDN URLs return real bytes). If a
        # direct fetch is blocked (auth/CORS), fall back to painting the already-
        # decoded <img> onto a canvas and reading that back as a data URL.
        if new_fetch:
            data_uris = await page.evaluate(
                """
                async (srcs) => {
                    const out = [];
                    for (const src of srcs) {
                        let uri = null;
                        try {
                            const r = await fetch(src);
                            if (r.ok) {
                                const blob = await r.blob();
                                if (blob && blob.size && blob.size <= 8000000) {
                                    uri = await new Promise(res => {
                                        const fr = new FileReader();
                                        fr.onload = () => res(fr.result);
                                        fr.onerror = () => res(null);
                                        fr.readAsDataURL(blob);
                                    });
                                }
                            }
                        } catch (e) { uri = null; }
                        if (!uri || !(''+uri).startsWith('data:image')) {
                            try {
                                const im = Array.from(document.images)
                                    .find(x => x.src === src && x.naturalWidth > 0);
                                if (im) {
                                    const c = document.createElement('canvas');
                                    c.width = im.naturalWidth;
                                    c.height = im.naturalHeight;
                                    c.getContext('2d').drawImage(im, 0, 0);
                                    uri = c.toDataURL('image/png');
                                }
                            } catch (e) { /* canvas tainted by cross-origin image */ }
                        }
                        out.push(uri && (''+uri).startsWith('data:image') ? uri : null);
                    }
                    return out;
                }
                """,
                [s for (_k, s) in new_fetch],
            )
            for (key, _src), uri in zip(new_fetch, data_uris):
                msg = collected.get(key)
                if not msg:
                    continue
                if uri and isinstance(uri, str) and uri.startswith("data:image"):
                    msg["imgs"].append(uri)
        return seen_ts

    # The message pane renders lazily after the chat opens. Wait until at least
    # one message is actually present before scraping; otherwise the first grab
    # finds nothing and the stale counter ends the scrape empty.
    # External / cross-tenant chats can be particularly slow on first load
    # (network fetch from a remote tenant), so poll for up to 45 s.
    for _ in range(45):
        n = await page.evaluate(
            '() => document.querySelectorAll(\'[data-tid="chat-pane-message"]\').length'
        )
        if n:
            break
        await asyncio.sleep(1)

    # Walk the thread NEWEST → OLDEST in small, real wheel steps, grabbing after
    # each one. Teams virtualizes the list (only messages near the viewport exist
    # in the DOM, older pages load on demand), so jumping to the top or setting
    # scrollTop numerically skips whole stretches of history. Scrolling
    # gradually guarantees every message passes through the viewport at least
    # once, which also lets lazy inline images load. Because the scroll is
    # continuous, "the oldest rendered message is older than the start bound"
    # reliably means everything in the requested range has been captured.
    pane_js = """
        (delta) => {
            const cands = [
                document.querySelector('[data-tid="message-pane-list-viewport"]'),
                document.querySelector('[data-tid="message-pane-list-runway"]'),
                document.querySelector('[data-tid="message-pane-body"]'),
            ].filter(Boolean);
            let sc = cands[0];
            if (!sc) {
                const m = document.querySelector('[data-tid="chat-pane-message"]');
                sc = m ? m.parentElement : null;
                while (sc && sc.scrollHeight <= sc.clientHeight) sc = sc.parentElement;
            }
            if (!sc) return null;
            if (delta === 'bottom') sc.scrollTop = sc.scrollHeight;
            else if (typeof delta === 'number') sc.scrollTop = sc.scrollTop + delta;
            const r = sc.getBoundingClientRect();
            const top = Math.max(r.top, 0), bottom = Math.min(r.bottom, window.innerHeight);
            return { top: sc.scrollTop, h: sc.scrollHeight, c: sc.clientHeight,
                     x: r.left + r.width / 2, y: (top + bottom) / 2 };
        }
    """
    mids_js = """
        () => Array.from(document.querySelectorAll('[data-tid="chat-pane-message"]')).map(el => {
            const b = el.querySelector('[data-tid="message-body-content"], [id^="content-"]');
            const m = b ? ((b.id || el.id || '') + '').match(/(\\d{12,})/) : null;
            return m ? Number(m[1]) : 0;
        }).filter(Boolean)
    """

    async def peek_mids() -> list:
        try:
            return await page.evaluate(mids_js) or []
        except Exception:
            return []

    async def wheel(info: dict, delta: int) -> None:
        try:
            await page.mouse.move(info["x"], info["y"])
            await page.mouse.wheel(0, delta)
        except Exception:
            pass

    async def fast_seek() -> bool:
        """Scroll up in big steps WITHOUT collecting anything until the rendered
        window reaches the end of the requested range, then back off so the
        window is entirely newer than it. Returns False if anything looks off,
        in which case the caller falls back to the plain gradual scroll."""
        mids = await peek_mids()
        if not mids or min(mids) <= hi_ms:
            return True  # range end is already on screen — nothing to skip
        status("Fast-forwarding to the requested date range…")
        prev_lo = min(mids)
        stale = 0
        reached = False
        for i in range(1500):
            info = await page.evaluate(pane_js, None)
            if not info:
                return False
            step = max(600, int(info["c"] * 3))
            await wheel(info, -step)
            lo = prev_lo
            for _ in range(12):  # poll up to ~3.6 s for Teams to render/load
                await asyncio.sleep(0.3)
                mids = await peek_mids()
                if mids and min(mids) < prev_lo:
                    lo = min(mids)
                    break
            else:
                await page.evaluate(pane_js, -step)  # wheel ignored → scroll directly
                await asyncio.sleep(0.6)
                mids = await peek_mids()
                if mids and min(mids) < prev_lo:
                    lo = min(mids)
            if lo < prev_lo:
                stale = 0
                prev_lo = lo
                if lo <= hi_ms:
                    reached = True
                    break
            else:
                stale += 1
                if stale >= 5:
                    return False
                await asyncio.sleep(1.5)  # top of what's loaded: let older pages arrive
            if i % 10 == 9:
                status(f"Fast-forwarding… now at {_fmt_time(_ts_from_mid(int(prev_lo)))}")
        if not reached:
            return False
        # Back off until the window holds only messages newer than the range
        # end, so the gradual pass below covers every message from there down.
        unchanged = 0
        for _ in range(120):
            mids = await peek_mids()
            if mids and min(mids) > hi_ms:
                return True
            info = await page.evaluate(pane_js, None)
            if not info:
                return False
            await wheel(info, max(300, int(info["c"] * 0.8)))
            await asyncio.sleep(0.6)
            mids2 = await peek_mids()
            unchanged = unchanged + 1 if mids2 == mids else 0
            if unchanged >= 3:
                return False
        return False

    await grab()
    await page.evaluate(pane_js, "bottom")
    await asyncio.sleep(1.0)
    if end_dt is not None and not await fast_seek():
        status("Fast-forward unavailable — scrolling through history normally…")
        await page.evaluate(pane_js, "bottom")
        await asyncio.sleep(1.0)
    seen = await grab()
    stale = 0
    prev_count = len(collected)
    prev_win_earliest = min(seen) if seen else ""
    prev_top = None
    prev_h = None
    # More patience when a start bound is set: older pages can take a while to
    # arrive, and stopping early silently yields an empty export.
    max_stale = 8
    for i in range(1500):
        info = await page.evaluate(pane_js, None)
        if not info:
            break
        step = max(200, int(info["c"] * 0.6))
        before_mids = await peek_mids()
        await wheel(info, -step)
        # Wait for the window to change (new messages rendered), but not blindly
        # for a fixed time: fast when Teams is quick, patient when it's slow.
        await asyncio.sleep(0.3)
        for _ in range(5):
            if await peek_mids() != before_mids:
                break
            await asyncio.sleep(0.15)
        await asyncio.sleep(0.2)
        info2 = await page.evaluate(pane_js, None)
        if info2 and info2["top"] == info["top"] and info2["h"] == info["h"] and info2["top"] > 0:
            # The wheel didn't move the pane — scroll it directly instead.
            info2 = await page.evaluate(pane_js, -step) or info2
            await asyncio.sleep(0.5)
        seen = await grab()
        win_earliest = min(seen) if seen else prev_win_earliest
        win_latest = max(seen) if seen else ""

        # Reached the requested start: the window now shows messages older than
        # the bound, so everything newer has been rendered along the way.
        if stop_dt is not None and win_earliest:
            wdt = _msg_dt(win_earliest)
            if wdt is not None and wdt < stop_dt:
                break

        cur_top = info2["top"] if info2 else None
        cur_h = info2["h"] if info2 else None
        progressed = (
            len(collected) > prev_count
            or (win_earliest and (not prev_win_earliest or win_earliest < prev_win_earliest))
            or cur_top != prev_top
            or cur_h != prev_h
        )
        prev_count = len(collected)
        prev_win_earliest = win_earliest
        prev_top, prev_h = cur_top, cur_h
        if progressed:
            stale = 0
        else:
            stale += 1
            if stale >= max_stale:
                break
            # At the top of what's loaded: give Teams time to fetch older pages.
            await asyncio.sleep(2.0)
        if i % 5 == 4:
            status(
                f"Scrolling… {len(collected)} messages captured "
                f"(window {_fmt_time(win_earliest) or '?'} → {_fmt_time(win_latest) or '?'})"
            )

    msgs = sorted(collected.values(), key=lambda m: (m["ts"] or "", m["_o"]))
    for m in msgs:
        # Turn any images we expected but never captured into a visible
        # "[N 张图片未能保存]" trace instead of a silently-empty bubble.
        expect = m.pop("_imgexpect", 0)
        got = len(m.get("imgs") or [])
        if expect > got:
            m["imgmiss"] = max(int(m.get("imgmiss") or 0), expect - got)
        m.pop("_o", None)
        m.pop("_imgseen", None)
        m.pop("_imgdone", None)
    return msgs


def _ts_from_mid(mid: int) -> str:
    """Convert an epoch-ms message id to a local-time ISO string, or '' if invalid.
    Teams encodes the send time in the message id (e.g. content-1781876502020)."""
    if not mid:
        return ""
    try:
        return datetime.fromtimestamp(mid / 1000).strftime("%Y-%m-%dT%H:%M:%S")
    except (ValueError, OSError, OverflowError):
        return ""


def _ts_to_local(ts: str) -> str:
    """Convert a UTC ISO timestamp (e.g. '2026-06-19T13:41:42.020Z') to a local
    naive ISO string, so dates/times match what the user sees in Teams."""
    if not ts:
        return ""
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return dt.astimezone().strftime("%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return ts


def _msg_date(ts: str) -> str:
    """Return YYYY-MM-DD from an ISO timestamp, or '' if not parseable."""
    if not ts:
        return ""
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", ts)
    if m:
        return m.group(0)
    return ""


def _msg_dt(ts: str):
    """Parse a message's local naive ISO ts into a datetime, or None."""
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", ""))
    except ValueError:
        return None


def _parse_bound(s: str, is_end: bool):
    """Parse a filter bound into a local naive datetime, or None.
    Accepts 'YYYY-MM-DD' (date only) or 'YYYY-MM-DDTHH:mm[:ss]' (with time).
    Date-only bounds expand to the start/end of the day; minute-precision end
    bounds expand to include the whole minute."""
    if not s:
        return None
    s = s.strip().replace(" ", "T")
    try:
        if "T" in s:
            dt = datetime.fromisoformat(s)
            if is_end and len(s) <= 16:  # 'YYYY-MM-DDTHH:mm' → include whole minute
                dt = dt.replace(second=59, microsecond=999999)
            return dt
        d = datetime.strptime(s, "%Y-%m-%d")
        if is_end:
            return d.replace(hour=23, minute=59, second=59, microsecond=999999)
        return d
    except ValueError:
        return None


def _fmt_time(ts: str) -> str:
    """Human-friendly timestamp for display (ts is already local naive ISO)."""
    if not ts:
        return ""
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return dt.strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return ts


def _filter_by_date(messages: list[dict], start: str, end: str) -> list[dict]:
    start_dt = _parse_bound(start, is_end=False)
    end_dt = _parse_bound(end, is_end=True)
    if not start_dt and not end_dt:
        return messages
    out = []
    for m in messages:
        dt = _msg_dt(m.get("ts", ""))
        if dt is None:
            out.append(m)  # keep undated messages
            continue
        if start_dt and dt < start_dt:
            continue
        if end_dt and dt > end_dt:
            continue
        out.append(m)
    return out


def _export_txt(messages: list[dict], chat_name: str, output_path: str) -> None:
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(f"Teams 聊天记录 — {chat_name}\n")
        f.write(f"导出时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
        f.write(f"共 {len(messages)} 条消息\n")
        f.write("=" * 60 + "\n\n")
        for m in messages:
            t = _fmt_time(m.get("ts", ""))
            sender = m.get("author") or "(未知)"
            body = m.get("body", "")
            n_img = len(m.get("imgs") or []) + int(m.get("imgmiss") or 0)
            if n_img:
                tag = f"[图片 ×{n_img}]" if n_img > 1 else "[图片]"
                body = (body + " " + tag).strip() if body else tag
            n_at = int(m.get("attach") or 0)
            if n_at:
                at_tag = f"[附件 ×{n_at}]" if n_at > 1 else "[附件]"
                body = (body + " " + at_tag).strip() if body else at_tag
            rx = m.get("reactions") or []
            if rx:
                rx_tag = "[回应: " + " ".join(rx) + "]"
                body = (body + "  " + rx_tag).strip() if body else rx_tag
            prefix = f"[{t}] " if t else ""
            f.write(f"{prefix}{sender}: {body}\n")


def _export_html(messages: list[dict], chat_name: str, output_path: str) -> None:
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>Teams 聊天记录 — {html_mod.escape(chat_name)}</title>
<style>
body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; max-width: 820px; margin: 0 auto; padding: 20px; background: #f5f5f7; }}
.header {{ text-align: center; padding: 20px 0; border-bottom: 2px solid #6264a7; margin-bottom: 20px; }}
.header h1 {{ color: #333; margin: 0 0 5px; }}
.header p {{ color: #888; margin: 2px 0; font-size: 14px; }}
.msg {{ margin: 10px 0; }}
.msg .meta {{ font-size: 12px; color: #6264a7; font-weight: 600; margin-bottom: 2px; }}
.msg .meta .time {{ color: #999; font-weight: 400; margin-left: 6px; }}
.msg .bubble {{ background: #fff; border: 1px solid #e3e3ea; border-radius: 8px; padding: 8px 12px; white-space: pre-wrap; word-break: break-word; }}
.msg .bubble img.attach {{ display: block; max-width: 360px; max-height: 360px; margin: 6px 0 2px; border-radius: 6px; border: 1px solid #e3e3ea; }}
.msg .bubble .imgmiss {{ color: #999; font-size: 12px; }}
.msg .bubble .attachfile {{ display: inline-block; margin-top: 6px; padding: 4px 10px; background: #f3f2f1; border: 1px solid #e1dfdd; border-radius: 6px; font-size: 13px; color: #444; }}
.msg .reactions {{ margin-top: 5px; }}
.msg .reactions .chip {{ display: inline-block; background: #eef0fb; border: 1px solid #d6d9f0; border-radius: 12px; padding: 1px 8px; margin: 2px 4px 0 0; font-size: 12px; color: #444; }}
.date-sep {{ text-align: center; margin: 18px 0; font-size: 12px; color: #999; }}
</style>
</head>
<body>
<div class="header">
<h1>{html_mod.escape(chat_name)}</h1>
<p>共 {len(messages)} 条消息</p>
<p>导出时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}</p>
</div>
""")
        last_date = ""
        for m in messages:
            ts = m.get("ts", "")
            date_str = _msg_date(ts)
            if date_str and date_str != last_date:
                f.write(f'<div class="date-sep">—— {date_str} ——</div>\n')
                last_date = date_str
            sender = html_mod.escape(m.get("author") or "(未知)")
            t = _fmt_time(ts)
            time_short = t[11:] if len(t) > 11 else ""
            body = html_mod.escape(m.get("body", ""))
            imgs_html = "".join(
                f'<img class="attach" src="{uri}" alt="image">'
                for uri in (m.get("imgs") or [])
            )
            miss = int(m.get("imgmiss") or 0)
            if miss:
                imgs_html += f'<div class="imgmiss">[{miss} 张图片未能保存]</div>'
            n_at = int(m.get("attach") or 0)
            at_html = ""
            if n_at:
                label = f"📎 附件 ×{n_at}" if n_at > 1 else "📎 附件"
                at_html = f'<div class="attachfile">{label}</div>'
            rx = m.get("reactions") or []
            rx_html = ""
            if rx:
                chips = "".join(
                    f'<span class="chip">{html_mod.escape(r)}</span>' for r in rx
                )
                rx_html = f'<div class="reactions">{chips}</div>'
            f.write('<div class="msg">\n')
            f.write(f'<div class="meta">{sender}<span class="time">{html_mod.escape(time_short)}</span></div>\n')
            f.write(f'<div class="bubble">{body}{imgs_html}{at_html}{rx_html}</div>\n')
            f.write('</div>\n')
        f.write("</body>\n</html>\n")


async def export_chat(chat_id: str, chat_name: str, output_path: str,
                      start_date: str, end_date: str, fmt: str) -> None:
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        ctx, page, ok = await _open_teams(p)
        try:
            if not ok:
                error("Authentication required — 未能登录 Teams。请重试并在弹出的 Edge 窗口中完成登录。")
                return

            status(f"Opening chat: {chat_name}…")
            opened = await _open_chat(page, chat_id, chat_name)
            if not opened:
                error(f"Could not open chat '{chat_name}'. It may have been renamed or is not in the recent list.")
                return

            status("Loading message history (scrolling up)…")
            messages = await _scrape_messages(page, stop_before=start_date, end_before=end_date)
            if not messages:
                error("No messages found in this chat.")
                return

            loaded = messages
            per_day: dict[str, int] = {}
            for m in loaded:
                d = _msg_date(m.get("ts", "")) or "unknown"
                per_day[d] = per_day.get(d, 0) + 1
            status("Loaded per day: " + ", ".join(f"{d[5:]}:{n}" for d, n in sorted(per_day.items())))
            messages = _filter_by_date(loaded, start_date, end_date)
            if not messages:
                stamps = sorted(m["ts"] for m in loaded if m.get("ts"))
                if stamps:
                    status(
                        f"⚠ 0 messages in range; loaded {len(loaded)} messages spanning "
                        f"{_fmt_time(stamps[0])} → {_fmt_time(stamps[-1])} (see per-day counts above)."
                    )
            status(f"Collected {len(messages)} messages, writing {fmt.upper()}…")

            if fmt == "html":
                _export_html(messages, chat_name, output_path)
            else:
                _export_txt(messages, chat_name, output_path)

            done({"count": len(messages), "name": chat_name})
        finally:
            await ctx.close()


# ---------------------------------------------------------------------------
# Diagnostic: check live selectors against the running Teams web app
# ---------------------------------------------------------------------------
async def diagnose_selectors() -> None:
    """Open Teams headlessly and verify every selector in teams_chat_selectors.json.

    Usage:  python teams_chat_worker.py diagnose

    Prints STATUS: lines for each selector showing found / NOT FOUND.
    When something breaks after a Teams update, run this first — it tells you
    exactly which selectors to fix, so you only need to update the JSON file.
    """
    from playwright.async_api import async_playwright

    status("\u2500" * 60)
    status("Teams Chat — selector diagnostic")
    status(f"Config:   {_SELECTOR_FILE}")
    status(f"Verified: {SEL.get('_verified', '') or '(built-in defaults)'}")
    status("\u2500" * 60)

    async with async_playwright() as p:
        ctx, page, ok = await _open_teams(p)
        try:
            if not ok:
                error("Cannot reach Teams — sign in first by running 'list'.")
                return

            # Navigate to Chat and wait for the rail to actually appear.
            kbd = SEL.get("chat_keyboard_shortcut", "Control+Shift+2")
            try:
                await page.keyboard.press(kbd)
            except Exception:
                pass

            rail_sel  = SEL.get("chat_rail", '[data-tid="simple-collab-dnd-rail"]')
            item_role = SEL.get("chat_item_role", "treeitem")

            # Wait up to 20 s for the rail to appear (keyboard shortcut needs time).
            status("\nWaiting for chat rail after keyboard shortcut…")
            for _ in range(20):
                try:
                    if await page.evaluate("(s) => !!document.querySelector(s)", rail_sel):
                        break
                except Exception:
                    pass
                await asyncio.sleep(1)
            else:
                # Fallback: use full _goto_chat_list
                await _goto_chat_list(page)
                for _ in range(10):
                    try:
                        if await page.evaluate("(s) => !!document.querySelector(s)", rail_sel):
                            break
                    except Exception:
                        pass
                    await asyncio.sleep(1)

            all_ok = True

            # --- Point selectors (chat-list level) ---
            status("\n▶ Level 1: Chat-list selectors (always present when Chat view is open)")
            for name in (
                "app_bar_wrapper",
                "chat_rail",
            ):
                sel = SEL.get(name, "")
                if not sel:
                    status(f"  ⚠  {name:<22} not configured")
                    continue
                try:
                    count = await page.evaluate(
                        "(s) => document.querySelectorAll(s).length", sel
                    )
                    mark = "\u2713" if count else "\u2717"
                    note = f"{count:>3} found" if count else "  0 found  \u2190 BROKEN"
                    status(f"  {mark}  {name:<22} {note}   {sel!r}")
                    if not count:
                        all_ok = False
                except Exception as ex:
                    status(f"  \u2717  {name:<22} ERROR: {ex}")
                    all_ok = False

            # --- Chat rail items (fixed: list arg for Playwright evaluate) ---
            rail_sel2 = SEL.get("chat_rail", "")
            item_role2 = SEL.get("chat_item_role", "treeitem")
            if rail_sel2:
                try:
                    n = await page.evaluate(
                        """([s, role]) => {
                            const rail = document.querySelector(s);
                            return rail ? rail.querySelectorAll('[role="' + role + '"]').length : 0;
                        }""",
                        [rail_sel2, item_role2],
                    )
                    mark = "\u2713" if n else "\u2717"
                    note = f"{n:>3} found" if n else "  0 found  \u2190 BROKEN"
                    status(f"  {mark}  chat_item [{item_role2}]        {note}   inside {rail_sel2!r}")
                    if not n:
                        all_ok = False
                except Exception as ex:
                    status(f"  \u2717  chat_item [{item_role2}]        ERROR: {ex}")
                    all_ok = False

            # --- Level 2: Conversation selectors (click first chat) ---
            status("\n\u25b6 Level 2: Conversation selectors")
            status("  (only present inside an open chat \u2014 clicking first chat\u2026)")
            _rs = rail_sel2 or '[data-tid="simple-collab-dnd-rail"]'
            _ir = item_role2 or "treeitem"
            entered_chat = False
            try:
                first = page.locator(f'{_rs} [role="{_ir}"]').first
                if await first.count():
                    await first.click()
                    _msg = SEL.get("message", '[data-tid="chat-pane-message"]')
                    for _ in range(25):
                        if await page.evaluate("(s) => document.querySelectorAll(s).length", _msg):
                            entered_chat = True
                            break
                        await asyncio.sleep(1)
            except Exception:
                pass

            if not entered_chat:
                status("  \u26a0  Could not open a chat \u2014 conversation selectors skipped")
            else:
                await asyncio.sleep(1)
                for name in ("message", "message_author", "reaction_summary",
                             "reaction_pill", "attachment_grid"):
                    sel = SEL.get(name, "")
                    if not sel:
                        status(f"  \u26a0  {name:<22} not configured")
                        continue
                    try:
                        count = await page.evaluate(
                            "(s) => document.querySelectorAll(s).length", sel
                        )
                        mark = "\u2713" if count else "\u26a0"
                        note = f"{count:>3} found" if count else "  0 (ok if no msgs/reactions)"
                        status(f"  {mark}  {name:<22} {note}   {sel!r}")
                    except Exception as ex:
                        status(f"  \u2717  {name:<22} ERROR: {ex}")
                        all_ok = False

            # --- Chat nav selectors ---
            status("\n  Chat nav button selectors (tried in order):")
            nav_sels = SEL.get("chat_nav_selectors", [])
            for i, sel in enumerate(nav_sels):
                try:
                    count = await page.evaluate(
                        "(s) => document.querySelectorAll(s).length", sel
                    )
                    mark = "\u2713" if count else "\u2717"
                    note = f"{count} found" if count else "NOT FOUND"
                    status(f"  [{i}] {mark} {note:<12} {sel!r}")
                    if not count and i == 0:
                        all_ok = False
                except Exception as ex:
                    status(f"  [{i}] \u2717 ERROR: {ex}")

            status(f"  [K] \u2139  {kbd!r}  \u2014 Teams official binding, always valid")

            # --- Summary ---
            status("\n" + "\u2500" * 60)
            if all_ok:
                status("\u2705 Level-1 selectors all working.")
            else:
                status("\u274c Some Level-1 selectors are broken.")
                status("   1. Note selectors showing 'BROKEN' in Level 1 above.")
                status("   2. Open Teams in a browser, DevTools > Console, run:")
                status("      document.querySelector('<broken selector>')")
                status("   3. Find the replacement and update teams_chat_selectors.json.")
                status("   No Python code changes needed.")
            status("\u2500" * 60)

            done({"diagnose": "ok" if all_ok else "broken"})
        finally:
            await ctx.close()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def main() -> None:
    if len(sys.argv) < 2:
        error("Usage: teams_chat_worker.py list | export <...> | diagnose")
        sys.exit(1)

    cmd = sys.argv[1]
    if cmd == "list":
        asyncio.run(list_chats())
    elif cmd == "export":
        if len(sys.argv) < 8:
            error("Usage: teams_chat_worker.py export <chat_id> <chat_name> <output> <start> <end> <format>")
            sys.exit(1)
        chat_id = sys.argv[2]
        chat_name = sys.argv[3]
        output_path = sys.argv[4]
        start_date = sys.argv[5]
        end_date = sys.argv[6]
        fmt = sys.argv[7] if sys.argv[7] in ("html", "txt") else "html"
        asyncio.run(export_chat(chat_id, chat_name, output_path, start_date, end_date, fmt))
    elif cmd == "diagnose":
        asyncio.run(diagnose_selectors())
    else:
        error(f"Unknown command: {cmd}")
        sys.exit(1)


if __name__ == "__main__":
    main()
