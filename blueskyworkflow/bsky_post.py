#!/usr/bin/env python3
"""Post the assigned creator's videos from the Google Sheet on the restored Bluesky account.

Usage:  bsky_post.py <out_dir>
Env:    BSKY_USER (set by csvtool), GSHEET_SA_JSON, MAX_VIDEOS (0 = all), RETRY_FAILED
Runs inside the emulator session (adb must see the device).
"""
import os, re, subprocess, sys, time, glob, json
import xml.etree.ElementTree as ET
import sheets

PKG = "xyz.blueskyweb.app"
OUT = sys.argv[1] if len(sys.argv) > 1 else "screenshots"
USER = os.environ.get("BSKY_USER", "")
MAX_VIDEOS = int(os.environ.get("MAX_VIDEOS", "0") or 0)
LIMIT = 300                       # Bluesky post text limit
MAX_BYTES = 95 * 1024 * 1024      # Bluesky video limit is 100 MB
os.makedirs(OUT, exist_ok=True)
os.makedirs("videos", exist_ok=True)


def log(*a):
    print("[post]", *a, flush=True)


# ---------------------------------------------------------------- adb / ui helpers
def adb(*args, timeout=60):
    return subprocess.run(["adb", *args], capture_output=True, text=True, timeout=timeout).stdout


def shot(name):
    with open(f"{OUT}/{name}.png", "wb") as f:
        f.write(subprocess.run(["adb", "exec-out", "screencap", "-p"], capture_output=True, timeout=30).stdout)


def dump(save_as=None):
    for _ in range(3):
        adb("shell", "uiautomator", "dump", "/sdcard/ui.xml", timeout=40)
        x = adb("exec-out", "cat", "/sdcard/ui.xml", timeout=20)
        if "<hierarchy" in x:
            if save_as:
                open(f"{OUT}/{save_as}.xml", "w").write(x)
            try:
                return ET.fromstring(x[x.index("<hierarchy"):])
            except ET.ParseError:
                pass
        time.sleep(1)
    return None


def find(root, pat, fields=("text", "content-desc", "resource-id")):
    if root is None:
        return []
    rx = re.compile(pat)
    return [n for n in root.iter("node") if any(rx.search(n.get(f) or "") for f in fields)]


def center(n):
    x1, y1, x2, y2 = map(int, re.findall(r"\d+", n.get("bounds")))
    return (x1 + x2) // 2, (y1 + y2) // 2


def tap(n):
    x, y = center(n)
    adb("shell", "input", "tap", str(x), str(y))


def wait_for(pat, timeout=30, **kw):
    end = time.time() + timeout
    while time.time() < end:
        root = dump()
        hits = find(root, pat, **kw)
        if hits:
            return hits
        allow_permissions(root)
        time.sleep(1.5)
    return []


def allow_permissions(root):
    for n in find(root, r"permission_allow_(foreground_button|all_button)|^Allow$|^While using the app$"):
        tap(n)
        time.sleep(1)
        return True
    return False


# ---------------------------------------------------------------- caption
def ascii_clean(s):
    s = (s or "").replace("\r", "").replace("@", "")
    return re.sub(r"[ \t]+", " ", s.encode("ascii", "ignore").decode()).strip()


def norm_tags(raw):
    out = []
    for t in re.split(r"[,\s]+", ascii_clean(raw)):
        t = "#" + re.sub(r"[^\w]", "", t.lstrip("#"))
        if len(t) > 1 and t.lower() not in [x.lower() for x in out]:
            out.append(t)
    return out


def build_caption(title, desc, tags_raw):
    t, d = ascii_clean(title).replace("\n", " "), ascii_clean(desc).replace("\n", " ")
    tags = norm_tags(tags_raw)
    join = lambda t, d, g: "\n\n".join(x for x in (t, d, " ".join(g)) if x)
    c = join(t, d, tags)
    if len(c) <= LIMIT:
        return c
    room = LIMIT - len(join(t, "", tags)) - 2
    if room > 20:
        c = join(t, d[:room - 3].rstrip() + "...", tags)
    else:
        c = join(t, "", tags)
    while len(c) > LIMIT and tags:      # still too long: drop trailing hashtags
        tags.pop()
        c = join(t, "", tags)
    return c[:LIMIT]


def type_text(text):
    special = set("\\'\"`$&|;<>()*?~!#{}[]^%")
    for li, line in enumerate(text.split("\n")):
        if li:
            adb("shell", "input", "keyevent", "66")
        for i in range(0, len(line), 30):
            chunk = "".join("\\" + ch if ch in special else ch for ch in line[i:i + 30]).replace(" ", "%s")
            adb("shell", "input", "text", chunk)


# ---------------------------------------------------------------- video file
def download(v):
    for old in glob.glob("videos/*"):
        os.remove(old)
    path = f"videos/{v['video_id']}.mp4"
    r = subprocess.run(["yt-dlp", "-f", "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/b", "--merge-output-format", "mp4",
                        "--no-playlist", "-o", path, v["watch_url"]], capture_output=True, text=True, timeout=600)
    if r.returncode != 0 or not os.path.exists(path):
        raise RuntimeError("download failed: " + (r.stderr or r.stdout)[-300:])
    if os.path.getsize(path) > MAX_BYTES:
        small = path + ".small.mp4"
        subprocess.run(["ffmpeg", "-y", "-i", path, "-vf", "scale=-2:720", "-c:v", "libx264", "-crf", "30",
                        "-c:a", "aac", "-b:a", "96k", small], capture_output=True, timeout=900)
        if os.path.exists(small) and os.path.getsize(small) < MAX_BYTES:
            os.replace(small, path)
        else:
            raise RuntimeError("video larger than 100 MB even after re-encode")
    return path


def push_video(path):
    adb("shell", "rm", "-rf", "/sdcard/Movies/*", "/sdcard/DCIM/*", "/sdcard/Download/*.mp4")
    adb("shell", "mkdir", "-p", "/sdcard/Movies")
    adb("push", path, "/sdcard/Movies/post.mp4", timeout=300)
    adb("shell", "am", "broadcast", "-a", "android.intent.action.MEDIA_SCANNER_SCAN_FILE",
        "-d", "file:///sdcard/Movies/post.mp4")
    time.sleep(4)


# ---------------------------------------------------------------- the actual post
def post_one(v, idx):
    caption = build_caption(v["title"], v["description"], v["hashtags"])
    path = download(v)
    push_video(path)
    adb("shell", "am", "force-stop", PKG)
    adb("shell", "monkey", "-p", PKG, "-c", "android.intent.category.LAUNCHER", "1")
    time.sleep(6)

    fab = wait_for(r"(?i)new post|compose", 45, fields=("content-desc", "text"))
    if not fab:
        raise RuntimeError("home screen / New post button not found")
    tap(fab[0]); time.sleep(2)

    box = wait_for(r"EditText", 20, fields=("class",))
    if not box:
        raise RuntimeError("composer text box not found")
    tap(box[0]); time.sleep(1)
    type_text(caption)
    adb("shell", "input", "keyevent", "111")  # ESC: hide keyboard so the toolbar is visible
    time.sleep(1)

    vid = wait_for(r"(?i)(add|select).{0,12}video|^video$|gallery|photo", 15, fields=("content-desc", "text"))
    if not vid:
        shot(f"fail_{idx}_toolbar"); dump(f"fail_{idx}_toolbar")
        raise RuntimeError("add-video button not found")
    tap(vid[0]); time.sleep(3)

    thumb = wait_for(r"icon_thumbnail|(?i)^video", 20, fields=("resource-id", "content-desc"))
    if not thumb:
        shot(f"fail_{idx}_picker"); dump(f"fail_{idx}_picker")
        raise RuntimeError("video picker has no items")
    tap(thumb[0]); time.sleep(2)
    for n in find(dump(), r"(?i)^(add|done|select)$"):     # multi-select pickers need confirm
        tap(n); break

    # wait for video processing, then Post becomes enabled
    end, post_btn = time.time() + 240, None
    while time.time() < end:
        root = dump()
        busy = find(root, r"(?i)(processing|uploading|compressing)")
        btns = [n for n in find(root, r"(?i)^(post|publish post)$") if n.get("enabled") == "true"]
        if btns and not busy:
            post_btn = btns[0]; break
        time.sleep(3)
    if not post_btn:
        shot(f"fail_{idx}_notready"); dump(f"fail_{idx}_notready")
        raise RuntimeError("Post button never became ready (video still processing or rejected)")
    shot(f"before_post_{idx}")
    tap(post_btn)

    # success = composer closes with no error text
    end = time.time() + 180
    while time.time() < end:
        time.sleep(4)
        root = dump()
        if find(root, r"(?i)something went wrong|failed|too long|exceeds|couldn't|could not|unable"):
            shot(f"fail_{idx}_error"); dump(f"fail_{idx}_error")
            raise RuntimeError("Bluesky showed an error after Post")
        if not find(root, r"(?i)^(post|publish post)$") and not find(root, r"EditText", fields=("class",)):
            shot(f"posted_{idx}")
            return
    shot(f"fail_{idx}_timeout")
    raise RuntimeError("composer did not close after Post")


def main():
    if not USER:
        log("BSKY_USER not set"); return 1
    for p in ("READ_MEDIA_VIDEO", "READ_MEDIA_IMAGES", "READ_EXTERNAL_STORAGE", "POST_NOTIFICATIONS"):
        adb("shell", "pm", "grant", PKG, f"android.permission.{p}")

    creator, vids = sheets.creator_for(USER)
    if not creator:
        log(f"{USER}: no creator assigned in the sheet - nothing to post"); return 0
    if MAX_VIDEOS:
        vids = vids[:MAX_VIDEOS]
    log(f"{USER}: creator {creator}, {len(vids)} video(s) to post")

    summary = {"user": USER, "creator": creator, "posted": 0, "failed": 0}
    for i, v in enumerate(vids, 1):
        log(f"[{i}/{len(vids)}] {v['video_id']} {v['watch_url']}")
        try:
            post_one(v, i)
            sheets.set_video_status(v["video_id"], creator, "posted")
            summary["posted"] += 1
        except Exception as e:
            log("FAILED:", e)
            sheets.set_video_status(v["video_id"], creator, "failed")
            summary["failed"] += 1
    if not [x for x in sheets.creator_for(USER)[1]]:
        sheets.mark_creator_done(creator, USER)
    json.dump(summary, open(f"{OUT}/post_summary.json", "w"))
    log("summary", summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
