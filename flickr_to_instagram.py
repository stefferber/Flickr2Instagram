#!/usr/bin/env python3
"""
Flickr -> Instagram Daily Auto-Publisher
==========================================

Posts one photo per day from a Flickr album to Instagram at 00:00 CE(S)T,
with an auto-generated caption built from EXIF, GPS, and species data.

------------------------------------------------------------------------
SETUP CHECKLIST (read this before running)
------------------------------------------------------------------------
All configuration and secrets live in a `.env` file next to this script
(loaded automatically; copy `.env.example`). Never commit `.env`.

1. pip install -r requirements.txt

2. Flickr API credentials + source album (in .env):
   FLICKR_API_KEY, FLICKR_API_SECRET, FLICKR_USERNAME, FLICKR_ALBUM_ID

   Run this once so the script can see your own private geo tags (Flickr's
   public API can't tell "no location" apart from "location marked
   private" -- being authenticated as yourself reveals the latter too):
     python3 flickr_to_instagram.py --flickr-auth
   Open the printed URL, authorize for read access, then run
     python3 flickr_to_instagram.py --flickr-auth --verifier <CODE>
   Saves a token to flickr_oauth_token.json (git-ignored); run once.

3. Instagram API with Instagram Login (NOT the same as Flickr's):
   - Meta Developer App with the "Instagram" product, Business/Creator
     IG account, long-lived token ("IGAA...", valid 60 days) generated in
     App Dashboard > Instagram > API setup with Instagram login.
   - Put it in .env next to this script (loaded automatically):
       IG_ACCESS_TOKEN=IGAA...
     IG_USER_ID is optional (resolved from the token).
   - Verify:  python3 flickr_to_instagram.py --ig-check
   - Keep it alive (refresh while still valid, e.g. weekly via cron):
       python3 flickr_to_instagram.py --ig-refresh

4. IMPORTANT CONSTRAINT: the Instagram Graph API does not accept a
   raw file upload for standard photo publishing -- it needs a
   *public* image URL it can fetch from. This script resizes/crops
   images locally, then uploads the result to Cloudinary via
   `host_image_and_get_url()`. Configure (get these from
   https://console.cloudinary.com/):
     CLOUDINARY_CLOUD_NAME, CLOUDINARY_API_KEY, CLOUDINARY_API_SECRET (in .env)
   Optional: CLOUDINARY_FOLDER (defaults to "ig-posts").
   If you'd rather use S3 or your own web server instead of Cloudinary,
   replace the body of `host_image_and_get_url()` with your own logic.

5. HONEST LIMITATIONS -- things this script does NOT fully automate:
   - Species identification: reliable animal ID from pixels alone
     isn't something this script does. It reads Flickr tags against
     a small SPECIES_DB dictionary (extend it!), and falls back to
     a manual `species_overrides.json` file keyed by photo ID if a
     tag match isn't found. You'll want to keep tagging your Flickr
     uploads with the species (in English) for this to work well.
   - The little personal/story flourishes in your example caption
     (e.g. "during the workshop with @naturfotocamp", the closing
     joke about the blurry foreground plant) are personal, creative
     touches -- this script supports an optional per-photo
     `caption_extra.json` override for lines like that, but won't
     invent them on its own.
   - Camera/lens/GPS EXIF must actually be present on Flickr's side
     (readable via the API) -- if you've stripped EXIF on upload or
     set it private, those fields will come back empty and are
     skipped gracefully in the caption.

------------------------------------------------------------------------
TWO-PHASE WORKFLOW: prepare content ahead of time, then publish
------------------------------------------------------------------------
Since each photo is only posted once, content (species, location, caption)
is generated in a separate batch step you can review/edit BEFORE anything
goes live -- the daily publish step just reads the approved entry and
posts it, it does not generate or guess anything itself.

1. Prepare content for unposted photos (does not post anything):
    python3 flickr_to_instagram.py --prepare
    python3 flickr_to_instagram.py --prepare --limit 5   # just the next 5

   This writes draft entries into content_queue.json (species, location,
   camera/lens/settings, icons, a full caption) with "reviewed": false.

2. Open content_queue.json and edit each entry by hand: fix the species if
   the tag-based guess is wrong (or fill it in if it's null), rewrite the
   caption text to taste, add personal flourishes, etc. Once you're happy
   with an entry, set "reviewed": true. Entries with "reviewed": false are
   never published.

3. Publish the next reviewed, unposted photo:
    python3 flickr_to_instagram.py --run-once

   If the next unposted photo has no queued entry, or its entry is still
   "reviewed": false, this exits with an error telling you to go prepare/
   review it first -- it will NOT fall back to auto-generating content.

- Continuous scheduler (posts every day at 00:00 Europe/Berlin, publish
  phase only -- keep running --prepare yourself ahead of time so there's
  always a reviewed entry waiting):
    python3 flickr_to_instagram.py --schedule

- Recommended for production (macOS): the launchd agent in launchd/ runs
  `--daily` at 00:00 and at login, so a post missed while the Mac was off
  goes out right after it starts; `--daily` never posts twice a day and
  refreshes the Instagram token weekly. See README.md.
"""

import os
import sys
import json
import time
import argparse
import logging
from pathlib import Path
from datetime import datetime

import requests
from requests_oauthlib import OAuth1Session
from PIL import Image

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    from backports.zoneinfo import ZoneInfo  # type: ignore

# ------------------------------------------------------------------
# CONFIG
# ------------------------------------------------------------------

ENV_FILE = Path(__file__).resolve().parent / ".env"


def _load_env_file(path: Path):
    """Minimal .env loader (KEY=VALUE lines). Real env vars take precedence."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_env_file(ENV_FILE)

FLICKR_API_KEY = os.environ.get("FLICKR_API_KEY", "")
FLICKR_API_SECRET = os.environ.get("FLICKR_API_SECRET", "")
FLICKR_USERNAME = os.environ.get("FLICKR_USERNAME", "")  # from your profile URL
FLICKR_ALBUM_ID = os.environ.get("FLICKR_ALBUM_ID", "")  # from your album URL

# Instagram API with Instagram Login (tokens start with "IGAA...").
# IG_USER_ID is optional -- resolved from the token via /me if unset.
IG_ACCESS_TOKEN = os.environ.get("IG_ACCESS_TOKEN", "")
IG_USER_ID = os.environ.get("IG_USER_ID", "")
IG_GRAPH_BASE = "https://graph.instagram.com/v21.0"

# Public image hosting for the resized photo (Instagram's Graph API needs a
# fetchable URL, not a file upload). Uses Cloudinary.
CLOUDINARY_CLOUD_NAME = os.environ.get("CLOUDINARY_CLOUD_NAME", "")
CLOUDINARY_API_KEY = os.environ.get("CLOUDINARY_API_KEY", "")
CLOUDINARY_API_SECRET = os.environ.get("CLOUDINARY_API_SECRET", "")
CLOUDINARY_FOLDER = os.environ.get("CLOUDINARY_FOLDER", "ig-posts")

TIMEZONE = ZoneInfo("Europe/Berlin")  # handles CET/CEST switch automatically
POST_HOUR = 0
POST_MINUTE = 0

WORK_DIR = Path("./work")
STATE_FILE = Path("./posted_state.json")
SPECIES_OVERRIDES_FILE = Path("./species_overrides.json")
CAPTION_EXTRAS_FILE = Path("./caption_extras.json")
# Per-photo manual location, e.g. for photos without GPS:
# {"<photo_id>": {"en": "...", "de": "...", "country": "Uganda", "prefix": "at the"}}
LOCATION_OVERRIDES_FILE = Path("./location_overrides.json")
CONTENT_QUEUE_FILE = Path("./content_queue.json")

FLICKR_REST_ENDPOINT = "https://api.flickr.com/services/rest/"
FLICKR_REQUEST_TOKEN_URL = "https://www.flickr.com/services/oauth/request_token"
FLICKR_AUTHORIZE_URL = "https://www.flickr.com/services/oauth/authorize"
FLICKR_ACCESS_TOKEN_URL = "https://www.flickr.com/services/oauth/access_token"
FLICKR_OAUTH_TOKEN_FILE = Path("./flickr_oauth_token.json")

# Instagram target dimensions per your spec
DIM_PORTRAIT = (1080, 1350)
DIM_LANDSCAPE = (1080, 566)
DIM_SQUARE = (1080, 1080)

# Small starter dictionary: Flickr tag keyword -> (English name, Latin name)
# Extend this as you tag more species.
SPECIES_DB = {
    "brown bear": ("Brown Bear", "Ursus arctos"),
    "wolf": ("Grey Wolf", "Canis lupus"),
    "lynx": ("Eurasian Lynx", "Lynx lynx"),
    "red deer": ("Red Deer", "Cervus elaphus"),
    "roe deer": ("Roe Deer", "Capreolus capreolus"),
    "red fox": ("Red Fox", "Vulpes vulpes"),
    "wild boar": ("Wild Boar", "Sus scrofa"),
    "golden eagle": ("Golden Eagle", "Aquila chrysaetos"),
    "otter": ("Eurasian Otter", "Lutra lutra"),
    "ibex": ("Alpine Ibex", "Capra ibex"),
    "red kite": ("Red Kite", "Milvus milvus"),
    "rotmilan": ("Red Kite", "Milvus milvus"),
    "vervet": ("Vervet Monkey", "Chlorocebus pygerythrus"),
}

SPECIES_ICONS = {
    "Brown Bear": "🐻",
    "Grey Wolf": "🐺",
    "Eurasian Lynx": "🐈‍⬛",
    "Red Deer": "🦌",
    "Roe Deer": "🦌",
    "Red Fox": "🦊",
    "Wild Boar": "🐗",
    "Golden Eagle": "🦅",
    "Eurasian Otter": "🦦",
    "Alpine Ibex": "🐐",
    "Red Kite": "🦅",
    "Vervet Monkey": "🐒",
}

COUNTRY_FLAGS = {
    "Germany": "🇩🇪",
    "Austria": "🇦🇹",
    "Switzerland": "🇨🇭",
    "Czechia": "🇨🇿",
    "Czech Republic": "🇨🇿",
    "Italy": "🇮🇹",
    "France": "🇫🇷",
    "Slovenia": "🇸🇮",
    "Norway": "🇳🇴",
    "Sweden": "🇸🇪",
    "Finland": "🇫🇮",
    "Uganda": "🇺🇬",
    "Kenya": "🇰🇪",
    "Tanzania": "🇹🇿",
    "Rwanda": "🇷🇼",
    "Ireland": "🇮🇪",
    "United Kingdom": "🇬🇧",
    "Spain": "🇪🇸",
    "Netherlands": "🇳🇱",
    "Denmark": "🇩🇰",
    "Poland": "🇵🇱",
}

HABITAT_KEYWORDS = {
    "forest": "🌳",
    "wald": "🌳",
    "mountain": "🏔️",
    "berg": "🏔️",
    "lake": "🌊",
    "see": "🌊",
    "river": "🌊",
    "fluss": "🌊",
    "coast": "🌊",
}
DEFAULT_HABITAT_ICON = "🌳"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("flickr2ig")


# ------------------------------------------------------------------
# FLICKR API
# ------------------------------------------------------------------

_flickr_oauth_session_cache = None


def get_flickr_oauth_session():
    """Return a signed OAuth1Session if flickr_oauth_login() has been run,
    else None (caller falls back to a plain, unauthenticated request).

    Signing as the account owner matters for one thing specifically: geo
    data privacy. flickr.photos.geo.getLocation returns the same "photo has
    no location information" response both when a photo truly has no geo
    data AND when it has geo data marked private -- the public API won't
    tell the two apart. Being authenticated as the owner reveals private
    geo data too.
    """
    global _flickr_oauth_session_cache
    if _flickr_oauth_session_cache is not None:
        return _flickr_oauth_session_cache
    if not FLICKR_OAUTH_TOKEN_FILE.exists():
        return None
    creds = json.loads(FLICKR_OAUTH_TOKEN_FILE.read_text())
    _flickr_oauth_session_cache = OAuth1Session(
        FLICKR_API_KEY,
        client_secret=FLICKR_API_SECRET,
        resource_owner_key=creds["oauth_token"],
        resource_owner_secret=creds["oauth_token_secret"],
    )
    return _flickr_oauth_session_cache


def flickr_oauth_login(verifier=None):
    """One-time interactive 3-legged OAuth flow so the script can read your
    own private data (e.g. non-public geo tags) from the Flickr API.
    Saves the resulting token to FLICKR_OAUTH_TOKEN_FILE; safe to re-run."""
    if not FLICKR_API_KEY or not FLICKR_API_SECRET:
        raise RuntimeError("FLICKR_API_KEY / FLICKR_API_SECRET not set")

    pending_file = FLICKR_OAUTH_TOKEN_FILE.with_suffix(".pending.json")

    if verifier is None:
        # Step 1: get a request token, print the authorize URL, and stop.
        oauth = OAuth1Session(FLICKR_API_KEY, client_secret=FLICKR_API_SECRET, callback_uri="oob")
        fetch_response = oauth.fetch_request_token(FLICKR_REQUEST_TOKEN_URL)
        pending_file.write_text(json.dumps({
            "oauth_token": fetch_response["oauth_token"],
            "oauth_token_secret": fetch_response["oauth_token_secret"],
        }))
        os.chmod(pending_file, 0o600)
        authorize_url = oauth.authorization_url(FLICKR_AUTHORIZE_URL, perms="read")
        print("\nOpen this URL in your browser and authorize the app for READ access:")
        print(f"  {authorize_url}\n")
        print("Then run:  python3 flickr_to_instagram.py --flickr-auth --verifier <CODE>")
        return

    # Step 2: exchange the request token + verifier for an access token.
    if not pending_file.exists():
        raise RuntimeError("No pending Flickr login -- run --flickr-auth without --verifier first")
    pending = json.loads(pending_file.read_text())
    resource_owner_key = pending["oauth_token"]
    resource_owner_secret = pending["oauth_token_secret"]

    oauth = OAuth1Session(
        FLICKR_API_KEY,
        client_secret=FLICKR_API_SECRET,
        resource_owner_key=resource_owner_key,
        resource_owner_secret=resource_owner_secret,
        verifier=verifier,
    )
    access_token_response = oauth.fetch_access_token(FLICKR_ACCESS_TOKEN_URL)

    FLICKR_OAUTH_TOKEN_FILE.write_text(json.dumps({
        "oauth_token": access_token_response["oauth_token"],
        "oauth_token_secret": access_token_response["oauth_token_secret"],
        "username": access_token_response.get("username", ""),
        "user_nsid": access_token_response.get("user_nsid", ""),
    }, indent=2))
    os.chmod(FLICKR_OAUTH_TOKEN_FILE, 0o600)
    pending_file.unlink(missing_ok=True)
    log.info(
        f"Flickr OAuth successful for user "
        f"{access_token_response.get('username', '?')} "
        f"({access_token_response.get('user_nsid', '?')}). "
        f"Token saved to {FLICKR_OAUTH_TOKEN_FILE}."
    )


def flickr_call(method: str, **params) -> dict:
    """Flickr REST API call (GET, JSON). Signed with OAuth if
    flickr_oauth_login() has been run (needed to see your own private geo
    data); otherwise an unauthenticated public call, which is fine for
    everything except private geo tags."""
    query = {
        "method": method,
        "api_key": FLICKR_API_KEY,
        "format": "json",
        "nojsoncallback": 1,
        **params,
    }
    session = get_flickr_oauth_session()
    if session is not None:
        resp = session.get(FLICKR_REST_ENDPOINT, params=query, timeout=20)
    else:
        resp = requests.get(FLICKR_REST_ENDPOINT, params=query, timeout=20)
    resp.raise_for_status()
    data = resp.json()
    if data.get("stat") != "ok":
        raise RuntimeError(f"Flickr API error on {method}: {data}")
    return data


_flickr_user_nsid_cache = None


def get_user_nsid() -> str:
    """flickr.photosets.getPhotos requires the account's NSID, not the
    @username shown in the profile URL -- resolve and cache it."""
    global _flickr_user_nsid_cache
    if _flickr_user_nsid_cache is None:
        data = flickr_call("flickr.people.findByUsername", username=FLICKR_USERNAME)
        _flickr_user_nsid_cache = data["user"]["nsid"]
    return _flickr_user_nsid_cache


def get_album_photo_ids() -> list:
    """Return photo IDs in the album, oldest-taken first."""
    data = flickr_call(
        "flickr.photosets.getPhotos",
        photoset_id=FLICKR_ALBUM_ID,
        user_id=get_user_nsid(),
        extras="date_taken,tags",
    )
    photos = data["photoset"]["photo"]
    photos.sort(key=lambda p: p.get("datetaken", ""))
    return photos


def get_photo_sizes(photo_id: str) -> dict:
    """Return the largest available size URL + dimensions."""
    data = flickr_call("flickr.photos.getSizes", photo_id=photo_id)
    sizes = data["sizes"]["size"]
    # Prefer "Original", fall back to the largest listed size
    original = next((s for s in sizes if s["label"] == "Original"), None)
    chosen = original or sizes[-1]
    return {
        "url": chosen["source"],
        "width": int(chosen["width"]),
        "height": int(chosen["height"]),
    }


def get_photo_exif(photo_id: str) -> dict:
    """Extract camera/lens/exposure info via the Flickr API.
    Returns empty strings for any field Flickr doesn't have/expose."""
    result = {"camera": "", "lens": "", "exposure": "", "fstop": "", "iso": ""}
    try:
        data = flickr_call("flickr.photos.getExif", photo_id=photo_id)
        exif_list = data.get("photo", {}).get("exif", [])
        # Camera model often also available directly:
        result["camera"] = data.get("photo", {}).get("camera", "")

        tag_map = {}
        for entry in exif_list:
            tag = entry.get("tag", "")
            raw = entry.get("raw", {})
            value = raw.get("_content", "") if isinstance(raw, dict) else ""
            tag_map[tag] = value

        result["lens"] = tag_map.get("Lens") or tag_map.get("LensModel", "")
        result["exposure"] = tag_map.get("ExposureTime", "")
        result["fstop"] = tag_map.get("FNumber", "") or tag_map.get("ApertureValue", "")
        result["iso"] = tag_map.get("ISO", "")

        if not result["camera"]:
            result["camera"] = tag_map.get("Model", "")
    except Exception as e:
        log.warning(f"Could not fetch EXIF for {photo_id}: {e}")
    return result


def _parse_exif_gps_coord(value: str, ref: str):
    """Parse Flickr's raw EXIF GPS string, e.g. '48 deg 54\' 36.86"' + 'North'."""
    import re
    nums = [float(n) for n in re.findall(r"[\d.]+", value or "")]
    if not nums:
        return None
    deg = nums[0] + (nums[1] / 60 if len(nums) > 1 else 0) + (nums[2] / 3600 if len(nums) > 2 else 0)
    if (ref or "").strip().upper()[:1] in ("S", "W"):
        deg = -deg
    return deg


def get_photo_geo(photo_id: str):
    """Return (lat, lon) or (None, None) if no geo data / private.

    Tries Flickr's map location first, then falls back to the GPS fields in
    the photo's EXIF (both are only visible to the API if public, or if the
    script is authenticated as the owner via --flickr-auth).
    """
    try:
        data = flickr_call("flickr.photos.geo.getLocation", photo_id=photo_id)
        loc = data["photo"]["location"]
        return float(loc["latitude"]), float(loc["longitude"])
    except Exception as e:
        log.info(f"No Flickr map location for {photo_id} ({e}); trying EXIF GPS")
    try:
        exif = flickr_call("flickr.photos.getExif", photo_id=photo_id)["photo"]["exif"]
        tags = {x.get("tag"): (x.get("raw") or {}).get("_content", "") for x in exif}
        lat = _parse_exif_gps_coord(tags.get("GPSLatitude"), tags.get("GPSLatitudeRef"))
        lon = _parse_exif_gps_coord(tags.get("GPSLongitude"), tags.get("GPSLongitudeRef"))
        if lat is not None and lon is not None:
            return lat, lon
    except Exception as e:
        log.warning(f"Could not read EXIF GPS for {photo_id}: {e}")
    log.warning(f"No geo data for {photo_id}")
    return None, None


# ------------------------------------------------------------------
# LOCATION NAMING (reverse geocoding via OpenStreetMap Nominatim, free/no key)
# ------------------------------------------------------------------

OVERPASS_ENDPOINTS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
]


def find_national_park(lat: float, lon: float):
    """Return (name_en, name_de) of the national park containing the point,
    or None. Uses the OpenStreetMap Overpass API (free, no key). Only
    national parks / IUCN class 1-2 areas -- smaller landscape-protection
    areas are too obscure for a caption."""
    query = (
        f'[out:json][timeout:25];is_in({lat},{lon})->.a;'
        f'area.a[boundary~"^(national_park|protected_area)$"][name];out tags;'
    )
    for endpoint in OVERPASS_ENDPOINTS:
        try:
            resp = requests.post(
                endpoint,
                data={"data": query},
                headers={"User-Agent": "Flickr2Instagram/1.0 (personal project)"},
                timeout=60,
            )
            resp.raise_for_status()
            elements = resp.json().get("elements", [])
        except Exception as e:
            log.info(f"National park lookup via {endpoint} failed ({e}); trying next server")
            continue
        for el in elements:
            t = el.get("tags", {})
            if t.get("boundary") == "national_park" or t.get("protect_class") in ("1", "1a", "1b", "2"):
                name = t["name"]
                return t.get("name:en", name), t.get("name:de", name)
        return None
    log.warning(f"National park lookup failed on all Overpass servers for {lat},{lon} "
                f"-- falling back to town name; check this entry when reviewing")
    return False


GEO_CACHE_FILE = Path("./geo_cache.json")


def reverse_geocode(lat: float, lon: float) -> dict:
    """Cached wrapper: photos taken at the same spot (~1 km grid) share one
    lookup. Results where the national-park lookup failed aren't cached."""
    if lat is None or lon is None:
        return _reverse_geocode_uncached(lat, lon)
    key = f"{round(lat, 2)},{round(lon, 2)}"
    cache = load_json(GEO_CACHE_FILE)
    if key in cache:
        return cache[key]
    result = _reverse_geocode_uncached(lat, lon)
    if result.pop("_park_lookup_ok", True) and result.get("name_en"):
        cache[key] = result
        save_json(GEO_CACHE_FILE, cache)
    return result


def _reverse_geocode_uncached(lat: float, lon: float) -> dict:
    """Return dict with English + German place names, country, and the
    preposition to use in the caption ("in the Bavarian Forest" vs
    "in Vaihingen an der Enz").

    Preference: named nature area > city/town > village > municipality >
    county > state.
    """
    result = {"name_en": "", "name_de": "", "country": "", "prefix": "in"}
    if lat is None or lon is None:
        return result

    headers = {"User-Agent": "Flickr2Instagram/1.0 (personal project)"}

    for lang, key in (("en", "name_en"), ("de", "name_de")):
        try:
            resp = requests.get(
                "https://nominatim.openstreetmap.org/reverse",
                params={
                    "lat": lat,
                    "lon": lon,
                    "format": "jsonv2",
                    "accept-language": lang,
                    "zoom": 12,  # town/forest level (address still includes town + county)
                },
                headers=headers,
                timeout=15,
            )
            resp.raise_for_status()
            data = resp.json()
            addr = data.get("address", {})
            nature = (
                addr.get("national_park") or addr.get("nature_reserve")
                or addr.get("protected_area") or addr.get("forest") or addr.get("natural")
            )
            name = nature or (
                addr.get("city") or addr.get("town") or addr.get("village")
                or addr.get("hamlet") or addr.get("municipality")
                or addr.get("county") or addr.get("state_district")
                or addr.get("state") or data.get("name") or data.get("display_name", "")
            )
            result[key] = name
            if lang == "en":
                result["prefix"] = "in the" if nature else "in"
            if lang == "en":
                result["country"] = addr.get("country", "")
            time.sleep(1)  # be polite to Nominatim's free tier rate limit
        except Exception as e:
            log.warning(f"Reverse geocoding ({lang}) failed: {e}")

    park = find_national_park(lat, lon)
    result["_park_lookup_ok"] = park is not False
    if park:
        result["name_en"], result["name_de"] = park
        result["prefix"] = "in the"

    return result


# ------------------------------------------------------------------
# SPECIES IDENTIFICATION
# ------------------------------------------------------------------

def load_json(path: Path) -> dict:
    if path.exists():
        return json.loads(path.read_text())
    return {}


def save_json(path: Path, data: dict):
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False))


def identify_species(photo_id: str, tags_str: str):
    """Try tag-based lookup first, then manual overrides file.
    Returns (english_name, latin_name) or (None, None) if unresolved."""
    overrides = load_json(SPECIES_OVERRIDES_FILE)
    if photo_id in overrides:
        entry = overrides[photo_id]
        return entry.get("en"), entry.get("latin")

    tags_lower = tags_str.lower()
    for keyword, (en, latin) in SPECIES_DB.items():
        if keyword in tags_lower:
            return en, latin

    log.warning(
        f"Species not identified for photo {photo_id} from tags '{tags_str}'. "
        f"Add an entry to {SPECIES_OVERRIDES_FILE} like: "
        f'{{"{photo_id}": {{"en": "Red Fox", "latin": "Vulpes vulpes"}}}}'
    )
    return None, None


def build_icons(species_en: str, country: str, location_text: str, species_icon: str = "") -> str:
    icons = ""
    if species_icon:
        icons += species_icon
    elif species_en:
        icons += SPECIES_ICONS.get(species_en, "🐾")
    icons += COUNTRY_FLAGS.get(country, "")

    habitat_icon = DEFAULT_HABITAT_ICON
    loc_lower = (location_text or "").lower()
    for kw, icon in HABITAT_KEYWORDS.items():
        if kw in loc_lower:
            habitat_icon = icon
            break
    icons += habitat_icon
    return icons


# ------------------------------------------------------------------
# IMAGE PROCESSING
# ------------------------------------------------------------------

def determine_target_size(width: int, height: int):
    ratio = width / height
    if abs(ratio - 1.0) < 0.05:
        return DIM_SQUARE
    elif ratio > 1.0:
        return DIM_LANDSCAPE
    else:
        return DIM_PORTRAIT


def resize_and_crop(src_path: Path, dest_path: Path, target_w: int, target_h: int):
    """Resize+center-crop to exactly fill the target dimensions
    (like CSS object-fit: cover) so Instagram doesn't letterbox it."""
    img = Image.open(src_path).convert("RGB")
    src_w, src_h = img.size
    target_ratio = target_w / target_h
    src_ratio = src_w / src_h

    if src_ratio > target_ratio:
        # source is wider than target -> crop left/right
        new_h = src_h
        new_w = int(target_ratio * new_h)
        left = (src_w - new_w) // 2
        img = img.crop((left, 0, left + new_w, new_h))
    else:
        # source is taller than target -> crop top/bottom
        new_w = src_w
        new_h = int(new_w / target_ratio)
        top = (src_h - new_h) // 2
        img = img.crop((0, top, new_w, top + new_h))

    img = img.resize((target_w, target_h), Image.LANCZOS)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(dest_path, "JPEG", quality=92)


def download_image(url: str, dest_path: Path):
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    resp = requests.get(url, timeout=30)
    resp.raise_for_status()
    dest_path.write_bytes(resp.content)


# ------------------------------------------------------------------
# CAPTION BUILDING
# ------------------------------------------------------------------

def format_exposure(exposure_raw: str) -> str:
    """Flickr often already returns e.g. '1/250' -- pass through if so,
    otherwise try to convert a decimal seconds value."""
    if not exposure_raw:
        return ""
    if "/" in exposure_raw:
        return exposure_raw
    try:
        val = float(exposure_raw)
        if val < 1:
            return f"1/{round(1/val)}"
        return f"{val}s"
    except ValueError:
        return exposure_raw


def build_caption(species_en, species_latin, location_en, location_de,
                   icons, camera, lens, exposure, fstop, iso, extra_lines=None,
                   location_prefix="in the", country=""):
    """Caption layout:
        <species> (<latin>) <prefix> <location> [("<German name>")] <context>  <icons>
        <story text>
        <camera> | <lens> | <exposure> | <f-stop> | ISO<iso> <#hashtags>
    The German name is only added for locations in Germany. Story text and
    hashtags come from caption_extras.json ("closing" -- trailing #tags are
    split off automatically -- and/or an explicit "hashtags" field).
    """
    import re
    parts = []

    species_part = ""
    if species_en:
        species_part = species_en  # plain text: Instagram doesn't render markdown
        if species_latin:
            species_part += f" ({species_latin})"

    location_part = ""
    if location_en:
        location_part = f"{location_prefix} {location_en}"
        if country == "Germany" and location_de and location_de != location_en:
            location_part += f' ("{location_de}")'

    headline = " ".join(p for p in [species_part, location_part] if p)
    if extra_lines and extra_lines.get("context"):
        headline = f"{headline} {extra_lines['context']}".strip()
    if icons:
        headline = f"{headline}  {icons}".strip() if headline else icons
    if headline:
        parts.append(headline)

    gear_bits = [b for b in [camera, lens] if b]
    settings_bits = [b for b in [format_exposure(exposure), fstop and f"{fstop}", iso and f"ISO{iso}"] if b]
    gear_line = " | ".join(gear_bits + settings_bits)

    closing = ((extra_lines or {}).get("closing") or "").strip()
    m = re.search(r"(?:\s*#\w+)+\s*$", closing)
    hashtags = m.group(0).strip() if m else ""
    story = closing[: m.start()].strip() if m else closing
    if (extra_lines or {}).get("hashtags"):
        hashtags = f"{hashtags} {extra_lines['hashtags']}".strip()

    if story:
        parts.append(story)
    last_line = " ".join(b for b in [gear_line, hashtags] if b)
    if last_line:
        parts.append(last_line)

    return "\n".join(parts)


# ------------------------------------------------------------------
# INSTAGRAM PUBLISHING (Graph API)
# ------------------------------------------------------------------

def host_image_and_get_url(local_path: Path) -> str:
    """Upload the resized image to Cloudinary and return its public URL.

    Requires:
      - `pip install cloudinary`
      - CLOUDINARY_CLOUD_NAME, CLOUDINARY_API_KEY, CLOUDINARY_API_SECRET
        (all three from your Cloudinary dashboard: https://console.cloudinary.com/)
      - Optionally CLOUDINARY_FOLDER (defaults to "ig-posts")

    If your setup isn't Cloudinary (S3, own web server, etc.), replace this
    function's body with your own upload + public URL logic.
    """
    if not (CLOUDINARY_CLOUD_NAME and CLOUDINARY_API_KEY and CLOUDINARY_API_SECRET):
        raise RuntimeError(
            "CLOUDINARY_CLOUD_NAME / CLOUDINARY_API_KEY / CLOUDINARY_API_SECRET "
            "are not all set. Either configure Cloudinary hosting (see "
            "host_image_and_get_url() docstring) or replace this function "
            "with your own image hosting method."
        )

    import cloudinary
    import cloudinary.uploader

    cloudinary.config(
        cloud_name=CLOUDINARY_CLOUD_NAME,
        api_key=CLOUDINARY_API_KEY,
        api_secret=CLOUDINARY_API_SECRET,
        secure=True,
    )

    result = cloudinary.uploader.upload(
        str(local_path),
        folder=CLOUDINARY_FOLDER,
        public_id=local_path.stem,
        overwrite=True,
        resource_type="image",
    )
    return result["secure_url"]


def _ig_request(method: str, path: str, **params) -> dict:
    """Call the Instagram Graph API; raise with Instagram's error message on failure."""
    params["access_token"] = IG_ACCESS_TOKEN
    url = f"{IG_GRAPH_BASE}/{path.lstrip('/')}"
    if method == "GET":
        resp = requests.get(url, params=params, timeout=30)
    else:
        resp = requests.post(url, data=params, timeout=60)
    data = resp.json() if resp.content else {}
    if not resp.ok or "error" in data:
        err = data.get("error", {})
        raise RuntimeError(
            f"Instagram API error on {method} {path}: "
            f"{err.get('message', resp.text)} (code {err.get('code')}, "
            f"subcode {err.get('error_subcode')})"
        )
    return data


def ig_get_user_id() -> str:
    global IG_USER_ID
    if not IG_USER_ID:
        IG_USER_ID = _ig_request("GET", "me", fields="user_id")["user_id"]
    return IG_USER_ID


def ig_check():
    """Print account info + publishing quota to verify the token works."""
    if not IG_ACCESS_TOKEN:
        raise RuntimeError(f"IG_ACCESS_TOKEN not set (put it in {ENV_FILE})")
    me = _ig_request("GET", "me", fields="user_id,username,account_type,media_count")
    print(json.dumps(me, indent=2))
    quota = _ig_request("GET", f"{me['user_id']}/content_publishing_limit",
                        fields="quota_usage,config")
    print(json.dumps(quota, indent=2))


def ig_refresh_token():
    """Extend the long-lived token by another 60 days and save it to .env.

    Only works while the current token is still valid and at least 24h old --
    run it e.g. weekly from cron so the token never expires.
    """
    global IG_ACCESS_TOKEN
    resp = requests.get(
        "https://graph.instagram.com/refresh_access_token",
        params={"grant_type": "ig_refresh_token", "access_token": IG_ACCESS_TOKEN},
        timeout=30,
    )
    data = resp.json()
    if not resp.ok or "access_token" not in data:
        raise RuntimeError(f"Token refresh failed: {data}")
    IG_ACCESS_TOKEN = data["access_token"]
    lines = ENV_FILE.read_text().splitlines() if ENV_FILE.exists() else []
    lines = [l for l in lines if not l.startswith("IG_ACCESS_TOKEN=")]
    lines.append(f"IG_ACCESS_TOKEN={IG_ACCESS_TOKEN}")
    ENV_FILE.write_text("\n".join(lines) + "\n")
    os.chmod(ENV_FILE, 0o600)
    days = int(data.get("expires_in", 0)) // 86400
    log.info(f"Instagram token refreshed; valid for ~{days} more days. Saved to {ENV_FILE}")


def post_to_instagram(image_url: str, caption: str, lat=None, lon=None):
    # Note: lat/lon are not used -- IG location tagging requires a Facebook
    # Page location_id, which isn't available via Instagram Login.
    user_id = ig_get_user_id()
    container_id = _ig_request("POST", f"{user_id}/media",
                               image_url=image_url, caption=caption)["id"]
    log.info(f"Created media container: {container_id}")

    # Instagram fetches + processes the image asynchronously; wait until ready.
    for _ in range(30):
        status = _ig_request("GET", container_id, fields="status_code,status")
        code = status.get("status_code")
        if code == "FINISHED":
            break
        if code in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Media container {container_id} failed: {status}")
        time.sleep(5)
    else:
        raise RuntimeError(f"Media container {container_id} not ready after 150s: {status}")

    media_id = _ig_request("POST", f"{user_id}/media_publish",
                           creation_id=container_id)["id"]
    log.info(f"Published to Instagram: {media_id}")
    return media_id


# ------------------------------------------------------------------
# STATE TRACKING
# ------------------------------------------------------------------

def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {"posted_ids": []}


def save_state(state: dict):
    STATE_FILE.write_text(json.dumps(state, indent=2))


# ------------------------------------------------------------------
# PHASE 1: PREPARE CONTENT (batch, reviewable, does not post anything)
# ------------------------------------------------------------------

def build_content_entry(photo: dict) -> dict:
    """Fetch everything needed to describe one photo (EXIF, geo, location
    name, species, caption) and return it as a plain dict ready to store in
    content_queue.json. Does NOT download/resize the image or post anything."""
    photo_id = photo["id"]
    tags_str = photo.get("tags", "")
    log.info(f"Fetching data for photo {photo_id} ({photo.get('title', '')})")

    sizes = get_photo_sizes(photo_id)
    exif = get_photo_exif(photo_id)
    lat, lon = get_photo_geo(photo_id)
    location = reverse_geocode(lat, lon)
    loc_override = load_json(LOCATION_OVERRIDES_FILE).get(photo_id)
    if loc_override:
        location = {
            "name_en": loc_override.get("en", location["name_en"]),
            "name_de": loc_override.get("de", loc_override.get("en", location["name_de"])),
            "country": loc_override.get("country", location["country"]),
            "prefix": loc_override.get("prefix", "in"),
        }
    species_en, species_latin = identify_species(photo_id, tags_str)

    species_icon = load_json(SPECIES_OVERRIDES_FILE).get(photo_id, {}).get("icon", "")
    icons = build_icons(species_en, location["country"], location["name_en"], species_icon)

    extras = load_json(CAPTION_EXTRAS_FILE).get(photo_id, {})
    caption = build_caption(
        species_en, species_latin,
        location["name_en"], location["name_de"],
        icons,
        exif["camera"], exif["lens"], exif["exposure"], exif["fstop"], exif["iso"],
        extra_lines=extras,
        location_prefix=location["prefix"],
        country=location["country"],
    )

    return {
        "title": photo.get("title", ""),
        "tags": tags_str,
        "flickr_url": f"https://www.flickr.com/photos/{FLICKR_USERNAME}/{photo_id}/",
        "sizes": sizes,
        "camera": exif["camera"],
        "lens": exif["lens"],
        "exposure": exif["exposure"],
        "fstop": exif["fstop"],
        "iso": exif["iso"],
        "lat": lat,
        "lon": lon,
        "location_en": location["name_en"],
        "location_de": location["name_de"],
        "location_prefix": location["prefix"],
        "country": location["country"],
        "species_en": species_en,
        "species_latin": species_latin,
        "species_confidence": load_json(SPECIES_OVERRIDES_FILE).get(photo_id, {}).get("confidence"),
        "icons": icons,
        "caption": caption,
        "reviewed": False,
        "prepared_at": datetime.now(TIMEZONE).isoformat(),
    }


def prepare_content(limit=None):
    """Batch-generate draft content for unposted photos that aren't already
    queued, and save it to CONTENT_QUEUE_FILE for manual review/editing.
    Safe to run repeatedly -- never overwrites an existing queued entry."""
    if not FLICKR_API_KEY:
        raise RuntimeError("FLICKR_API_KEY not set")

    state = load_state()
    queue = load_json(CONTENT_QUEUE_FILE)
    photos = get_album_photo_ids()
    pending = [p for p in photos if p["id"] not in state["posted_ids"] and p["id"] not in queue]

    if limit:
        pending = pending[:limit]

    if not pending:
        log.info("Nothing to prepare -- every unposted photo already has queued content.")
        return

    log.info(f"Preparing content for {len(pending)} photo(s)...")
    for photo in pending:
        entry = build_content_entry(photo)
        queue[photo["id"]] = entry
        save_json(CONTENT_QUEUE_FILE, queue)  # save after each photo so a partial run isn't lost
        flag = "  [NEEDS REVIEW: species not identified]" if not entry["species_en"] else ""
        log.info(f"Queued {photo['id']} ({photo.get('title', '')}){flag}")

    log.info(
        f"Done. {len(pending)} photo(s) added to {CONTENT_QUEUE_FILE}. "
        f'Review/edit each entry, then set "reviewed": true before it can be published.'
    )


# ------------------------------------------------------------------
# PHASE 2: PUBLISH (reads a reviewed queue entry, does not generate content)
# ------------------------------------------------------------------

def process_and_post_next_photo():
    if not FLICKR_API_KEY:
        raise RuntimeError("FLICKR_API_KEY not set")
    if not IG_ACCESS_TOKEN:
        raise RuntimeError(f"IG_ACCESS_TOKEN not set (put it in {ENV_FILE})")

    state = load_state()
    queue = load_json(CONTENT_QUEUE_FILE)
    # Posting order = order of entries in content_queue.json (see --mix-order).
    # Unreviewed entries are skipped (they keep their place and go out once reviewed).
    unposted = [pid for pid in queue if pid not in state["posted_ids"]]
    if not unposted:
        log.info("Nothing left in the queue -- run --prepare for new photos.")
        return
    photo_id = next((pid for pid in unposted if queue[pid].get("reviewed")), None)
    skipped = unposted[: unposted.index(photo_id)] if photo_id else unposted
    if skipped:
        log.warning(f"Skipping {len(skipped)} unreviewed entr{'y' if len(skipped) == 1 else 'ies'} "
                    f"ahead in the queue: {', '.join(skipped[:5])}{' ...' if len(skipped) > 5 else ''}")
    if photo_id is None:
        raise RuntimeError(
            f"No reviewed entry left in {CONTENT_QUEUE_FILE}. Review drafts and set "
            f'"reviewed": true.'
        )
    entry = queue[photo_id]
    next_photo = {"id": photo_id, "title": entry.get("title", "")}

    log.info(f"Publishing photo {photo_id} ({next_photo.get('title', '')})")
    log.info(f"Caption:\n{entry['caption']}")

    # Flickr signs the URLs of private originals and the signature expires,
    # so the URL stored at --prepare time goes stale. Fetch a fresh one now.
    sizes = get_photo_sizes(photo_id)
    src_path = WORK_DIR / f"{photo_id}_original.jpg"
    download_image(sizes["url"], src_path)

    target_w, target_h = determine_target_size(sizes["width"], sizes["height"])
    processed_path = WORK_DIR / f"{photo_id}_processed.jpg"
    resize_and_crop(src_path, processed_path, target_w, target_h)
    log.info(f"Resized to {target_w}x{target_h} -> {processed_path}")

    public_url = host_image_and_get_url(processed_path)
    post_to_instagram(public_url, entry["caption"], entry.get("lat"), entry.get("lon"))

    state["posted_ids"].append(photo_id)
    state["last_posted_date"] = datetime.now(TIMEZONE).date().isoformat()
    save_state(state)
    log.info(f"Done. {len(state['posted_ids'])} photo(s) posted so far.")


# ------------------------------------------------------------------
# QUEUE ORDER & REVIEW PAGE
# ------------------------------------------------------------------

def mix_queue_order(keep_first=None):
    """Reorder unposted entries in content_queue.json so that similar photos
    (same species, same place, same trip) are spread out instead of posted
    in the same week. Posted entries stay on top; the next `keep_first`
    unposted entries keep their place -- by default the leading block of
    already-reviewed entries (the user's hand-arranged next days).

    Method: every place's photos are spaced evenly over the whole queue
    (a place with 20 photos lands roughly every 6 days), species are
    interleaved within a place, then a repair pass swaps entries to remove
    remaining repeats (same species within 7 days / same place within 3).
    Deterministic, so re-running gives the same order.
    """
    import hashlib
    from collections import defaultdict
    state = load_state()
    queue = load_json(CONTENT_QUEUE_FILE)
    posted = [k for k in queue if k in state["posted_ids"]]
    unposted = [k for k in queue if k not in state["posted_ids"]]
    if keep_first is None:
        # keep the leading block of reviewed entries exactly as the user arranged it
        keep_first = 0
        while keep_first < len(unposted) and queue[unposted[keep_first]].get("reviewed"):
            keep_first += 1
        keep_first = max(keep_first, 1)
    fixed, pool = unposted[:keep_first], unposted[keep_first:]
    log.info(f"Keeping the first {len(fixed)} entries in place; mixing the remaining {len(pool)}.")

    def keys(pid):
        e = queue[pid]
        return {
            "species": (e.get("species_en") or e.get("title", "")).lower(),
            "place": (e.get("location_en") or "?").lower(),
        }

    # 1) even spread per place, species round-robin inside each place
    by_place = defaultdict(list)
    for pid in sorted(pool, key=lambda p: queue[p].get("title", "")):
        by_place[keys(pid)["place"]].append(pid)
    targets = {}
    for place, items in by_place.items():
        by_sp = defaultdict(list)
        for pid in items:
            by_sp[keys(pid)["species"]].append(pid)
        lanes = sorted(by_sp.values(), key=len, reverse=True)
        interleaved = []
        while any(lanes):
            for lane in lanes:
                if lane:
                    interleaved.append(lane.pop(0))
        offset = int(hashlib.md5(place.encode()).hexdigest(), 16) % 1000 / 1000
        for j, pid in enumerate(interleaved):
            targets[pid] = (j + offset) / len(interleaved)
    order = fixed + sorted(pool, key=lambda p: (targets[p], p))

    # 2) repair pass: swap away remaining near-repeats
    # min gap per value: 7 days for species / 3 for places, but never more
    # than evenly possible (20 gorillas in 123 days -> every 6 days)
    counts = defaultdict(int)
    for pid in order:
        for kind, val in keys(pid).items():
            counts[(kind, val)] += 1
    base = {"species": 7, "place": 3}

    def conflicts(seq, i):
        k = keys(seq[i])
        n = 0
        for kind in base:
            lim = min(base[kind], max(1, len(seq) // counts[(kind, k[kind])]))
            for j in range(max(0, i - lim + 1), min(len(seq), i + lim)):
                if j != i and keys(seq[j])[kind] == k[kind]:
                    n += 1
        return n

    for _ in range(3):
        for i in range(len(fixed), len(order)):
            if not conflicts(order, i):
                continue
            best_j, best_gain = None, 0
            for j in range(len(fixed), len(order)):
                if j == i:
                    continue
                before = conflicts(order, i) + conflicts(order, j)
                order[i], order[j] = order[j], order[i]
                gain = before - (conflicts(order, i) + conflicts(order, j))
                order[i], order[j] = order[j], order[i]
                if gain > best_gain:
                    best_j, best_gain = j, gain
            if best_j is not None:
                order[i], order[best_j] = order[best_j], order[i]

    save_json(CONTENT_QUEUE_FILE, {pid: queue[pid] for pid in posted + order})

    # report how well it spread things out
    def min_gap(kind):
        seen, gaps = {}, []
        for i, pid in enumerate(order):
            v = keys(pid)[kind]
            if v in seen:
                gaps.append(i - seen[v])
            seen[v] = i
        return min(gaps) if gaps else None
    log.info(f"Mixed {len(order)} unposted entries. Smallest gap between repeats: "
             f"species {min_gap('species')} days, place {min_gap('place')} days.")


REVIEW_PAGE_FILE = Path("./review.html")


def write_review_page():
    """Write review.html: one card per unposted entry, in posting order
    (= content_queue.json order), numbered by posting day."""
    import html
    state = load_state()
    queue = load_json(CONTENT_QUEUE_FILE)
    overrides = load_json(SPECIES_OVERRIDES_FILE)
    try:
        r = flickr_call("flickr.photosets.getPhotos", photoset_id=FLICKR_ALBUM_ID,
                        user_id=get_user_nsid(), extras="url_m", per_page=500)
        thumbs = {p["id"]: p.get("url_m", "") for p in r["photoset"]["photo"]}
    except Exception as e:
        log.warning(f"Could not fetch thumbnails: {e}")
        thumbs = {}

    today = datetime.now(TIMEZONE).date()
    if state.get("last_posted_date") == today.isoformat():
        from datetime import timedelta
        start = today + timedelta(days=1)
    else:
        start = today
    unposted = [pid for pid in queue if pid not in state["posted_ids"]]

    cards, flagged = [], []
    from datetime import timedelta
    for i, pid in enumerate(unposted, 1):
        e = queue[pid]
        flags = []
        conf = e.get("species_confidence")
        if conf in ("low", "medium"):
            flags.append(f"{conf} confidence ID")
        if e.get("review_note"):
            flags.append(e["review_note"])
        if "(probable)" in (e.get("species_en") or ""):
            flags.append('remove "(probable)" from the name')
        if flags:
            flagged.append((i, pid, e))
        note = overrides.get(pid, {}).get("_note", "").replace("identified by Claude from image: ", "")
        badges = "".join(f'<span class="flag">{html.escape(x)}</span>' for x in flags) or '<span class="ok">looks fine</span>'
        status = '<span class="rev">✅ reviewed</span>' if e.get("reviewed") else '<span class="draft">draft</span>'
        day = (start + timedelta(days=i - 1)).strftime("%a %d %b %Y")
        cards.append(
            f'<article id="p{i}"><a href="{e["flickr_url"]}" target="_blank"><img loading="lazy" src="{thumbs.get(pid, "")}"></a>'
            f'<div><div class="meta"><b>#{i}</b> · planned {day} · taken {html.escape(e.get("title", "")[:10])} · '
            f'<a href="{e["flickr_url"]}" target="_blank">{pid}</a> · {status}</div>'
            f'{badges}<pre>{html.escape(e["caption"])}</pre><div class="note"><b>ID notes:</b> {html.escape(note)}</div></div></article>'
        )
    flag_links = " ".join(f'<a href="#p{i}">#{i} {html.escape(e.get("species_en") or "?")}</a>' for i, _, e in flagged)
    n_rev = sum(1 for pid in unposted if queue[pid].get("reviewed"))
    page = f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Flickr2Instagram Review</title><style>
:root{{--bg:#fafaf8;--card:#fff;--fg:#1d1d1b;--mute:#6b6b66;--flag:#fdecc8;--flagfg:#7a4b00;--ok:#e3f3e6;--okfg:#1e6b33;--line:#e6e4df;--link:#1f5fbf}}
@media (prefers-color-scheme:dark){{:root{{--bg:#161615;--card:#20201e;--fg:#ecebe6;--mute:#a3a29c;--flag:#4a3610;--flagfg:#ffd88a;--ok:#173521;--okfg:#9be0ad;--line:#33322f;--link:#8ab4ff}}}}
body{{background:var(--bg);color:var(--fg);font:15px/1.45 -apple-system,system-ui,sans-serif;margin:0;padding:24px 16px}}
main{{max-width:980px;margin:auto}} h1{{font-size:22px;margin:0 0 4px}} p.sub{{color:var(--mute);margin:0 0 12px}}
.flaglist{{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px 14px;margin-bottom:20px;font-size:13.5px;line-height:1.9}}
.flaglist a{{color:var(--link);margin-right:10px;white-space:nowrap}}
article{{display:grid;grid-template-columns:240px 1fr;gap:16px;background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px;margin-bottom:12px;scroll-margin-top:12px}}
article:target{{outline:2px solid var(--link)}}
img{{width:100%;border-radius:6px;display:block}} .meta{{color:var(--mute);font-size:13px;margin-bottom:6px}} .meta a{{color:inherit}} .meta b{{color:var(--fg)}}
.flag,.ok{{display:inline-block;font-size:12.5px;padding:2px 8px;border-radius:99px;margin:0 6px 6px 0}} .flag{{background:var(--flag);color:var(--flagfg)}} .ok{{background:var(--ok);color:var(--okfg)}}
.rev{{color:var(--okfg);font-weight:600}}
pre{{white-space:pre-wrap;font:14px/1.45 -apple-system,system-ui,sans-serif;margin:6px 0}} .note{{color:var(--mute);font-size:13px}}
@media (max-width:640px){{article{{grid-template-columns:1fr}}}}
</style></head><body><main><h1>Flickr → Instagram posting queue</h1>
<p class="sub">{len(unposted)} upcoming posts in posting order (same order as content_queue.json) · {n_rev} reviewed · {len(flagged)} flagged · regenerate with <code>--review</code></p>
<div class="flaglist"><b>Flagged:</b> {flag_links or "none"}</div>
{"".join(cards)}</main></body></html>"""
    REVIEW_PAGE_FILE.write_text(page)
    log.info(f"Wrote {REVIEW_PAGE_FILE} ({len(unposted)} entries, {len(flagged)} flagged)")


# ------------------------------------------------------------------
# SCHEDULING
# ------------------------------------------------------------------

def _notify_mac(title: str, message: str):
    """Best-effort macOS notification (no-op elsewhere)."""
    import subprocess
    msg = message.replace('"', "'")[:200]
    try:
        subprocess.run(["osascript", "-e", f'display notification "{msg}" with title "{title}"'],
                       timeout=10, check=False)
    except Exception:
        pass


def _wait_for_network(max_wait_s: int = 600):
    """After boot/wake the network may not be up yet -- wait for it."""
    deadline = time.time() + max_wait_s
    while True:
        try:
            requests.head("https://graph.instagram.com", timeout=10)
            return
        except Exception:
            if time.time() > deadline:
                raise RuntimeError("No network connection after waiting 10 minutes")
            time.sleep(15)


def run_daily():
    """Entry point for launchd: runs at 00:00 Europe/Berlin AND at login/boot.

    Posts the next reviewed photo unless one was already posted today
    (Berlin date), so a run after the Mac was off at midnight catches up
    exactly once. Also refreshes the Instagram token every 7 days.
    """
    today = datetime.now(TIMEZONE).date()
    state = load_state()
    if state.get("last_posted_date") == today.isoformat():
        log.info(f"Already posted today ({today}); nothing to do.")
        return
    try:
        _wait_for_network()

        last_refresh = state.get("ig_token_refreshed_at")
        if not last_refresh or (today - datetime.fromisoformat(last_refresh).date()).days >= 7:
            try:
                ig_refresh_token()
                state = load_state()
                state["ig_token_refreshed_at"] = today.isoformat()
                save_state(state)
            except Exception as e:
                log.warning(f"Instagram token refresh failed (will retry next run): {e}")
                _notify_mac("Flickr2Instagram", f"Token refresh failed: {e}")

        process_and_post_next_photo()
    except Exception as e:
        log.exception("Daily post failed")
        _notify_mac("Flickr2Instagram: post failed", str(e))
        raise


def run_scheduler():
    from apscheduler.schedulers.blocking import BlockingScheduler
    from apscheduler.triggers.cron import CronTrigger

    scheduler = BlockingScheduler(timezone=TIMEZONE)
    scheduler.add_job(
        process_and_post_next_photo,
        CronTrigger(hour=POST_HOUR, minute=POST_MINUTE, timezone=TIMEZONE),
    )
    log.info(f"Scheduler started. Will post daily at {POST_HOUR:02d}:{POST_MINUTE:02d} {TIMEZONE}.")
    scheduler.start()


# ------------------------------------------------------------------
# ENTRY POINT
# ------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Flickr -> Instagram daily publisher")
    parser.add_argument(
        "--flickr-auth", action="store_true",
        help="One-time interactive Flickr OAuth login, needed to read your own "
             "private geo tags (run this once before --prepare if your photos' "
             "location privacy isn't set to public)",
    )
    parser.add_argument("--verifier", help="With --flickr-auth: the code Flickr showed after authorizing")
    parser.add_argument(
        "--prepare", action="store_true",
        help="Batch-generate draft content (species/location/caption) for unposted, "
             "not-yet-queued photos into content_queue.json for review. Does not post anything.",
    )
    parser.add_argument(
        "--limit", type=int, default=None,
        help="With --prepare, only prepare content for the next N photos",
    )
    parser.add_argument(
        "--run-once", action="store_true",
        help="Publish the next unposted photo that has reviewed content queued, then exit",
    )
    parser.add_argument("--schedule", action="store_true", help="Run continuously, publishing daily at 00:00 CE(S)T")
    parser.add_argument("--mix-order", action="store_true",
                        help="Reorder unposted queue entries so similar photos (species/place/trip) "
                             "are spread out; keeps the next entry in place")
    parser.add_argument("--review", action="store_true",
                        help="Write review.html (all upcoming posts in posting order)")
    parser.add_argument("--daily", action="store_true",
                        help="For launchd: post the next reviewed photo unless already posted "
                             "today (Berlin time); refreshes the IG token weekly")
    parser.add_argument("--ig-check", action="store_true",
                        help="Verify the Instagram token: print account info and publishing quota")
    parser.add_argument("--ig-refresh", action="store_true",
                        help="Extend the Instagram token by 60 days and save it to .env")
    args = parser.parse_args()

    if args.mix_order:
        mix_queue_order()
    elif args.review:
        write_review_page()
    elif args.daily:
        run_daily()
    elif args.ig_check:
        ig_check()
    elif args.ig_refresh:
        ig_refresh_token()
    elif args.flickr_auth:
        flickr_oauth_login(args.verifier)
    elif args.prepare:
        prepare_content(limit=args.limit)
    elif args.run_once:
        process_and_post_next_photo()
    elif args.schedule:
        run_scheduler()
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
