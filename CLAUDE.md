# Flickr → Instagram Daily Publisher

See `README.md` for the workflow, setup and commands. Original requirements
are in `Instagram Prompt.md`. This file covers working notes for Claude.

## Status (2026-12-13)
- The whole pipeline works and is live: Flickr API (authenticated via
  OAuth, so private GPS is visible) → resize → Cloudinary → Instagram API
  with Instagram Login (`graph.instagram.com`, `IGAA…` token).
- The launchd agent (`~/Library/LaunchAgents/local.flickr2instagram.daily.plist`,
  built from `launchd/…template`) runs `--daily` at 00:00 and at login.
- All album photos are drafted. The user reviews in blocks and arranges the
  next days by hand at the top of `content_queue.json`.

## Rules / user preferences
- **Never publish unreviewed content.** `--run-once`/`--daily` only post
  `"reviewed": true` entries. Ask before any manual `--run-once`, since it
  posts publicly.
- **Posting order = key order of `content_queue.json`.** After the user
  edits or reviews, run `--mix-order` (it keeps the leading reviewed block
  exactly as arranged) and then `--review`. Never change the content of
  entries the user has reviewed or edited; reordering is fine.
- Caption format: line 1 `Species (Latin) in/at <place> [("German name")
  only if in Germany]  <icons>`, line 2 the story, line 3
  `camera | lens | exposure | f | ISO… #hashtags`. No markdown
  bold/italics (Instagram shows it literally). Species names are capitalised
  word by word ("Brown Bear").
- **Species ID:** Claude identifies species by viewing each image (Flickr
  "Large" size, checked against GPS and date for range) and records name,
  Latin name, emoji, confidence and notes in `species_overrides.json`,
  plus the story and hashtags in `caption_extras.json`, *before*
  `--prepare`. Be honest about confidence. Story lines: 1–2 light sentences
  about what is visible. Don't invent personal details.
- Photos without GPS: ask the user, and put the answer in
  `location_overrides.json`.

## Repo / secrets
- Public GitHub repo. Content, captions and GPS data are intentionally
  public. **Only secrets stay out:** `.env` (all keys/tokens, Flickr
  username/album, IG user ID) and `flickr_oauth_token.json`, both
  git-ignored. Don't put account IDs or keys into tracked files.
- The Instagram token lasts 60 days and is refreshed weekly by `--daily`.
  An expired token can't be refreshed: the user must generate a new one in
  the Meta App Dashboard (pop-ups must be allowed for the "Token
  generieren" button).

## Gotchas
- The public Overpass servers are flaky. Failed national-park lookups aren't
  cached (`geo_cache.json`), so retry later.
- `.venv` must be rebuilt after a Homebrew Python upgrade (broken
  interpreter link → `No module named requests`).
