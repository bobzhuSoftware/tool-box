"""
ServiceNow count worker — run as a subprocess from the server.

Opens ServiceNow list URLs in an Edge automation profile (sign in once, incl. 2FA; the
session is then reused) and returns the record count of each list.

Usage:
    python servicenow_worker.py count <url> [<url> ...]
    python servicenow_worker.py count --file <json file: a list of urls, or {"urls", "exclusion_terms"}>
    python servicenow_worker.py     resolve --file <json file with a list of saved-list / state-list urls>
    python servicenow_worker.py names --file <json file with [{"table", "targets": {field: [values]}}]>
    python servicenow_worker.py login

Environment (set per login identity by the server):
    VT_EDGE_AUTOMATION_DIR   Edge user-data dir for this identity
    VT_SN_SESSION_FILE       cookie backup file for this identity

Progress is written to stdout as:
    STATUS:<message>
    STAGE:check|window|working             (check: silent check of the saved login; window: user must
                                            sign in in the visible Edge window; working: signed in)
    RESULT:{"url","count","source"[,"unconfirmed"]}   (count: one per URL, as soon as it is read;
                                            unconfirmed: REST said 0 and the page could not confirm it;
                                            with exclusion_terms also exclusion "applied"|"skipped", note,
                                            total (before exclusion) and items [{number, short_description,
                                            customer, matched, excluded}], count being the kept records)
    RESULT:{"url","table","query","title","resolved_url"} or {"url","error"}   (resolve: one per URL)
    RESULT:{"kind":"names","table","fields","values"}   (names; resolve also sends it for the ids it found)
    IDENTITY:{"user_name","display_name"}  (who the session is logged in as)
    DONE:{...}                             (count: {"results":[...]}; login: {"user_name",...})
    ERROR:<message>
"""
import asyncio
import io
import json
import os
import re
import shutil
import sys
import time
from urllib.parse import urlencode, urlparse

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace", line_buffering=True)

from browser_utils import (  # noqa: E402
    _robust_copy, ensure_automation_profile, get_automation_user_data_dir,
)
from app.core import sn_exclusions, sn_query  # noqa: E402

LOGIN_WAIT_SECS = 300
HEADLESS_SSO_SECS = 30
HOME_URL = "https://servicecentral.dsv.com/now/nav/ui/home"

_LEGACY_SESSION_FILE = os.path.join(
    os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "VideoTranscript", "servicenow-session.json"
)
_COOKIE_DOMAINS = ("dsv.com", "service-now.com", "microsoftonline.com")


def status(msg: str) -> None:
    print(f"STATUS:{msg}", flush=True)


def stage(name: str) -> None:
    print(f"STAGE:{name}", flush=True)


def error(msg: str) -> None:
    print(f"ERROR:{msg}", flush=True)


def done(data: dict) -> None:
    print(f"DONE:{json.dumps(data, ensure_ascii=False)}", flush=True)


def _on_servicenow(url: str) -> bool:
    u = (url or "").lower()
    host = urlparse(u).hostname or ""
    # auth_redirect.do is the transient hop that bounces to the SSO, not a signed-in page.
    return (sn_query.is_servicenow_host(host) and "/login.do" not in u
            and "/sso/" not in u and "/auth_redirect.do" not in u)


# Read the count straight from ServiceNow's aggregate API using the page's own session.
_JS_STATS = """async ({table, query, token, groupBy}) => {
    const qs = new URLSearchParams({sysparm_count: 'true'});
    if (query) qs.set('sysparm_query', query);
    if (groupBy) qs.set('sysparm_group_by', groupBy);
    const headers = {'Accept': 'application/json'};
    if (token) headers['X-UserToken'] = token;
    const r = await fetch(`/api/now/stats/${table}?${qs.toString()}`, {headers, credentials: 'same-origin'});
    const text = await r.text();
    return {status: r.status, text};
}"""

# One page of records (number + short description, plus any extra field) for the customer exclusion.
_JS_RECORDS = """async ({table, query, token, offset, limit, fields}) => {
    const qs = new URLSearchParams({
        sysparm_fields: fields, sysparm_limit: String(limit),
        sysparm_offset: String(offset), sysparm_exclude_reference_link: 'true',
    });
    qs.set('sysparm_query', query ? `${query}^ORDERBYnumber` : 'ORDERBYnumber');
    const headers = {'Accept': 'application/json'};
    if (token) headers['X-UserToken'] = token;
    const r = await fetch(`/api/now/table/${table}?${qs.toString()}`, {headers, credentials: 'same-origin'});
    const text = await r.text();
    return {status: r.status, text};
}"""

_JS_IDENTITY = """async (token) => {
    const headers = {'Accept': 'application/json'};
    if (token) headers['X-UserToken'] = token;
    const r = await fetch('/api/now/ui/user/current_user', {headers, credentials: 'same-origin'});
    if (!r.ok) return null;
    const u = (await r.json()).result || {};
    return {user_name: u.user_name || '', display_name: u.user_display_name || ''};
}"""

# Classic list (inside the gsft_main frame): the list table carries the total row count.
_JS_CLASSIC = """() => {
    const t = document.querySelector('table[grand_total_rows]');
    if (t) {
        const n = parseInt(t.getAttribute('grand_total_rows'), 10);
        if (!isNaN(n)) return n;
    }
    const m = document.body && document.body.innerText.match(/\\d[\\d,]*\\s*to\\s*\\d[\\d,]*\\s*of\\s*([\\d,]+)/i);
    if (m) return parseInt(m[1].replace(/,/g, ''), 10);
    return null;
}"""

# Fallback: find the count badge after the list title, piercing shadow roots.
_JS_DOM = """(title) => {
    const els = [];
    const walk = (root) => {
        for (const el of root.querySelectorAll('*')) {
            els.push(el);
            if (el.shadowRoot) walk(el.shadowRoot);
        }
    };
    walk(document);
    const own = (el) => Array.from(el.childNodes).filter(n => n.nodeType === 3)
        .map(n => n.textContent.trim()).join(' ').trim();
    const i = els.findIndex(el => title && own(el).includes(title));
    if (i < 0) return null;
    for (let j = i; j < Math.min(els.length, i + 25); j++) {
        const t = own(els[j]);
        if (/^\\d+$/.test(t)) return parseInt(t, 10);
    }
    return null;
}"""


def _stats_args(info: dict, token, group_by: str | None = None) -> dict:
    """Arguments of _JS_STATS for a parsed link. The ^GROUPBY of the link moves from the query to
    sysparm_group_by, so the stats come back as one row per value of that field."""
    return {
        "table": info["table"], "query": sn_query.split_group_by(info["query"])[0], "token": token,
        "groupBy": info["group_by"] if group_by is None else group_by,
    }


def _stats_count(text: str, group_by: str) -> int:
    """The count in a stats response: the number of records, or with `group_by` the number of distinct
    values of that field (one row per value; records without a value are not counted)."""
    result = json.loads(text)["result"]
    if not group_by:
        return int(result["stats"]["count"])
    if not isinstance(result, list):
        raise ValueError("unexpected grouped stats")
    return sum(1 for row in result if any(g.get("value") for g in row.get("groupby_fields") or []))


def _session_file() -> str:
    # Edge drops session-only cookies (Keycloak/ADFS/ServiceNow) on exit, so keep our own copy.
    return os.environ.get("VT_SN_SESSION_FILE") or _LEGACY_SESSION_FILE


# Browser-level sign-in state. Edge's "force sign-in" policy shows a sign-in page (which breaks
# Playwright: "Browser window not found") whenever a profile has no account, and a headless run
# signs a fresh profile out. Site cookies/storage are deliberately NOT cloned.
_SIGNIN_FILES = [
    ("Default", "Preferences"), ("Default", "Secure Preferences"),
    ("Default", "Web Data"), ("Default", "Web Data-journal"), ("Local State",),
]


def _has_account(user_data_dir: str) -> bool:
    try:
        with open(os.path.join(user_data_dir, "Default", "Preferences"), encoding="utf-8") as f:
            return bool(json.load(f).get("account_info"))
    except (OSError, ValueError):
        return False


def _shared_automation_dir() -> str:
    """The Edge automation profile shared with the Teams tools (ignoring this identity's override)."""
    saved = os.environ.pop("VT_EDGE_AUTOMATION_DIR", None)
    try:
        return get_automation_user_data_dir()
    finally:
        if saved is not None:
            os.environ["VT_EDGE_AUTOMATION_DIR"] = saved


def _prepare_profile(slot_dir: str, force: bool = False) -> None:
    """Give an identity profile the browser sign-in state of the shared automation profile."""
    if _has_account(slot_dir) and not force:
        return
    template = _shared_automation_dir()
    if os.path.abspath(template) == os.path.abspath(slot_dir) or not _has_account(template):
        return
    for rel in _SIGNIN_FILES:
        src = os.path.join(template, *rel)
        if os.path.isfile(src):
            os.makedirs(os.path.dirname(os.path.join(slot_dir, *rel)), exist_ok=True)
            _robust_copy(src, os.path.join(slot_dir, *rel))
    one_auth = os.path.join(template, "OneAuth")
    if os.path.isdir(one_auth):
        shutil.copytree(one_auth, os.path.join(slot_dir, "OneAuth"), dirs_exist_ok=True)


async def _launch(p, automation_dir: str, headless: bool):
    # Modern headless via arg (legacy flag crashes persistent contexts);
    # --profile-directory=Default shares the session with the other Edge workers.
    args = ["--no-first-run", "--no-default-browser-check", "--profile-directory=Default",
            "--disable-blink-features=AutomationControlled"]
    if headless:
        args.append("--headless=new")
    ctx = await p.chromium.launch_persistent_context(
        user_data_dir=automation_dir, channel="msedge", headless=False, args=args,
        ignore_default_args=["--enable-automation"],
    )
    page = ctx.pages[0] if ctx.pages else await ctx.new_page()
    # Present as a normal Edge: with a "HeadlessChrome" UA, ADFS rejected an already-valid session.
    cdp = await ctx.new_cdp_session(page)
    ua = (await cdp.send("Browser.getVersion"))["userAgent"].replace("HeadlessChrome", "Chrome")
    await cdp.send("Emulation.setUserAgentOverride", {"userAgent": ua})
    holder = {"token": None}

    def on_request(req):
        tok = req.headers.get("x-usertoken")
        if tok:
            holder["token"] = tok

    page.on("request", on_request)
    await _restore_session(ctx)
    return ctx, page, holder


async def _save_session(ctx) -> None:
    try:
        cookies = [c for c in await ctx.cookies() if any(d in c["domain"] for d in _COOKIE_DOMAINS)]
        path = _session_file()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(cookies, f)
    except Exception as e:
        status(f"保存登录会话失败：{e}")


async def _restore_session(ctx) -> None:
    try:
        with open(_session_file(), encoding="utf-8") as f:
            cookies = json.load(f)
    except Exception:
        return
    now = time.time()
    live = [c for c in cookies if c.get("expires", -1) == -1 or c["expires"] > now]
    if live:
        try:
            await ctx.add_cookies(live)
        except Exception as e:
            status(f"恢复登录会话失败：{e}")


async def _open(page, url: str) -> None:
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=60000)
    except Exception:
        pass  # redirects to SSO may abort the first navigation


async def _wait_servicenow(page, secs: int) -> bool:
    for _ in range(secs):
        if _on_servicenow(page.url):
            return True
        await asyncio.sleep(1)
    return False


async def _get_token(page, holder: dict):
    """Wait for the page's session token (X-UserToken) so in-page REST calls are accepted."""
    for _ in range(30):
        token = await _page_token(page) or holder["token"]
        if token:
            return token
        await asyncio.sleep(1)
    return None


async def _page_token(page):
    try:
        return await page.evaluate("() => window.g_ck || null")
    except Exception:
        return None


async def _identity(page, holder, tries: int = 30):
    """Read the signed-in user. Right after login the captured token can be a stale pre-login one
    (-> 401), so re-read the token from the page and retry until the session is usable."""
    for _ in range(tries):
        token = await _page_token(page) or holder["token"]
        try:
            ident = await page.evaluate(_JS_IDENTITY, token)
        except Exception:
            ident = None
        if ident:
            return ident
        await asyncio.sleep(1)
    return None


async def _ensure_login(p, automation_dir: str, first_url: str):
    """Return (ctx, page, holder) once signed in to ServiceNow, or None on login timeout."""
    # Headless needs a saved session and the browser sign-in state, otherwise it would fail or sign
    # the profile out; in those cases go straight to the visible window. A visible run leaves the
    # sign-in state in a shape headless Edge rejects, so refresh it from the shared profile first.
    if os.path.isfile(_session_file()):
        _prepare_profile(automation_dir, force=True)
    if os.path.isfile(_session_file()) and _has_account(automation_dir):
        stage("check")
        ctx, page, holder = await _launch(p, automation_dir, headless=True)
        await _open(page, first_url)
        status("正在检查 ServiceNow 登录状态…")
        if await _wait_servicenow(page, HEADLESS_SSO_SECS):
            stage("working")
            return ctx, page, holder
        await ctx.close()

    stage("window")
    status("需要登录：正在打开 Edge 窗口…")
    ctx, page, holder = await _launch(p, automation_dir, headless=False)
    await _open(page, first_url)
    if not await _wait_servicenow(page, LOGIN_WAIT_SECS):
        await ctx.close()
        return None
    stage("working")
    status("登录成功，继续…")
    await asyncio.sleep(3)
    await _save_session(ctx)
    return ctx, page, holder


async def _capture_list_count(resp, captured: list) -> None:
    """Record the total of every Next Experience list the page loads.

    The list loads through GraphQL (operation nowRecordListConnected); layoutQuery.count is the
    number the page shows, and it honours conditions the REST stats API cannot read (e.g. sys_tags).
    """
    if "/api/now/graphql" not in resp.url:
        return
    try:
        req = json.loads(resp.request.post_data or "")
        body = await resp.json()
        reqs = req if isinstance(req, list) else [req]
        bodies = body if isinstance(body, list) else [body]
        for rq, bd in zip(reqs, bodies):
            if rq.get("operationName") != "nowRecordListConnected":
                continue
            count = bd["data"]["GlideListLayout_Query"]["getListLayout"]["layoutQuery"]["count"]
            variables = rq.get("variables") or {}
            captured.append({"table": variables.get("table"), "query": variables.get("query") or "", "count": int(count)})
    except Exception:
        return


async def _count_one(page, holder: dict, url: str) -> dict:
    info = sn_query.parse_list_url(url)
    if not info["table"]:
        return {"url": url, "count": None, "source": None, "error": "URL 无法解析表名（需要 simplelist 或经典 _list.do 链接）"}

    captured: list = []
    handler = None
    if info["title"]:
        handler = lambda r: asyncio.create_task(_capture_list_count(r, captured))  # noqa: E731
        page.on("response", handler)
    try:
        res = await _count_page(page, holder, url, info, captured)
        if info["group_by"] and not res.get("error"):
            res["distinct"] = info["group_by"]
        return res
    finally:
        if handler:
            page.remove_listener("response", handler)


async def _count_page(page, holder: dict, url: str, info: dict, captured: list) -> dict:
    await _open(page, url)
    if not await _wait_servicenow(page, 60):
        return {"url": url, "count": None, "source": None, "error": "未能进入 ServiceNow 页面（可能需要重新登录）"}

    token = await _get_token(page, holder)

    rest_count = None
    rest_err = ""
    try:
        res = await page.evaluate(_JS_STATS, _stats_args(info, token))
        if res["status"] == 200:
            rest_count = _stats_count(res["text"], info["group_by"])
            if rest_count > 0:
                return {"url": url, "count": rest_count, "source": "rest"}
            # The stats API silently returns 0 when the query uses a field the API user can't read
            # (e.g. sys_tags), so a 0 is re-checked against what the page itself shows.
            status("REST 返回 0，用页面再确认…")
        else:
            status(f"REST 统计接口返回 {res['status']}，改用页面读取…")
            rest_err = f"统计接口返回 {res['status']}，页面也未能读到数字"
    except Exception as e:
        # Keep the raw reason in the progress log; the cell only gets a friendly message.
        status(f"REST 统计失败（{e}），改用页面读取…")
        rest_err = "统计接口请求失败，页面也未能读到数字"

    n = await _read_page_count(page, info, captured, tries=30 if rest_count is None else 20)
    if n is None and rest_count == 0:
        # A slow or stalled page load is the usual reason the page can't confirm a REST 0; load it once more.
        status("页面没有读到数字，重新加载后再试一次…")
        captured.clear()
        await _open(page, url)
        n = await _read_page_count(page, info, captured, tries=30)
    if info["group_by"] and n:
        # The page shows records, not distinct values, so it can't confirm (or replace) a distinct count.
        return {"url": url, "count": None, "source": None,
                "error": f"统计接口读不到这条链接的条件，无法按 {info['group_by']} 去重（页面显示 {n} 条记录）"}
    if n is not None:
        return {"url": url, "count": n, "source": "dom"}
    if rest_count is not None:
        # A REST 0 the page could not confirm may be wrong (e.g. an unreadable sys_tags condition).
        return {"url": url, "count": rest_count, "source": "rest", "unconfirmed": rest_count == 0}
    return {"url": url, "count": None, "source": None, "error": rest_err or "无法读取数量"}


async def _read_page_count(page, info: dict, captured: list, tries: int):
    """Read the count the page itself shows: classic lists (no title) via the gsft_main frame;
    Next Experience lists from the page's own GraphQL response, else the badge next to the title."""
    for attempt in range(tries):
        n = None
        try:
            if info["title"]:
                same_table = [c for c in captured if c["table"] == info["table"]]
                exact = [c for c in same_table if c["query"] == info["query"]]
                if exact:
                    return exact[-1]["count"]
                # A response for another query of this table may be left over from the previous page, so it
                # is only used when the page never sent one for this exact query.
                if same_table and attempt >= 5:
                    return same_table[-1]["count"]
                n = await page.evaluate(_JS_DOM, info["title"])
            else:
                for fr in page.frames:
                    if fr.name == "gsft_main" or "_list.do" in fr.url:
                        n = await fr.evaluate(_JS_CLASSIC)
                        if n is not None:
                            break
        except Exception:
            n = None
        if n is not None:
            return n
        await asyncio.sleep(1)
    return None


async def _capture_tiny_layout(resp, captured: list) -> None:
    """Record the layout of every saved list (getTinyListLayout) the page loads: its filter, title and table."""
    if "/api/now/graphql" not in resp.url:
        return
    try:
        req = json.loads(resp.request.post_data or "")
        body = await resp.json()
        reqs = req if isinstance(req, list) else [req]
        bodies = body if isinstance(body, list) else [body]
        for rq, bd in zip(reqs, bodies):
            if rq.get("operationName") != "nowRecordListConnected":
                continue
            layout = bd["data"]["GlideListLayout_Query"]["getTinyListLayout"]
            fixed = layout.get("fixedQuery") or ""
            query = layout.get("query") or ""
            captured.append({
                "table": (layout.get("layoutQuery") or {}).get("table") or "",
                "query": "^".join(q for q in (fixed, query) if q),
                "title": layout.get("listTitle") or "",
                "table_label": layout.get("tableLabel") or "",
            })
    except Exception:
        return


async def _capture_state_table(resp, list_id: str, found: dict) -> None:
    """Find the table of a Workspace list (state link) from what its page loads. found['menu'] is the table
    the list menu gives for this list id (exact); found['history'] is the title the page records for the
    visit, which is the table name for a list (a temporary copy of a list has an id the menu doesn't know)."""
    try:
        if "/api/now/uxf/databroker/exec" in resp.url:
            m = re.search(rf'"id":"{re.escape(list_id)}".{{0,300}}?"table":"([A-Za-z0-9_]+)"', await resp.text())
            if m:
                found["menu"] = m.group(1)
        elif "/api/now/ui/history" in resp.url and resp.request.method == "POST":
            nav = (json.loads(resp.request.post_data or "{}") or {}).get("navigator_history") or {}
            title = nav.get("title") or ""
            if list_id in (nav.get("url") or "") and re.match(r"^[a-z][a-z0-9_]{0,79}$", title):
                found["history"] = title
    except Exception:
        return


async def _resolve_one(page, url: str) -> dict:
    info = sn_query.parse_list_url(url)
    if info["kind"] == "statelist":
        return await _resolve_state(page, url, info)
    if info["kind"] != "savedlist":
        return {"url": url, "error": "不是已保存列表链接"}
    captured: list = []
    handler = lambda r: asyncio.create_task(_capture_tiny_layout(r, captured))  # noqa: E731
    page.on("response", handler)
    try:
        await _open(page, url)
        if not await _wait_servicenow(page, 60):
            return {"url": url, "error": "未能进入 ServiceNow 页面（可能需要重新登录）"}
        for _ in range(45):
            if captured:
                break
            await asyncio.sleep(1)
        if not captured:
            return {"url": url, "error": "页面没有返回列表信息（链接可能已失效或没有权限）"}
        layout = captured[-1]
        if not layout["table"]:
            return {"url": url, "error": "读到了列表，但无法确定它属于哪张表"}
        return {
            "url": url,
            "table": layout["table"],
            "query": layout["query"],
            "title": layout["title"] or layout["table_label"],
            "resolved_url": sn_query.build_url(
                "simplelist", info["host"], layout["table"], layout["query"], layout["title"], info["app_path"]
            ),
        }
    finally:
        page.remove_listener("response", handler)


async def _resolve_state(page, url: str, info: dict) -> dict:
    """A Workspace list link carries its filter in the address; only the table has to be read from the page."""
    if not info["query"]:
        return {"url": url, "error": "无法读取这条链接里的条件"}
    list_id = re.search(r"/list-id/([^/]+)/", urlparse(url).path).group(1)
    found: dict = {}
    handler = lambda r: asyncio.create_task(_capture_state_table(r, list_id, found))  # noqa: E731
    page.on("response", handler)
    try:
        await _open(page, url)
        if not await _wait_servicenow(page, 60):
            return {"url": url, "error": "未能进入 ServiceNow 页面（可能需要重新登录）"}
        for tick in range(45):
            if found.get("menu"):
                break
            await asyncio.sleep(1)
            if found.get("history") and tick >= 8:  # give the menu a few seconds to arrive, then settle for the title
                break
        table = found.get("menu") or found.get("history") or ""
        if not _NAME_RE.match(table):
            return {"url": url, "query": info["query"], "error": "读不到这条链接所属的表，请手动选择"}
        title = "临时列表"
        return {
            "url": url,
            "table": table,
            "query": info["query"],
            "title": title,
            "resolved_url": sn_query.build_url("simplelist", info["host"], table, info["query"], title),
        }
    finally:
        page.remove_listener("response", handler)


def _emit_result(res: dict) -> None:
    print(f"RESULT:{json.dumps(res, ensure_ascii=False)}", flush=True)


async def _rest_count_fast(page, token, info: dict, group_by: str | None = None):
    """One stats REST call on the page we're already on (no navigation). Returns the int count (may be 0),
    or None when the call can't be used (non-200 or malformed) so the caller falls back to the page read.
    `group_by` overrides the link's own ^GROUPBY ('' counts records)."""
    args = _stats_args(info, token, group_by)
    try:
        res = await page.evaluate(_JS_STATS, args)
    except Exception:
        return None
    if res["status"] != 200:
        return None
    try:
        return _stats_count(res["text"], args["groupBy"])
    except (ValueError, KeyError, TypeError):
        return None


_RECORD_PAGE = 500
_MAX_RECORDS = 5000


async def _fetch_records(page, token, info: dict, expected: int):
    """All (number, short_description) records of the list through the table API, plus the field the link
    groups by; (records, None) or (None, reason). Fails when fewer records come back than the stats count
    (e.g. an ACL hides some)."""
    records: list = []
    fields = ",".join(["number", "short_description", *([info["group_by"]] if info["group_by"] else [])])
    try:
        while len(records) < min(expected, _MAX_RECORDS):
            res = await page.evaluate(_JS_RECORDS, {
                "table": info["table"], "query": sn_query.split_group_by(info["query"])[0], "token": token,
                "offset": len(records), "limit": _RECORD_PAGE, "fields": fields,
            })
            if res["status"] != 200:
                return None, f"读取记录失败（接口返回 {res['status']}）"
            batch = json.loads(res["text"])["result"]
            if not batch:
                break
            records.extend(batch)
    except Exception as e:
        return None, f"读取记录失败（{type(e).__name__}）"
    if len(records) < expected:
        return None, f"只读到 {len(records)} 条记录，少于统计数 {expected}"
    return records, None


def _field_value(record: dict, field: str) -> str:
    value = record.get(field)
    if isinstance(value, dict):
        value = value.get("value")
    return str(value or "")


async def _apply_exclusions(page, token, info: dict, res: dict, terms: list) -> None:
    """Replace the REST count in `res` by the number of records whose customer is not in `terms`, and attach
    the classified records for review. When the records can't be read the count is left as is and flagged.
    For a distinct count (link with ^GROUPBY) the result is the number of distinct values among the records
    that are kept; the records themselves are not attached, as a correction by ticket doesn't map to it."""
    group_by = info["group_by"]
    # `count` of a distinct count is the number of values; the records to read are the rows behind them.
    total = await _rest_count_fast(page, token, info, group_by="") if group_by else res["count"]
    if not total:
        res.update(exclusion="skipped", note="读不到记录数，未应用客户排除")
        return
    if total > _MAX_RECORDS:
        res.update(exclusion="skipped", note=f"记录数超过 {_MAX_RECORDS}，未应用客户排除")
        return
    status("读取记录并按客户排除…")
    records, reason = await _fetch_records(page, token, info, total)
    if records is None:
        res.update(exclusion="skipped", note=f"{reason}，未应用客户排除")
        return
    items = sn_exclusions.classify(records, terms)
    if group_by:
        kept = {_field_value(r, group_by) for r, it in zip(records, items) if not it["excluded"]} - {""}
        res.update(
            exclusion="applied", count=len(kept),
            note=f"{sum(1 for i in items if i['excluded'])} / {len(items)} 条记录被客户排除，不提供明细",
        )
        return
    res.update(
        exclusion="applied", total=len(items), count=sum(1 for i in items if not i["excluded"]),
        items=items[: sn_exclusions.MAX_ITEMS],
    )
    if len(items) > sn_exclusions.MAX_ITEMS:
        res["note"] = f"明细只保留前 {sn_exclusions.MAX_ITEMS} 条，复核列表不完整"


async def cmd_count(urls: list[str], terms: list | None = None) -> None:
    from playwright.async_api import async_playwright

    automation_dir = ensure_automation_profile()
    _prepare_profile(automation_dir)
    async with async_playwright() as p:
        status("正在准备…")
        session = await _ensure_login(p, automation_dir, urls[0])
        if not session:
            error("登录超时，请重试并在弹出的 Edge 窗口中完成登录")
            return
        ctx, page, holder = session
        try:
            results: list = [None] * len(urls)

            # Fast pass: read each count straight from the stats REST API on the page we're already on,
            # without navigating to every list. A link on another ServiceNow instance, or one REST can't
            # confirm (0 / error, e.g. an unreadable sys_tags condition), is deferred to the page read below.
            token = await _get_token(page, holder)
            page_host = urlparse(page.url).netloc
            deferred: list = []
            for i, url in enumerate(urls):
                info = sn_query.parse_list_url(url)
                fast = None
                if token and info["table"] and urlparse(url).netloc == page_host:
                    status(f"正在快速读取 ({i + 1}/{len(urls)})…")
                    n = await _rest_count_fast(page, token, info)
                    if n is not None and n > 0:
                        fast = {"url": url, "count": n, "source": "rest"}
                        if info["group_by"]:
                            fast["distinct"] = info["group_by"]
                        if terms:
                            await _apply_exclusions(page, token, info, fast, terms)
                if fast is not None:
                    results[i] = fast
                    _emit_result(fast)
                else:
                    deferred.append((i, url))

            # Slow pass: links REST couldn't confirm are read from the list page (GraphQL / classic frame).
            for n, (i, url) in enumerate(deferred, 1):
                status(f"正在逐个确认 ({n}/{len(deferred)})…")
                res = await _count_one(page, holder, url)
                if terms and res.get("count"):
                    if res.get("source") == "rest":
                        # The page is still on this link's instance, so the table API works here too.
                        info = sn_query.parse_list_url(url)
                        await _apply_exclusions(page, await _get_token(page, holder), info, res, terms)
                    else:
                        res.update(exclusion="skipped", note="这个数字来自页面读取，无法按客户排除")
                results[i] = res
                _emit_result(res)

            ident = await _identity(page, holder, tries=5)
            if ident:
                print(f"IDENTITY:{json.dumps(ident, ensure_ascii=False)}", flush=True)
            await _save_session(ctx)
            done({"results": results})
        finally:
            try:
                await ctx.close()
            except Exception:
                pass


_JS_GET = """async ({path, token}) => {
    const headers = {'Accept': 'application/json'};
    if (token) headers['X-UserToken'] = token;
    const r = await fetch(path, {headers, credentials: 'same-origin'});
    return {status: r.status, text: await r.text()};
}"""

_NAME_RE = re.compile(r"^[A-Za-z0-9_]{1,80}$")


async def _get_json(page, token, path: str):
    try:
        res = await page.evaluate(_JS_GET, {"path": path, "token": token})
        return json.loads(res["text"]) if res["status"] == 200 else None
    except Exception:
        return None


async def _stats_names(page, token, table: str, field: str, values: list[str]) -> dict:
    """value -> display name for the records of <table> that use these values, from one grouped count."""
    qs = urlencode({
        "sysparm_query": f"{field}IN{','.join(values)}", "sysparm_group_by": field,
        "sysparm_count": "true", "sysparm_display_value": "all",
    })
    data = await _get_json(page, token, f"/api/now/stats/{table}?{qs}")
    out: dict = {}
    for row in (data or {}).get("result") or []:
        for g in row.get("groupby_fields") or []:
            if g.get("field") == field and g.get("value") and g.get("display_value"):
                out[g["value"]] = g["display_value"]
    return out


async def _lookup_names(page, token, table: str, targets: dict) -> dict:
    """Readable names for the fields and values a table's conditions use: the field labels, and the names
    of the people / records (reference fields) and choices they point at. Values that can't be named get ''
    so they are not asked for again."""
    meta = await _get_json(page, token, f"/api/now/ui/meta/{table}")
    cols = ((meta or {}).get("result") or {}).get("columns") or {}
    fields: dict = {}
    values: dict = {}
    for field, vals in targets.items():
        col = cols.get(field) or {}
        fields[field] = col.get("label") or field
        kind = col.get("type")
        if kind not in ("choice", "reference") and (col or not all(re.fullmatch(r"[0-9a-f]{32}", v) for v in vals)):
            continue
        found: dict = {}
        if kind == "choice":
            found = {str(c.get("value")): c.get("label") for c in col.get("choices") or [] if c.get("label")}
        left = [v for v in vals if v not in found]
        if left:
            found.update(await _stats_names(page, token, table, field, left))
        left = [v for v in vals if v not in found]
        ref = col.get("reference")
        shown = col.get("reference_display_field") or "name"
        if left and kind == "reference" and _NAME_RE.match(str(ref or "")) and _NAME_RE.match(shown):
            qs = urlencode({"sysparm_query": f"sys_idIN{','.join(left)}", "sysparm_fields": f"sys_id,{shown}", "sysparm_limit": len(left)})
            data = await _get_json(page, token, f"/api/now/table/{ref}?{qs}")
            for rec in (data or {}).get("result") or []:
                if rec.get("sys_id") and rec.get(shown):
                    found[rec["sys_id"]] = rec[shown]
        values[field] = {v: found.get(v, "") for v in vals}
    return {"kind": "names", "table": table, "fields": fields, "values": values}


async def cmd_names(specs: list[dict]) -> None:
    """Read the readable names behind the conditions of each {"table", "targets": {field: [values]}}."""
    from playwright.async_api import async_playwright

    automation_dir = ensure_automation_profile()
    _prepare_profile(automation_dir)
    async with async_playwright() as p:
        status("正在准备…")
        session = await _ensure_login(p, automation_dir, HOME_URL)
        if not session:
            error("登录超时，请重试并在弹出的 Edge 窗口中完成登录")
            return
        ctx, page, holder = session
        try:
            token = await _get_token(page, holder)
            for i, spec in enumerate(specs, 1):
                table = str(spec.get("table") or "")
                if not _NAME_RE.match(table):
                    continue
                status(f"正在读取名称 ({i}/{len(specs)})…")
                res = await _lookup_names(page, token, table, spec.get("targets") or {})
                print(f"RESULT:{json.dumps(res, ensure_ascii=False)}", flush=True)
            await _save_session(ctx)
            done({"tables": len(specs)})
        finally:
            try:
                await ctx.close()
            except Exception:
                pass


async def cmd_resolve(urls: list[str]) -> None:
    """Read the filter behind each Next Experience saved-list link (.../list/params/list-id/<id>/tiny-id/<tiny>)."""
    from playwright.async_api import async_playwright

    automation_dir = ensure_automation_profile()
    _prepare_profile(automation_dir)
    async with async_playwright() as p:
        status("正在准备…")
        session = await _ensure_login(p, automation_dir, urls[0])
        if not session:
            error("登录超时，请重试并在弹出的 Edge 窗口中完成登录")
            return
        ctx, page, holder = session
        try:
            results = []
            for i, url in enumerate(urls, 1):
                status(f"正在解析已保存列表 ({i}/{len(urls)})…")
                res = await _resolve_one(page, url)
                results.append(res)
                print(f"RESULT:{json.dumps(res, ensure_ascii=False)}", flush=True)
                if res.get("table") and _NAME_RE.match(res["table"]):
                    targets = sn_query.name_targets(sn_query.split_query(res.get("query") or "")[0])
                    if targets:
                        status("正在读取名称…")
                        token = await _get_token(page, holder)
                        names = await _lookup_names(page, token, res["table"], targets)
                        print(f"RESULT:{json.dumps(names, ensure_ascii=False)}", flush=True)

            ident = await _identity(page, holder, tries=5)
            if ident:
                print(f"IDENTITY:{json.dumps(ident, ensure_ascii=False)}", flush=True)
            await _save_session(ctx)
            done({"results": results})
        finally:
            try:
                await ctx.close()
            except Exception:
                pass


async def cmd_login() -> None:
    from playwright.async_api import async_playwright

    automation_dir = ensure_automation_profile()
    _prepare_profile(automation_dir)
    async with async_playwright() as p:
        status("正在准备…")
        session = await _ensure_login(p, automation_dir, HOME_URL)
        if not session:
            error("登录超时，请重试并在弹出的 Edge 窗口中完成登录")
            return
        ctx, page, holder = session
        try:
            status("正在读取用户信息…")
            ident = await _identity(page, holder)
            if not ident:
                error("已登录，但无法读取当前用户信息")
                return
            print(f"IDENTITY:{json.dumps(ident, ensure_ascii=False)}", flush=True)
            await _save_session(ctx)
            done(ident)
        finally:
            try:
                await ctx.close()
            except Exception:
                pass


def main() -> None:
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    try:
        if cmd == "login":
            asyncio.run(cmd_login())
        elif cmd == "count" and len(sys.argv) >= 3:
            if sys.argv[2] == "--file":
                with open(sys.argv[3], encoding="utf-8") as f:
                    data = json.load(f)
                # A plain list of urls, or {"urls": [...], "exclusion_terms": [...]}.
                urls = data["urls"] if isinstance(data, dict) else data
                terms = data.get("exclusion_terms") if isinstance(data, dict) else None
            else:
                urls, terms = sys.argv[2:], None
            if not urls:
                error("没有需要读取的链接")
                sys.exit(2)
            asyncio.run(cmd_count(urls, terms))
        elif cmd == "resolve" and len(sys.argv) >= 4 and sys.argv[2] == "--file":
            with open(sys.argv[3], encoding="utf-8") as f:
                urls = json.load(f)
            if not urls:
                error("没有需要解析的链接")
                sys.exit(2)
            asyncio.run(cmd_resolve(urls))
        elif cmd == "names" and len(sys.argv) >= 4 and sys.argv[2] == "--file":
            with open(sys.argv[3], encoding="utf-8") as f:
                specs = json.load(f)
            if not specs:
                error("没有需要读取名称的条件")
                sys.exit(2)
            asyncio.run(cmd_names(specs))
        else:
            error("Usage: servicenow_worker.py count <url>... | count --file <json> | resolve --file <json> | names --file <json> | login")
            sys.exit(2)
    except Exception as e:
        error(f"{type(e).__name__}: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
