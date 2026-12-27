"""Stream Oke Vercel backend: FastAPI app for music, HLS relay, and Movie Oke relay."""
import base64
import gzip
import hashlib
import hmac
import http.cookiejar
import json
import os
import queue
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from starlette.concurrency import run_in_threadpool

ROOT = os.path.dirname(os.path.abspath(__file__))
PUBLIC = os.path.join(ROOT, "public")
UPSTREAM = "https://wbapp-0hvf1672tfnoyqevloztwf.apps.workbuddy.host"
SHARE_CODE = "X4TVVLNXXC"
# The APK is distributed from the GitHub release, not from this deployment.
# Hosting an installable APK on the same domain made Safari and Chrome show
# their deceptive-site warning ("may trick you into installing software").
APP_APK_URL = "https://github.com/morpius02-web/streamoke/releases/latest/download/StreamOke.apk"
API_RE = re.compile(r"^/(?:home|filter|movies|tv-series|cats|search|detail/|episodes/|api/|wefeed-)")

HLS_HOSTS = {
    "gma": "http://136.158.97.2:6610/",
    "a2z": "http://136.239.173.2:6610/",
    "alltv2": "http://136.239.158.10:6610/",
}
HLS_UA = ("Mozilla/5.0 (Linux; Android 13; SM-S918B) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Version/4.0 Chrome/110.0.0.0 Mobile Safari/537.36")
MEDIA_UA = ("Mozilla/5.0 (Linux; Android 13; SM-S918B) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Version/4.0 Chrome/110.0.0.0 Mobile Safari/537.36")
YT_UA = "com.google.android.youtube/20.10.38 (Linux; U; Android 13)"
YT_CTX = {"client": {"clientName": "ANDROID", "clientVersion": "20.10.38", "hl": "en", "gl": "PH"}}

# Music Oke's built-in bridge relays YouTube through this backend, and YouTube
# answers "Sign in to confirm you're not a bot" to addresses it does not trust,
# which is every serverless region Stream Oke has run in. Two optional
# environment variables give the relay a better address or a real identity:
#
#   YT_PROXY   an HTTP/SOCKS proxy to leave through, e.g. http://user:pass@host:port
#   YT_COOKIE  a youtube.com cookie string from a signed-in browser; player
#              requests are then authenticated (SAPISIDHASH) and the gate no
#              longer applies
#
# Both are read at import, so changing them needs a redeploy. With neither set
# the relay behaves exactly as before.
YT_PROXY = os.environ.get("YT_PROXY", "").strip()
YT_COOKIE = os.environ.get("YT_COOKIE", "").strip()
YT_ORIGIN = "https://www.youtube.com"
_YT_OPENER = None


def _yt_opener():
    """The opener relayed YouTube requests use, leaving through YT_PROXY when one is set."""
    global _YT_OPENER
    if _YT_OPENER is None:
        handlers = []
        if YT_PROXY:
            handlers.append(urllib.request.ProxyHandler({"http": YT_PROXY, "https": YT_PROXY}))
        _YT_OPENER = urllib.request.build_opener(*handlers) if handlers else urllib.request.urlopen
    return _YT_OPENER


def _yt_auth_headers(url, cookie=""):
    """Cookie and SAPISIDHASH for a signed-in relay, or nothing when there is no cookie.

    The cookie comes from YT_COOKIE, or from the caller: Music Oke's Settings
    stores it in the browser and sends it with each relayed request, so the
    owner does not have to put a credential in the deployment's environment.
    """
    cookie = (cookie or YT_COOKIE).strip()
    if not cookie:
        return {}
    host = urllib.parse.urlparse(url).hostname or ""
    if not (host.endswith("youtube.com") or host.endswith("google.com")):
        return {}
    headers = {"Cookie": cookie, "X-Goog-AuthUser": "0", "X-Origin": YT_ORIGIN}
    sapisid = ""
    for part in cookie.split(";"):
        name, _, value = part.strip().partition("=")
        if name in ("SAPISID", "__Secure-3PAPISID"):
            sapisid = value
            break
    if sapisid:
        stamp = str(int(time.time()))
        digest = hashlib.sha1(f"{stamp} {sapisid} {YT_ORIGIN}".encode()).hexdigest()
        headers["Authorization"] = f"SAPISIDHASH {stamp}_{digest}"
    return headers

# Player fallbacks. Some videos are gated behind a po_token / "confirm you're not
# a bot" check on the ANDROID client, so try several clients until one plays.
YT_PLAYERS = [
    ({"client": {"clientName": "ANDROID", "clientVersion": "20.10.38",
                 "androidSdkVersion": 30, "hl": "en", "gl": "PH"}},
     YT_UA),
    ({"client": {"clientName": "IOS", "clientVersion": "20.10.4",
                 "deviceModel": "iPhone16,2", "hl": "en", "gl": "PH"}},
     "com.google.ios.youtube/20.10.4 (iPhone16,2; U; CPU iOS 18_1_0 like Mac OS X;)"),
    ({"client": {"clientName": "TVHTML5_SIMPLY_EMBEDDED_PLAYER", "clientVersion": "2.0",
                 "hl": "en", "gl": "PH"},
      "thirdParty": {"embedUrl": "https://www.youtube.com/"}},
     "Mozilla/5.0 (PlayStation; PlayStation 4/12.00) AppleWebKit/605.1.15 "
     "(KHTML, like Gecko) Version/16.0 Safari/605.1.15"),
    ({"client": {"clientName": "WEB_EMBEDDED_PLAYER", "clientVersion": "1.20250204.01.00",
                 "hl": "en", "gl": "PH"},
      "thirdParty": {"embedUrl": "https://www.youtube.com/"}},
     "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
     "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
    ({"client": {"clientName": "MWEB", "clientVersion": "2.20250204.01.00",
                 "hl": "en", "gl": "PH"}},
     "Mozilla/5.0 (iPhone; CPU iPhone OS 18_1_0 like Mac OS X) AppleWebKit/605.1.15 "
     "(KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1"),
]

app = FastAPI()
CORS = {"Access-Control-Allow-Origin": "*", "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff"}


def safe_range(value):
    if not value:
        return None
    m = re.match(r"bytes=(\d+)-(\d*)$", value.strip())
    if m and not m.group(2):
        start = int(m.group(1))
        return "bytes=%d-%d" % (start, start + 1048575)
    return value


def relay_blocked(ctype, is_download=False):
    """True when a relayed response is a document, not media.

    /proxy and /hls accept an arbitrary target URL. If they also returned
    HTML or scripts, anyone could serve a phishing page from this domain --
    exactly what the browsers' deceptive-site warning is about. Media,
    playlists, subtitles and binary downloads still pass.
    """
    if is_download:
        return False
    c = (ctype or "").lower()
    return c.startswith("text/html") or "javascript" in c


def yt_post(path, payload, ua=None):
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        "https://www.youtube.com/youtubei/v1/" + path + "?prettyPrint=false",
        data=body,
        headers={"Content-Type": "text/plain;charset=UTF-8",
                 "User-Agent": ua or YT_UA,
                 "Origin": "https://www.youtube.com"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


# DASH needs googlevideo URLs that answer every byte range: the ANDROID/IOS
# clients' URLs start returning 403 after roughly 1 MB of ranges (and carry the
# `n` throttle parameter), which is why dash.js could not finish a single song
# with them. VISIONOS and IOS_PRODUCER hand out URLs without `n` that serve
# the whole file; VISIONOS covers most videos, IOS_PRODUCER also covers the
# made-for-kids videos VISIONOS refuses.
YT_VISIONOS_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 15_7_3) AppleWebKit/605.1.15 "
                  "(KHTML, like Gecko) Version/26.0 Safari/605.1.15")
YT_PRODUCER_UA = ("com.google.ios.youtubeproducer/0.147.945 (iPhone16,2; U; CPU iOS 18_3_2 "
                  "like Mac OS X;)")
YT_WEB_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
             "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
YT_DASH_CLIENTS = [
    ({"client": {"clientName": "VISIONOS", "clientVersion": "1.02",
                 "deviceMake": "Apple", "deviceModel": "RealityDevice17,1",
                 "userAgent": YT_VISIONOS_UA, "osName": "visionOS",
                 "osVersion": "26.5.23O471", "hl": "en",
                 "timeZone": "UTC", "utcOffsetMinutes": 0}},
     {"User-Agent": YT_VISIONOS_UA, "X-YouTube-Client-Name": "101",
      "X-YouTube-Client-Version": "1.02"}),
    ({"client": {"clientName": "IOS_PRODUCER", "clientVersion": "0.147.945",
                 "deviceMake": "Apple", "deviceModel": "iPhone16,2",
                 "userAgent": YT_PRODUCER_UA, "osName": "iPhone",
                 "osVersion": "18.3.2.22D82", "hl": "en"}},
     {"User-Agent": YT_PRODUCER_UA, "X-YouTube-Client-Name": "92",
      "X-YouTube-Client-Version": "0.147.945"}),
]


def yt_dash_player(vid, ctx, client_headers):
    """Player response from a client that yields streamable googlevideo URLs.

    YouTube only answers these clients when the call looks like the real app:
    a watch-page visit first (which sets the consent cookies and yields a
    visitor id), then the player request carrying the client identity headers.
    Without them it answers "Sign in to confirm you're not a bot".
    """
    jar = http.cookiejar.CookieJar()
    handlers = [urllib.request.HTTPCookieProcessor(jar)]
    if YT_PROXY:
        handlers.append(urllib.request.ProxyHandler({"http": YT_PROXY, "https": YT_PROXY}))
    opener = urllib.request.build_opener(*handlers)
    html = ""
    try:
        page = urllib.request.Request(
            YT_ORIGIN + "/watch?v=" + vid + "&bpctr=9999999999&has_verified=1",
            headers={"User-Agent": YT_WEB_UA, "Accept-Language": "en-us,en;q=0.5",
                     "Cookie": "PREF=hl=en&tz=UTC; SOCS=CAI"})
        with opener.open(page, timeout=20) as r:
            html = r.read().decode("utf-8", "replace")
    except Exception:
        pass
    m = re.search(r'"VISITOR_DATA":"([^"]+)"', html)
    payload = {"context": ctx, "videoId": vid,
               "playbackContext": {"contentPlaybackContext": {
                   "html5Preference": "HTML5_PREF_WANTS"}},
               "contentCheckOk": True, "racyCheckOk": True}
    headers = dict(client_headers)
    headers.update({"Content-Type": "application/json",
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "en-us,en;q=0.5", "Origin": YT_ORIGIN})
    if m:
        headers["X-Goog-Visitor-Id"] = m.group(1)
    req = urllib.request.Request(YT_ORIGIN + "/youtubei/v1/player?prettyPrint=false",
                                 data=json.dumps(payload).encode("utf-8"),
                                 headers=headers, method="POST")
    with opener.open(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def stream_body(resp, headers):
    try:
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            yield chunk
    finally:
        try:
            resp.close()
        except Exception:
            pass


_H2_CLIENT = None
_H2_TRIED = False


def _h2_client():
    """Lazily build a shared HTTP/2 client. Returns None when httpx is absent."""
    global _H2_CLIENT, _H2_TRIED
    if _H2_TRIED:
        return _H2_CLIENT
    _H2_TRIED = True
    try:
        import httpx
        _H2_CLIENT = httpx.Client(http2=True, timeout=httpx.Timeout(90.0),
                                  follow_redirects=True,
                                  limits=httpx.Limits(max_connections=32,
                                                      max_keepalive_connections=16))
    except Exception:
        _H2_CLIENT = None
    return _H2_CLIENT


def _h2_body(resp):
    try:
        for chunk in resp.iter_bytes(65536):
            if chunk:
                yield chunk
    finally:
        try:
            resp.close()
        except Exception:
            pass


@app.get("/yt/search")
def yt_search(request: Request):
    q = request.query_params.get("q", "")
    try:
        d = yt_post("search", {"context": YT_CTX, "query": q})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=502, headers=CORS)
    out, seen = [], set()

    def walk(n):
        if isinstance(n, list):
            for x in n:
                walk(x)
            return
        if not isinstance(n, dict):
            return
        v = n.get("videoRenderer") or n.get("compactVideoRenderer")
        if v and isinstance(v, dict):
            vid = v.get("videoId")
            if vid and vid not in seen:
                seen.add(vid)
                title = ("".join(r.get("text", "") for r in (v.get("title", {}).get("runs") or []))
                         or v.get("title", {}).get("simpleText", ""))

                def byline(key):
                    node = v.get(key) or {}
                    if node.get("simpleText"):
                        return node["simpleText"]
                    return "".join(str(r.get("text", "")) for r in (node.get("runs") or []))

                artist = ""
                for key in ("shortBylineText", "longBylineText", "ownerText"):
                    artist = byline(key)
                    if artist:
                        break
                if not artist:
                    artist = "YouTube"
                dur = v.get("lengthText", {}).get("simpleText", "")
                thumbs = v.get("thumbnail", {}).get("thumbnails") or []
                out.append({"id": vid, "title": title, "artist": artist,
                            "duration": dur, "art": thumbs[-1]["url"] if thumbs else ""})
        for val in n.values():
            if isinstance(val, (dict, list)):
                walk(val)

    walk(d.get("contents"))
    for key in ("onResponseReceivedActions", "continuationItems"):
        walk(d.get(key))
    return JSONResponse({"results": out[:40]}, headers=CORS)


@app.get("/yt/stream")
def yt_stream(request: Request):
    vid = request.query_params.get("id", "")
    if not vid:
        return JSONResponse({"error": "missing id"}, status_code=400, headers=CORS)

    last_reason = "unplayable"
    for ctx, ua in YT_PLAYERS:
        try:
            d = yt_post("player", {"context": ctx, "videoId": vid}, ua)
        except Exception as e:
            last_reason = str(e)
            continue
        status = d.get("playabilityStatus", {})
        if status.get("status") != "OK":
            last_reason = status.get("reason", "unplayable")
            continue
        sd = d.get("streamingData") or {}
        fmts = (sd.get("adaptiveFormats") or []) + (sd.get("formats") or [])
        aud = [f for f in fmts
               if str(f.get("mimeType", "")).startswith("audio/") and f.get("url")]
        if not aud:
            last_reason = "no audio stream"
            continue

        def score(f):
            m = str(f.get("mimeType", ""))
            return (2 if "opus" in m else 1,
                    int(f.get("bitrate") or f.get("averageBitrate") or 0))

        aud.sort(key=score, reverse=True)
        f = aud[0]
        vd = d.get("videoDetails", {})
        return JSONResponse({
            "url": f["url"],
            "type": f.get("mimeType", "audio/mp4"),
            "bitrate": f.get("bitrate"),
            "duration": int(vd.get("lengthSeconds") or 0),
            "title": vd.get("title", ""),
            "artist": vd.get("author", "") or "YouTube",
            "art": (vd.get("thumbnail", {}).get("thumbnails") or [{}])[-1].get("url", ""),
        }, headers=CORS)

    return JSONResponse({"error": last_reason}, status_code=442, headers=CORS)


@app.get("/yt/video")
def yt_video(request: Request):
    """Progressive (muxed audio+video) stream for the YouTube Oke karaoke page.

    /yt/stream only returns an audio track (for Music Oke). Karaoke needs the
    picture with the lyrics, so pick the best muxed format the player
    response carries (itag 22/18 first); if a video has none, the page falls
    back to the YouTube embed player.
    """
    vid = request.query_params.get("id", "")
    if not vid:
        return JSONResponse({"error": "missing id"}, status_code=400, headers=CORS)

    last_reason = "no muxed stream"
    for ctx, ua in YT_PLAYERS:
        try:
            d = yt_post("player", {"context": ctx, "videoId": vid}, ua)
        except Exception as e:
            last_reason = str(e)
            continue
        status = d.get("playabilityStatus", {})
        if status.get("status") != "OK":
            last_reason = status.get("reason", "unplayable")
            continue
        sd = d.get("streamingData") or {}
        muxed = [f for f in (sd.get("formats") or [])
                 if f.get("url") and str(f.get("mimeType", "")).startswith("video/")
                 and (f.get("audioChannels") or f.get("audioQuality"))]
        if not muxed:
            last_reason = "no muxed stream"
            continue

        def score(f):
            itag = int(f.get("itag") or 0)
            pref = 3 if itag == 22 else 2 if itag == 18 else 1
            return (pref, int(f.get("height") or 0), int(f.get("bitrate") or 0))

        muxed.sort(key=score, reverse=True)
        f = muxed[0]
        vd = d.get("videoDetails", {})
        return JSONResponse({
            "url": f["url"],
            "type": f.get("mimeType", "video/mp4"),
            "itag": f.get("itag"),
            "height": f.get("height"),
            "duration": int(vd.get("lengthSeconds") or 0),
            "title": vd.get("title", ""),
            "artist": vd.get("author", "") or "YouTube",
            "art": (vd.get("thumbnail", {}).get("thumbnails") or [{}])[-1].get("url", ""),
        }, headers=CORS)

    return JSONResponse({"error": last_reason}, status_code=442, headers=CORS)


_YT_DASH_CACHE = {}
_YT_DASH_TTL = 240


@app.get("/yt/dash")
def yt_dash(request: Request):
    """Ad-free DASH manifest (best video + best audio adaptive formats) for
    the YouTube Oke karaoke player. Direct googlevideo streams carry no ads,
    unlike the YouTube embed fallback. Returns a static single-period MPD;
    dash.js plays it from the page."""
    vid = request.query_params.get("id", "")
    if not vid:
        return JSONResponse({"error": "missing id"}, status_code=400, headers=CORS)

    def esc(s):
        return (str(s).replace("&", "&amp;").replace("<", "&lt;")
                .replace(">", "&gt;").replace('"', "&quot;"))

    def rep(f, rid):
        mt = str(f.get("mimeType") or "")
        m = re.search(r'codecs="([^"]+)"', mt)
        codecs = m.group(1) if m else ""
        ir = f.get("indexRange") or {}
        init = f.get("initRange") or {}
        attrs = f'id="{rid}" bandwidth="{int(f.get("bitrate") or 0)}" codecs="{esc(codecs)}"'
        if f.get("width"):
            attrs += f' width="{int(f["width"])}"'
        if f.get("height"):
            attrs += f' height="{int(f["height"])}"'
        if f.get("fps"):
            attrs += f' frameRate="{int(f["fps"])}"'
        # Segments are fetched same-origin through /proxy: googlevideo blocks
        # cross-origin XHR (CORS), and this dash.js build has no working
        # request interceptor. /proxy forwards Range and answers CORS.
        proxied = "/proxy?u=" + urllib.parse.quote(f["url"], safe="")
        return (f"<Representation {attrs}>"
                f"<BaseURL>{esc(proxied)}</BaseURL>"
                f'<SegmentBase indexRange="{int(ir.get("start") or 0)}-{int(ir.get("end") or 0)}">'
                f'<Initialization range="{int(init.get("start") or 0)}-{int(init.get("end") or 0)}"/>'
                f"</SegmentBase></Representation>")

    hit = _YT_DASH_CACHE.get(vid)
    if hit and hit[0] > time.time():
        return Response(content=hit[1], media_type="application/dash+xml", headers=CORS)

    sources = [lambda c=ctx, h=hdrs: yt_dash_player(vid, c, h) for ctx, hdrs in YT_DASH_CLIENTS]
    # Only the clients above give URLs that survive a whole song; the older
    # YT_PLAYERS ones break after ~1 MB, so when both refuse we let the page
    # fall back to the embed instead of starting a stream that dies midway.

    last_reason = "no dash stream"
    for source in sources:
        try:
            d = source()
        except Exception as e:
            last_reason = str(e)
            continue
        status = d.get("playabilityStatus", {})
        if status.get("status") != "OK":
            last_reason = status.get("reason", "unplayable")
            continue
        sd = d.get("streamingData") or {}
        fmts = sd.get("adaptiveFormats") or []
        vids = [f for f in fmts if f.get("url") and str(f.get("mimeType", "")).startswith("video/")]
        auds = [f for f in fmts if f.get("url") and str(f.get("mimeType", "")).startswith("audio/")]
        if not vids or not auds:
            last_reason = "no dash stream"
            continue
        # H.264 in MP4 first (plays everywhere), capped at 1080p.
        hd = [f for f in vids if int(f.get("height") or 0) <= 1080]
        vids = sorted(hd or vids, key=lambda f: (
            1 if str(f.get("mimeType", "")).startswith("video/mp4") else 0,
            1 if "avc1" in str(f.get("mimeType", "")) else 0,
            int(f.get("height") or 0), int(f.get("bitrate") or 0)), reverse=True)
        # MP4/AAC audio for DASH: SegmentBase+sidx handling is far more
        # reliable than WebM/Opus in dash.js (WebM has no sidx to enumerate).
        auds.sort(key=lambda f: (1 if str(f.get("mimeType", "")).startswith("audio/mp4") else 0,
                                 2 if "opus" in str(f.get("mimeType", "")) else 1,
                                 int(f.get("bitrate") or f.get("averageBitrate") or 0)), reverse=True)
        v, a = vids[0], auds[0]
        dur = int((d.get("videoDetails") or {}).get("lengthSeconds") or 0)
        avail = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        vmt = str(v.get("mimeType") or "video/mp4").split(";")[0]
        amt = str(a.get("mimeType") or "audio/mp4").split(";")[0]
        mpd = ('<?xml version="1.0" encoding="UTF-8"?>'
               f'<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" mediaTypes="audio,video" minBufferTime="PT1.5S" type="static" '
               f'mediaPresentationDuration="PT{dur}S" '
               f'availabilityStartTime="{avail}" profiles="urn:mpeg:dash:profile:isoff-live:2011">'
               f'<Period id="0" start="PT0S" duration="PT{dur}S">'
               f'<AdaptationSet id="0" mimeType="{esc(vmt)}">{rep(v, "v1")}</AdaptationSet>'
               f'<AdaptationSet id="1" mimeType="{esc(amt)}">{rep(a, "a1")}</AdaptationSet>'
               '</Period></MPD>')
        if len(_YT_DASH_CACHE) > 64:
            now = time.time()
            for k in [k for k, val in _YT_DASH_CACHE.items() if val[0] <= now]:
                _YT_DASH_CACHE.pop(k, None)
        _YT_DASH_CACHE[vid] = (time.time() + _YT_DASH_TTL, mpd)
        return Response(content=mpd, media_type="application/dash+xml", headers=CORS)

    return JSONResponse({"error": last_reason}, status_code=442, headers=CORS)


@app.get("/yt/dbg")
def yt_dbg(request: Request):
    """Per-client diagnostics for the YouTube relay (temporary)."""
    vid = request.query_params.get("id", "")
    out = {"vid": vid, "watch": {}, "clients": []}
    try:
        req = urllib.request.Request(
            YT_ORIGIN + "/watch?v=" + vid,
            headers={"User-Agent": YT_WEB_UA, "Accept-Language": "en-us,en;q=0.5",
                     "Cookie": "PREF=hl=en&tz=UTC; SOCS=CAI"})
        with urllib.request.urlopen(req, timeout=20) as r:
            html = r.read().decode("utf-8", "replace")
            out["watch"] = {"status": r.status, "len": len(html),
                            "visitor": bool(re.search(r'"VISITOR_DATA":"([^"]+)"', html)),
                            "final": r.geturl()[:120]}
    except Exception as e:
        out["watch"] = {"err": "%s: %s" % (type(e).__name__, str(e)[:120])}
    for ctx, hdrs in YT_DASH_CLIENTS:
        name = ctx["client"]["clientName"]
        try:
            d = yt_dash_player(vid, ctx, hdrs)
            ps = d.get("playabilityStatus", {})
            sd = d.get("streamingData") or {}
            out["clients"].append({"name": name, "status": ps.get("status"),
                                   "reason": str(ps.get("reason"))[:90],
                                   "adaptive": len(sd.get("adaptiveFormats") or []),
                                   "formats": len(sd.get("formats") or [])})
        except Exception as e:
            out["clients"].append({"name": name, "err": "%s: %s" % (type(e).__name__, str(e)[:100])})
    for ctx, ua in YT_PLAYERS:
        name = ctx["client"]["clientName"]
        try:
            d = yt_post("player", {"context": ctx, "videoId": vid}, ua)
            ps = d.get("playabilityStatus", {})
            sd = d.get("streamingData") or {}
            out["clients"].append({"name": name, "status": ps.get("status"),
                                   "reason": str(ps.get("reason"))[:90],
                                   "adaptive": len(sd.get("adaptiveFormats") or []),
                                   "formats": len(sd.get("formats") or [])})
        except Exception as e:
            out["clients"].append({"name": name, "err": "%s: %s" % (type(e).__name__, str(e)[:100])})
    return JSONResponse(out, headers=CORS)


# --- YouTube Oke remote link (phone-as-remote via QR / room code) ---
# One screen plays the karaoke (usually a TV/phone fullscreen), another
# phone scans the QR and acts as the remote: search + reserve songs into a
# shared queue while playback continues. State lives in memory per room
# (single region) with a 2-hour TTL; the player polls every 2s and executes
# play/skip commands, while the remote only enqueues / presses Next.
import random as _random
import threading as _threading
import uuid as _uuid

_ROOMS = {}
_ROOMS_LOCK = _threading.Lock()
_ROOM_TTL = 2 * 3600
_ROOM_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def _room_new_code():
    while True:
        code = "".join(_random.choice(_ROOM_ALPHABET) for _ in range(6))
        if code not in _ROOMS:
            return code


def _room_get(code, create=False):
    code = (code or "").strip().upper()
    if not code:
        return None
    now = time.time()
    room = _ROOMS.get(code)
    if room and now - room["ts"] > _ROOM_TTL:
        del _ROOMS[code]
        room = None
    if room is None and create:
        room = {"queue": [], "now": None, "rev": 0, "cmd": None, "ts": now, "seq": 0}
        _ROOMS[code] = room
    if room is not None:
        room["ts"] = now
    return room


def _room_state(code, room):
    return {"code": code, "queue": room["queue"], "now": room["now"],
            "rev": room["rev"], "cmd": room["cmd"]}


@app.post("/ytlink/create")
def ytlink_create():
    with _ROOMS_LOCK:
        code = _room_new_code()
        _room_get(code, create=True)
        return JSONResponse({"code": code}, headers=CORS)


@app.get("/ytlink/{code}/state")
def ytlink_state(code: str):
    with _ROOMS_LOCK:
        room = _room_get(code)
        if room is None:
            return JSONResponse({"error": "room not found or expired"}, status_code=404, headers=CORS)
        return JSONResponse(_room_state(code.upper(), room), headers=CORS)


@app.post("/ytlink/{code}/enqueue")
async def ytlink_enqueue(code: str, request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid json"}, status_code=400, headers=CORS)
    if not body.get("id"):
        return JSONResponse({"error": "missing id"}, status_code=400, headers=CORS)
    reserver = str(body.get("reserver") or "Guest").strip()[:40] or "Guest"
    with _ROOMS_LOCK:
        room = _room_get(code, create=True)
        # Fair turns: a reserver's Nth queued song gets round N-1 (their 1st
        # song is round 0), and new songs insert before the first queued song
        # of a later round — so everyone gets one turn before anyone's
        # second song plays. Manual reorder still applies on top.
        prior = ([room["now"]] if room["now"] else []) + room["queue"]
        rnd = sum(1 for q in prior
                  if str(q.get("reserver") or "Guest").strip().lower() == reserver.lower())
        room["seq"] = room.get("seq", 0) + 1
        item = {
            "uid": _uuid.uuid4().hex[:10],
            "id": str(body.get("id")),
            "title": str(body.get("title") or "YouTube video")[:200],
            "artist": str(body.get("artist") or "YouTube")[:120],
            "art": str(body.get("art") or "")[:500],
            "duration": str(body.get("duration") or "")[:30],
            "reserver": reserver,
            "round": rnd,
            "seq": room["seq"],
        }
        idx = next((i for i, q in enumerate(room["queue"]) if int(q.get("round") or 0) > rnd),
                   len(room["queue"]))
        room["queue"].insert(idx, item)
        if len(room["queue"]) > 60:
            room["queue"] = room["queue"][-60:]
        return JSONResponse({"ok": True, "uid": item["uid"], "queue_len": len(room["queue"])}, headers=CORS)


@app.post("/ytlink/{code}/remove")
async def ytlink_remove(code: str, request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid json"}, status_code=400, headers=CORS)
    uid = str(body.get("uid") or "")
    with _ROOMS_LOCK:
        room = _room_get(code)
        if room is None:
            return JSONResponse({"error": "room not found or expired"}, status_code=404, headers=CORS)
        room["queue"] = [q for q in room["queue"] if q.get("uid") != uid]
        return JSONResponse(_room_state(code.upper(), room), headers=CORS)


@app.post("/ytlink/{code}/reorder")
async def ytlink_reorder(code: str, request: Request):
    """Move a queued song one step up/down (dir=-1|1) for remote queue mgmt."""
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid json"}, status_code=400, headers=CORS)
    uid = str(body.get("uid") or "")
    try:
        direction = int(body.get("dir") or 0)
    except Exception:
        direction = 0
    with _ROOMS_LOCK:
        room = _room_get(code)
        if room is None:
            return JSONResponse({"error": "room not found or expired"}, status_code=404, headers=CORS)
        idx = next((i for i, q in enumerate(room["queue"]) if q.get("uid") == uid), -1)
        if idx >= 0 and direction in (-1, 1):
            ni = idx + direction
            if 0 <= ni < len(room["queue"]):
                room["queue"][idx], room["queue"][ni] = room["queue"][ni], room["queue"][idx]
        return JSONResponse(_room_state(code.upper(), room), headers=CORS)


@app.post("/ytlink/{code}/command")
async def ytlink_command(code: str, request: Request):
    """Remote/player commands. type=next: advance atomically (pop queue into
    now + cmd play, or clear now + cmd stop). type=skip: cmd skip only."""
    try:
        body = await request.json()
    except Exception:
        body = {}
    ctype = str(body.get("type") or "next")
    with _ROOMS_LOCK:
        room = _room_get(code, create=True)
        if ctype == "next":
            if room["queue"]:
                room["now"] = room["queue"].pop(0)
                room["rev"] += 1
                room["cmd"] = {"type": "play", "item": room["now"], "rev": room["rev"]}
            else:
                room["now"] = None
                room["rev"] += 1
                room["cmd"] = {"type": "stop", "rev": room["rev"]}
        elif ctype == "play_item":
            uid = str(body.get("uid") or "")
            idx = next((i for i, q in enumerate(room["queue"]) if q.get("uid") == uid), -1)
            if idx >= 0:
                room["now"] = room["queue"].pop(idx)
                room["rev"] += 1
                room["cmd"] = {"type": "play", "item": room["now"], "rev": room["rev"]}
        elif ctype == "skip":
            room["rev"] += 1
            room["cmd"] = {"type": "skip", "rev": room["rev"]}
        return JSONResponse(_room_state(code.upper(), room), headers=CORS)


@app.post("/ytlink/{code}/done")
async def ytlink_done(code: str, request: Request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    uid = str(body.get("uid") or "")
    with _ROOMS_LOCK:
        room = _room_get(code)
        if room is None:
            return JSONResponse({"error": "room not found or expired"}, status_code=404, headers=CORS)
        if room["now"] and room["now"].get("uid") == uid:
            room["now"] = None
            room["rev"] += 1
        return JSONResponse(_room_state(code.upper(), room), headers=CORS)


# --- YouTube Music (catalogue-quality metadata: track, artist, album, duration) ---
YTM_CTX = {"client": {"clientName": "WEB_REMIX", "clientVersion": "1.20250204.01.00",
                      "hl": "en", "gl": "PH"}}
YTM_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
YTM_SONGS = "EgWKAQIIAWoKEAkQBRAKEAMQBA%3D%3D"


def ytm_post(path, payload):
    req = urllib.request.Request(
        "https://music.youtube.com/youtubei/v1/" + path + "?prettyPrint=false",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": YTM_UA,
                 "Origin": "https://music.youtube.com",
                 "Referer": "https://music.youtube.com/"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _runs_text(node):
    if not node:
        return ""
    if node.get("simpleText"):
        return node["simpleText"]
    return "".join(str(r.get("text", "")) for r in (node.get("runs") or []))


def _dur_secs(s):
    try:
        total = 0
        for part in str(s or "").split(":"):
            total = total * 60 + int(part)
        return total
    except Exception:
        return 0


@app.get("/ytm/search")
def ytm_search(request: Request):
    q = request.query_params.get("q", "")
    if not q:
        return JSONResponse({"results": []}, headers=CORS)
    try:
        d = ytm_post("search", {"context": YTM_CTX, "query": q, "params": YTM_SONGS})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=502, headers=CORS)

    out, seen = [], set()

    def walk(n, dep=0):
        if dep > 12 or not isinstance(n, (dict, list)):
            return
        if isinstance(n, list):
            for x in n:
                walk(x, dep + 1)
            return
        r = n.get("musicResponsiveListItemRenderer")
        if isinstance(r, dict):
            vid = ""
            try:
                vid = r["playlistItemData"]["videoId"]
            except Exception:
                try:
                    vid = (r["overlay"]["musicItemThumbnailOverlayRenderer"]["content"]
                           ["musicPlayButtonRenderer"]["playNavigationEndpoint"]
                           ["watchEndpoint"]["videoId"])
                except Exception:
                    pass
            cols = r.get("flexColumns") or []
            title = _runs_text((cols[0].get("musicResponsiveListItemFlexColumnRenderer", {})
                                .get("text")) if cols else None)
            sub = _runs_text((cols[1].get("musicResponsiveListItemFlexColumnRenderer", {})
                              .get("text")) if len(cols) > 1 else None)
            parts = [p.strip() for p in sub.split("\u2022") if p.strip()]
            artist = parts[0] if parts else "YouTube Music"
            album = parts[1] if len(parts) > 2 else ""
            duration = parts[-1] if len(parts) > 1 and ":" in parts[-1] else ""
            art = ""
            try:
                art = (r["thumbnail"]["musicThumbnailRenderer"]["thumbnail"]
                       ["thumbnails"][-1]["url"])
            except Exception:
                pass
            if vid and title and vid not in seen and _dur_secs(duration) <= 1200 and len(title) <= 100:
                seen.add(vid)
                out.append({"id": vid, "title": title, "artist": artist,
                            "album": album, "duration": duration, "art": art})
        for k in n:
            if isinstance(n[k], (dict, list)):
                walk(n[k], dep + 1)

    walk(d)
    return JSONResponse({"results": out[:40]}, headers=CORS)


# --- Audius: full-length streaming that works from server IPs ---
AUD_API = "https://api.audius.co/v1"
AUD_APP = "StreamOke"


def _mmss(secs):
    try:
        s = int(secs)
    except Exception:
        return ""
    if s <= 0:
        return ""
    return "%d:%02d" % (s // 60, s % 60)


@app.get("/diag")
def diag(request: Request):
    """Report which HTTP transports the media relay can actually use."""
    target = request.query_params.get("u", "")
    out = {"httpx": None, "h2": None, "probe": None,
           "yt_proxy": bool(YT_PROXY), "yt_cookie": bool(YT_COOKIE)}
    try:
        import httpx
        out["httpx"] = httpx.__version__
    except Exception as e:
        out["httpx"] = "missing: %s" % e
    try:
        import h2
        out["h2"] = getattr(h2, "__version__", "ok")
    except Exception as e:
        out["h2"] = "missing: %s" % e
    if target:
        h = {"User-Agent": MEDIA_UA, "Accept": "*/*", "Range": "bytes=0-1023"}
        blob = request.query_params.get("h", "")
        if blob:
            try:
                padded = blob + "=" * (-len(blob) % 4)
                dec = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
                if isinstance(dec, dict):
                    h.update({str(k): str(v) for k, v in dec.items() if v is not None})
            except Exception:
                pass
        probe = {}
        c = _h2_client()
        if c is not None:
            try:
                r = c.get(target, headers=h)
                probe["httpx"] = "%s %s" % (r.status_code, r.headers.get("content-type"))
            except Exception as e:
                probe["httpx"] = "error: %s" % e
        try:
            req = urllib.request.Request(target, headers=h)
            try:
                r2 = urllib.request.urlopen(req, timeout=20)
            except urllib.error.HTTPError as e:
                r2 = e
            probe["urllib"] = "%s %s" % (getattr(r2, "status", 0), r2.headers.get("content-type"))
        except Exception as e:
            probe["urllib"] = "error: %s" % e
        out["probe"] = probe
    return JSONResponse(out, headers=CORS)


@app.get("/aud/search")
def aud_search(request: Request):
    q = request.query_params.get("q", "")
    if not q:
        return JSONResponse({"results": []}, headers=CORS)
    url = "%s/tracks/search?query=%s&limit=30&app_name=%s" % (
        AUD_API, urllib.parse.quote(q), AUD_APP)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0",
                                                   "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=25) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=502, headers=CORS)

    out = []
    for t in (d.get("data") or []):
        art = t.get("artwork") or {}
        out.append({
            "id": t.get("id", ""),
            "title": t.get("title", ""),
            "artist": (t.get("user") or {}).get("name", "") or "Audius",
            "album": t.get("genre", "") or "",
            "duration": _mmss(t.get("duration")),
            "art": art.get("480x480") or art.get("150x150") or "",
        })
    return JSONResponse({"results": out}, headers=CORS)


@app.api_route("/nat", methods=["GET", "POST", "OPTIONS"])
async def nat(request: Request):
    """JSON API relay for Movie Oke.

    The Movie Oke client was written against an Android bridge that returned both
    the response body *and* response headers (the auth token arrives in the
    ``x-user`` header). A browser fetch cannot read those cross-origin, so this
    endpoint replays the signed request server-side and hands back an envelope.
    Always answers 200 so the client can branch on ``status`` itself.
    """
    if request.method == "OPTIONS":
        return Response(status_code=204, headers=CORS)
    target = request.query_params.get("u", "")
    if not target:
        return JSONResponse({"status": 0, "text": "", "xuser": "", "error": "missing u"}, headers=CORS)
    # The client sometimes relays a bare path (its own /api/stream routes). Resolve
    # those against this deployment so they hit our own handlers instead of failing
    # inside urllib with "unknown url type".
    if target.startswith("//"):
        target = request.url.scheme + ":" + target
    elif target.startswith("/"):
        target = str(request.base_url).rstrip("/") + target
    headers = {}
    blob = request.query_params.get("h", "")
    if blob:
        try:
            padded = blob + "=" * (-len(blob) % 4)
            decoded = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
            if isinstance(decoded, dict):
                headers = {str(k): str(v) for k, v in decoded.items() if v is not None}
        except Exception:
            pass
    if not headers.get("User-Agent"):
        headers["User-Agent"] = MEDIA_UA
    payload = None
    if request.method == "POST":
        try:
            payload = await request.body()
        except Exception:
            payload = None
        if payload is None:
            payload = b""
    # urllib blocks, and the relayed URL is frequently one of our own routes, so it
    # must run off the event loop or the request deadlocks against itself.
    try:
        code, text, xuser = await run_in_threadpool(_nat_fetch, target, headers, payload)
        return JSONResponse({"status": code, "text": text, "xuser": xuser}, headers=CORS)
    except Exception as e:
        return JSONResponse({"status": 0, "text": "", "xuser": "", "error": str(e)}, headers=CORS)


def _nat_fetch(target, headers, payload):
    req = urllib.request.Request(target, data=payload, headers=headers,
                                 method="POST" if payload is not None else "GET")
    try:
        resp = urllib.request.urlopen(req, timeout=45)
    except urllib.error.HTTPError as e:
        resp = e
    raw = resp.read()
    text = raw.decode("utf-8", "replace")
    code = getattr(resp, "status", None) or getattr(resp, "code", 0) or 0
    xuser = (resp.headers.get("x-user") or resp.headers.get("x-user-token")
             or resp.headers.get("x-token") or "")
    return code, text, xuser


@app.get("/proxy")
def proxy(request: Request):
    target = request.query_params.get("u", "")
    if not target:
        return JSONResponse({"error": "missing u"}, status_code=400, headers=CORS)
    headers = {}
    blob = request.query_params.get("h", "")
    if blob:
        try:
            padded = blob + "=" * (-len(blob) % 4)
            decoded = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
            if isinstance(decoded, dict):
                headers = {str(k): str(v) for k, v in decoded.items() if v is not None}
        except Exception:
            pass
    if not headers.get("User-Agent"):
        headers["User-Agent"] = MEDIA_UA
    if not headers.get("Accept"):
        headers["Accept"] = "*/*"
    rng = safe_range(request.headers.get("Range"))
    if rng:
        headers["Range"] = rng
    is_download = request.query_params.get("dl") == "1"
    dl_name = re.sub(r'[\r\n"\\]', "_", request.query_params.get("fn") or "download.mp4")[:180]

    # Many of the movie CDNs answer 426 Upgrade Required to HTTP/1.1 requests
    # but serve fine over HTTP/2, which urllib cannot speak. Try httpx first.
    client = _h2_client()
    if client is not None:
        try:
            req = client.build_request("GET", target, headers=headers)
            resp = client.send(req, stream=True)
            ctype = resp.headers.get("Content-Type", "application/octet-stream")
            if relay_blocked(ctype, is_download):
                try:
                    resp.close()
                except Exception:
                    pass
                return JSONResponse({"error": "media relay only"}, status_code=403, headers=CORS)
            hdrs = dict(CORS)
            for k in ("Content-Range", "Accept-Ranges", "Content-Length"):
                if resp.headers.get(k):
                    hdrs[k] = resp.headers[k]
            # A range request is a slice of an immutable media file: let the
            # browser keep it so a seek or replay does not cross the relay again.
            hdrs["Cache-Control"] = "public, max-age=86400" if rng else "public, max-age=600"
            if is_download:
                hdrs["Content-Disposition"] = 'attachment; filename="%s"' % dl_name
            return StreamingResponse(_h2_body(resp), status_code=resp.status_code,
                                     media_type=ctype, headers=hdrs)
        except Exception:
            pass

    try:
        req = urllib.request.Request(target, headers=headers)
        try:
            resp = urllib.request.urlopen(req, timeout=90)
        except urllib.error.HTTPError as e:
            resp = e
        ctype = resp.headers.get("Content-Type", "application/octet-stream")
        if relay_blocked(ctype, is_download):
            try:
                resp.close()
            except Exception:
                pass
            return JSONResponse({"error": "media relay only"}, status_code=403, headers=CORS)
        hdrs = dict(CORS)
        for k in ("Content-Range", "Accept-Ranges", "Content-Length"):
            if resp.headers.get(k):
                hdrs[k] = resp.headers[k]
        hdrs["Cache-Control"] = "public, max-age=86400" if rng else "public, max-age=600"
        if is_download:
            hdrs["Content-Disposition"] = 'attachment; filename="%s"' % dl_name
        return StreamingResponse(stream_body(resp, hdrs), status_code=resp.status,
                                  media_type=ctype, headers=hdrs)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=502, headers=CORS)


# ---------------------------------------------------------------------------
# Bundle download: one .zip holding the video and the subtitle picked with it.
#
# The plain path clicks an <a download> at /proxy, and Safari on iPad sometimes
# ignores that and plays the file in a tab instead of saving it. A single
# attachment response cannot be swallowed that way, and it also keeps the pair
# together: the subtitle lands next to the video instead of being saved
# separately (or not at all).
# ---------------------------------------------------------------------------


class _ZipPipe:
    """Write-only sink so zipfile can stream into a queue as it goes."""

    def __init__(self, sink):
        self.sink = sink

    def write(self, data):
        if data:
            self.sink.put(bytes(data))
        return len(data)

    def flush(self):
        pass


# The app fetches its homepage straight from the PH-localized h5 mirrors
# (host=moviebox.ph). The generic upstream behind /home serves a different,
# global section list, which is why the web homepage looked nothing like the
# app's. Mirror the app: try the same bases, keep a short-lived cache.
_PH_HOME_BASES = [
    "https://h5-api.aoneroom.com/wefeed-h5api-bff",
    "https://123moviesfree.club/wefeed-h5api-bff",
    "https://movie-box.co/wefeed-h5api-bff",
    "https://movieboxonline.net/wefeed-h5api-bff",
    "https://netnaija.film/wefeed-h5api-bff",
    "https://movieboxhd.net/wefeed-h5api-bff",
]
_PH_HOME_CACHE = {"t": 0.0, "body": b""}


def _ph_home_feed() -> bytes:
    now = time.time()
    if _PH_HOME_CACHE["body"] and now - _PH_HOME_CACHE["t"] < 120:
        return _PH_HOME_CACHE["body"]
    for base in _PH_HOME_BASES:
        try:
            req = urllib.request.Request(
                base + "/home?host=moviebox.ph",
                headers={
                    "User-Agent": "Mozilla/5.0 (Linux; Android 15; Pixel 9) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/154.0.0.0 Mobile Safari/537.36",
                    "Referer": "https://moviebox.ph/",
                    "Accept": "application/json",
                    "Accept-Encoding": "gzip",
                },
            )
            with urllib.request.urlopen(req, timeout=25) as resp:
                body = resp.read()
            if body[:2] == b"\x1f\x8b":
                body = gzip.decompress(body)
            doc = json.loads(body.decode("utf-8", "replace"))
            data = doc.get("data") if isinstance(doc, dict) else None
            if isinstance(data, dict) and ("operatingList" in data or "items" in data):
                _PH_HOME_CACHE.update(t=now, body=body)
                return body
            if isinstance(doc, dict) and "operatingList" in doc:
                _PH_HOME_CACHE.update(t=now, body=body)
                return body
        except Exception:
            continue
    return _PH_HOME_CACHE["body"]


def _bundle_headers(request: Request) -> dict:
    """Same header contract as /proxy: a base64 JSON blob plus an optional cookie."""
    headers = {}
    blob = request.query_params.get("h", "")
    if blob:
        try:
            padded = blob + "=" * (-len(blob) % 4)
            decoded = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
            if isinstance(decoded, dict):
                headers = {str(k): str(v) for k, v in decoded.items() if v is not None}
        except Exception:
            pass
    cookie = request.query_params.get("c", "")
    if cookie:
        headers["Cookie"] = cookie
    headers.setdefault("User-Agent", MEDIA_UA)
    headers.setdefault("Accept", "*/*")
    return headers


def _bundle_name(raw: str) -> str:
    clean = re.sub(r'[\r\n"\\/:*?<>|]+', "_", raw or "movie").strip(" ._")
    return (clean or "movie")[:90]


def _bundle_ext(url: str, ctype: str = "") -> str:
    ext = os.path.splitext(urllib.parse.urlsplit(url).path)[1].lower().lstrip(".")
    if ext in ("mp4", "mkv", "webm", "m4v", "mov", "avi", "ts"):
        return ext
    ctype = (ctype or "").lower()
    if "matroska" in ctype:
        return "mkv"
    if "webm" in ctype:
        return "webm"
    return "mp4"


def _sub_ext(url: str, body: bytes) -> str:
    ext = os.path.splitext(urllib.parse.urlsplit(url).path)[1].lower().lstrip(".")
    if ext in ("srt", "ass", "ssa", "vtt", "sub"):
        return ext
    head = body[:600].lstrip(b"\xef\xbb\xbf").lstrip()
    if head[:6] == b"WEBVTT":
        return "vtt"
    if head[:13] == b"[Script Info]" or b"\nDialogue:" in body[:8000]:
        return "ass"
    return "srt"


def _open_bundle_media(target: str, headers: dict):
    """Open a media URL for reading. Returns (chunk iterator, content type)."""
    client = _h2_client()
    if client is not None:
        try:
            req = client.build_request("GET", target, headers=headers)
            resp = client.send(req, stream=True)
            if resp.status_code >= 400:
                resp.close()
                raise RuntimeError("upstream %s" % resp.status_code)
            return _h2_body(resp), resp.headers.get("Content-Type", "application/octet-stream")
        except Exception:
            pass
    req = urllib.request.Request(target, headers=headers)
    resp = urllib.request.urlopen(req, timeout=90)
    return stream_body(resp, {}), resp.headers.get("Content-Type", "application/octet-stream")


@app.get("/bundle")
def bundle(request: Request):
    video = request.query_params.get("v", "")
    if not video:
        return JSONResponse({"error": "missing v"}, status_code=400, headers=CORS)
    name = _bundle_name(request.query_params.get("n", ""))
    headers = _bundle_headers(request)
    sub_url = request.query_params.get("s", "")

    try:
        chunks, ctype = _open_bundle_media(video, headers)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=502, headers=CORS)

    sub_name, sub_body = "", b""
    if sub_url:
        # The browser hands us its own /proxy-wrapped subtitle URL; if that
        # round-trip fails, unwrap it and fetch the caption CDN directly.
        sub_urls = [sub_url]
        try:
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(sub_url).query)
            if qs.get("u"):
                sub_urls.append(qs["u"][-1])
        except Exception:
            pass
        for su in sub_urls:
            try:
                sreq = urllib.request.Request(su, headers=headers)
                with urllib.request.urlopen(sreq, timeout=45) as sresp:
                    sub_body = sresp.read(4 * 1024 * 1024)
                if sub_body:
                    sub_name = "%s.%s" % (name, _sub_ext(su, sub_body))
                    break
            except Exception:
                sub_body = b""

    video_name = "%s.%s" % (name, _bundle_ext(video, ctype))
    sink: "queue.Queue" = queue.Queue(maxsize=8)
    done = object()

    def worker():
        # ZIP_STORED: the video is already compressed, so deflating it would only
        # cost time and CPU. zipfile writes the entries with data descriptors, so
        # sizes never have to be known in advance.
        try:
            with zipfile.ZipFile(_ZipPipe(sink), "w", zipfile.ZIP_STORED, allowZip64=True) as zf:
                with zf.open(video_name, "w", force_zip64=True) as dst:
                    for chunk in chunks:
                        if chunk:
                            dst.write(chunk)
                if sub_name and sub_body:
                    zf.writestr(sub_name, sub_body)
        except Exception:
            pass
        finally:
            sink.put(done)

    threading.Thread(target=worker, daemon=True).start()

    def body():
        while True:
            item = sink.get()
            if item is done:
                break
            yield item

    return StreamingResponse(
        body(),
        media_type="application/zip",
        headers={"Content-Disposition": 'attachment; filename="%s.zip"' % name,
                 "Cache-Control": "no-store", **CORS},
    )


@app.api_route("/hls/{rest:path}", methods=["GET", "HEAD"])
def hls(rest: str, request: Request):
    parts = urllib.parse.urlsplit(rest)
    seg = parts.path.split("/")
    key = seg[0] if seg else ""
    tail = "/".join(seg[1:])
    query = request.url.query or parts.query
    if query:
        tail += "?" + query
    headers = {"User-Agent": HLS_UA, "Accept": "*/*"}
    direct = False
    base = HLS_HOSTS.get(key)
    if key == "generic" and tail:
        try:
            raw = tail.split("/")[0]
            padded = raw + "=" * (-len(raw) % 4)
            target = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
        except Exception:
            target = ""
        headers["User-Agent"] = MEDIA_UA
        direct = True
    elif base:
        target = base + tail
    else:
        return JSONResponse({"error": "unknown channel"}, status_code=404, headers=CORS)
    if not target.startswith(("http://", "https://")):
        return JSONResponse({"error": "invalid target"}, status_code=400, headers=CORS)
    rng = safe_range(request.headers.get("Range"))
    if rng:
        headers["Range"] = rng
    try:
        req = urllib.request.Request(target, headers=headers)
        try:
            resp = urllib.request.urlopen(req, timeout=90)
        except urllib.error.HTTPError as e:
            resp = e
        if resp.status in (301, 302, 303, 307, 308):
            loc = resp.headers.get("Location") or ""
            if direct or not loc.startswith(("http://", "https://")):
                joined = urllib.parse.urljoin(target, loc)
                b = base64.urlsafe_b64encode(joined.encode("utf-8")).decode("ascii").rstrip("=")
                rewrite = "/hls/generic/" + b + "/index.m3u8"
            else:
                lp = urllib.parse.urlsplit(loc)
                rewrite = "/hls/" + key + "/" + lp.path.lstrip("/") + (("?" + lp.query) if lp.query else "")
            try:
                resp.close()
            except Exception:
                pass
            return RedirectResponse(url=rewrite, status_code=resp.status, headers=CORS)
        ctype = resp.headers.get("Content-Type", "application/vnd.apple.mpegurl")
        path_l = urllib.parse.urlsplit(target).path.lower()
        is_m3u8 = ".m3u8" in path_l or "mpegurl" in ctype.lower()
        if is_m3u8:
            body = resp.read()
            text = body.decode("utf-8", "replace")
            lines = []
            for line in text.splitlines():
                s = line.strip()
                if not s:
                    continue
                if s.startswith("#"):
                    if s.startswith("#EXT-X-KEY:") and "URI=" in s:
                        def keyuri(m):
                            v = m.group(1)
                            if v.startswith(("http://", "https://")):
                                b = base64.urlsafe_b64encode(v.encode("utf-8")).decode("ascii").rstrip("=")
                                return 'URI="/hls/generic/' + b + '/key"'
                            return 'URI="' + urllib.parse.urljoin(target, v) + '"'
                        s = re.sub(r'URI="([^"]+)"', keyuri, s)
                    lines.append(s)
                    continue
                absu = urllib.parse.urljoin(target, s)
                if direct:
                    b = base64.urlsafe_b64encode(absu.encode("utf-8")).decode("ascii").rstrip("=")
                    suffix = "index.m3u8" if absu.split("?")[0].lower().endswith(".m3u8") else "seg"
                    lines.append("/hls/generic/" + b + "/" + suffix)
                else:
                    u = urllib.parse.urlsplit(absu)
                    lines.append("/hls/" + key + "/" + u.path.lstrip("/") + (("?" + u.query) if u.query else ""))
            try:
                resp.close()
            except Exception:
                pass
            body = ("\n".join(lines) + "\n").encode("utf-8")
            hdrs = dict(CORS)
            hdrs["Content-Length"] = str(len(body))
            hdrs["Cache-Control"] = "no-cache"
            return Response(content=body, media_type="application/vnd.apple.mpegurl", headers=hdrs)
        if relay_blocked(ctype):
            try:
                resp.close()
            except Exception:
                pass
            return JSONResponse({"error": "media relay only"}, status_code=403, headers=CORS)
        hdrs = dict(CORS)
        for k in ("Content-Range", "Accept-Ranges"):
            if resp.headers.get(k):
                hdrs[k] = resp.headers[k]
        hdrs["Cache-Control"] = "public, max-age=86400"
        return StreamingResponse(stream_body(resp, hdrs), status_code=resp.status,
                                  media_type=ctype, headers=hdrs)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=502, headers=CORS)


@app.post("/ytfetch")
async def ytfetch(request: Request):
    """Server-side YouTube request relay for the built-in Music Oke bridge.

    The ReChord UI talks to its companion extension with a signed postMessage
    envelope. In the web app we answer that envelope in the page and forward
    yt.fetch calls here, so no browser extension is needed.
    """
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid json"}, status_code=400, headers=CORS)
    url = str(body.get("url") or "")
    parsed = urllib.parse.urlparse(url)
    if parsed.hostname not in {
        "music.youtube.com", "www.youtube.com", "youtube.com", "s.youtube.com",
        "jnn-pa.googleapis.com", "www.google.com",
    }:
        return JSONResponse({"error": "host not allowed"}, status_code=400, headers=CORS)
    method = str(body.get("method") or "GET").upper()
    headers = dict(body.get("headers") or {})
    headers.pop("Accept-Encoding", None)
    headers.pop("accept-encoding", None)
    if not headers.get("User-Agent"):
        headers["User-Agent"] = MEDIA_UA
    payload = body.get("body")
    data = payload.encode("utf-8") if isinstance(payload, str) and payload else None
    for key, value in _yt_auth_headers(url, str(body.get("cookie") or "")).items():
        headers.setdefault(key, value)
    opener = _yt_opener()

    def run():
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with opener(req, timeout=45) as resp:
                raw = resp.read()
                ctype = resp.headers.get_content_type()
                charset = resp.headers.get_content_charset() or "utf-8"
                text = raw.decode(charset, "replace") if ctype.startswith("text/") or "json" in ctype else base64.b64encode(raw).decode()
                return {
                    "status": resp.status,
                    "headers": dict(resp.headers.items()),
                    "body": text,
                    "bodyEncoding": "text" if ctype.startswith("text/") or "json" in ctype else "base64",
                    "url": resp.geturl(),
                }
        except urllib.error.HTTPError as e:
            raw = e.read()
            return {"status": e.code, "headers": dict(e.headers.items()),
                    "body": raw.decode("utf-8", "replace"), "bodyEncoding": "text", "url": url}

    try:
        return JSONResponse(await run_in_threadpool(run), headers=CORS)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=502, headers=CORS)


@app.api_route("/ytmedia", methods=["GET", "HEAD"])
async def ytmedia(request: Request):
    """Same-origin relay for YouTube media URLs used by the built-in Music Oke bridge.

    Shaka fetches the audio URLs from the player response directly. The old
    browser extension supplied an Access-Control-Allow-Origin header; without
    it the browser blocks googlevideo.com. Serving the bytes from this origin
    removes the CORS dependency, and the Range headers keep byte seeking intact.
    """
    target = request.query_params.get("url") or ""
    parsed = urllib.parse.urlparse(target)
    host = parsed.hostname or ""
    if parsed.scheme != "https" or not (host == "googlevideo.com" or host.endswith(".googlevideo.com")):
        return Response(status_code=400, content="host not allowed")

    headers = {"User-Agent": MEDIA_UA}
    range_header = request.headers.get("range")
    if range_header:
        headers["Range"] = range_header
    opener = _yt_opener()

    def run():
        req = urllib.request.Request(target, headers=headers, method=request.method)
        try:
            with opener(req, timeout=45) as resp:
                raw = b"" if request.method == "HEAD" else resp.read()
                out = {}
                for key in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges", "ETag", "Last-Modified"):
                    value = resp.headers.get(key)
                    if value:
                        out[key] = value
                out["Cache-Control"] = "private, max-age=3600"
                out["Access-Control-Allow-Origin"] = "*"
                return raw, resp.status, out
        except urllib.error.HTTPError as e:
            return b"", e.code, {"Cache-Control": "no-store"}

    try:
        raw, status, out = await run_in_threadpool(run)
        return Response(content=raw, status_code=status, headers=out)
    except Exception as e:
        return Response(status_code=502, content=str(e))


# ---- Deezer source ---------------------------------------------------------------
#
# YouTube answers this backend with "Sign in to confirm you're not a bot" because
# the gate is applied per egress address. Deezer has no such gate: an account
# session (the `arl` cookie) is enough, and its CDN serves the file directly.
# The protocol is Deezer's own, ported from Spotui's DeezerSession/DeezerCrypto
# (GPLv3, github.com/Spotui/Spotui):
#
#   1. deezer.getUserData with `Cookie: arl=…` bootstraps an api_token, the
#      session id, and the account's license_token + entitled quality.
#   2. song.getListData returns the per-track TRACK_TOKEN.
#   3. POST media.deezer.com/v1/get_url exchanges license_token + TRACK_TOKEN
#      for a CDN URL, with cipher BF_CBC_STRIPE.
#   4. That stream is Blowfish-CBC encrypted on every third 2048-byte chunk,
#      keyed by MD5(track_id) folded with a fixed secret.
#
# DEEZER_ARL can be set deployment-wide; a per-request arl (from Settings)
# takes precedence, exactly like YT_COOKIE.

DEEZER_ARL = os.environ.get("DEEZER_ARL", "").strip()
DEEZER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
             "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
DEEZER_SECRET = b"g4el58wc0zvf9na1"
DEEZER_IV = bytes([0, 1, 2, 3, 4, 5, 6, 7])
DEEZER_CHUNK = 2048
DEEZER_QUALITY_NAME = {9: "FLAC", 3: "MP3 320", 1: "MP3 128"}
DEEZER_FORMAT = {9: "FLAC", 3: "MP3_320", 1: "MP3_128"}
_deezer_sessions = {}


def _deezer_arl(request=None, supplied: str = "") -> str:
    return (supplied or "").strip() or DEEZER_ARL


def _deezer_post(url: str, body: dict, cookie: str) -> dict:
    payload = json.dumps(body).encode()
    req = urllib.request.Request(url, data=payload, headers={
        "User-Agent": DEEZER_UA,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Cookie": cookie,
        "Origin": "https://www.deezer.com",
        "Referer": "https://www.deezer.com/",
    })
    with urllib.request.urlopen(req, timeout=25) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def _deezer_gw(arl: str, method: str, body: dict, token: str = "null", sid: str = "") -> dict:
    cookie = "arl=" + arl + (("; sid=" + sid) if sid else "")
    url = ("https://www.deezer.com/ajax/gw-light.php?method=" + method +
           "&input=3&api_version=1.0&api_token=" + urllib.parse.quote(token or "null"))
    return _deezer_post(url, body, cookie)


def _deezer_session(arl: str) -> dict:
    """Bootstrap (and cache) the account session for [arl]."""
    cached = _deezer_sessions.get(arl)
    if cached and cached.get("license") and time.time() - cached["at"] < 1200:
        return cached
    data = _deezer_gw(arl, "deezer.getUserData", {})
    results = data.get("results") or {}
    if not isinstance(results, dict) or not results.get("checkForm"):
        raise ValueError("Deezer refused the session: the arl cookie is invalid or logged out")
    user_id = results.get("USER_ID") or 0
    options = ((results.get("USER") or {}).get("OPTIONS") or {})
    if not user_id or not options:
        raise ValueError("Deezer returned no account for this arl cookie")
    quality = 9 if (options.get("web_lossless") or options.get("mobile_lossless")) else \
        3 if (options.get("web_hq") or options.get("mobile_hq")) else 1
    session = {
        "token": results["checkForm"],
        "sid": results.get("SESSION_ID") or "",
        "license": options.get("license_token") or "",
        "quality": quality,
        "user": user_id,
        "at": time.time(),
    }
    _deezer_sessions[arl] = session
    return session


def _deezer_track_token(session: dict, arl: str, track_id: str) -> str:
    data = _deezer_gw(arl, "song.getListData", {"sng_ids": [int(track_id)]},
                      token=session["token"], sid=session["sid"])
    results = data.get("results") or {}
    rows = results.get("data") or []
    if not rows:
        raise ValueError("Deezer returned no data for track " + str(track_id))
    token = rows[0].get("TRACK_TOKEN") or ""
    if not token:
        raise ValueError("Deezer did not release a stream token for track " + str(track_id))
    return token


def _deezer_stream_url(session: dict, arl: str, track_id: str, retry: bool = True) -> str:
    token = _deezer_track_token(session, arl, track_id)
    body = {
        "license_token": session["license"],
        "media": [{"type": "FULL",
                   "formats": [{"cipher": "BF_CBC_STRIPE",
                                "format": DEEZER_FORMAT[session["quality"]]}]}],
        "track_tokens": [token],
    }
    data = _deezer_post("https://media.deezer.com/v1/get_url", body, "arl=" + arl)
    for row in data.get("data") or []:
        for error in row.get("errors") or []:
            # 2001: the track token went stale. Refresh it once.
            if error.get("code") == 2001 and retry:
                _deezer_sessions.pop(arl, None)
                return _deezer_stream_url(_deezer_session(arl), arl, track_id, retry=False)
        for media in row.get("media") or []:
            for source in media.get("sources") or []:
                url = source.get("url")
                if url:
                    return url
    raise ValueError("Deezer returned no stream URL (the account may not be entitled to this track)")


def _deezer_key(track_id: str) -> bytes:
    """The Blowfish key: MD5(track id) hex folded with Deezer's fixed secret."""
    digest = hashlib.md5(str(track_id).encode()).hexdigest()
    return bytes(ord(digest[i]) ^ ord(digest[i + 16]) ^ DEEZER_SECRET[i] for i in range(16))


def _deezer_decrypt(raw: bytes, track_id: str, first_index: int = 0) -> bytes:
    """Decrypt BF_CBC_STRIPE: every third 2048-byte chunk, from the start of file.

    Each chunk is its own CBC message. Spotui decrypts with `Cipher.doFinal`,
    which resets to the IV afterwards, so a fresh cipher per chunk is required:
    pycryptodome would otherwise chain the state across chunks and corrupt
    everything after the first one.
    """
    try:
        from Crypto.Cipher import Blowfish
    except Exception as exc:  # pragma: no cover - dependency guard
        raise RuntimeError("pycryptodome is required to decrypt Deezer streams") from exc
    key = _deezer_key(track_id)
    out = bytearray(raw)
    for offset in range(0, len(out) - DEEZER_CHUNK + 1, DEEZER_CHUNK):
        index = first_index + offset // DEEZER_CHUNK
        if index % 3 == 0:
            cipher = Blowfish.new(key, Blowfish.MODE_CBC, DEEZER_IV)
            out[offset:offset + DEEZER_CHUNK] = cipher.decrypt(bytes(out[offset:offset + DEEZER_CHUNK]))
    return bytes(out)


@app.get("/deezer/status")
async def deezer_status(request: Request):
    """Whether a Deezer session is usable, and what quality it entitles."""
    arl = _deezer_arl(request, request.query_params.get("arl") or "")
    if not arl:
        return JSONResponse({"session": False, "reason": "no arl cookie set"}, headers=CORS)
    try:
        session = await run_in_threadpool(_deezer_session, arl)
        return JSONResponse({
            "session": True,
            "quality": DEEZER_QUALITY_NAME[session["quality"]],
            "user": session["user"],
        }, headers=CORS)
    except Exception as exc:
        return JSONResponse({"session": False, "reason": str(exc)}, headers=CORS)


@app.get("/deezer/resolve")
async def deezer_resolve(request: Request):
    """Resolve a track to a playable Deezer stream, by ISRC or title/artist."""
    params = request.query_params
    arl = _deezer_arl(request, params.get("arl") or "")
    if not arl:
        return JSONResponse({"error": "no arl cookie set"}, status_code=400, headers=CORS)

    track_id = params.get("id") or ""
    isrc = (params.get("isrc") or "").strip().upper()
    query = " ".join(x for x in [(params.get("artist") or "").strip(),
                                 (params.get("title") or "").strip()] if x)
    duration = int(params.get("duration") or 0)

    def run():
        if not track_id:
            found = ""
            if isrc:
                try:
                    data = json.loads(urllib.request.urlopen(
                        urllib.request.Request("https://api.deezer.com/track/isrc:" + isrc,
                                               headers={"User-Agent": DEEZER_UA}),
                        timeout=15).read())
                    if not data.get("error"):
                        found = str(data.get("id") or "")
                except Exception:
                    found = ""
            if not found and query:
                limit = 5 if duration else 1
                url = ("https://api.deezer.com/search/track?q=" +
                       urllib.parse.quote(query) + "&limit=" + str(limit))
                data = json.loads(urllib.request.urlopen(
                    urllib.request.Request(url, headers={"User-Agent": DEEZER_UA}),
                    timeout=15).read())
                best, best_delta = "", 1 << 30
                for row in data.get("data") or []:
                    rid = str(row.get("id") or "")
                    if not rid:
                        continue
                    delta = abs(int(row.get("duration") or 0) - duration) if duration else 0
                    if delta < best_delta:
                        best, best_delta = rid, delta
                # More than ten seconds out is a cover, a remix or another song.
                found = best if (not duration or best_delta <= 10) else ""
            track_id_local = found
        else:
            track_id_local = track_id
        if not track_id_local:
            raise ValueError("no Deezer match for this track")
        session = _deezer_session(arl)
        url = _deezer_stream_url(session, arl, track_id_local)
        return {"url": url, "track": track_id_local,
                "quality": DEEZER_QUALITY_NAME[session["quality"]]}

    try:
        result = await run_in_threadpool(run)
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=502, headers=CORS)

    # Hand back a same-origin URL so the page needs no CORS from dzcdn.net.
    relayed = "/deezer/media?track=" + result["track"] + "&url=" + urllib.parse.quote(result["url"], safe="")
    result["url"] = relayed
    return JSONResponse(result, headers=CORS)


@app.get("/deezer/media")
async def deezer_media(request: Request):
    """Relay a Deezer CDN stream, decrypting the Blowfish stripes.

    Ranges are aligned down to the 2048-byte chunk grid because decryption is
    chunk-aligned; the leading bytes are then trimmed so the caller still gets
    exactly the range it asked for.
    """
    target = request.query_params.get("url") or ""
    track_id = request.query_params.get("track") or ""
    parsed = urllib.parse.urlparse(target)
    host = parsed.hostname or ""
    if parsed.scheme != "https" or not (host.endswith("dzcdn.net") or host.endswith("deezer.com")):
        return Response(status_code=400, content="host not allowed")
    if not track_id.isdigit():
        return Response(status_code=400, content="track id required")

    range_header = request.headers.get("range") or ""
    start = end = None
    if range_header.startswith("bytes="):
        piece = range_header[6:].split(",")[0].strip()
        if "-" in piece:
            left, _, right = piece.partition("-")
            if left.strip():
                start = int(left)
                end = int(right) if right.strip() else None
            elif right.strip():
                # A suffix range ("bytes=-5000") is rare for audio; pass it through.
                start = None

    def run():
        headers = {"User-Agent": DEEZER_UA}
        aligned = 0
        if start is not None:
            aligned = (start // DEEZER_CHUNK) * DEEZER_CHUNK
            headers["Range"] = "bytes=" + str(aligned) + "-" + (str(end) if end is not None else "")
        req = urllib.request.Request(target, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                raw = resp.read()
                total = None
                content_range = resp.headers.get("Content-Range") or ""
                if "/" in content_range:
                    total = int(content_range.rsplit("/", 1)[1])
                elif start is None:
                    total = int(resp.headers.get("Content-Length") or len(raw))
                return raw, resp.status, resp.headers.get("Content-Type"), total, aligned
        except urllib.error.HTTPError as exc:
            return b"", exc.code, None, None, 0

    try:
        raw, status, media_type, total, aligned = await run_in_threadpool(run)
    except Exception as exc:
        return Response(status_code=502, content=str(exc))
    if status >= 400:
        return Response(status_code=status, content=b"")

    data = _deezer_decrypt(raw, track_id, first_index=aligned // DEEZER_CHUNK)
    out_headers = {"Accept-Ranges": "bytes", "Access-Control-Allow-Origin": "*",
                   "Cache-Control": "private, max-age=3600"}

    if start is None:
        if total is not None:
            out_headers["Content-Length"] = str(len(data))
        return Response(content=data, media_type=media_type or "audio/mpeg", headers=out_headers)

    trim = start - aligned
    body = data[trim:]
    if end is not None:
        body = body[: end - start + 1]
    if total is None:
        total = aligned + len(data)
    out_headers["Content-Range"] = "bytes " + str(start) + "-" + str(start + len(body) - 1) + "/" + str(total)
    out_headers["Content-Length"] = str(len(body))
    return Response(content=body, status_code=206, media_type=media_type or "audio/mpeg", headers=out_headers)


# --- Movie streams: H5 web-player resolver -----------------------------------
#
# The upstream MovieBox API started returning a 23-second "Update now. Keep
# watching." notice video for every /api/stream/{id} request. That notice is
# also what its own native and web play endpoints return unless the request
# carries the two anti-bot headers the official H5 web player sends ("h5sec "
# and "everyday ", each ending in a non-breaking space) plus a Referer that
# includes the title's detailPath. Reproduce those headers here and decode the
# real streams from the H5 /subject/play endpoint, then fall back to the old
# upstream if no usable stream can be resolved.
H5_PLAY_HOSTS = [
    "https://123moviesfree.club",
    "https://h5-api.aoneroom.com",
    "https://netnaija.film",
    "https://movieboxhd.net",
]
H5_ANTIBOT = {"x-fetc-url": "h5sec\u00a0", "x-fetch-thief": "everyday\u00a0"}
WEB_UA = ("Mozilla/5.0 (Linux; Android 15; Pixel 9) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/154.0.0.0 Mobile Safari/537.36")
UPGRADE_NOTICE = "80da52722ee7de7a4303290af6783424"
# Older rotation of the same 23-second "Update now" notice video.
UPGRADE_NOTICES = (UPGRADE_NOTICE, "b164fbfb4347792950bdfbfb563d39d9")
_DP_CACHE = {}
# Resolved streams are signed URLs; a short server-side cache (90s) turns a
# repeat play / episode step into an instant answer instead of re-probing
# every mirror. The client keeps its own 120s cache on top of this.
_STREAM_CACHE = {}


# ---------------------------------------------------------------------------
# Direct MovieBox TV / Mobile BFF client (signed requests, v2 stream resolver).
# The legacy H5 subject/play and mobile play-info endpoints now answer native
# catalog titles (and VIP anime such as Firefly Wedding) with an empty list or a
# 23-second app-upgrade dummy video. The TV BFF play-info/v2 endpoint returns the
# real H.264 MP4s on bcdnt.hakunaymatata.com, which also send CORS "*" so a web
# browser can play them directly without a slow relay.
# ---------------------------------------------------------------------------
_BFF_KEY = base64.b64decode(base64.b64decode("NzZpUmwwN3MweFNOOWpxbUVXQXQ3OUVCSlp1bElRSXNWNjRGWnIyTw=="))
_MOBILE_HOSTS = ["https://api3.aoneroom.com", "https://apig.inmoviebox.com", "https://api4.aoneroom.com"]
_TV_HOST = "https://tv.aoneroom.com"
_IDENT = {
    "mobile": ("com.community.mbox.in", "4.0.03.0920.03", 50020130),
    "tv": ("com.community.mbox.tv", "1.2.3.1113", 50040022),
}
_TOKENS = {}
_TOK_LOCK = threading.Lock()
_CACHE = {}
_CACHE_LOCK = threading.Lock()

_ADULT_GENRE_RE = re.compile(r"(^|[,;|/\s])(adult|erotic|erotica|hentai|ecchi|porn\w*|xxx|nsfw|18\s*\+)([,;|/\s]|$)", re.I)
_ROW_BAD_TITLE_RE = re.compile(r"^\s*Part\s*\d|\s-\s*S\d+E\d+|\[Full episode\]|\[CAM\]|\bCAM\s*Rip\b|\bHDCAM\b|\b(quarter|grade\s*\d+|module|lesson|worksheet)\b", re.I)
_ROW_SOFT_RE = re.compile(r"oppai|hentai|ecchi|loli|shota|porn|prostitut|breastfriend|onlyfans|vivamax", re.I)
_LANG_TAG_RE = re.compile(r"\s*\[(English|Tagalog|Filipino|Hindi|Arabic|French|Spanish|Portuguese|Tamil|Telugu|Japanese)(?:\s+(?:dub|Dub))?\]\s*$")
_PH_SOFT_GENRE_RE = re.compile(r"(^|[,;|/\s])(romance|drama)([,;|/\s]|$)", re.I)
_PH_SAFE_GENRE_RE = re.compile(r"(^|[,;|/\s])(animation|anime|family|kids|documentary|music|sport|biography|history)([,;|/\s]|$)", re.I)
_PH_UGC_RE = re.compile(r"creepypasta|horror stories|pinoy creep|hatinggabi|full movie", re.I)


def _cache_get(key, ttl):
    with _CACHE_LOCK:
        it = _CACHE.get(key)
        if it and time.time() - it[0] < ttl:
            return it[1]
    return None


def _cache_put(key, val):
    with _CACHE_LOCK:
        if len(_CACHE) >= 600:
            oldest = sorted(_CACHE.items(), key=lambda kv: kv[1][0])[:120]
            for k, _ in oldest:
                _CACHE.pop(k, None)
        _CACHE[key] = (time.time(), val)
    return val


_TV_GEO_IP = "112.204.55.17"


def _bff_sign_headers(kind, method, url, body_bytes, token):
    pkg, vn, vc = _IDENT[kind]
    p = urllib.parse.urlparse(url)
    pairs = []
    if p.query:
        for s in p.query.split("&"):
            if not s:
                continue
            if "=" in s:
                k, v = s.split("=", 1)
                pairs.append((urllib.parse.unquote_plus(k), urllib.parse.unquote_plus(v)))
            else:
                pairs.append((s, ""))
        pairs.sort(key=lambda x: x[0])
    resource = p.path + ("?" + "&".join(k + "=" + v for k, v in pairs) if pairs else "")
    ts = str(int(time.time() * 1000))
    bl = str(len(body_bytes)) if body_bytes else ""
    bh = hashlib.md5(body_bytes[:102400]).hexdigest() if body_bytes else ""
    canon = "\n".join([method.upper(), "application/json", "application/json", bl, ts, bh, resource])
    sig = ts + "|2|" + base64.b64encode(hmac.new(_BFF_KEY, canon.encode("utf-8"), hashlib.md5).digest()).decode()
    ci = json.dumps({
        "package_name": pkg, "version_name": vn, "version_code": vc,
        "os": "android", "os_version": "14",
        "device_id": "0123456789abcdef0123456789abcdef",
        "install_store": "official",
        "gaid": "1b2212c1-dadf-43c3-a0c8-bd6ce48ae22d",
        "brand": "Google", "model": "Pixel 8", "system_language": "en",
        "net": "NETWORK_WIFI", "region": "PH", "timezone": "Asia/Manila", "sp_code": "",
    }, separators=(",", ":"))
    h = {
        "user-agent": "%s/%s (Linux; U; Android 14; en_US; Pixel 8; Build/UD1A.230803.041; Cronet/145.0.7582.0)" % (pkg, vc),
        "accept": "application/json", "content-type": "application/json",
        "x-client-token": ts + "," + hashlib.md5(ts[::-1].encode()).hexdigest(),
        "x-tr-signature": sig, "x-client-info": ci, "x-client-status": "0",
        "Accept-Encoding": "identity", "Connection": "close",
    }
    if kind == "tv":
        # tv.aoneroom.com geo-checks client IP and blocks SG/US datacenters with
        # 403 "Service not available in current region". Its backend trusts the
        # first X-Forwarded-For / X-Real-IP value, so send a Philippine IP there.
        h["X-Forwarded-For"] = _TV_GEO_IP
        h["X-Real-IP"] = _TV_GEO_IP
    if token:
        h["authorization"] = "Bearer " + token
    return h


def _http_json_raw(req, timeout):
    try:
        r = urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        r = e
    try:
        raw = r.read()
        if raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        txt = raw.decode("utf-8", "replace")
        xu = r.headers.get("x-user") or ""
        st = getattr(r, "status", None) or getattr(r, "code", 0) or 0
    finally:
        try:
            r.close()
        except Exception:
            pass
    doc = None
    try:
        doc = json.loads(txt)
    except Exception:
        pass
    return st, doc, xu


def _get_bff_token(kind, force=False):
    with _TOK_LOCK:
        cur = _TOKENS.get(kind)
        if cur and not force and time.time() - cur[1] < 1800:
            return cur[0]
        tok = ""
        if kind == "tv":
            u = _TV_HOST + "/wefeed-tv-bff/user/visitor-login?host=tv.aoneroom.com"
            body = b"{}"
            h = _bff_sign_headers("tv", "POST", u, body, None)
            req = urllib.request.Request(u, data=body, headers=h, method="POST")
            try:
                st, d, xu = _http_json_raw(req, 12)
                if isinstance(d, dict):
                    tok = ((d.get("data") or {}).get("token")) or ""
            except Exception:
                tok = ""
        else:
            path = "/wefeed-mobile-bff/tab/ranking-list?tabId=0&categoryType=4516404531735022304&page=1&perPage=1"
            for base in _MOBILE_HOSTS:
                u = base + path
                h = _bff_sign_headers("mobile", "GET", u, b"", None)
                req = urllib.request.Request(u, headers=h, method="GET")
                try:
                    st, d, xu = _http_json_raw(req, 10)
                    if xu:
                        tok = (json.loads(xu) or {}).get("token") or ""
                    if tok:
                        break
                except Exception:
                    continue
        if tok:
            _TOKENS[kind] = (tok, time.time())
            return tok
        # Fall back to any still-cached token if refresh failed transiently.
        return cur[0] if cur else ""


def _bff_call(kind, method, path_q, body_obj=None, timeout=12, hosts=None):
    bases = hosts or ([_TV_HOST] if kind == "tv" else _MOBILE_HOSTS)
    body_bytes = json.dumps(body_obj, separators=(",", ":")).encode("utf-8") if body_obj is not None else b""
    token = _get_bff_token(kind)
    last_exc = None
    for base in bases:
        full = base + path_q
        for attempt in range(2):
            h = _bff_sign_headers(kind, method, full, body_bytes, token)
            data = body_bytes if method.upper() == "POST" else None
            req = urllib.request.Request(full, data=data, headers=h, method=method.upper())
            try:
                st, d, xu = _http_json_raw(req, timeout)
                if xu:
                    try:
                        nt = (json.loads(xu) or {}).get("token")
                        if nt:
                            with _TOK_LOCK:
                                _TOKENS[kind] = (nt, time.time())
                            token = nt
                    except Exception:
                        pass
                code = (d or {}).get("code") if isinstance(d, dict) else None
                if st in (401, 403) or code in (401, 403):
                    token = _get_bff_token(kind, force=True)
                    continue
                return d
            except Exception as e:
                last_exc = e
                break
    if last_exc:
        raise last_exc
    return None


def _map_item(it):
    sid = str(it.get("subjectId") or it.get("subject_id") or "")
    st = it.get("subjectType")
    if st is None:
        st = it.get("subject_type")
    try:
        st = int(st or 0)
    except Exception:
        st = 0
    cv = it.get("cover")
    if isinstance(cv, dict):
        cv = cv.get("url") or cv.get("thumbnail") or ""
    cv = cv if isinstance(cv, str) else ""
    du = str(it.get("detailUrl") or "")
    dp = str(it.get("detailPath") or "")
    if not dp and du:
        dp = urllib.parse.urlparse(du).path.rstrip("/").rsplit("/", 1)[-1] if "/" in urllib.parse.urlparse(du).path else du
    country = it.get("countryName") or it.get("country") or ""
    return {
        "subject_id": sid, "title": it.get("title") or "",
        "cover": cv, "imdb_rating": it.get("imdbRatingValue") or it.get("imdb_rating") or "",
        "release_date": str(it.get("releaseDate") or it.get("release_date") or "")[:10],
        "subject_type": st, "type": "Movie" if st == 1 else ("Series" if st == 2 else ""),
        "detail_path": dp, "genre": it.get("genre") or "",
        "country": country, "countryName": country, "language": it.get("language") or "",
    }


def _native_list(tab, st, sort="Hottest", genre="All", country="All", year="All", page=1, per=20, classify="", timeout=12):
    g_map = {"Kids": "Family"}
    c_map = {}
    if genre == "Nollywood":
        c_map["country"] = "Nigeria"
        genre = "All"
    body = {
        "tabId": int(tab), "subjectType": int(st), "sort": sort or "Hottest",
        "genre": g_map.get(genre, genre or "All"), "country": c_map.get("country", country or "All"), "year": year or "All",
        "page": int(page), "perPage": min(max(int(per or 20), 1), 20),
    }
    if classify:
        body["classify"] = classify
    j = _bff_call("mobile", "POST", "/wefeed-mobile-bff/subject-api/list", body, timeout=timeout)
    d = (j or {}).get("data") or {}
    raw = d.get("items") or d.get("list") or []
    pager = d.get("pager") or {}
    items = []
    seen = set()
    today = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 8 * 3600))
    for it in raw:
        x = _map_item(it)
        if not x["subject_id"] or x["subject_type"] not in (1, 2) or x["subject_id"] in seen:
            continue
        if _ROW_BAD_TITLE_RE.search(str(x.get("title") or "")):
            continue
        rd = str(x.get("release_date") or "")
        if len(rd) == 10 and rd > today:
            continue
        if _ADULT_GENRE_RE.search(str(x.get("genre") or "")):
            continue
        seen.add(x["subject_id"])
        items.append(x)
    return items, bool(pager.get("hasMore", len(raw) >= per))


def _edit_dist_le2(a, b):
    la, lb = len(a), len(b)
    if abs(la - lb) > 2:
        return False
    if la > lb:
        a, b, la, lb = b, a, lb, la
    prev = list(range(lb + 1))
    for i in range(1, la + 1):
        cur = [i] + [0] * lb
        row_min = i
        ca = a[i - 1]
        for j in range(1, lb + 1):
            cost = 0 if ca == b[j - 1] else 1
            v = min(cur[j - 1] + 1, prev[j] + 1, prev[j - 1] + cost)
            cur[j] = v
            if v < row_min:
                row_min = v
        if row_min > 2:
            return False
        prev = cur
    return prev[lb] <= 2


def clean_title_for_check(t):
    return str(t or "").strip()


def _clean_row_title(t):
    t = str(t or "").strip()
    prev = None
    while prev != t:
        prev = t
        t = _LANG_TAG_RE.sub("", t).strip()
    return t


def _curate_rows_items(raw_lists, kind, limit_all=60):
    today = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 8 * 3600))
    now_yr = int(today[:4])
    by_base = {}
    for x in raw_lists:
        sid = x.get("subject_id") or ""
        if not sid or x.get("subject_type") not in (1, 2):
            continue
        d = str(x.get("release_date") or "")
        g = str(x.get("genre") or "")
        country = str(x.get("country") or "")
        title = str(x.get("title") or "")
        if len(d) != 10 or d > today:
            continue
        try:
            yr = int(d[:4])
        except Exception:
            continue
        if yr < now_yr - 2:
            continue
        if _ADULT_GENRE_RE.search(g) or _ROW_BAD_TITLE_RE.search(title) or _ROW_SOFT_RE.search(title):
            continue
        if kind == "anime":
            if "anime" not in g.lower():
                continue
        elif kind == "kdrama":
            if "korea" not in country.lower() or "drama" not in g.lower():
                continue
        elif kind in ("ph_movie", "ph_series"):
            if "philippin" not in country.lower():
                continue
            if yr < now_yr - 1:
                continue
            if kind == "ph_movie":
                letters = [c for c in title if c.isalpha()]
                is_caps = len(letters) >= 5 and sum(1 for c in letters if c.isupper()) / len(letters) > 0.8
                if is_caps or _PH_UGC_RE.search(title):
                    continue
                # Mirror client boldPh() so r18ScanHome doesn't wipe the shelf:
                # PH movie must have a non-drama/romance genre token (or family-safe genre).
                if not g or _PH_SOFT_GENRE_RE.search(g):
                    if not (g and _PH_SAFE_GENRE_RE.search(g)):
                        continue
                if re.search(r"reality|talk-show|news|variety|horror", g, re.I):
                    continue
        clean = _clean_row_title(title)
        if not clean:
            continue
        x = dict(x)
        x["title"] = clean
        key = re.sub(r"\s+", " ", clean.lower()).strip()
        score = (1 if title.strip() == clean else 0, -d.__len__())
        prev = by_base.get(key)
        if prev is None:
            by_base[key] = (d, (0 if title.strip() == clean else 1), x)
        else:
            # Prefer untagged original title for same date; otherwise newer date wins.
            cand_key = (d, 1 if title.strip() == clean else 0)
            old_key = (prev[0], prev[1])
            if cand_key > old_key:
                by_base[key] = (d, (0 if title.strip() == clean else 1), x)
    vals = [v[2] for v in by_base.values()]
    vals.sort(key=lambda x: (str(x.get("release_date") or ""), x.get("title") or ""), reverse=True)
    # Dedupe identical titles differing only in punctuation/case, plus identical
    # poster+date re-uploads (e.g. "Devils' Crest" vs "Demons' Crest").
    out = []
    seen_clean = set()
    seen_cov = {}
    for x in vals:
        ck = re.sub(r"[^a-z0-9]+", "", x["title"].lower())
        if ck in seen_clean:
            continue
        cv = x.get("cover") or ""
        rd = str(x.get("release_date") or "")
        if cv and cv in seen_cov and seen_cov[cv] == rd:
            continue
        # Same release date and almost identical title (<=2 char edit distance) -> one entry.
        dup = False
        for prev in out:
            if str(prev.get("release_date")) != rd:
                continue
            pk = re.sub(r"[^a-z0-9]+", "", prev["title"].lower())
            if abs(len(pk) - len(ck)) <= 2 and _edit_dist_le2(pk, ck):
                dup = True
                break
        if dup:
            continue
        if cv:
            seen_cov[cv] = rd
        seen_clean.add(ck)
        out.append(x)
        if len(out) >= limit_all:
            break
    return out


def _build_home_rows():
    ck = "home-rows-v4"
    hit = _cache_get(ck, 900)
    if hit is not None:
        return hit
    from concurrent.futures import ThreadPoolExecutor

    def safe_list(tab, st, sort, genre, country, pg):
        try:
            items, _ = _native_list(tab, st, sort, genre, country, "All", pg, 20, timeout=14)
            return items
        except Exception:
            return []

    specs = {
        "anime_s": [(5, 2, "Latest", "Anime", "All", p) for p in (1, 2, 3, 4)],
        "anime_m": [(2, 1, "Latest", "Anime", "All", 1)],
        "kdrama": [(5, 2, "Latest", "Drama", "Korea", p) for p in (1, 2, 3)],
        "ph_movie": [(2, 1, "Latest", "All", "Philippines", p) for p in (1, 2, 3)],
        "ph_series": [(5, 2, "Latest", "All", "Philippines", p) for p in (1, 2, 3)],
    }
    ph_m_jobs = [(2, 1, "Latest", g, "Philippines", p) for g, ps in
                 (("Comedy", (1, 2, 3)), ("Action", (1, 2)), ("Family", (1,)), ("Thriller", (1,)), ("Adventure", (1,))) for p in ps]
    jobs = []
    job_keys = []
    for k, lst in specs.items():
        if k == "ph_movie":
            for sp in ph_m_jobs:
                job_keys.append(k)
                jobs.append(sp)
        else:
            for sp in lst:
                job_keys.append(k)
                jobs.append(sp)
    buckets = {k: [] for k in specs}
    with ThreadPoolExecutor(max_workers=16) as ex:
        for k, res in zip(job_keys, ex.map(lambda a: safe_list(*a), jobs)):
            buckets[k].extend(res)
    rows = [
        {"t": "New Anime", "kind": "anime", "all": _curate_rows_items(buckets["anime_s"] + buckets["anime_m"], "anime")},
        {"t": "New K-Drama", "kind": "kdrama", "all": _curate_rows_items(buckets["kdrama"], "kdrama")},
        {"t": "New Movies (Philippines)", "kind": "ph_movie", "all": _curate_rows_items(buckets["ph_movie"], "ph_movie")},
        {"t": "New Series (Philippines)", "kind": "ph_series", "all": _curate_rows_items(buckets["ph_series"], "ph_series")},
    ]
    for r in rows:
        r["items"] = r["all"][:20]
        r["all"] = r["all"][:60]
    _cache_put(ck, rows)
    return rows


def _policy_mpd(cookie):
    """Extract DASH manifest base from CloudFront / Edge-Cache signCookie."""
    if not cookie:
        return ""
    m = re.search(r"Edge-Cache-Cookie=urlprefix=([^:;\s]+)", cookie)
    if m:
        try:
            b = m.group(1) + "=" * (-len(m.group(1)) % 4)
            s0 = base64.urlsafe_b64decode(b).decode("utf-8", "replace")
            if s0:
                return s0.rstrip("/") + "/index.mpd"
        except Exception:
            pass
    m = re.search(r"CloudFront-Policy=([^;]+)", cookie)
    if m:
        try:
            raw = m.group(1).replace("-", "+").replace("_", "=")
            raw += "=" * (-len(raw) % 4)
            import base64 as _b64
            # Handle URL-encoded policy
            dec = urllib.parse.unquote(raw)
            dec += "=" * (-len(dec) % 4)
            pol = json.loads(_b64.b64decode(dec).decode("utf-8", "replace"))
            for st in pol.get("Statement") or []:
                res = st.get("Resource") or ""
                if res:
                    return res.rstrip("*").rstrip("/") + "/index.mpd"
        except Exception:
            pass
    return ""


def _qv_num(s):
    s = str(s or "")
    for q in (2160, 1440, 1080, 720, 480, 360, 240):
        if str(q) in s:
            return q
    return 0


def _tv_streams(subject_id, se, ep):
    """Resolve real streams from TV BFF play-info/v2 (native catalog + VIP included)."""
    path = "/wefeed-tv-bff/subject/play-info/v2?" + urllib.parse.urlencode({
        "subjectId": subject_id, "se": se, "ep": ep, "vipLevel": 1, "host": "tv.aoneroom.com",
    })
    j = _bff_call("tv", "GET", path, timeout=7)
    d = (j or {}).get("data") or {}
    out = []
    seen = set()

    def emit(u, qv, fmt, dur, codec, cookie="", size=0, direct=False, res_label=""):
        if not u or not str(u).startswith("http"):
            return
        u = str(u)
        low = u.lower()
        if any(n in low for n in UPGRADE_NOTICES):
            return
        # External page links (.html / .htm) are not playable media.
        if re.search(r"\.html?(\?|$)", low):
            return
        if 0 < int(dur or 0) <= 30 and "netshort" not in low:
            return
        is_dash = "dash" in str(fmt).lower() or low.endswith(".mpd") or "/index.mpd" in low
        is_hls = "m3u8" in low or "hls" in str(fmt).lower()
        if cookie:
            mpd = _policy_mpd(cookie)
            if mpd:
                u = mpd
                is_dash = True
                low = u.lower()
        if u in seen:
            return
        seen.add(u)
        quality = (str(qv) + "p") if qv else ("Adaptive" if is_dash else (res_label or "Default"))
        out.append({
            "source": "StreamOke TV",
            "format": "DASH" if is_dash else ("HLS" if is_hls else "MP4"),
            "quality": quality, "quality_value": qv or (720 if is_dash else 0),
            "resolution_tag": res_label or (str(qv) + "p" if qv else ""),
            "url": u,
            "size_mb": round(size / 1048576.0, 1) if size else 0,
            "size_bytes": size or 0,
            "codec": codec or "h264",
            "duration_sec": int(dur or 0) or None,
            "cookie": cookie or "",
            "direct": bool(direct and not is_dash and not is_hls and not cookie),
            # Deliberately no Referer/Origin here: bcdnt rejects foreign referers
            # while serving plain UA requests (and browser <video> direct) fine.
            "headers": {"User-Agent": "Mozilla/5.0"},
            "_tv": True,
        })

    for st in (d.get("streams") or []):
        if not isinstance(st, dict):
            continue
        u = st.get("url") or ""
        qv = _qv_num(st.get("resolutions") or st.get("resolution"))
        ck = st.get("signCookie") or ""
        try:
            sz = int(st.get("size") or 0)
        except Exception:
            sz = 0
        emit(u, qv, st.get("format") or "", st.get("duration") or 0, st.get("codecName") or "", ck, sz, False, str(st.get("resolutions") or ""))

    for r in (d.get("resources") or []):
        if not isinstance(r, dict):
            continue
        u = r.get("url") or ""
        res_s = str(r.get("resolution") or "")
        qv = _qv_num(res_s)
        try:
            dur = int(r.get("duration") or 0)
        except Exception:
            dur = 0
        try:
            sz = int(r.get("size") or 0)
        except Exception:
            sz = 0
        emit(u, qv, "MP4", dur, r.get("codec") or "h264", "", sz, True, res_s)

    # Collapse duplicate file URLs (OutsideUrl entries sometimes repeat the
    # same MP4 under 480p and 1080p labels): keep the higher label once.
    ded = {}
    for s in out:
        k = s["url"]
        if k not in ded or (s.get("quality_value") or 0) > (ded[k].get("quality_value") or 0):
            ded[k] = s
    out = list(ded.values())
    return out


def _h5_json(url, headers):
    h = {"User-Agent": WEB_UA, "Accept": "application/json",
         "Accept-Encoding": "identity"}
    h.update(headers)
    with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=10) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _h5_web_token(dom):
    """H5 web endpoints expect a JWT in Authorization: Bearer from x-user JSON."""
    cache_key = "h5tok:" + dom
    ck = _cache_get(cache_key, 1200)
    if ck:
        return ck
    hd = {"User-Agent": WEB_UA, "Referer": "https://moviebox.ph/",
          "Accept": "application/json", "Accept-Encoding": "identity"}
    req = urllib.request.Request(dom + "/wefeed-h5api-bff/home?host=moviebox.ph", headers=hd)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            xu = r.headers.get("x-user") or ""
            try:
                r.read(256)
            except Exception:
                pass
    except Exception as e:
        try:
            xu = e.headers.get("x-user") if e.headers else ""
        except Exception:
            xu = ""
    tok = ""
    try:
        tok = json.loads(xu or "{}").get("token") or ""
    except Exception:
        tok = xu or ""
    if tok:
        _cache_put(cache_key, tok)
    return tok


def _detail_path(subject_id):
    cached = _DP_CACHE.get(subject_id)
    if cached and time.time() - cached[0] < 3600:
        return cached[1]
    dp = ""
    # Native get gives us the exact title; H5 /subject/search returns detailPath
    # for titles that exist on the H5 web catalog.
    try:
        j = _bff_call("mobile", "GET", "/wefeed-mobile-bff/subject-api/get?subjectId=" + urllib.parse.quote(str(subject_id), safe=""), timeout=8)
        subj = (j or {}).get("data") or {}
        dp0 = str(subj.get("detailPath") or "")
        du = str(subj.get("detailUrl") or "")
        if dp0:
            dp = dp0
        elif du and "/" not in du.strip("/"):
            dp = du
        title = subj.get("title") or ""
        if not dp and title:
            dom = "https://123moviesfree.club"
            tk = _h5_web_token(dom)
            hd = {"User-Agent": WEB_UA, "Referer": "https://moviebox.ph/",
                  "Accept": "application/json", "Content-Type": "application/json",
                  "x-client-info": '{"timezone":"Asia/Calcutta"}', "x-request-lang": "en"}
            if tk:
                hd["Authorization"] = "Bearer " + tk
            body = json.dumps({"keyword": title, "page": 1, "perPage": 20, "subjectType": 0}).encode("utf-8")
            req = urllib.request.Request(dom + "/wefeed-h5api-bff/subject/search", data=body, headers=hd, method="POST")
            with urllib.request.urlopen(req, timeout=8) as r:
                sd = json.loads(r.read().decode("utf-8", "replace"))
            for it in ((sd.get("data") or {}).get("items") or []):
                if str(it.get("subjectId")) == str(subject_id) and it.get("detailPath"):
                    dp = str(it.get("detailPath"))
                    break
    except Exception:
        dp = ""
    if dp:
        _DP_CACHE[subject_id] = (time.time(), dp)
    return dp


def _h5_streams(subject_id, se, ep, detail_path):
    dp = detail_path or _detail_path(subject_id)

    def from_host(host):
        out, seen = [], set()
        qs = urllib.parse.urlencode({
            "subjectId": subject_id, "se": se, "ep": ep, "detailPath": dp,
        })
        ref = host + "/movies/" + dp + "?id=" + subject_id + "&type=/movie/detail"
        hdrs = dict(H5_ANTIBOT)
        hdrs["Referer"] = ref
        hdrs["X-Client-Info"] = '{"timezone":"Asia/Manila"}'
        hdrs["X-Source"] = ""
        try:
            doc = _h5_json(host + "/wefeed-h5api-bff/subject/play?" + qs, hdrs)
        except Exception:
            return []
        d = (doc or {}).get("data") or {}
        for st in (d.get("streams") or []) + (d.get("hls") or []):
            url = st.get("url") or ""
            if not url or url in seen or any(n in url for n in UPGRADE_NOTICES):
                continue
            try:
                dur = int(st.get("duration") or 0)
            except Exception:
                dur = 0
            # The upgrade notice is 23 seconds. ShortTV / short-drama episodes
            # are only 1-3 minutes, so a blanket "<240s" drop (the old rule)
            # threw away every real ShortTV stream and the player reported
            # "Server only returned an app-upgrade notice video". Only drop
            # streams short enough to actually be the notice itself.
            if 0 < dur <= 30:
                continue
            seen.add(url)
            res = str(st.get("resolutions") or "")
            qv = 0
            for q in (2160, 1440, 1080, 720, 480, 360, 240):
                if str(q) in res:
                    qv = q
                    break
            try:
                size = int(st.get("size") or 0)
            except Exception:
                size = 0
            out.append({
                "source": "Web CDN (" + host + ")",
                "format": st.get("format") or "MP4",
                "quality": (str(qv) + "p") if qv else (res or "Default"),
                "quality_value": qv,
                "resolution_tag": res,
                "url": url,
                "size_mb": round(size / 1048576, 1) if size else 0,
                "size_bytes": size,
                "codec": st.get("codecName") or "",
                "duration_sec": dur or None,
                "headers": {"User-Agent": "Mozilla/5.0",
                            "Referer": "https://123moviesfree.club/",
                            "Origin": "https://123moviesfree.club"},
            })
        return out

    # Probe every mirror in parallel instead of one after another. Serially,
    # the first hosts often 403/time out from a datacenter IP, which made the
    # published site wait 4-8s before offering a stream while localhost felt
    # instant. Merge whatever answers before the deadline; fall back to the
    # upstream resolver only when nothing answered.
    merged, seen = [], set()
    ex = None
    try:
        from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
        ex = ThreadPoolExecutor(max_workers=len(H5_PLAY_HOSTS))
        futs = {ex.submit(from_host, h) for h in H5_PLAY_HOSTS}
        # Return as soon as one mirror answers, plus a short grace window to
        # also collect mirrors that finished at nearly the same moment (they
        # become extra fallbacks in the player). A hanging mirror must never
        # hold the answer hostage: hard deadline 15s only while nothing has
        # answered yet.
        deadline = time.time() + 9
        grace_until = None
        while futs:
            limit = deadline if grace_until is None else grace_until
            remaining = limit - time.time()
            if remaining <= 0:
                break
            done, futs = wait(futs, timeout=remaining, return_when=FIRST_COMPLETED)
            if not done:
                break
            for fut in done:
                try:
                    got = fut.result()
                except Exception:
                    continue
                for s in got:
                    if s["url"] not in seen:
                        seen.add(s["url"])
                        merged.append(s)
            if merged and grace_until is None:
                grace_until = time.time() + 0.8
    except Exception:
        pass
    finally:
        if ex is not None:
            ex.shutdown(wait=False)
    merged.sort(key=lambda s: s.get("quality_value") or 0, reverse=True)
    return merged


@app.get("/api/stream/{subject_id}/captions")
def api_stream_captions(subject_id: str, request: Request):
    se = int(request.query_params.get("se") or 0)
    ep = int(request.query_params.get("ep") or 0)
    ck = ("cap2", subject_id, se, ep)
    hit = _cache_get(ck, 900)
    if hit is not None:
        return JSONResponse(hit, headers=CORS)

    subs, seen = [], set()

    def add(it, lang_key="lanName", code_key="lan"):
        if not isinstance(it, dict):
            return
        u = it.get("url") or ""
        if not u or u in seen:
            return
        seen.add(u)
        lang = it.get(lang_key) or it.get("language") or it.get("lanName") or "English"
        code = it.get(code_key) or it.get("lan") or it.get("languageCode") or it.get("language_code") or ""
        subs.append({"id": str(it.get("id") or it.get("captionId") or ""), "language": lang, "code": code, "url": u, "size": it.get("size") or 0})

    def from_ext():
        got = []
        try:
            rid = "0"
            # Mobile play-info/v2 returns the stream id that get-ext-captions expects
            # (resourceId=0 returns nothing for most titles). Works from any region.
            pi_path = "/wefeed-mobile-bff/subject-api/play-info/v2?" + urllib.parse.urlencode(
                {"subjectId": subject_id, "se": se, "ep": ep} if se and ep else {"subjectId": subject_id})
            j0 = _bff_call("mobile", "GET", pi_path, timeout=8)
            st0 = (((j0 or {}).get("data") or {}).get("streams")) or []
            if st0 and isinstance(st0[0], dict) and st0[0].get("id"):
                rid = str(st0[0]["id"])
            rids = [rid] + (["0"] if rid != "0" else [])
            for r0 in rids:
                try:
                    u = "/wefeed-mobile-bff/subject-api/get-ext-captions?subjectId=" + urllib.parse.quote(subject_id) + "&resourceId=" + urllib.parse.quote(r0, safe="") + "&episode=" + str(ep or 1)
                    j = _bff_call("mobile", "GET", u, timeout=8)
                    d = (j or {}).get("data")
                    arr = d if isinstance(d, list) else ((d or {}).get("extCaptions") or (d or {}).get("captions") or [])
                    for it in arr:
                        u2 = it.get("url") if isinstance(it, dict) else ""
                        if u2 and u2 not in seen:
                            seen.add(u2)
                            got.append({"id": str(it.get("id") or ""), "language": it.get("lanName") or it.get("language") or "English",
                                        "code": it.get("lan") or "", "url": u2, "size": it.get("size") or 0})
                except Exception:
                    continue
        except Exception:
            pass
        return got

    def from_tv():
        got = []
        try:
            p = "/wefeed-tv-bff/subject/play-info/v2?" + urllib.parse.urlencode({"subjectId": subject_id, "se": se or 1, "ep": ep or 1, "vipLevel": 1, "host": "tv.aoneroom.com"})
            j = _bff_call("tv", "GET", p, timeout=5)
            res = (((j or {}).get("data") or {}).get("resources")) or (((j or {}).get("data") or {}).get("streams")) or []
            rid = (res[0].get("resourceId") or res[0].get("id")) if res and isinstance(res[0], dict) else None
            if rid is not None and j and j.get("code") == 0:
                u = "/wefeed-tv-bff/subject/stream-captions?" + urllib.parse.urlencode({"subjectId": subject_id, "streamId": rid, "host": "tv.aoneroom.com"})
                j2 = _bff_call("tv", "GET", u, timeout=5)
                arr = (((j2 or {}).get("data") or {}).get("captions")) or []
                for it in arr:
                    u2 = it.get("url") if isinstance(it, dict) else ""
                    if u2 and u2 not in seen:
                        seen.add(u2)
                        got.append({"id": str(it.get("captionId") or ""), "language": it.get("language") or "English",
                                    "code": it.get("languageCode") or "", "url": u2, "size": 0})
        except Exception:
            pass
        return got

    from concurrent.futures import ThreadPoolExecutor
    ex = ThreadPoolExecutor(max_workers=2)
    try:
        futs = [ex.submit(fn) for fn in (from_ext, from_tv)]
        for f in futs:
            try:
                for s0 in f.result(timeout=9) or []:
                    if s0["url"] not in [x["url"] for x in subs]:
                        subs.append(s0)
            except Exception:
                continue
    finally:
        ex.shutdown(wait=False)
    subs.sort(key=lambda s: (0 if str(s.get("code", "")).lower().startswith("en") or "english" in str(s.get("language", "")).lower() else 1))

    if not subs:
        # Fall back to upstream captions proxy.
        url = UPSTREAM + "/api/stream/" + urllib.parse.quote(subject_id, safe="") + "/captions"
        if request.url.query:
            url += "?" + request.url.query
        try:
            req = urllib.request.Request(url, headers={"X-Share-Code": SHARE_CODE, "Accept": "application/json", "User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=20) as r:
                doc = json.loads(r.read().decode("utf-8", "replace"))
            if isinstance(doc, dict) and doc.get("captions"):
                _cache_put(ck, doc)
            return JSONResponse(doc, headers=CORS)
        except Exception:
            pass
    LBL = {"en": "English", "eng": "English", "id": "Indonesian", "ar": "Arabic", "bn": "Bengali",
           "ms": "Malay", "tl": "Filipino", "fil": "Filipino", "es": "Spanish", "pt": "Portuguese",
           "fr": "French", "de": "German", "ja": "Japanese", "ko": "Korean", "zh": "Chinese",
           "th": "Thai", "vi": "Vietnamese", "hi": "Hindi", "ru": "Russian", "it": "Italian"}
    for s0 in subs:
        c = str(s0.get("code") or "").lower()
        lg = str(s0.get("language") or "")
        if lg.lower() == c or len(lg) <= 3:
            s0["language"] = LBL.get(c, lg or "Unknown")
    doc = {"subject_id": subject_id, "season": se, "episode": ep, "count": len(subs), "captions": subs}
    if subs:
        _cache_put(ck, doc)
    return JSONResponse(doc, headers=CORS)


@app.get("/api/stream/{subject_id}")
def api_stream(subject_id: str, request: Request):
    se = int(request.query_params.get("se") or 0)
    ep = int(request.query_params.get("ep") or 0)
    dp = request.query_params.get("detail_path") or ""
    # Series always pass se>=1; TV resolver expects movie se=0/ep=0, episode se>=1/ep>=1.
    ckey = (subject_id, se, ep)
    hit = _STREAM_CACHE.get(ckey)
    if hit and time.time() - hit[0] < 120:
        streams = hit[1]
    else:
        from concurrent.futures import ThreadPoolExecutor
        tv_out, h5_out = [], []
        ex = ThreadPoolExecutor(max_workers=2)
        try:
            f_tv = ex.submit(_tv_streams, subject_id, se, ep)
            f_h5 = ex.submit(_h5_streams, subject_id, se, ep, dp)
            try:
                tv_out = f_tv.result(timeout=7.5) or []
            except Exception:
                tv_out = []
            # TV BFF streams are direct CDN MP4s; if we already have them, only give
            # the slower H5 mirrors a brief 1.0s window to supplement extra qualities.
            h5_budget = 1.0 if tv_out else 3.0
            try:
                h5_out = f_h5.result(timeout=h5_budget) or []
            except Exception:
                h5_out = []
        finally:
            ex.shutdown(wait=False)
        # Merge, keeping TV's direct-playable clean MP4s ahead of duplicate H5 URLs.
        merged, seen = [], set()
        for s in (tv_out + h5_out):
            u = s.get("url")
            if not u or u in seen:
                continue
            seen.add(u)
            merged.append(s)
        # Primary ordering: direct non-dash streams first by quality desc, then other MP4, then adaptive.
        direct_mp4 = [x for x in merged if x.get("direct")]
        other_mp4 = [x for x in merged if not x.get("direct") and not is_dash_stream(x)]
        adaptive = [x for x in merged if is_dash_stream(x)]
        direct_mp4.sort(key=lambda x: -(x.get("quality_value") or 0))
        other_mp4.sort(key=lambda x: -(x.get("quality_value") or 0))
        adaptive.sort(key=lambda x: -(x.get("quality_value") or 0))
        streams = direct_mp4 + other_mp4 + adaptive
        if streams:
            _STREAM_CACHE[ckey] = (time.time(), streams)
            if len(_STREAM_CACHE) > 300:
                for k0 in sorted(_STREAM_CACHE.keys(), key=lambda k: _STREAM_CACHE[k][0])[:80]:
                    _STREAM_CACHE.pop(k0, None)
    if streams:
        return JSONResponse({
            "subject_id": subject_id, "season": se, "episode": ep,
            "count": len(streams), "streams": streams,
        }, headers=CORS)
    # Fall back to the original upstream resolver.
    url = UPSTREAM + "/api/stream/" + urllib.parse.quote(subject_id, safe="")
    url += "?" + (request.url.query or urllib.parse.urlencode({"se": se, "ep": ep}))
    try:
        req = urllib.request.Request(url, headers={
            "X-Share-Code": SHARE_CODE, "Accept": "application/json",
            "User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=20) as r:
            body = r.read()
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=502, headers=CORS)
    try:
        doc = json.loads(body.decode("utf-8", "replace"))
    except Exception:
        return Response(content=body, media_type="application/json", headers=CORS)
    if isinstance(doc, dict) and isinstance(doc.get("streams"), list):
        def _is_notice(s):
            u = str((s or {}).get("url") or "")
            if any(n in u for n in UPGRADE_NOTICES):
                return True
            try:
                d = int((s or {}).get("duration_sec") or (s or {}).get("duration") or 0)
            except Exception:
                d = 0
            return 0 < d <= 30 and "netshort" not in u
        doc["streams"] = [s for s in doc["streams"] if not _is_notice(s)]
        doc["count"] = len(doc["streams"])
        body = json.dumps(doc).encode("utf-8")
    return Response(content=body, media_type="application/json", headers=CORS)


def is_dash_stream(x):
    u = str(x.get("url") or "")
    f = str(x.get("format") or "")
    return "dash" in f.lower() or "hls" in f.lower() or ".mpd" in u or ".m3u8" in u


# ---------------------------------------------------------------------------
# Fast native catalog endpoints (search, list, detail, episodes, curated rows).
# These avoid the slow upstream workbuddy relay and power accurate shelves.
# ---------------------------------------------------------------------------

@app.get("/search")
def api_search(request: Request):
    qp = request.query_params
    q = (qp.get("q") or qp.get("keyword") or "").strip()
    page = max(1, int(qp.get("page") or 1))
    per = min(max(int(qp.get("per_page") or qp.get("perPage") or 20), 1), 20)
    if not q:
        return JSONResponse({"query": q, "page": page, "results": [], "has_more": False}, headers=CORS)
    ck = ("search", q.lower(), page, per)
    hit = _cache_get(ck, 300)
    if hit is not None:
        return JSONResponse(hit, headers=CORS)
    out = None
    try:
        j = _bff_call("mobile", "POST", "/wefeed-mobile-bff/subject-api/search",
                      {"keyword": q, "page": page, "perPage": per, "subjectType": 0}, timeout=12)
        d = (j or {}).get("data") or {}
        raw = d.get("items") or d.get("list") or []
        pager = d.get("pager") or {}
        res, seen = [], set()
        for it in raw:
            x = _map_item(it)
            if not x["subject_id"] or x["subject_type"] not in (1, 2) or x["subject_id"] in seen:
                continue
            seen.add(x["subject_id"])
            res.append(x)
        ql = q.lower().strip()
        qwords = [w for w in re.findall(r"[a-z0-9]+", ql) if len(w) > 1 or ql.isalnum()]
        def _rel(item):
            tl = str(item.get("title") or "").lower()
            base = _clean_row_title(tl).lower()
            if base == ql or tl == ql:
                r = 0
            elif base.startswith(ql) or tl.startswith(ql):
                r = 1
            elif ql in base:
                r = 2
            elif qwords and all(re.search(r"(?<![a-z0-9])" + re.escape(w), tl) for w in qwords):
                r = 3
            elif qwords and sum(1 for w in qwords if w in tl) * 2 >= len(qwords):
                r = 4
            else:
                r = 5
            return r
        res.sort(key=_rel)
        out = {"query": q, "page": page, "per_page": per, "total": pager.get("totalCount", len(res)),
               "has_more": bool(pager.get("hasMore", len(raw) >= per)), "results": res}
    except Exception:
        out = None
    if out is not None and (out["results"] or q):
        if out["results"]:
            _cache_put(ck, out)
            return JSONResponse(out, headers=CORS)
    # Fallback to upstream proxy if native search failed or returned nothing on page 1.
    url = UPSTREAM + "/search?keyword=" + urllib.parse.quote(q) + "&page=" + str(page) + "&per_page=" + str(per)
    url2 = UPSTREAM + "/search?q=" + urllib.parse.quote(q) + "&page=" + str(page) + "&per_page=" + str(per)
    for u in (url2, url):
        try:
            req = urllib.request.Request(u, headers={"X-Share-Code": SHARE_CODE, "Accept": "application/json", "User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=20) as r:
                doc = json.loads(r.read().decode("utf-8", "replace"))
            if isinstance(doc, dict) and doc.get("results"):
                _cache_put(ck, doc)
                return JSONResponse(doc, headers=CORS)
        except Exception:
            continue
    return JSONResponse(out or {"query": q, "page": page, "results": [], "has_more": False}, headers=CORS)


def _native_list_response(request, force_st=None):
    qp = request.query_params
    page = max(1, int(qp.get("page") or 1))
    per = min(max(int(qp.get("per_page") or 20), 1), 20)
    path = request.url.path
    tab = int(qp.get("tab") or (5 if path.endswith("tv-series") else 2))
    if force_st is not None:
        tab = 5 if force_st == 2 else 2
    st = int(qp.get("st") or (2 if tab == 5 else 1))
    if tab not in (2, 5, 8):
        tab = 5 if st == 2 else 2
    genre = qp.get("genre") or "All"
    country = qp.get("country") or "All"
    year = qp.get("year") or "All"
    sort = qp.get("sort") or "Hottest"
    classify = qp.get("classify") or ""
    ck = ("nlist", tab, st, sort, genre, country, year, page, per, classify)
    hit = _cache_get(ck, 300)
    if hit is not None:
        return JSONResponse(hit, headers=CORS)
    try:
        items, has_more = _native_list(tab, st, sort, genre, country, year, page, per, classify, timeout=14)
        doc = {"page": page, "per_page": per, "total": len(items), "has_more": bool(has_more and items),
               "sort": sort, "genre": genre, "country": country, "year": year, "classify": classify, "items": items}
        if items:
            _cache_put(ck, doc)
        return JSONResponse(doc, headers=CORS)
    except Exception as e:
        return JSONResponse({"error": str(e), "items": [], "has_more": False}, status_code=502, headers=CORS)


@app.get("/movies")
def api_movies(request: Request):
    return _native_list_response(request, force_st=1)


@app.get("/tv-series")
def api_tv_series(request: Request):
    return _native_list_response(request, force_st=2)


@app.get("/filter")
def api_filter(request: Request):
    return _native_list_response(request, force_st=None)


@app.get("/detail/{subject_id}")
def api_detail(subject_id: str, request: Request):
    ck = ("detail", subject_id)
    hit = _cache_get(ck, 1800)
    if hit is not None:
        return JSONResponse(hit, headers=CORS)
    try:
        j = _bff_call("mobile", "GET", "/wefeed-mobile-bff/subject-api/get?subjectId=" + urllib.parse.quote(subject_id, safe=""), timeout=12)
        d = (j or {}).get("data") or {}
        if not d.get("title"):
            raise ValueError("no detail")
        st = d.get("subjectType") or 1
        du = str(d.get("detailUrl") or "")
        dp = str(d.get("detailPath") or "")
        if not dp and du:
            pth = urllib.parse.urlparse(du).path
            dp = pth.rstrip("/").rsplit("/", 1)[-1] if "/" in pth else du
        cv = d.get("cover")
        if isinstance(cv, dict):
            cv = cv.get("url") or ""
        dubs = []
        for x in (d.get("dubs") or []):
            if not isinstance(x, dict):
                continue
            uid = str(x.get("subjectId") if x.get("subjectId") is not None else (x.get("subject_id") or ""))
            lbl = x.get("lanName") or x.get("lang_name") or x.get("language") or ""
            if uid and uid != "undefined":
                dubs.append({"subject_id": uid, "lang_name": lbl, "language": x.get("language")})
        out = {
            "subject_id": subject_id, "title": d.get("title") or "",
            "subject_type": st, "type": "Series" if int(st) == 2 else "Movie",
            "description": d.get("description") or "", "release_date": d.get("releaseDate") or "",
            "duration": d.get("duration") or "", "imdb_rating": d.get("imdbRatingValue") or "",
            "genre": d.get("genre") or "", "country": d.get("countryName") or "", "language": d.get("language") or "",
            "cover": cv if isinstance(cv, str) else "", "detail_path": dp, "dubs": dubs,
        }
        _cache_put(ck, out)
        return JSONResponse(out, headers=CORS)
    except Exception:
        pass
    url = UPSTREAM + "/detail/" + urllib.parse.quote(subject_id, safe="")
    try:
        req = urllib.request.Request(url, headers={"X-Share-Code": SHARE_CODE, "Accept": "application/json", "User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=20) as r:
            body = r.read()
        return Response(content=body, media_type="application/json", headers=CORS)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=502, headers=CORS)


@app.get("/episodes/{subject_id}")
def api_episodes(subject_id: str, request: Request):
    ck = ("eps", subject_id)
    hit = _cache_get(ck, 900)
    if hit is not None:
        return JSONResponse(hit, headers=CORS)
    try:
        j = _bff_call("mobile", "GET", "/wefeed-mobile-bff/subject-api/season-info?subjectId=" + urllib.parse.quote(subject_id, safe=""), timeout=12)
        ss_ = ((j or {}).get("data") or {}).get("seasons") or []
        out = {"subject_id": subject_id, "seasons": [
            {"season": s.get("se") if s.get("se") is not None else 1,
             "episode_count": s.get("maxEp") if s.get("maxEp") is not None else 1,
             "resolutions": s.get("resolutions") or []}
            for s in ss_ if isinstance(s, dict)
        ]}
        _cache_put(ck, out)
        return JSONResponse(out, headers=CORS)
    except Exception:
        pass
    url = UPSTREAM + "/episodes/" + urllib.parse.quote(subject_id, safe="")
    try:
        req = urllib.request.Request(url, headers={"X-Share-Code": SHARE_CODE, "Accept": "application/json", "User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=20) as r:
            body = r.read()
        return Response(content=body, media_type="application/json", headers=CORS)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=502, headers=CORS)


@app.get("/api/home-rows")
def api_home_rows():
    rows = _build_home_rows()
    return JSONResponse({"rows": rows, "ts": time.time()}, headers=CORS)


@app.get("/api/row-items")
def api_row_items(request: Request):
    qp = request.query_params
    kind = qp.get("kind") or "anime"
    page = max(1, int(qp.get("page") or 1))
    cfg = {
        "anime": (5, 2, "Latest", "Anime", "All"),
        "kdrama": (5, 2, "Latest", "Drama", "Korea"),
        "ph_movie": (2, 1, "Latest", "All", "Philippines"),
        "ph_series": (5, 2, "Latest", "All", "Philippines"),
    }.get(kind, (5, 2, "Latest", "Anime", "All"))
    try:
        from concurrent.futures import ThreadPoolExecutor
        ck = ("row-items", kind, page)
        hit = _cache_get(ck, 300)
        if hit is not None:
            return JSONResponse(hit, headers=CORS)
        raw, hm1, hm2 = [], False, False
        if kind == "ph_movie":
            qs = [(2, 1, "Latest", g, "Philippines", p) for g in ("Comedy", "Action", "Family", "Thriller") for p in (page * 2 - 1, page * 2)]
            with ThreadPoolExecutor(max_workers=8) as ex:
                res_list = list(ex.map(lambda q: _native_list(q[0], q[1], q[2], q[3], q[4], "All", q[5], 20, "", 14), qs))
            for rr, hh in res_list:
                raw.extend(rr)
                hm1 = hm1 or hh
        else:
            with ThreadPoolExecutor(max_workers=2) as ex:
                r1 = ex.submit(_native_list, cfg[0], cfg[1], cfg[2], cfg[3], cfg[4], "All", page * 2 - 1, 20, "", 14)
                r2 = ex.submit(_native_list, cfg[0], cfg[1], cfg[2], cfg[3], cfg[4], "All", page * 2, 20, "", 14)
                raw1, hm1 = r1.result() or ([], False)
                raw2, hm2 = r2.result() or ([], False)
            raw = raw1 + raw2
        clean = _curate_rows_items(raw, kind, limit_all=40)
        out = {"items": clean, "has_more": bool((hm1 or hm2) and len(raw) > 0)}
        _cache_put(ck, out)
        return JSONResponse(out, headers=CORS)
    except Exception as e:
        return JSONResponse({"error": str(e), "items": [], "has_more": False}, status_code=502, headers=CORS)


def _static_response(candidate: str):
    """Serve a file from public/ with cache headers that match its name.

    Vite fingerprints every build output under /music/assets/, so those names
    change whenever their bytes change and can be cached forever. index.html is
    the opposite: it is the only file that names the current fingerprints, so
    it must be revalidated on every load. Caching it is what left browsers
    running an old shell that asked for chunks the new deploy had deleted.
    """
    rel = os.path.relpath(candidate, PUBLIC).replace("\\", "/")
    if "/assets/" in rel:
        headers = {"Cache-Control": "public, max-age=31536000, immutable"}
    elif rel.endswith(".html"):
        headers = {"Cache-Control": "no-cache, must-revalidate"}
    else:
        headers = {"Cache-Control": "public, max-age=0, must-revalidate"}
    return FileResponse(candidate, headers=headers)


@app.get("/cats")
def api_cats(request: Request):
    tid = int(request.query_params.get("tab") or 2)
    common = [
        {"t": "Action", "genre": "Action"}, {"t": "Comedy", "genre": "Comedy"},
        {"t": "Drama", "genre": "Drama"}, {"t": "Romance", "genre": "Romance"},
        {"t": "Horror", "genre": "Horror"}, {"t": "Sci-Fi", "genre": "Sci-Fi"},
        {"t": "Thriller", "genre": "Thriller"}, {"t": "Crime", "genre": "Crime"},
        {"t": "Family", "genre": "Family"}, {"t": "Animation", "genre": "Animation"},
        {"t": "Filipino", "country": "Philippines"}, {"t": "K-Drama", "genre": "Drama", "country": "Korea"},
        {"t": "Korea", "country": "Korea"}, {"t": "Japan", "country": "Japan"},
        {"t": "China", "country": "China"}, {"t": "Thailand", "country": "Thailand"},
        {"t": "India", "country": "India"}, {"t": "US", "country": "United States"},
    ]
    anime = {"t": "Anime", "genre": "Anime"}
    cats = ([anime] + common) if tid == 5 else common
    return JSONResponse({"cats": cats, "tab": tid}, headers=CORS)


@app.api_route("/{full_path:path}", methods=["GET", "HEAD"])
def fallback(full_path: str, request: Request):
    rel = full_path or "index.html"
    norm = os.path.normpath(rel).replace("\\", "/").lstrip("/")
    if norm == "version.json":
        return JSONResponse({
            "version": "1.0.9",
            "apk": APP_APK_URL,
            "notes": "Version 1.0.9: Fixed - Short Drama/ShortTV and IPTV now play inside the app, smoother interface, faster streaming. IMPORTANT: 1.0.9 uses a new signing key (the old one was lost), so uninstall the old Stream Oke first, then install this update.",
        }, headers=CORS)
    if norm == "version.js":
        return Response(
            content='window.SO_UPDATE={"version":"1.0.9","apk":' + json.dumps(APP_APK_URL) + ',"notes":"Version 1.0.9: Fixed - Short Drama/ShortTV and IPTV now play inside the app, smoother interface, faster streaming. IMPORTANT: 1.0.9 uses a new signing key (the old one was lost), so uninstall the old Stream Oke first, then install this update."};',
            media_type="application/javascript", headers=CORS)
    if not norm.startswith(".."):
        candidate = os.path.join(PUBLIC, norm)
        if os.path.isfile(candidate):
            return _static_response(candidate)
        if os.path.isdir(candidate):
            index_file = os.path.join(candidate, "index.html")
            if os.path.isfile(index_file):
                return _static_response(index_file)
    path = "/" + full_path
    # Music Oke used to live under /music/ as its own single-page app. It is
    # gone, so an old bookmark, a home-screen shortcut or a cached deep link is
    # sent back to the homepage instead of answering {"error":"not found"}.
    if norm == "music" or norm.startswith("music/"):
        return RedirectResponse("/", status_code=302)
    if not API_RE.match(path):
        return JSONResponse({"error": "not found"}, status_code=404, headers=CORS)
    if norm == "home":
        ph_body = _ph_home_feed()
        if ph_body:
            return Response(content=ph_body, media_type="application/json", headers=CORS)
    url = UPSTREAM + path
    if request.url.query:
        url += "?" + request.url.query
    headers = {"X-Share-Code": SHARE_CODE,
               "Accept": "application/json",
               "User-Agent": "Mozilla/5.0"}
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read()
        return Response(content=body, media_type="application/json", headers=CORS)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=502, headers=CORS)
