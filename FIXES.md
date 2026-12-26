# Stream Oke — ShortTV + IPTV playback fixes (Dec 2026)

## Root causes found

### 1. Short Drama / ShortTV: "Server only returned an app-upgrade notice video…"
The MovieBox upstream answers some play requests with a **23-second**
"Update now" notice video. To avoid playing that notice, the code dropped
**every stream shorter than 240 seconds**:

- `vercel/app.py` (`_h5_streams`): `if 0 < dur < 240: continue`
- `vercel/public/movie.html` + `movie.html` (`usable()`): same `<240` filter
- `looksPlaceholder()`: any video `<240s` in a series was treated as the notice

ShortTV episodes are 1–3 minutes (verified sample: **131s**, 720×1282 portrait),
so every real ShortTV stream was discarded, the fallback upstream answered
with the actual 23s notice, and the player showed the "Server only returned
an app-upgrade notice video" error without ever requesting media.

**Fix:** the notice is now identified precisely — by its known URL hashes
(`80da5272…`, `b164fbfb…`) or a duration of **≤30s** — in the backend, in the
client stream filter, and in `looksPlaceholder()` (which also keeps a sanity
check: a <4 min video when the title is expected to run >15 min is still
treated as a placeholder). The `/api/stream` upstream fallback also strips
notice streams so it returns an honest empty list instead of a fake stream.

### 2. IPTV inside the APK never played
The APK loads `file:///android_asset/remote/iptv.html`. In that bundled copy
`SO_HLS_PROXY=''`, so channels played **direct** `http://136.x.x.x:6610` ZTE
streams (403 to non-set-top clients, blocked as cleartext/CORS in a WebView),
with the only fallback being a `127.0.0.1:8899` relay that exists on nobody's
phone. The web build worked because it sets `SO_HLS_PROXY='/hls/'`.

**Fix (root `iptv.html`, the APK asset source):** `SO_HLS_PROXY` is now the
absolute `https://streamoke.vercel.app/hls/` (a relative `/hls/` cannot work
from a `file://` page), and the generic-proxy path (`soProxyUrl` +
fallback in `soHlsUrl`/`srcList`) was ported from the web build so non-keyed
channels also relay through Vercel.

### 3. Generic HLS relay token corruption (web + app)
`/hls/generic/<token>/…` used plain `btoa()`, whose output often contains
`/`. A `/` splits the path, the relay decodes a truncated token, and the
request fails. **Fix:** URL-safe base64 (`+`→`-`, `/`→`_`, strip `=`) in
`soProxyUrl` (both copies). The relay already decodes URL-safe tokens.

## Why published felt slow (measured) + speed fixes
Measured local (PC) vs live Vercel: `/diag` 2–20ms vs 512–1,825ms (cold
start), `/api/stream` (ShortTV) 1.0–1.35s vs 3.6–7.5s, `/hls` GMA playlist
~0.4s vs ~1.4s. Causes: (1) no Vercel region was set, so the function ran
far from PH viewers and PH upstreams — every HLS segment paid that trip;
(2) Python cold starts after idle; (3) `_h5_streams` probed mirrors
serially, and the first ones 403/time out from datacenter IPs.
Fixes: function region pinned to `sin1` (Singapore, closest to PH viewers
and upstreams) in `vercel.json`; mirrors are now probed **in parallel**
(first answer + 1.5s grace to collect near-simultaneous mirrors, 15s hard
deadline only while nothing answered); resolved streams are cached
server-side for 90s (repeat resolve measured at 2–12ms locally). Cold
starts can still add ~1s on the first hit after idle — that is inherent to
serverless, and the sin1 region keeps warm hits fast. Verified after the
speed refactor: ShortTV + GMA + ALLTV2 playback still advancing.

## Interface pass (smooth UI layer, all pages)
One shared `<style id="so-smooth-ui">` layer injected into every page
(web `vercel/public/*` + app copies `movie/iptv/stream/music/index`):
shared ease/duration for buttons & cards, staggered rise-in for poster
cards / channel tiles / homepage tiles (fill: backwards, so hover/focus
rules still win afterwards), hover lift + poster zoom, shine sweep on
homepage tiles, scroll-snap + smooth scrolling on shelves/feeds, soft
depth shadows and heading rhythm, sticky-header blur, themed scrollbars,
text selection, focus-visible rings and tabular numerals, and a
`prefers-reduced-motion` reset. Layout, navigation and content are
unchanged; the homepage keeps its original two tiles.

## Files changed
- `vercel/app.py` — notice detection (hashes + ≤30s), fallback stripping
- `vercel/public/movie.html`, `movie.html` — BAD_KEYS, stream filter, `looksPlaceholder()`
- `vercel/public/iptv.html` — URL-safe generic token
- `iptv.html` (root / APK source) — absolute Vercel HLS proxy + generic relay port + URL-safe token

## Verified locally (FastAPI on :8791, browser-driven)
- `GET /api/stream/520848155861211736?se=1&ep=1&detail_path=…` (From F-Rank Snake):
  was notice-only; now returns the real 131s 720p netshort MP4.
- ShortTV episode plays end-to-end in Movie Oke (portrait 720×1282, advancing).
- IPTV GMA + A2Z play through the relay; Cinemo plays; normal movie (Tantara) unaffected.
- APK simulation: root `iptv.html` served from a different origin still plays
  GMA via the absolute Vercel proxy (same cross-origin shape as `file://` in the WebView).

## Deploy (web)
Push these changes to `main` (Vercel Root Directory = `vercel/`); Vercel
redeploys automatically. No env changes needed.

## APK 1.0.9 (published)
The old signing keystore password (`streamoke.jks`, cert `975a2749…`) was
lost, so 1.0.9 was rebuilt from the published 1.0.8 APK with apktool,
surgical asset patches (ShortTV filter, IPTV absolute relay + URL-safe
token, smooth UI layer), version bumped to 1.0.9 (481), and signed with a
**new** keystore (`~/.streamoke/streamoke-new.jks`, password in
`~/.streamoke/streamoke-new-password.txt` on the build machine — never
commit either to git). Because the signature changed, existing users must
uninstall 1.0.8 before installing 1.0.9; this is stated in the release
notes, the download page, and the in-app update notes. Future updates must
be signed with `streamoke-new.jks` to install over 1.0.9.
