"""Savekaroo — Personal media saver.

Flask backend powered by yt-dlp.

Endpoints:
  GET  /                        -> the single-page frontend (index.html)
  POST /api/formats             -> JSON: video info + available formats
  GET  /api/download            -> streams the chosen format as a file download

Supported sites: YouTube, Instagram, Facebook.
No sign-in, no accounts, no stored history.
"""

import json
import os
import re
import shutil
import subprocess
import uuid
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

from flask import Flask, jsonify, request, send_file, after_this_request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TMP_DIR = os.path.join(BASE_DIR, "tmp")
YT_DLP = shutil.which("yt-dlp") or os.path.expanduser("~/workspace/yt-dlp-venv/bin/yt-dlp")
FFMPEG = "/usr/bin/ffmpeg"

app = Flask(__name__, static_folder=BASE_DIR, static_url_path="")

# ---------------------------------------------------------------------------
# URL validation / platform detection
# ---------------------------------------------------------------------------

ALLOWED_HOSTS = {
    "youtube.com": "youtube",
    "www.youtube.com": "youtube",
    "m.youtube.com": "youtube",
    "music.youtube.com": "youtube",
    "youtu.be": "youtube",
    "instagram.com": "instagram",
    "www.instagram.com": "instagram",
    "facebook.com": "facebook",
    "www.facebook.com": "facebook",
    "m.facebook.com": "facebook",
    "fb.watch": "facebook",
    "www.fb.watch": "facebook",
}

FORMAT_ID_RE = re.compile(r"^[A-Za-z0-9_\-\+\.\[\]\*\/= ]+$")


def detect_platform(url):
    """Return 'youtube' | 'instagram' | 'facebook', or None if unsupported."""
    try:
        host = urlparse(url).netloc.lower().split(":")[0]
    except Exception:
        return None
    return ALLOWED_HOSTS.get(host)


def friendly_error(stderr):
    """Turn yt-dlp stderr noise into a short, user-friendly message."""
    text = (stderr or "").strip()
    low = text.lower()
    if "private video" in low:
        return "This video is private. Only public videos you have permission to save can be downloaded."
    if "unavailable" in low or "no longer available" in low or "removed" in low:
        return "This video is unavailable — it may have been removed or deleted."
    if "cannot parse data" in low:
        return "Facebook didn't share this video's data, so it can't be fetched right now — Facebook often blocks downloads without a login. Try a public YouTube or Instagram link instead."
    if "login required" in low or "log in" in low or "sign in" in low:
        return "This content needs a login on its platform, so it can't be fetched here. Try a public link instead."
    if "unsupported url" in low:
        return "That link isn't supported. Paste a YouTube, Instagram, or Facebook link."
    if "timed out" in low or "timeout" in low:
        return "The platform took too long to respond. Please try again."
    if "unable to download" in low:
        return "Couldn't reach that link. Check the URL and try again."
    # Fall back to the last meaningful line of stderr, capped in length.
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    for ln in reversed(lines):
        if ln.startswith("ERROR:"):
            return ln[len("ERROR:"):].strip()[:200]
    return "Couldn't read that link. Check the URL and try again."


def run_ytdlp(args, timeout, player_client=None):
    """Run the yt-dlp binary; returns (returncode, stdout, stderr)."""
    cmd = [YT_DLP, "--force-ipv4"]
    if player_client:
        cmd += ["--extractor-args", f"youtube:player_client={player_client}"]
    else:
        cmd += ["--extractor-args", "youtube:player_client=android"]
    cmd += args
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        return -1, "", "timed out"


def extract_info(url, player_client):
    """Extract -J info with a given YouTube player client.

    Returns (info_dict_or_None, stderr_text).
    """
    rc, out, err = run_ytdlp(["-J", "--no-playlist", url], timeout=120,
                              player_client=player_client)
    if rc != 0 or not out.strip():
        return None, err
    try:
        return json.loads(out), err
    except json.JSONDecodeError:
        return None, err


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    return send_file(os.path.join(BASE_DIR, "index.html"))


@app.route("/api/formats", methods=["POST"])
def formats():
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    if not url:
        return jsonify({"error": "Paste a link first."}), 400
    if not url.startswith(("http://", "https://")):
        return jsonify({"error": "That doesn't look like a link — paste a full URL starting with https://"}), 400

    platform = detect_platform(url)
    if platform is None:
        return jsonify({
            "error": "Only YouTube, Instagram, and Facebook links are supported."
        }), 400

    # YouTube: extract twice in parallel — the "android" client gives the
    # basic info + legacy combined formats, "android_music" gives the full
    # DASH set (video-only up to 4K + audio-only). Other platforms: one pass.
    info = None
    dash = None
    err_text = ""
    if platform == "youtube":
        with ThreadPoolExecutor(max_workers=2) as ex:
            fut_main = ex.submit(extract_info, url, "android")
            fut_dash = ex.submit(extract_info, url, "android_music")
            info, err_main = fut_main.result()
            dash, err_dash = fut_dash.result()
            err_text = err_main or err_dash
    else:
        rc, out, err_text = run_ytdlp(["-J", "--no-playlist", url], timeout=120)
        if rc == 0 and out.strip():
            try:
                info = json.loads(out)
            except json.JSONDecodeError:
                info = None
        # Facebook sometimes fails to parse on the first try ("Cannot parse
        # data"); retry once against the mobile page, which Facebook serves
        # more reliably to non-browser clients.
        if info is None and platform == "facebook":
            m_url = re.sub(r"^(https?://)(www\.|m\.)?facebook\.com",
                           r"\1m.facebook.com", url)
            if m_url != url:
                rc, out, err_text = run_ytdlp(["-J", "--no-playlist", m_url],
                                              timeout=120)
                if rc == 0 and out.strip():
                    try:
                        info = json.loads(out)
                    except json.JSONDecodeError:
                        info = None

    if info is None:
        return jsonify({"error": friendly_error(err_text)}), 422

    if info.get("_type") == "playlist":
        return jsonify({"error": "Playlists aren't supported — paste a link to a single video."}), 400

    title = info.get("title") or "Untitled"
    thumbnails = info.get("thumbnails") or []
    thumbnail = ""
    if thumbnails:
        # Pick the largest thumbnail available.
        best = max(thumbnails, key=lambda t: (t.get("width") or 0) * (t.get("height") or 0))
        thumbnail = best.get("url") or ""

    main_formats = info.get("formats") or []
    dash_formats = (dash or {}).get("formats") or []

    # Best audio-only stream (for merging with video-only formats).
    audio_candidates = [f for f in dash_formats + main_formats
                        if f.get("vcodec") in (None, "none")
                        and f.get("acodec") not in (None, "none")
                        and f.get("url")]
    best_audio = None
    if audio_candidates:
        best_audio = max(audio_candidates,
                         key=lambda f: (f.get("abr") or 0, f.get("filesize") or 0))
    best_audio_size = (best_audio.get("filesize") or best_audio.get("filesize_approx")) \
        if best_audio else None

    # --- Video options: one per resolution. ---
    video_opts = {}
    # 1) Combined mp4 (video + audio in one file) from the main extraction.
    for f in main_formats:
        if f.get("vcodec") in (None, "none") or f.get("acodec") in (None, "none"):
            continue
        if f.get("ext") != "mp4" or not f.get("height") or not f.get("url"):
            continue
        height = f["height"]
        size = f.get("filesize") or f.get("filesize_approx")
        prev = video_opts.get(height)
        if prev is None or (size or 0) > (prev.get("filesize") or 0):
            video_opts[height] = {
                "format_id": f["format_id"],
                "label": f"{height}p",
                "ext": "mp4",
                "kind": "video",
                "filesize": size,
                "fps": f.get("fps"),
                "client": "android",
                "combined": True,
            }
    # 2) Video-only mp4 from the DASH extraction, merged with best audio.
    for f in dash_formats:
        if f.get("vcodec") in (None, "none") or f.get("acodec") not in (None, "none"):
            continue
        if f.get("ext") != "mp4" or not f.get("height") or not f.get("url"):
            continue
        height = f["height"]
        vsize = f.get("filesize") or f.get("filesize_approx")
        size = (vsize + best_audio_size) if (vsize and best_audio_size) else None
        fid = f["format_id"]
        candidate = {
            "format_id": f"{fid}+ba[ext=m4a]/{fid}+ba/b",
            "label": f"{height}p",
            "ext": "mp4",
            "kind": "video",
            "filesize": size,
            "fps": f.get("fps"),
            "client": "android_music",
            "combined": False,
        }
        prev = video_opts.get(height)
        if prev is None:
            video_opts[height] = candidate
        elif prev.get("combined"):
            continue  # combined single-file download is simpler; keep it
        elif (size or 0) > (prev.get("filesize") or 0):
            video_opts[height] = candidate
    # 2b) Non-YouTube platforms (Facebook/Instagram): video-only mp4 streams
    # arrive in the main extraction (e.g. Facebook DASH video at 720p/1080p/
    # 1440p). Offer one per resolution, merged with best audio — same as the
    # YouTube DASH path above. Kept separate so YouTube format IDs are never
    # mixed across the android / android_music extractions.
    if platform != "youtube":
        for f in main_formats:
            if f.get("vcodec") in (None, "none") or f.get("acodec") not in (None, "none"):
                continue
            if f.get("ext") != "mp4" or not f.get("height") or not f.get("url"):
                continue
            height = f["height"]
            vsize = f.get("filesize") or f.get("filesize_approx")
            size = (vsize + best_audio_size) if (vsize and best_audio_size) else None
            fid = f["format_id"]
            candidate = {
                "format_id": f"{fid}+ba[ext=m4a]/{fid}+ba/b",
                "label": f"{height}p",
                "ext": "mp4",
                "kind": "video",
                "filesize": size,
                "fps": f.get("fps"),
                "client": "android",
                "combined": False,
            }
            prev = video_opts.get(height)
            if prev is None:
                video_opts[height] = candidate
            elif prev.get("combined"):
                continue  # combined single-file download is simpler; keep it
            elif (size or 0) > (prev.get("filesize") or 0):
                video_opts[height] = candidate
    video_list = sorted(video_opts.values(), key=lambda v: int(v["label"][:-1]), reverse=True)
    if not video_list:
        video_list = [{
            "format_id": "bv[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/b",
            "label": "Best quality",
            "ext": "mp4",
            "kind": "video",
            "filesize": None,
            "fps": None,
            "client": "android_music",
            "combined": False,
        }]

    # --- Audio options: audio-only streams, best per container. ---
    audio_opts = {}
    for f in audio_candidates:
        ext = f.get("ext") or "m4a"
        size = f.get("filesize") or f.get("filesize_approx")
        abr = f.get("abr") or 0
        prev = audio_opts.get(ext)
        if prev is None or abr > (prev.get("abr") or 0):
            audio_opts[ext] = {
                "format_id": f["format_id"],
                "label": f"MP3 audio ({abr:.0f} kbps)" if abr and abr >= 16 else "MP3 audio",
                "ext": ext,
                "kind": "audio",
                "filesize": size,
                "abr": abr,
                "download_ext": "mp3",
                "client": "android_music" if f in dash_formats else "android",
            }
    audio_list = sorted(audio_opts.values(), key=lambda a: a.get("abr") or 0, reverse=True)
    if not audio_list and video_list:
        # No audio-only stream: extract the audio out of the best video.
        src = video_list[0]
        audio_list = [{
            "format_id": src["format_id"].split("+")[0],
            "label": "MP3 audio",
            "ext": "mp4",
            "kind": "audio",
            "filesize": None,
            "abr": None,
            "download_ext": "mp3",
            "client": src.get("client", "android"),
        }]

    return jsonify({
        "title": title,
        "thumbnail": thumbnail,
        "duration": info.get("duration"),
        "uploader": info.get("uploader") or info.get("channel") or "",
        "platform": platform,
        "formats": {"video": video_list, "audio": audio_list},
    })


@app.route("/api/download")
def download():
    url = (request.args.get("url") or "").strip()
    format_id = (request.args.get("format_id") or "").strip()
    kind = (request.args.get("kind") or "video").strip().lower()
    client = (request.args.get("client") or "").strip()
    if client not in ("android", "android_music"):
        client = "android_music" if detect_platform(url) == "youtube" else None

    if not url or not format_id:
        return jsonify({"error": "Missing url or format_id."}), 400
    if detect_platform(url) is None:
        return jsonify({"error": "Only YouTube, Instagram, and Facebook links are supported."}), 400
    if not FORMAT_ID_RE.match(format_id):
        return jsonify({"error": "Invalid format selection."}), 400
    if kind not in ("video", "audio"):
        kind = "video"

    job_dir = os.path.join(TMP_DIR, uuid.uuid4().hex)
    os.makedirs(job_dir, exist_ok=True)
    out_tpl = os.path.join(job_dir, "%(title).80s.%(ext)s")

    args = ["--no-playlist", "-f", format_id, "-o", out_tpl]
    if kind == "video":
        args += ["--merge-output-format", "mp4"]
    if kind == "audio":
        args += ["-x", "--audio-format", "mp3"]
    args.append(url)

    rc, out, err = run_ytdlp(args, timeout=600, player_client=client)
    # Facebook downloads can fail on the first try even when the format list
    # worked; retry once against the mobile page before giving up.
    if rc != 0 and detect_platform(url) == "facebook":
        m_url = re.sub(r"^(https?://)(www\.|m\.)?facebook\.com",
                       r"\1m.facebook.com", url)
        if m_url != url:
            args2 = args[:-1] + [m_url]
            rc, out, err = run_ytdlp(args2, timeout=600, player_client=client)
    if rc != 0:
        shutil.rmtree(job_dir, ignore_errors=True)
        return jsonify({"error": friendly_error(err)}), 422

    files = [f for f in os.listdir(job_dir)
             if os.path.isfile(os.path.join(job_dir, f))]
    if not files:
        shutil.rmtree(job_dir, ignore_errors=True)
        return jsonify({"error": "The download finished but no file was produced."}), 500
    # If yt-dlp left several files (e.g. thumbnail), take the largest media file.
    files.sort(key=lambda f: os.path.getsize(os.path.join(job_dir, f)), reverse=True)
    path = os.path.join(job_dir, files[0])
    filename = files[0]

    @after_this_request
    def _cleanup(response):
        shutil.rmtree(job_dir, ignore_errors=True)
        return response

    return send_file(path, as_attachment=True, download_name=filename)


@app.route("/api/health")
def health():
    return jsonify({"status": "ok"})


if __name__ == "__main__":
    os.makedirs(TMP_DIR, exist_ok=True)
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port)
