#!/usr/bin/env python3
"""Post the assigned creator's videos from the Google Sheet on the restored Bluesky account.

Per video:  download (RedGifs API, fallback yt-dlp) -> push to emulator -> Bluesky composer ->
            Post -> delete the temporary files -> write posted/failed to the sheet.

Usage:  bsky_post.py <out_dir>
Env:    BSKY_USER, GSHEET_SA_JSON, MAX_VIDEOS (0 = all), RETRY_FAILED
Every important screen is saved to <out_dir> as step_*.png + step_*.xml for debugging.
"""
import os, re, subprocess, sys, time, glob, json
import xml.etree.ElementTree as ET
import requests
import sheets

PKG = "xyz.blueskyweb.app"
OUT = sys.argv[1] if len(sys.argv) > 1 else "screenshots"
USER = os.environ.get("BSKY_USER", "")
MAX_VIDEOS = int(os.environ.get("MAX_VIDEOS", "0") or 0)
LIMIT = 300                       # Bluesky post text limit
MAX_BYTES = 95 * 1024 * 1024      # Bluesky video limit is 100 MB
RG_API = "https://api.redgifs.com/v2"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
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
                open(f"{OUT}/{save_as}.xml", "w", encoding="utf-8").write(x)
            try:
                return ET.fromstring(x[x.index("<hierarchy"):])
            except ET.ParseError:
                pass
        time.sleep(1)
    return None


def snap(name):
    """screenshot + UI dump, for debugging selectors"""
    shot(name)
    return dump(name)


def find(root, pat, fields=("text", "content-desc", "resource-id")):
    """all nodes where any of `fields` matches regex `pat` (case-insensitive)"""
    if root is None:
        return []
    rx = re.compile(pat, re.I)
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


def list_buttons(root):
    """log every labelled button so a wrong selector can be fixed from the log alone"""
    seen = []
    for n in (root.iter("node") if root is not None else []):
        d, t, i = n.get("content-desc"), n.get("text"), n.get("resource-id")
        if (d or t or i) and n.get("clickable") == "true":
            seen.append(f"desc={d!r} text={t!r} id={i!r}")
    log("clickable elements on screen:\n    " + "\n    ".join(seen[:40]))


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
    c = join(t, d[:room - 3].rstrip() + "...", tags) if room > 20 else join(t, "", tags)
    while len(c) > LIMIT and tags:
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


# ---------------------------------------------------------------- download (temporary file)
def _rg_session():
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Referer": "https://www.redgifs.com/", "Origin": "https://www.redgifs.com"})
    return s


def download_api(video_id, path):
    """Same method as scrape.py: RedGifs media links are tied to the IP + User-Agent that asked
    the API for them, so token, gif lookup and file download share ONE requests.Session."""
    s = _rg_session()
    token = s.get(f"{RG_API}/auth/temporary", timeout=30).json()["token"]
    gif = None
    for attempt in range(3):
        r = s.get(f"{RG_API}/gifs/{video_id.lower()}", headers={"Authorization": f"Bearer {token}"}, timeout=30)
        if r.status_code == 429:
            time.sleep(10 * (attempt + 1)); continue
        r.raise_for_status()
        gif = r.json()["gif"]; break
    if not gif:
        raise RuntimeError("RedGifs API refused (429)")
    urls = gif.get("urls") or {}
    url = urls.get("hd") or urls.get("sd")
    if not url:
        raise RuntimeError("no hd/sd url in API response")
    tmp = path + ".part"
    with s.get(url, stream=True, timeout=180) as r:
        r.raise_for_status()
        with open(tmp, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)
    os.replace(tmp, path)
    log(f"downloaded via API: {os.path.getsize(path) / 1e6:.1f} MB")


def download_ytdlp(url, path):
    r = subprocess.run(["yt-dlp", "-f", "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/b", "--merge-output-format", "mp4",
                        "--no-playlist", "-o", path, url], capture_output=True, text=True, timeout=600)
    if r.returncode != 0 or not os.path.exists(path):
        raise RuntimeError("yt-dlp failed: " + (r.stderr or r.stdout)[-300:])
    log(f"downloaded via yt-dlp: {os.path.getsize(path) / 1e6:.1f} MB")


def download(v):
    for old in glob.glob("videos/*"):
        os.remove(old)
    path = f"videos/{v['video_id']}.mp4"
    try:
        download_api(v["video_id"], path)
    except Exception as e:
        log("API download failed (" + str(e)[:100] + ") -> trying yt-dlp")
        download_ytdlp(v["watch_url"], path)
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


def cleanup():
    """temporary files are deleted after every video (posted or failed)"""
    for f in glob.glob("videos/*"):
        try: os.remove(f)
        except OSError: pass
    adb("shell", "rm", "-f", "/sdcard/Movies/post.mp4")
    adb("shell", "am", "broadcast", "-a", "android.intent.action.MEDIA_SCANNER_SCAN_FILE",
        "-d", "file:///sdcard/Movies/post.mp4")


# ---------------------------------------------------------------- the actual post
def composer_nodes(root):
    """Only the nodes INSIDE the composer screen (descendants of composePostView in the UI tree).
    The home feed stays in the tree behind it, so feed text must never be matched."""
    if root is None:
        return []
    comp = next((n for n in root.iter("node") if "composePostView" in (n.get("resource-id") or "")), None)
    if comp is None:
        return []
    return [n for n in comp.iter("node") if n is not comp]


def comp_find(root, pat, fields=("text", "content-desc", "resource-id"), skip_edit=True):
    rx = re.compile(pat, re.I)
    return [n for n in composer_nodes(root)
            if not (skip_edit and "EditText" in (n.get("class") or ""))
            and any(rx.search(n.get(f) or "") for f in fields)]


def pick_file_in_picker(idx):
    """Android 'Recent' file picker (com.google.android.documentsui). Tap the ROW of post.mp4.
    (Tapping the small 'Preview the file post.mp4' icon only opens a preview - that was the old bug.)"""
    hits = wait_for(r"^post\.mp4$|icon_thumbnail|documentsui:id/item_root", 25, fields=("text", "resource-id"))
    if not hits:
        root = snap(f"fail_{idx}_picker")
        list_buttons(root)
        raise RuntimeError("file picker shows no post.mp4")
    snap(f"step_{idx}_3_picker")
    pick = (next((n for n in hits if (n.get("text") or "").lower() == "post.mp4"), None)
            or next((n for n in hits if "item_root" in (n.get("resource-id") or "")), None) or hits[0])
    log("picking file:", pick.get("text") or pick.get("resource-id"))
    tap(pick)
    for attempt in range(3):                      # some pickers need an extra confirm
        time.sleep(3)
        root = dump()
        if not find(root, r"documentsui|providers\.media", fields=("resource-id", "package")):
            return                                # picker closed -> file was chosen
        confirm = find(root, r"^(open|select|done|add)$|action_menu_select|button_add", fields=("text", "content-desc", "resource-id"))
        if confirm:
            log("confirming selection:", confirm[0].get("text") or confirm[0].get("resource-id"))
            tap(confirm[0])
        else:                                     # multi-select mode: long-press selects, then confirm
            x, y = center(pick)
            adb("shell", "input", "swipe", str(x), str(y), str(x), str(y), "800")
    root = snap(f"fail_{idx}_picker_stuck")
    list_buttons(root)
    raise RuntimeError("file picker did not close after selecting post.mp4")


def post_one(v, idx):
    caption = build_caption(v["title"], v["description"], v["hashtags"])
    log("caption:", repr(caption[:120]))
    path = download(v)
    push_video(path)
    adb("shell", "am", "force-stop", PKG)
    adb("shell", "monkey", "-p", PKG, "-c", "android.intent.category.LAUNCHER", "1")
    time.sleep(6)

    # home screen: FAB (id composeFAB, desc 'New post') or the 'Compose new post' bar
    fab = wait_for(r"composeFAB|^New post$|^Compose new post$", 45, fields=("content-desc", "resource-id"))
    if not fab:
        snap(f"fail_{idx}_home")
        raise RuntimeError("home screen / New post button not found")
    tap(fab[0]); time.sleep(3)

    box = wait_for(r"composerTextInput", 20, fields=("resource-id",))
    if not box:
        snap(f"fail_{idx}_composer")
        raise RuntimeError("composer text box not found")
    snap(f"step_{idx}_1_composer")
    tap(box[0]); time.sleep(1)
    type_text(caption)
    time.sleep(1)

    media = wait_for(r"openMediaBtn|^Add media to post$", 15, fields=("resource-id", "content-desc"))
    if not media:
        root = snap(f"fail_{idx}_toolbar")
        list_buttons(root)
        raise RuntimeError("'Add media to post' button not found")
    snap(f"step_{idx}_2_composer_typed")
    tap(media[0]); time.sleep(3)

    pick_file_in_picker(idx)

    # back in the composer: the video MUST be attached before Post is pressed, otherwise the post
    # would go out as text only. Attached = media button disabled, or a video/remove control shows.
    end, attached = time.time() + 90, False
    while time.time() < end:
        root = dump()
        if composer_nodes(root):
            mb = comp_find(root, r"openMediaBtn", fields=("resource-id",))
            vid = comp_find(root, r"remove.{0,15}(video|media)|^video\b|video preview|play video|\.mp4")
            if (mb and mb[0].get("enabled") == "false") or vid:
                attached = True
                break
        time.sleep(2)
    if not attached:
        root = snap(f"fail_{idx}_not_attached")
        list_buttons(root)
        raise RuntimeError("video did not attach to the composer")
    log("video attached")

    # wait for video processing, then the Publish button is enabled
    end, post_btn = time.time() + 300, None
    while time.time() < end:
        root = dump()
        busy = comp_find(root, r"processing|uploading|compressing")
        pb = comp_find(root, r"composerPublishBtn", fields=("resource-id",))
        if pb and pb[0].get("enabled") == "true" and not busy:
            post_btn = pb[0]; break
        time.sleep(3)
    if not post_btn:
        root = snap(f"fail_{idx}_notready")
        list_buttons(root)
        raise RuntimeError("Post button never became ready (video still processing or rejected)")
    snap(f"step_{idx}_4_before_post")
    tap(post_btn)

    # success = the composer screen is gone; failure = an error message INSIDE the composer
    err_pat = r"something went wrong|couldn't|could not|verify your email|failed to|upload failed|too large|too long|not allowed"
    end = time.time() + 180
    while time.time() < end:
        time.sleep(4)
        root = dump()
        if not composer_nodes(root):
            snap(f"step_{idx}_5_posted")
            return
        err = comp_find(root, err_pat)
        if err:
            snap(f"fail_{idx}_error")
            raise RuntimeError("Bluesky error after Post: " + (err[0].get("text") or err[0].get("content-desc") or "")[:120])
    snap(f"fail_{idx}_timeout")
    raise RuntimeError("composer did not close after Post")


def main():
    if not USER:
        log("BSKY_USER not set"); return 1
    for p in ("READ_MEDIA_VIDEO", "READ_MEDIA_IMAGES", "READ_EXTERNAL_STORAGE", "POST_NOTIFICATIONS"):
        adb("shell", "pm", "grant", PKG, f"android.permission.{p}")

    creator, vids = sheets.creator_for(USER)
    if not creator:
        log(f"{USER}: no creator with unposted videos available - nothing to post"); return 0
    if MAX_VIDEOS:
        vids = vids[:MAX_VIDEOS]
    log(f"{USER}: creator {creator}, {len(vids)} video(s) to post")

    summary = {"user": USER, "creator": creator, "posted": 0, "failed": 0}
    for i, v in enumerate(vids, 1):
        log(f"[{i}/{len(vids)}] {v['video_id']} {v['watch_url']}")
        try:
            post_one(v, i)
            sheets.set_video_status(v["video_id"], creator, "posted", v.get("_row"))
            summary["posted"] += 1
            log("POSTED")
        except Exception as e:
            log("FAILED:", e)
            sheets.set_video_status(v["video_id"], creator, "failed", v.get("_row"))
            summary["failed"] += 1
        finally:
            cleanup()
    json.dump(summary, open(f"{OUT}/post_summary.json", "w"))
    log("summary", summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
