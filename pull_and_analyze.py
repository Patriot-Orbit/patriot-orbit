#!/usr/bin/env python3
"""
Patriot Orbit — Full Automated Space Domain Awareness Updater
Pulls public GP/TLE data for adversary constellations (PRC, CIS, NKOR, IRAN),
detects significant orbital changes, generates detailed AUTO_NOTES.txt,
and maintains MASTER_ALL_SPACE_OBJECTS.csv + previous_snapshot.csv.

Primary source: Space-Track.org (with credentials)
Fallback: CelesTrak public GP endpoints

Designed to run on a schedule via GitHub Actions.
COMPLIANT: One GP query per hour, then local filtering.
"""

import os
import sys
import time
import json
import requests
import pandas as pd
from datetime import datetime
from spacetrack import SpaceTrackClient

# =============================================================================
# CONFIGURATION
# =============================================================================
IDENTITY = os.getenv('SPACETRACK_USER', 'bradenrbailey02@gmail.com')
PASSWORD = os.getenv('SPACETRACK_PASS', 'Uscuscusc9777!!!')

CELESTRAK_HEADERS = {
    'User-Agent': 'PatriotOrbit/1.0 (public TLE/GP fallback; +https://patriotorbit.com)'
}

# Constellation keywords to keep after the single pull
TARGET_KEYWORDS = [
    'YAOGAN', 'BEIDOU', 'GAOFEN', 'QIANFAN',
    'FENGYUN', 'HAIYANG', 'JILIN', 'TIANHUI',
    'LUOJIA', 'SHIJIAN', 'TIANLIAN', 'YUNHAI', 'ZHANGHENG',
    'XINGYUN', 'TIANQI', 'APSTAR',
    'GLONASS', 'COSMOS', 'KANOPUS', 'RESURS',
    'LOTOS', 'TUNDRA', 'MERIDIAN', 'PERSONA', 'BARS',
    'KWANGMYONGSONG', 'MALLIGYONG',
    'NOOR', 'KHAYYAM', 'SAFIR'
]

WATCHLIST_NORADS = []

COUNTRY_MAP = {
    'YAOGAN': 'PRC', 'BEIDOU': 'PRC', 'GAOFEN': 'PRC', 'QIANFAN': 'PRC',
    'FENGYUN': 'PRC', 'HAIYANG': 'PRC', 'JILIN': 'PRC', 'TIANHUI': 'PRC',
    'LUOJIA': 'PRC', 'SHIJIAN': 'PRC', 'TIANLIAN': 'PRC', 'YUNHAI': 'PRC',
    'ZHANGHENG': 'PRC', 'XINGYUN': 'PRC', 'TIANQI': 'PRC', 'APSTAR': 'PRC',
    'GLONASS': 'CIS', 'COSMOS': 'CIS', 'KANOPUS': 'CIS', 'RESURS': 'CIS',
    'LOTOS': 'CIS', 'TUNDRA': 'CIS', 'MERIDIAN': 'CIS', 'PERSONA': 'CIS', 'BARS': 'CIS',
    'KWANGMYONGSONG': 'NKOR', 'MALLIGYONG': 'NKOR',
    'NOOR': 'IRAN', 'KHAYYAM': 'IRAN', 'SAFIR': 'IRAN'
}

ALLOWED_COUNTRIES = {'PRC', 'CIS', 'NKOR', 'IRAN'}

PREV_SNAPSHOT = 'previous_snapshot.csv'
MASTER_CSV = 'MASTER_ALL_SPACE_OBJECTS.csv'
NOTES_FILE = 'AUTO_NOTES.txt'
WATCHLIST_JSON = 'watchlist_tles.json'
HTML_SNIPPET = 'major_movements_snippet.html'
DEEP_SPACE_JSON = 'deep_space.json'

INCLINATION_THRESHOLD = 0.05
MEAN_MOTION_THRESHOLD = 0.001

# =============================================================================
# UTILITIES
# =============================================================================
def rate_limit_sleep(seconds=3.0):
    time.sleep(seconds)

def safe_numeric(df: pd.DataFrame, columns: list) -> pd.DataFrame:
    for col in columns:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors='coerce')
    return df

def log(msg: str):
    ts = datetime.utcnow().strftime('%H:%M:%S')
    print(f"[{ts}] {msg}")

def describe_change(name, norad, param, old, new, unit=""):
    delta = new - old
    direction = "increased" if delta > 0 else "decreased"
    abs_delta = abs(delta)
    return (
        f"- {name} (NORAD {norad}): {param} {direction} by {abs_delta:.4f}{unit} "
        f"({old:.4f}{unit} → {new:.4f}{unit})"
    )

def parse_tle_text(tle_text: str) -> list:
    """Turn a block of TLE text into a list of dicts with TLE_LINE1/2."""
    lines = [ln.strip() for ln in tle_text.splitlines() if ln.strip()]
    records = []
    i = 0
    while i + 2 < len(lines):
        name = lines[i]
        l1 = lines[i+1]
        l2 = lines[i+2]
        if l1.startswith('1 ') and l2.startswith('2 '):
            norad = l1[2:7].strip()
            records.append({
                'OBJECT_NAME': name,
                'NORAD_CAT_ID': norad,
                'TLE_LINE1': l1,
                'TLE_LINE2': l2,
            })
            i += 3
        else:
            i += 1
    return records

def assign_constellation(name: str) -> str:
    name_upper = str(name).upper()
    for kw in TARGET_KEYWORDS:
        if kw in name_upper:
            return kw
    return 'OTHER'

def load_existing_master() -> pd.DataFrame | None:
    """Load the current master CSV so we can merge new updates into it."""
    if not os.path.exists(MASTER_CSV):
        return None
    try:
        df = pd.read_csv(MASTER_CSV)
        if 'NORAD_CAT_ID' in df.columns:
            df['NORAD_CAT_ID'] = df['NORAD_CAT_ID'].astype(str)
        df = safe_numeric(df, ['INCLINATION', 'MEAN_MOTION', 'SEMIMAJOR_AXIS'])
        log(f"Loaded existing master CSV: {len(df)} objects")
        return df
    except Exception as e:
        log(f"Failed to load existing master CSV: {e}")
        return None

# =============================================================================
# DATA FETCHERS
# =============================================================================
def fetch_celestrak_tle(name: str) -> list:
    """Fetch full TLE block from CelesTrak for a constellation."""
    clean = name.replace('~~', '')
    url = 'https://celestrak.org/NORAD/elements/gp.php'
    params = {'NAME': clean, 'FORMAT': 'tle'}
    try:
        r = requests.get(url, params=params, headers=CELESTRAK_HEADERS, timeout=90)
        r.raise_for_status()
        return parse_tle_text(r.text)
    except Exception as e:
        log(f"CelesTrak TLE failed for {clean}: {e}")
        return []

def fetch_celestrak_json(name: str) -> list:
    clean = name.replace('~~', '')
    url = 'https://celestrak.org/NORAD/elements/gp.php'
    params = {'NAME': clean, 'FORMAT': 'json'}
    try:
        r = requests.get(url, params=params, headers=CELESTRAK_HEADERS, timeout=60)
        r.raise_for_status()
        data = r.json()
        return data if isinstance(data, list) else []
    except Exception as e:
        log(f"CelesTrak JSON failed for {clean}: {e}")
        return []

def fetch_celestrak_tle_by_norad(norad: str) -> tuple:
    url = 'https://celestrak.org/NORAD/elements/gp.php'
    try:
        r = requests.get(url, params={'CATNR': norad, 'FORMAT': 'tle'},
                         headers=CELESTRAK_HEADERS, timeout=30)
        r.raise_for_status()
        lines = [ln.strip() for ln in r.text.splitlines() if ln.strip()]
        if len(lines) >= 3 and lines[1].startswith('1 ') and lines[2].startswith('2 '):
            return lines[0], lines[1], lines[2]
    except Exception as e:
        log(f"CelesTrak TLE failed for NORAD {norad}: {e}")
    return None, None, None

# =============================================================================
# LOAD PREVIOUS SNAPSHOT
# =============================================================================
def load_previous_snapshot() -> pd.DataFrame | None:
    if not os.path.exists(PREV_SNAPSHOT):
        log("No previous snapshot found.")
        return None
    try:
        df = pd.read_csv(PREV_SNAPSHOT)
        if 'NORAD_CAT_ID' in df.columns:
            df['NORAD_CAT_ID'] = df['NORAD_CAT_ID'].astype(str)
        df = safe_numeric(df, ['INCLINATION', 'MEAN_MOTION', 'SEMIMAJOR_AXIS'])
        log(f"Loaded previous snapshot: {len(df)} objects")
        return df
    except Exception as e:
        log(f"Failed to load previous snapshot: {e}")
        return None

previous = load_previous_snapshot()

# =============================================================================
# MAIN DATA PULL — ONE QUERY ONLY
# =============================================================================
all_dfs = []
watchlist_data = []
pull_stats = []

log("Starting hourly-compliant pull (single GP query)...")

st = None
master_df = None
source = None
start = time.time()

try:
    st = SpaceTrackClient(IDENTITY, PASSWORD)
    # Single compliant query: objects with epochs in the last 1 day
    data = st.gp(
        decay_date='null-val',
        epoch='%3Enow-1',
        format='json'
    )
    sats = json.loads(data)
    if sats:
        master_df = pd.DataFrame(sats)
        source = 'Space-Track'
        log(f"Space-Track single query returned {len(master_df)} objects")
except Exception as e:
    log(f"Space-Track unavailable ({e}). Falling back to CelesTrak for this run.")
    st = None

# Fallback: only use CelesTrak to fill gaps if Space-Track returned little or nothing
if master_df is None or len(master_df) < 300:
    log("Space-Track returned few/no objects — using CelesTrak to fill gaps")
    fallback_dfs = []
    for kw in TARGET_KEYWORDS:
        tle_records = fetch_celestrak_tle(kw)
        if tle_records:
            df = pd.DataFrame(tle_records)
            df['CONSTELLATION'] = kw
            fallback_dfs.append(df)
        rate_limit_sleep(1.5)
    if fallback_dfs:
        celestrak_df = pd.concat(fallback_dfs, ignore_index=True)
        if master_df is not None and not master_df.empty:
            # Only add objects not already present from Space-Track
            existing_ids = set(master_df['NORAD_CAT_ID'].astype(str))
            celestrak_df = celestrak_df[~celestrak_df['NORAD_CAT_ID'].astype(str).isin(existing_ids)]
            master_df = pd.concat([master_df, celestrak_df], ignore_index=True)
            source = 'Space-Track + CelesTrak'
        else:
            master_df = celestrak_df
            source = 'CelesTrak-TLE'
        log(f"After CelesTrak gap fill: {len(master_df)} objects")

if master_df is not None and not master_df.empty:
    # Assign constellation based on object name
    if 'OBJECT_NAME' in master_df.columns:
        master_df['CONSTELLATION'] = master_df['OBJECT_NAME'].apply(assign_constellation)
    else:
        master_df['CONSTELLATION'] = 'OTHER'

    # Keep only target constellations
    master_df = master_df[master_df['CONSTELLATION'].isin(TARGET_KEYWORDS)].copy()

    if not master_df.empty:
        master_df['COUNTRY_CODE'] = master_df['CONSTELLATION'].map(COUNTRY_MAP).fillna('UNK')
        master_df = master_df[master_df['COUNTRY_CODE'].isin(ALLOWED_COUNTRIES)]

        if 'NORAD_CAT_ID' in master_df.columns:
            master_df['NORAD_CAT_ID'] = master_df['NORAD_CAT_ID'].astype(str)
        if 'TLE_LINE1' not in master_df.columns:
            master_df['TLE_LINE1'] = ''
        if 'TLE_LINE2' not in master_df.columns:
            master_df['TLE_LINE2'] = ''

        elapsed = time.time() - start
        log(f"Filtered to {len(master_df)} target objects via {source} ({elapsed:.1f}s)")
        all_dfs.append(master_df)
        pull_stats.append(('ALL_TARGETS', len(master_df), source, elapsed))
    else:
        log("No target objects found after filtering")
else:
    log("No data retrieved from either source")

# =============================================================================
# WATCHLIST
# =============================================================================
if WATCHLIST_NORADS:
    log("Processing watchlist...")
    for norad in WATCHLIST_NORADS:
        entry = {
            'norad': norad,
            'name': '',
            'tle_line1': '',
            'tle_line2': '',
            'epoch': '',
            'inclination': ''
        }
        success = False
        if st is not None:
            try:
                data = st.gp(norad_cat_id=norad, format='json',
                              epoch='%3Enow-10', decay_date='null-val')
                sats = json.loads(data)
                if sats:
                    s = sats[0]
                    entry.update({
                        'name': s.get('OBJECT_NAME', ''),
                        'tle_line1': s.get('TLE_LINE1', ''),
                        'tle_line2': s.get('TLE_LINE2', ''),
                        'epoch': s.get('EPOCH', ''),
                        'inclination': str(s.get('INCLINATION', '')),
                    })
                    success = True
            except Exception as e:
                log(f"Watchlist Space-Track failed for {norad}: {e}")

        if not success:
            name, l1, l2 = fetch_celestrak_tle_by_norad(norad)
            if l1:
                entry.update({'name': name or '', 'tle_line1': l1, 'tle_line2': l2 or ''})
                success = True

        if success:
            watchlist_data.append(entry)
        rate_limit_sleep(1)

    log(f"Watchlist complete: {len(watchlist_data)} objects")

with open(WATCHLIST_JSON, 'w') as f:
    json.dump(watchlist_data, f, indent=2)

# =============================================================================
# CHANGE DETECTION + NOTES GENERATION
# =============================================================================
notes = []
now_str = datetime.utcnow().strftime('%Y-%m-%d %H:%M UTC')
notes.append(f"Patriot Orbit Update — {now_str}")
notes.append("")

changes = []
html_changes = []

if all_dfs:
    new_data = pd.concat(all_dfs, ignore_index=True)
    new_data = new_data[new_data['COUNTRY_CODE'].isin(ALLOWED_COUNTRIES)].copy()
    new_data = safe_numeric(new_data, ['INCLINATION', 'MEAN_MOTION', 'SEMIMAJOR_AXIS'])

    # --- MERGE WITH EXISTING MASTER (prevents overwrite of full dataset) ---
    existing = load_existing_master()
    if existing is not None and not existing.empty:
        # Drop objects that are being updated by this run, then append the new ones
        updated_ids = set(new_data['NORAD_CAT_ID'].astype(str))
        kept = existing[~existing['NORAD_CAT_ID'].astype(str).isin(updated_ids)]
        master = pd.concat([kept, new_data], ignore_index=True)
        log(f"Merged: kept {len(kept)} previous objects + {len(new_data)} new/updated = {len(master)} total")
    else:
        master = new_data.copy()
        log(f"No existing master found — using new pull only ({len(master)} objects)")

    # Ensure required columns
    if 'EPOCH' in master.columns:
        master['EPOCH_DT'] = pd.to_datetime(master['EPOCH'], errors='coerce', utc=True)
        cutoff = pd.Timestamp.utcnow() - pd.Timedelta(hours=12)
        master['FRESH_EPOCH'] = master['EPOCH_DT'] >= cutoff
        master = master.drop(columns=['EPOCH_DT'])
    else:
        master['FRESH_EPOCH'] = False

    if 'TLE_LINE1' not in master.columns:
        master['TLE_LINE1'] = ''
    if 'TLE_LINE2' not in master.columns:
        master['TLE_LINE2'] = ''

    log(f"Master dataframe assembled: {len(master)} objects")

    if previous is not None and not previous.empty and 'NORAD_CAT_ID' in previous.columns:
        prev_cols = ['NORAD_CAT_ID']
        for col in ['INCLINATION', 'MEAN_MOTION', 'SEMIMAJOR_AXIS']:
            if col in previous.columns:
                prev_cols.append(col)

        try:
            merged = master.merge(
                previous[prev_cols],
                on='NORAD_CAT_ID',
                how='left',
                suffixes=('', '_prev')
            )

            if 'INCLINATION_prev' in merged.columns:
                mask = (merged['INCLINATION'] - merged['INCLINATION_prev']).abs() > INCLINATION_THRESHOLD
                for _, row in merged[mask].iterrows():
                    if pd.notna(row['INCLINATION']) and pd.notna(row['INCLINATION_prev']):
                        desc = describe_change(
                            row.get('OBJECT_NAME', 'UNK'),
                            row['NORAD_CAT_ID'],
                            "Inclination",
                            row['INCLINATION_prev'],
                            row['INCLINATION'],
                            "°"
                        )
                        changes.append(desc)
                        html_changes.append(desc[2:])

            if 'MEAN_MOTION_prev' in merged.columns:
                mask = (merged['MEAN_MOTION'] - merged['MEAN_MOTION_prev']).abs() > MEAN_MOTION_THRESHOLD
                for _, row in merged[mask].iterrows():
                    if pd.notna(row['MEAN_MOTION']) and pd.notna(row['MEAN_MOTION_prev']):
                        desc = describe_change(
                            row.get('OBJECT_NAME', 'UNK'),
                            row['NORAD_CAT_ID'],
                            "Mean motion",
                            row['MEAN_MOTION_prev'],
                            row['MEAN_MOTION']
                        )
                        changes.append(desc)
                        html_changes.append(desc[2:])

            log(f"Change detection complete: {len(changes)} significant shifts found")
        except Exception as e:
            log(f"Change detection error (continuing): {e}")

    master.to_csv(PREV_SNAPSHOT, index=False)
    master.to_csv(MASTER_CSV, index=False)
    log(f"Saved {MASTER_CSV} and {PREV_SNAPSHOT}")

    if changes:
        notes.append("Significant Orbital Changes Detected:")
        notes.extend(changes[:25])
        if len(changes) > 25:
            notes.append(f"- ...and {len(changes) - 25} more changes")
        notes.append("")
    else:
        notes.append("No significant orbital changes detected this run.")
        notes.append("")

    china = master[master['COUNTRY_CODE'] == 'PRC']
    notes.append(f"Chinese Activity: {len(china)} objects tracked.")
    if not china.empty:
        yaogan = china[china['CONSTELLATION'] == 'YAOGAN']
        notes.append(f"- Yaogan: {len(yaogan)} objects (includes known debris and triplets).")
        for const in sorted(china['CONSTELLATION'].unique()):
            count = len(china[china['CONSTELLATION'] == const])
            if const != 'YAOGAN':
                notes.append(f"- {const}: {count} objects")
        notes.append("")

    russia = master[master['COUNTRY_CODE'] == 'CIS']
    notes.append(f"Russian Activity: {len(russia)} objects tracked.")
    if not russia.empty:
        notes.append("- Includes GLONASS navigation and COSMOS reconnaissance satellites.")
        for const in sorted(russia['CONSTELLATION'].unique()):
            count = len(russia[russia['CONSTELLATION'] == const])
            notes.append(f"- {const}: {count} objects")
        notes.append("")

    nk = master[master['COUNTRY_CODE'] == 'NKOR']
    notes.append(f"North Korean Activity: {len(nk)} objects tracked.")
    if not nk.empty:
        notes.append("- Malligyong-1 remains the primary active object.")
        notes.append("")

    iran = master[master['COUNTRY_CODE'] == 'IRAN']
    notes.append(f"Iranian Activity: {len(iran)} objects tracked.")
    if not iran.empty:
        notes.append("- Includes Noor military satellites and related objects.")
        notes.append("")

    notes.append(f"Total objects in master file: {len(master)}")
    notes.append("")
    notes.append("Pull statistics:")
    for name, count, source, elapsed in pull_stats:
        notes.append(f"  {name:<16} {count:>5} objects  ({source}, {elapsed:.1f}s)")

else:
    notes.append("No data pulled this run (both Space-Track and CelesTrak failed).")
    log("WARNING: No data retrieved from either source.")

with open(NOTES_FILE, 'w') as f:
    f.write('\n'.join(notes))
log(f"Wrote {NOTES_FILE}")

if html_changes:
    html_lines = ['<ul class="movements">']
    for c in html_changes[:15]:
        html_lines.append(f"  <li>{c}</li>")
    if len(html_changes) > 15:
        html_lines.append(f"  <li>...and {len(html_changes) - 15} more</li>")
    html_lines.append('</ul>')
    with open(HTML_SNIPPET, 'w') as f:
        f.write('\n'.join(html_lines))
    log(f"Wrote optional {HTML_SNIPPET}")

# =============================================================================
# DEEP SPACE (LUNAR & MARS) — curated status
# =============================================================================
# Note: Public TLEs do not cover these objects the same way as Earth satellites.
# This file provides status for the website. Live positions require separate
# ephemeris sources (e.g. JPL Horizons) and are not available via the same pipeline.
deep_space = {
    "updated": datetime.utcnow().strftime('%Y-%m-%d %H:%M UTC'),
    "note": "Public TLEs do not cover lunar/Mars spacecraft. Status is curated from open sources.",
    "lunar": [
        {
            "name": "Chang’e-4 Lander",
            "country": "PRC",
            "status": "Active (far side)",
            "type": "Lander",
            "notes": "Von Kármán crater. Yutu-2 rover still operating."
        },
        {
            "name": "Yutu-2 Rover",
            "country": "PRC",
            "status": "Active",
            "type": "Rover",
            "notes": "Chang’e-4 rover"
        },
        {
            "name": "Chang’e-5 Orbiter",
            "country": "PRC",
            "status": "In lunar orbit",
            "type": "Orbiter",
            "notes": "Sample return mission orbiter"
        },
        {
            "name": "Chang’e-6 Orbiter",
            "country": "PRC",
            "status": "In lunar orbit",
            "type": "Orbiter",
            "notes": "2024 far-side sample return"
        }
    ],
    "mars": [
        {
            "name": "Tianwen-1 Orbiter",
            "country": "PRC",
            "status": "Active",
            "type": "Orbiter",
            "notes": "Primary Chinese Mars orbiter"
        },
        {
            "name": "Zhurong Rover",
            "country": "PRC",
            "status": "Inactive / unknown",
            "type": "Rover",
            "notes": "Tianwen-1 rover. Last contact ~2022."
        }
    ]
}

with open(DEEP_SPACE_JSON, 'w') as f:
    json.dump(deep_space, f, indent=2)
log(f"Wrote {DEEP_SPACE_JSON}")

log("Run complete.")
