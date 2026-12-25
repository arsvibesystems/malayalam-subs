import json
from datetime import datetime, timedelta, timezone

def fix_interleaving():
    try:
        with open('../data/subtitles.json', 'r', encoding='utf-8') as f:
            db = json.load(f)
    except Exception as e:
        print(f"Error loading db: {e}")
        return

    # Group by source
    sources = {}
    for item in db:
        site = item.get("source_site", "unknown")
        if site not in sources:
            sources[site] = []
        sources[site].append(item)

    # Sort each source internally by its TRUE mathematical chronological order
    # For MSone, items with release_number are sorted by release_number; newer addon-only items (without release_number)
    # stay ordered by created_at ahead of release_number items.
    for site, items in sources.items():
        if site == "msone":
            items.sort(
                key=lambda x: (
                    1 if (x.get("release_number") is None and x.get("created_at", "") > "2026-09-20") else 0,
                    x.get("release_number") or 0,
                    x.get("created_at", ""),
                ),
                reverse=True,
            )
        else:
            items.sort(key=lambda x: x.get("created_at", ""), reverse=True)

    # Calculate _chrono_pct for each item to interleave them perfectly!
    all_items = []
    for site, items in sources.items():
        if not items: continue
        limit = 100.0
        for i, item in enumerate(items):
            # 0.0 is newest, 100.0 is oldest
            pct = (i / max(1, len(items) - 1)) * limit
            item["_chrono_pct"] = pct
            all_items.append(item)

    # Synthesize timestamps based purely on _chrono_pct
    # We will spread all subtitles over a 10-year (3650 days) window starting from today.
    # pct=0.0 -> today
    # pct=100.0 -> 10 years ago
    
    now = datetime.now(timezone.utc)
    max_days = 3650

    # Deterministic tie-breaker so latest releases appear in preferred source order
    # (msone -> teamgoat -> moviemirror -> ddmlsub -> malayalamsub), then chronologically.
    source_priority = {
        "msone": 0,
        "teamgoat": 1,
        "moviemirror": 2,
        "ddmlsub": 3,
        "malayalamsub": 4,
    }
    
    updates = 0
    for item in all_items:
        pct = item["_chrono_pct"]
        days_to_subtract = (pct / 100.0) * max_days
        prio_offset = source_priority.get(item.get("source_site", ""), 5)
        
        synthetic_dt = now - timedelta(days=days_to_subtract, seconds=prio_offset)
        
        synthetic_str = synthetic_dt.isoformat()
        
        # Overwrite both created_at and updated_at so the app sorts it perfectly regardless of app version!
        item["created_at"] = synthetic_str
        item["updated_at"] = synthetic_str
        del item["_chrono_pct"]
        updates += 1

    # Sort the final database by updated_at descending
    all_items.sort(key=lambda x: x.get("updated_at", ""), reverse=True)

    if updates > 0:
        with open('../data/subtitles.json', 'w', encoding='utf-8') as f:
            json.dump(all_items, f, ensure_ascii=False, indent=2)
        print(f"Successfully synthesized beautifully interleaved timestamps for all {updates} items across {len(sources)} sources!")

if __name__ == '__main__':
    fix_interleaving()
