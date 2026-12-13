# Flickr → Instagram Daily Publisher

Posts one wildlife photo per day from a Flickr album to Instagram at
00:00 (Europe/Berlin), with a caption built from species, location, camera
EXIF data and a short story line.

Content is **prepared and reviewed ahead of time**. Nothing goes to
Instagram that hasn't been marked `"reviewed": true` by a human.

Example caption:

```
Red Kite (Milvus milvus) in Vaihingen an der Enz  🦅🇩🇪🌳
Effortlessly gliding over the Enz valley, steering with that deeply forked tail. Fun fact: about 40% of all red kites worldwide breed in Germany
Nikon Z 7 | NIKKOR Z 24-200mm f/4-6.3 VR | 1/2000 | 6.3 | ISO1000 #redkite #rotmilan #birdsofprey #wildlife #Nikon
```

## How it works

```
Flickr album ──► --prepare ──► content_queue.json ──► review (by hand) ──► --daily / --run-once
  (API: EXIF,      species,        drafts in             edit captions,        resize → Cloudinary
   GPS, sizes)     place names,    posting order         "reviewed": true      → Instagram Graph API
                   icons, caption
```

1. **Prepare**: `--prepare` fetches EXIF (camera, lens, exposure, f-stop,
   ISO) and GPS for every unposted photo via the Flickr API, turns GPS into
   a place name, and writes a draft caption to `content_queue.json`.
   - Place names: the national park if the photo lies in one (OpenStreetMap
     Overpass), else the town or village (Nominatim). The German name is added
     in parentheses for places in Germany.
   - Species: from `species_overrides.json` (in this project, filled by
     identifying the species from each image and noting the confidence) or
     from Flickr tags matched against `SPECIES_DB`.
   - Story line and hashtags: from `caption_extras.json`.
2. **Mix**: `--mix-order` spreads similar photos out (same place at least 3
   days apart, same species about a week apart). Reviewed entries at the top
   keep their place.
3. **Review**: `--review` writes `review.html`, which lists all upcoming posts
   in posting order with thumbnails, planned dates and flags (uncertain
   species ID, missing GPS…). Edit `content_queue.json` and set
   `"reviewed": true`.
4. **Publish**: `--daily` posts the first reviewed, unposted entry in queue
   order. The image is resized/cropped to Instagram's portrait (1080×1350),
   landscape (1080×566) or square (1080×1080) format, uploaded to Cloudinary
   (Instagram needs a public URL), then published.

## Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env        # fill in keys, see comments in the file
chmod 600 .env
```

You need:

- **Flickr API key**: <https://www.flickr.com/services/apps/create/>. If
  your photos' location is not public, log the script in once (read-only):
  ```bash
  .venv/bin/python flickr_to_instagram.py --flickr-auth                    # prints a URL
  .venv/bin/python flickr_to_instagram.py --flickr-auth --verifier <CODE>   # code shown by Flickr after authorizing
  ```
- **Cloudinary** account (free tier is fine), API key with upload rights.
- **Instagram** Business or Creator account and a Meta app with *Instagram API
  with Instagram Login*. Generate a token under App Dashboard → Instagram →
  API setup with Instagram login. It is valid for 60 days, and `--daily`
  refreshes it weekly. Check it with `--ig-check`.

## Commands

| Command | What it does |
|---|---|
| `--prepare [--limit N]` | Draft content for unposted photos not yet in the queue |
| `--mix-order` | Re-spread unposted entries; keeps the leading reviewed block in place |
| `--review` | Write `review.html` (posting order, planned dates, flags) |
| `--run-once` | Publish the next reviewed entry now |
| `--daily` | Like `--run-once`, but only if nothing was posted today; refreshes the IG token weekly; macOS notification on failure |
| `--ig-check` / `--ig-refresh` | Verify / extend the Instagram token |
| `--flickr-auth [--verifier CODE]` | One-time Flickr read-only login |

Run them with `.venv/bin/python flickr_to_instagram.py <command>`.

## Daily schedule (macOS)

```bash
sed "s#__PROJECT_DIR__#$PWD#g" launchd/flickr2instagram.daily.plist.template \
  > ~/Library/LaunchAgents/local.flickr2instagram.daily.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.flickr2instagram.daily.plist
```

The job runs at 00:00 and at login. If the Mac was asleep it runs on wake;
if it was off, it runs at the next login. Output goes to `post.log`.

## Files

| File | Purpose |
|---|---|
| `flickr_to_instagram.py` | The script |
| `content_queue.json` | Drafts and reviewed captions; **key order = posting order** |
| `posted_state.json` | IDs already posted, last post date, token refresh date |
| `species_overrides.json` | Species per photo (name, Latin, emoji, confidence, notes) |
| `caption_extras.json` | Story line (`closing`) and `hashtags` per photo |
| `location_overrides.json` | Manual place for photos without GPS |
| `geo_cache.json` | Cached place-name lookups (~1 km grid) |
| `Instagram Prompt.md` | Original requirements and worked examples |
| `.env` | Keys and tokens (**git-ignored**) |

## Limitations

- Instagram location tags (places) aren't available through *Instagram
  Login*, so the location only appears in the caption text.
- The public Overpass servers are sometimes overloaded. If the national-park
  lookup fails, the draft falls back to the town name with a warning, and the
  failure isn't cached, so the next run retries.
- Cropping is centred and not content-aware. Check small subjects in large
  frames.
