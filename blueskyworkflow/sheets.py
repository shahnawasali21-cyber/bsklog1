#!/usr/bin/env python3
"""Google Sheet helper for the Bluesky restore-and-post workflow.

Assignment is stored in a column named "assigned":
  Credentials tab -> assigned = creator_path (e.g. /users/kyliedesire1)   (one per bluesky account)
  Creators tab    -> assigned = bluesky username that owns this creator
The "status" columns of Creators/Credentials are NOT touched.
Videos tab: "status" column (added automatically) = posted / failed; empty = not posted yet.

Env:  GSHEET_SA_JSON, SHEET_ID, RETRY_FAILED (true = also retry failed videos)

CLI:
  sheets.py assign [--limit N] [--user USERNAME]
  sheets.py show USERNAME

Google allows ~60 read requests/minute per user, so this file keeps reads to a minimum
(5 per load) and waits + retries automatically on 429 quota errors.
"""
import argparse, json, os, random, time
import gspread
from google.oauth2.service_account import Credentials

SHEET_ID = os.environ.get("SHEET_ID", "1z0vvEOO8IVtwT38kM8Tkhvd81SaOMz6nU8HtvnHqoWQ")
SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
RETRY_FAILED = os.environ.get("RETRY_FAILED", "false").lower() == "true"
A = "assigned"
_CACHE = {}   # Videos worksheet + status column number, filled by load()


def norm_user(u):
    return (u or "").strip().lstrip("@").lower()


def retry(fn, *a, **kw):
    """Run a Sheets call; on quota (429) / server errors wait and try again (up to ~5 min)."""
    delay = 15
    for i in range(8):
        try:
            return fn(*a, **kw)
        except gspread.exceptions.APIError as e:
            code = getattr(getattr(e, "response", None), "status_code", 0)
            if code not in (429, 500, 502, 503, 504) or i == 7:
                raise
            print(f"[sheets] HTTP {code}, waiting {delay}s then retrying", flush=True)
            time.sleep(delay + random.random() * 5)
            delay = min(delay + 15, 60)


def open_book():
    info = json.loads(os.environ["GSHEET_SA_JSON"])
    gc = gspread.authorize(Credentials.from_service_account_info(info, scopes=SCOPES))
    return retry(gc.open_by_key, SHEET_ID)


def table(ws):
    vals = retry(ws.get_all_values)
    return [h.strip() for h in vals[0]], vals[1:]


def col(ws, hdr, name):
    """1-based column number; creates the column header if missing."""
    if name in hdr:
        return hdr.index(name) + 1
    n = len(hdr) + 1
    if n > ws.col_count:
        retry(ws.add_cols, 1)
    retry(ws.update_cell, 1, n, name)
    hdr.append(name)
    return n


def cell(row, hdr, name):
    i = hdr.index(name) if name in hdr else -1
    return row[i].strip() if 0 <= i < len(row) else ""


def load():
    """Read Credentials, Creators, Videos once (5 read requests total)."""
    book = open_book()
    wss = {w.title: w for w in retry(book.worksheets)}
    d = {}
    for name in ("Credentials", "Creators", "Videos"):
        ws = wss[name]
        hdr, rows = table(ws)
        d[name] = (ws, hdr, rows)
    vws, vhdr, _ = d["Videos"]
    _CACHE["vws"], _CACHE["scol"] = vws, col(vws, vhdr, "status")
    return d


def is_pending(status):
    s = status.strip().lower()
    return s == "" or (RETRY_FAILED and s == "failed")


def pending_for(vrows, vhdr, creator_path):
    out = []
    for i, r in enumerate(vrows):
        if cell(r, vhdr, "creator_path") == creator_path and cell(r, vhdr, "watch_url") \
                and is_pending(cell(r, vhdr, "status")):
            v = {k: cell(r, vhdr, k) for k in
                 ("creator_path", "video_id", "title", "description", "hashtags", "watch_url")}
            v["_row"] = i + 2          # sheet row number, so the status write needs no re-read
            out.append(v)
    return out


def cmd_assign(limit=0, only_user=None, data=None):
    d = data or load()
    cws, chdr, crows = d["Creators"]
    kws, khdr, krows = d["Credentials"]
    _, vhdr, vrows = d["Videos"]
    c_as, k_as = col(cws, chdr, A), col(kws, khdr, A)

    if only_user:
        users = [norm_user(only_user)]
    else:
        users = [norm_user(cell(r, khdr, "username")) for r in krows
                 if cell(r, khdr, "status").lower() == "logged in" and cell(r, khdr, "username")]
        if limit:
            users = users[:limit]

    owner = {}   # creator_path -> username
    for r in crows:
        if cell(r, chdr, A):
            owner[cell(r, chdr, "creator_path")] = norm_user(cell(r, chdr, A))
    acct = {}    # username -> creator_path
    for r in krows:
        if cell(r, khdr, A):
            acct[norm_user(cell(r, khdr, "username"))] = cell(r, khdr, A)
            owner.setdefault(cell(r, khdr, A), norm_user(cell(r, khdr, "username")))

    cupd, kupd = [], []
    for u in users:
        cur = acct.get(u)
        if cur and pending_for(vrows, vhdr, cur):
            print(f"{u}: keeps {cur}")
            new = cur
        else:
            new = next((cell(r, chdr, "creator_path") for r in crows
                        if cell(r, chdr, "creator_path") and cell(r, chdr, "creator_path") not in owner
                        and pending_for(vrows, vhdr, cell(r, chdr, "creator_path"))), None)
            if not new:
                print(f"{u}: NO free creator with pending videos")
                continue
            print(f"{u}: assigned {new}")
            owner[new] = u
            acct[u] = new
        for i, r in enumerate(crows):
            if cell(r, chdr, "creator_path") == new and cell(r, chdr, A) != u:
                cupd.append({"range": gspread.utils.rowcol_to_a1(i + 2, c_as), "values": [[u]]})
        for i, r in enumerate(krows):
            if norm_user(cell(r, khdr, "username")) == u and cell(r, khdr, A) != new:
                kupd.append({"range": gspread.utils.rowcol_to_a1(i + 2, k_as), "values": [[new]]})
    if cupd:
        retry(cws.batch_update, cupd)
    if kupd:
        retry(kws.batch_update, kupd)


def creator_for(username):
    """-> (creator_path, pending videos). Assigns a creator on the fly if the account has none."""
    u = norm_user(username)
    path = ""
    for attempt in range(2):
        d = load()
        _, khdr, krows = d["Credentials"]
        _, vhdr, vrows = d["Videos"]
        path = next((cell(r, khdr, A) for r in krows if norm_user(cell(r, khdr, "username")) == u), "")
        pend = pending_for(vrows, vhdr, path) if path else []
        if path and pend:
            return path, pend
        if attempt == 0:
            cmd_assign(only_user=u, data=d)   # none assigned yet, or current creator has nothing left
    return (path or None), []


def set_video_status(video_id, creator_path, status, row=None):
    """One write when the row number is known (it is, for videos from creator_for)."""
    if row and _CACHE.get("vws"):
        retry(_CACHE["vws"].update_cell, row, _CACHE["scol"], status)
        return True
    d = load()
    vws, vhdr, vrows = d["Videos"]
    for i, r in enumerate(vrows):
        if cell(r, vhdr, "video_id") == video_id and cell(r, vhdr, "creator_path") == creator_path:
            retry(vws.update_cell, i + 2, _CACHE["scol"], status)
            return True
    return False


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("assign"); a.add_argument("--limit", type=int, default=0); a.add_argument("--user")
    s = sub.add_parser("show"); s.add_argument("username")
    args = ap.parse_args()
    if args.cmd == "assign":
        cmd_assign(args.limit, args.user)
    else:
        p, v = creator_for(args.username)
        print(json.dumps({"creator": p, "pending": len(v), "videos": v}, indent=1))
