#!/usr/bin/env python3
"""Google Sheet helper for the Bluesky restore-and-post workflow.

Env:  GSHEET_SA_JSON  (service-account JSON, from the GitHub secret)
      SHEET_ID        (defaults to your sheet)
      RETRY_FAILED    ("true" = also retry videos whose status is failed)

CLI:
  sheets.py assign [--limit N]   assign the next free Creator to every 'logged in'
                                 account (run ONCE, in the prepare job - not parallel safe)
  sheets.py show USERNAME        print the creator + pending videos for one account
"""
import argparse, json, os, sys, time
import gspread
from google.oauth2.service_account import Credentials

SHEET_ID = os.environ.get("SHEET_ID", "1z0vvEOO8IVtwT38kM8Tkhvd81SaOMz6nU8HtvnHqoWQ")
SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
RETRY_FAILED = os.environ.get("RETRY_FAILED", "false").lower() == "true"


def norm_user(u):
    return (u or "").strip().lstrip("@").lower()


def open_book():
    info = json.loads(os.environ["GSHEET_SA_JSON"])
    gc = gspread.authorize(Credentials.from_service_account_info(info, scopes=SCOPES))
    return gc.open_by_key(SHEET_ID)


def retry(fn, *a, **kw):
    for i in range(6):
        try:
            return fn(*a, **kw)
        except gspread.exceptions.APIError as e:
            if i == 5:
                raise
            time.sleep(5 * (i + 1))  # quota / transient errors


def table(ws):
    vals = retry(ws.get_all_values)
    hdr = [h.strip() for h in vals[0]]
    return hdr, vals[1:]


def col(ws, hdr, name):
    """1-based column number, creating the column if missing."""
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


def is_pending(status):
    s = status.strip().lower()
    return s == "" or (RETRY_FAILED and s == "failed")


def pending_for(vrows, vhdr, creator_path):
    out = []
    for r in vrows:
        if cell(r, vhdr, "creator_path") == creator_path and cell(r, vhdr, "watch_url") \
                and is_pending(cell(r, vhdr, "status")):
            out.append({k: cell(r, vhdr, k) for k in
                        ("creator_path", "video_id", "title", "description", "hashtags", "watch_url")})
    return out


def cmd_assign(limit):
    book = open_book()
    cws, vws, kws = book.worksheet("Creators"), book.worksheet("Videos"), book.worksheet("Credentials")
    chdr, crows = table(cws)
    vhdr, vrows = table(vws)
    khdr, krows = table(kws)
    cstat = col(cws, chdr, "status")
    col(vws, vhdr, "status")

    users = [norm_user(cell(r, khdr, "username")) for r in krows
             if cell(r, khdr, "status").lower() == "logged in" and cell(r, khdr, "username")]
    if limit:
        users = users[:limit]

    owner = {}   # creator row index -> username that owns it
    for i, r in enumerate(crows):
        s = cell(r, chdr, "status")
        if s.lower().startswith(("assigned:", "done:")):
            owner[i] = norm_user(s.split(":", 1)[1])

    updates = []
    for u in users:
        mine = next((i for i, o in owner.items() if o == u), None)
        if mine is not None and pending_for(vrows, vhdr, cell(crows[mine], chdr, "creator_path")):
            print(f"{u}: keeps creator {cell(crows[mine], chdr, 'creator_path')}")
            continue
        free = next((i for i, r in enumerate(crows)
                     if i not in owner and cell(r, chdr, "status") == ""
                     and pending_for(vrows, vhdr, cell(r, chdr, "creator_path"))), None)
        if free is None:
            print(f"{u}: NO free creator with pending videos")
            continue
        owner[free] = u
        updates.append({"range": gspread.utils.rowcol_to_a1(free + 2, cstat), "values": [[f"assigned:{u}"]]})
        print(f"{u}: assigned creator {cell(crows[free], chdr, 'creator_path')}")
    if updates:
        retry(cws.batch_update, updates)


def creator_for(username):
    """-> (creator_path, [pending videos]) for the creator assigned to this username."""
    book = open_book()
    chdr, crows = table(book.worksheet("Creators"))
    vhdr, vrows = table(book.worksheet("Videos"))
    u = norm_user(username)
    for r in crows:
        s = cell(r, chdr, "status")
        if s.lower().startswith("assigned:") and norm_user(s.split(":", 1)[1]) == u:
            path = cell(r, chdr, "creator_path")
            return path, pending_for(vrows, vhdr, path)
    return None, []


def set_video_status(video_id, creator_path, status):
    book = open_book()
    vws = book.worksheet("Videos")
    vhdr, vrows = table(vws)
    scol = col(vws, vhdr, "status")
    for i, r in enumerate(vrows):
        if cell(r, vhdr, "video_id") == video_id and cell(r, vhdr, "creator_path") == creator_path:
            retry(vws.update_cell, i + 2, scol, status)
            return True
    return False


def mark_creator_done(creator_path, username):
    book = open_book()
    cws = book.worksheet("Creators")
    chdr, crows = table(cws)
    scol = col(cws, chdr, "status")
    for i, r in enumerate(crows):
        if cell(r, chdr, "creator_path") == creator_path:
            retry(cws.update_cell, i + 2, scol, f"done:{norm_user(username)}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("assign"); a.add_argument("--limit", type=int, default=0)
    s = sub.add_parser("show"); s.add_argument("username")
    args = ap.parse_args()
    if args.cmd == "assign":
        cmd_assign(args.limit)
    else:
        p, v = creator_for(args.username)
        print(json.dumps({"creator": p, "pending": len(v), "videos": v}, indent=1))
