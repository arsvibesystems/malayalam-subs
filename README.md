# 🎬 മലയാളം Subs — Malayalam Subtitles Aggregator

An Android app and automated backend pipeline that aggregates Malayalam subtitles from 4 community-driven subtitle sources into one searchable, filterable, dark-themed interface — enriched with Stremio addon metadata, HD posters/backdrops, IMDb ratings, and direct `.srt` downloads.

## 📱 Features

- **Unified Browse (5,500+ Releases)**: Subtitles from 4 major sources in one place:
  - **[MSone](https://malayalamsubtitles.org/)** — 3,720+ releases (movies & series)
  - **[Movie Mirror](https://moviemirrorsubtitles.com/)** — 870+ releases
  - **[Team GOAT](https://malayalamsubtitles.in/)** — 530+ releases
  - **[DDMLSub](https://t.me/ddmlsub)** — 380+ Telegram archive releases
- **Stremio Addon Integration**:
  - Direct `.srt` subtitle downloads via the official MSone (`addon.malayalamsubtitles.org`) and Team GOAT / Movie Mirror (`malayalam-subs.onrender.com`) Stremio addons
  - Automatic metadata enrichment (HD posters, backdrops, IMDb IDs, ratings, genres, and K-Drama/festival tags)
  - Runtime fallback metadata fetching via Cinemeta & site pages
- **Smart Search & Filters**: Search by title, translator, language, or genre; filter by language, genre, IMDb rating, translator, source site, and movie/series
- **Chronological Interleaving**: Releases across all 4 sources are interleaved by true release order
- **Auto-Sync**: GitHub Actions scrapes, enriches, upgrades posters, and re-interleaves data every 6 hours
- **Premium Dark UI**: Netflix-style grid with IMDb badges, source badges, hero animations, and external player/browser support

## 🏗️ Architecture

```text
├── backend/                        # Python scrapers & enrichment pipeline
│   ├── scrapers/
│   │   ├── base.py                 # Base scraper (curl_cffi, rate limiting, proxy support)
│   │   ├── msone.py                # malayalamsubtitles.org scraper (RSS + web + Telegram)
│   │   ├── teamgoat.py             # malayalamsubtitles.in scraper
│   │   ├── moviemirror.py          # moviemirrorsubtitles.com scraper
│   │   └── ddmlsub.py              # t.me/ddmlsub Telegram scraper
│   ├── run_scraper.py              # Main scraper runner & JSON/stats builder
│   ├── enrich_from_addons.py       # Stremio addon enrichment & MSone detail resolution
│   ├── fix_latest_posters.py       # Upgrades blurry Telegram posters to HQ posters
│   ├── fix_interleaving.py         # Chronological cross-site timestamp interleaving
│   └── requirements.txt
├── cloudflare-worker/              # Optional Cloudflare Worker proxy for MSone
│   ├── worker.js
│   ├── wrangler.toml
│   └── README.md
├── app/                            # Flutter Android app
│   └── lib/
│       ├── main.dart
│       ├── models/                 # Subtitle & stats models
│       ├── providers/              # SubtitleProvider state management
│       ├── screens/                # Home, Category, Detail, Search screens
│       ├── services/
│       │   ├── api_service.dart        # GitHub raw JSON & stats fetcher
│       │   ├── addon_service.dart      # Stremio addon direct SRT & metadata service
│       │   ├── cinemata_service.dart   # Cinemeta IMDb metadata fallback
│       │   └── metadata_fetcher.dart   # Runtime page metadata fetcher
│       ├── theme/                  # Dark UI design system
│       └── widgets/                # PosterImage, SubtitleCard, etc.
├── data/                           # Scraped & enriched JSON data (auto-updated)
│   ├── subtitles.json
│   └── stats.json
└── .github/workflows/
    └── scrape.yml                  # 6-hour automated scrape + enrich + interleave job
```

## 🚀 Getting Started

### 1. Backend (Scraper & Enrichment)

```bash
cd backend
pip install -r requirements.txt

# Scrape latest pages
python run_scraper.py --pages 1

# Full scrape (all pages)
python run_scraper.py --full

# Scrape a specific site
python run_scraper.py --sites msone

# Enrich metadata & posters from Stremio addons
python enrich_from_addons.py --pages 3          # Incremental (fast)
python enrich_from_addons.py --full             # Full catalog scan
python enrich_from_addons.py --resolve-msone    # Resolve incomplete MSone entries

# Re-interleave chronological ordering across all sources
python fix_interleaving.py
```

### 2. GitHub Actions Auto-Sync

The workflow in `.github/workflows/scrape.yml` runs automatically every 6 hours (and supports manual `workflow_dispatch`):
1. Runs `run_scraper.py`
2. Runs `fix_latest_posters.py`
3. Runs `enrich_from_addons.py --pages 3`
4. Runs `fix_interleaving.py`
5. Commits and pushes updated `data/subtitles.json` and `data/stats.json`

#### Optional: MSone Cloudflare Worker Proxy
If GitHub Actions runner IPs are challenged by Cloudflare on `malayalamsubtitles.org`, deploy `cloudflare-worker/` and add these repository secrets:
- `MSONE_PROXY_URL` — Deployed Worker URL
- `MSONE_PROXY_AUTH_TOKEN` — Optional `X-Auth-Token` secret

### 3. Build the Flutter App

```bash
cd app
flutter pub get
flutter run            # Run on connected device/emulator
flutter build apk      # Build release APK
```

## ⚙️ Configuration

### Data URL
Update `app/lib/services/api_service.dart` if forking to your own repository:
```dart
static const String _baseUrl = 'https://raw.githubusercontent.com/YOUR_USERNAME/YOUR_REPO/main/data';
```

### Scraper Rate Limiting
Scrapers wait `3–5` seconds (with random jitter) between requests. Configurable in `backend/scrapers/base.py`.

## 📋 Disclaimer

This app is for **personal use only**. Subtitle data and translations belong to the respective community teams (**MSone**, **Team GOAT**, **Movie Mirror**, **DDMLSub**). Obtain permission/NOC from the respective websites before any public distribution.
