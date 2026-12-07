#!/usr/bin/env python3
"""Set a Bluesky profile from the Google Sheet row: avatar, display name, bio, pronouns.

Runs on the runner AFTER the emulator login succeeded and BEFORE the session backup is packed.
Uses the AT Protocol directly (no UI automation), so it is far more reliable than tapping
through the app. Standard library only (Pillow is used if present, to shrink big avatars).

Env:
  BSKY_USER            handle / email of the account (set by csvtool.py get)
  BSKY_PASS            password (falls back to BSKY_PASSWORD, then the sheet's password column)
  PRONOUNS             default "she/her"
  PROFILE_CSV          optional path to the pulled Credentials CSV (auto-detected otherwise)
Sheet columns used (case-insensitive): display_name, bio, avatar_url
Empty cells are skipped, so nothing existing is blanked out.
"""
import csv
import glob
import io
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

LOG = "screenshots/profile_log.txt"
STATUS = "screenshots/profile_status.txt"
UA = "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 Chrome/120 Mobile Safari/537.36"
MAX_BLOB = 950_000  # Bluesky avatar limit is 1,000,000 bytes


def log(msg):
    print(msg, flush=True)
    os.makedirs("screenshots", exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(msg + "\n")


def finish(status, code=0):
    os.makedirs("screenshots", exist_ok=True)
    with open(STATUS, "w", encoding="utf-8") as f:
        f.write(status)
    log("profile status: " + status)
    sys.exit(code)


def http(method, url, body=None, headers=None, raw=False):
    h = {"User-Agent": UA}
    h.update(headers or {})
    data = None
    if body is not None:
        if isinstance(body, (bytes, bytearray)):
            data = bytes(body)
        else:
            data = json.dumps(body).encode()
            h.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            payload = r.read()
            return payload if raw else json.loads(payload or b"{}")
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read())
        except Exception:
            err = {}
        raise RuntimeError(f"{err.get('error', 'HTTP')} {e.code}: {err.get('message', '')}".strip())


def find_row(user):
    paths = [os.environ.get("PROFILE_CSV", "")] + sorted(glob.glob("blueskyworkflow/*.csv")) + sorted(glob.glob("*.csv"))
    u = (user or "").strip().lower()
    for p in paths:
        if not p or not os.path.isfile(p):
            continue
        with open(p, newline="", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                row = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
                if u and any(v.lower() == u for v in row.values()):
                    return row
    return None


def shrink(img_bytes):
    """Return (bytes, mime). Re-encode with Pillow when too big or unsupported."""
    mime = None
    if img_bytes[:3] == b"\xff\xd8\xff":
        mime = "image/jpeg"
    elif img_bytes[:8] == b"\x89PNG\r\n\x1a\n":
        mime = "image/png"
    if mime and len(img_bytes) <= MAX_BLOB:
        return img_bytes, mime
    try:
        from PIL import Image
    except ImportError:
        raise RuntimeError("avatar is too big or not jpeg/png and Pillow is not installed")
    im = Image.open(io.BytesIO(img_bytes)).convert("RGB")
    side = min(im.size)  # square centre crop
    l, t = (im.width - side) // 2, (im.height - side) // 2
    im = im.crop((l, t, l + side, t + side))
    for size, q in ((1000, 90), (800, 85), (640, 80), (512, 75), (400, 70)):
        out = io.BytesIO()
        im.resize((min(size, side), min(size, side))).save(out, "JPEG", quality=q)
        if out.tell() <= MAX_BLOB:
            return out.getvalue(), "image/jpeg"
    raise RuntimeError("could not shrink avatar under 1 MB")


def main():
    user = os.environ.get("BSKY_USER", "").strip()
    if not user:
        finish("skipped - BSKY_USER not set", 1)
    row = find_row(user)
    if not row:
        finish("skipped - account row not found in sheet CSV", 1)

    password = os.environ.get("BSKY_PASS") or os.environ.get("BSKY_PASSWORD") or row.get("password", "")
    if not password:
        finish("failed - no password available", 1)

    display_name = row.get("display_name", "")
    bio = row.get("bio", "")
    avatar_url = row.get("avatar_url", "")
    pronouns = os.environ.get("PRONOUNS", "she/her")
    log(f"row found. display_name={'yes' if display_name else 'no'} bio={'yes' if bio else 'no'} avatar_url={'yes' if avatar_url else 'no'}")

    # 1) log in over the API (separate from the emulator session; does not log the app out)
    try:
        s = http("POST", "https://bsky.social/xrpc/com.atproto.server.createSession",
                 {"identifier": user, "password": password})
    except RuntimeError as e:
        finish(f"failed - api login: {e}", 1)
    jwt, did = s["accessJwt"], s["did"]
    pds = "https://bsky.social"
    for svc in (s.get("didDoc") or {}).get("service", []):
        if svc.get("id", "").endswith("#atproto_pds"):
            pds = svc["serviceEndpoint"].rstrip("/")
    auth = {"Authorization": "Bearer " + jwt}
    log(f"api login ok ({did}) pds={pds}")

    # 2) existing profile record (keep banner, pinned post, labels ...)
    record, swap = {"$type": "app.bsky.actor.profile"}, None
    try:
        q = urllib.parse.urlencode({"repo": did, "collection": "app.bsky.actor.profile", "rkey": "self"})
        cur = http("GET", f"{pds}/xrpc/com.atproto.repo.getRecord?{q}", headers=auth)
        record, swap = cur["value"], cur.get("cid")
        record.setdefault("$type", "app.bsky.actor.profile")
    except RuntimeError as e:
        log(f"no existing profile record ({e}); creating one")

    # 3) avatar
    if avatar_url:
        try:
            img = http("GET", avatar_url, raw=True)
            img, mime = shrink(img)
            up = http("POST", f"{pds}/xrpc/com.atproto.repo.uploadBlob", img,
                      headers=dict(auth, **{"Content-Type": mime}))
            record["avatar"] = up["blob"]
            log(f"avatar uploaded ({len(img)} bytes, {mime})")
        except Exception as e:
            log(f"avatar FAILED: {e}")
            record["_avatar_failed"] = True

    failed_avatar = record.pop("_avatar_failed", False)

    # 4) text fields (limits: name 64, bio 256, pronouns 20 characters)
    if display_name:
        record["displayName"] = display_name[:64]
    if bio:
        record["description"] = bio[:256]
    if pronouns:
        record["pronouns"] = pronouns[:20]

    # 5) save
    body = {"repo": did, "collection": "app.bsky.actor.profile", "rkey": "self", "record": record}
    if swap:
        body["swapRecord"] = swap
    try:
        http("POST", f"{pds}/xrpc/com.atproto.repo.putRecord", body, headers=auth)
    except RuntimeError as e:
        finish(f"failed - save profile: {e}", 1)
    log("profile record saved")

    # 6) verify
    try:
        p = http("GET", "https://public.api.bsky.app/xrpc/app.bsky.actor.getProfile?actor=" + did)
        log(f"verify: name='{p.get('displayName','')}' avatar={'yes' if p.get('avatar') else 'no'} "
            f"bio_len={len(p.get('description',''))} pronouns='{p.get('pronouns','')}'")
    except Exception as e:
        log(f"verify skipped: {e}")

    finish("profile saved - avatar failed" if failed_avatar else "profile saved", 0)


if __name__ == "__main__":
    main()
