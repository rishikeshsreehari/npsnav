import requests
import pandas as pd
import os
import sys
import json
from collections import OrderedDict
from datetime import datetime, timedelta
import concurrent.futures
import urllib3
from io import BytesIO, StringIO
import tempfile
import time
import logging

try:
    from .nav_validation import clean_cell, compare_nav_sources, filter_rows_for_scheme, find_nav_gaps, find_uncovered_weekdays, group_records_by_date, merge_latest_records, apply_protean_names, parse_nav, parse_protean_line, parse_source_date, pick_protean_member
except ImportError:
    from nav_validation import clean_cell, compare_nav_sources, filter_rows_for_scheme, find_nav_gaps, find_uncovered_weekdays, group_records_by_date, merge_latest_records, apply_protean_names, parse_nav, parse_protean_line, parse_source_date, pick_protean_member

# Disable SSL warnings
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# Setup logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

DATE_FORMAT = '%m/%d/%Y'
DISPLAY_DATE_FORMAT = '%d-%m-%Y'
BASE_URL = "https://npstrust.org.in/scheme-wise-nav-report-excel"
DISCOVERY_URL = "https://npstrust.org.in/nav-report-excel"
PROTEAN_URL = "https://www.npscra.proteantech.in/download/NAV_File_{date_str}.zip"
# NPS Trust started silently remapping old POP codes to DIRECT on the per-scheme endpoint
# around this date. Entries on/after this date in old POP JSON files are corrupted.
CORRUPTION_START_DATE = '06/15/2026'
# Re-scan Protean this many days before the newest stored date on every run
PROTEAN_RECHECK_DAYS = 7
# Gap repair: look this far back for trading days a scheme is missing
GAP_WINDOW_DAYS = 30
# Long-running scheme whose NPS Trust per-scheme history is used to confirm a
# trading day that every scheme is missing (when Protean has no file for it)
GAP_REFERENCE_SCHEME = 'SM001001'

# Protean results per date for this run (404s cached as {}), so gap repair
# doesn't re-download files the daily fetch already tried.
_protean_cache = {}


def sync_schemes_from_dump():
    """
    Hit the full NAV dump, compare against data.json, and:
    - Auto-add new schemes (so they get backfilled in this same run)
    - Log new and dead schemes to missing_funds.json
    Returns True if data.json was modified.
    """
    data_file = "data/data.json"
    missing_file = "data/missing_funds.json"

    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
        'Referer': 'https://npstrust.org.in/',
    }

    logger.info("Syncing scheme list from full NAV dump...")
    try:
        r = requests.get(DISCOVERY_URL, headers=headers, verify=False, timeout=30)
        if r.status_code != 200 or len(r.content) < 100:
            logger.warning(f"Full dump unavailable (status={r.status_code}), skipping sync")
            return False
        text = r.content.decode('utf-8', errors='ignore')
        df = pd.read_csv(StringIO(text), sep='\t')
    except Exception as e:
        logger.warning(f"Could not fetch full dump: {e}, skipping sync")
        return False

    # Build dump map: scheme_code -> {name, pfm_name, nav, date}
    dump = {}
    for _, row in df.iterrows():
        code = clean_cell(row.get('SCHEME ID'))
        if not code:
            continue
        dump[code] = {
            'name': clean_cell(row.get('SCHEME NAME')),
            'pfm_name': clean_cell(row.get('PFM NAME')),
            'nav': parse_nav(row.get('NAV VALUE')),
            'date': clean_cell(row.get('DATE OF NAV')),
        }

    # Load existing data.json
    try:
        with open(data_file) as f:
            data = json.load(f)
    except Exception as e:
        logger.error(f"Could not read data.json: {e}")
        return False

    our_map = {d['Scheme Code']: d for d in data}

    new_schemes = []
    dead_schemes = []

    # Collect new schemes
    for code, info in dump.items():
        if code not in our_map:
            # New scheme — derive PFM code from scheme code (SM008025 -> PFM008)
            pfm_code = f"PFM{code[2:5]}"
            # Parse date from dump (YYYY-MM-DD) to our DATE_FORMAT (MM/DD/YYYY)
            try:
                dt = datetime.strptime(info['date'], '%Y-%m-%d')
                formatted_date = dt.strftime(DATE_FORMAT)
            except ValueError:
                formatted_date = None
            if not info['nav'] or not formatted_date or not info['name']:
                # Don't add a scheme from a blank/malformed row; it will be picked up
                # on a later run once the dump has a complete row for it.
                logger.warning(f"Skipping new scheme {code}: incomplete dump row {info}")
                continue

            new_entry = {
                "Date": formatted_date,
                "PFM Code": pfm_code,
                "PFM Name": info['pfm_name'],
                "Scheme Code": code,
                "Scheme Name": info['name'],
                "NAV": info['nav'],
            }
            data.append(new_entry)
            our_map[code] = new_entry
            new_schemes.append(new_entry)
            logger.info(f"Auto-added new scheme: {code} - {info['name']}")
        # Existing schemes are NOT renamed from the dump: its names are stale (no POP
        # suffix, pre-rename PFM names). Names come from Protean via apply_protean_names().

    # Find dead schemes (in ours but not in dump)
    for code, entry in our_map.items():
        if code not in dump:
            dead_schemes.append({'Scheme Code': code, 'Scheme Name': entry['Scheme Name']})

    if new_schemes:
        with open(data_file, 'w') as f:
            json.dump(list(our_map.values()), f, indent=4)
        logger.info(f"data.json updated: {len(new_schemes)} new schemes added")

    # Write missing_funds.json
    if new_schemes or dead_schemes:
        missing_data = {
            "timestamp": datetime.now().isoformat(),
            "summary": {
                "new_schemes_added": len(new_schemes),
                "dead_schemes_count": len(dead_schemes),
            },
            "new_schemes": new_schemes,
            "dead_schemes": dead_schemes,
        }
        with open(missing_file, 'w') as f:
            json.dump(missing_data, f, indent=4)
        logger.info(f"missing_funds.json updated: {len(new_schemes)} new, {len(dead_schemes)} dead")

    logger.info(f"Sync complete: {len(new_schemes)} new, {len(dead_schemes)} dead")
    return new_schemes

def _get_last_stored_date():
    """Return the most recent date stored across all scheme JSON files."""
    latest = None
    data_dir = 'data'
    for fname in os.listdir(data_dir):
        if not fname.startswith('SM') or not fname.endswith('.json'):
            continue
        try:
            with open(os.path.join(data_dir, fname)) as f:
                d = json.load(f)
            if d:
                first_key = next(iter(d))  # files are sorted newest first
                dt = datetime.strptime(first_key, DATE_FORMAT)
                if latest is None or dt > latest:
                    latest = dt
        except Exception:
            continue
    return latest


def _fetch_protean(dt):
    """Fetch NAV data from Protean ZIP for a specific date (cached per run). Returns {scheme_code: {nav, date, pfm_name, scheme_name}} or {}."""
    date_str = dt.strftime('%d%m%Y')
    if date_str not in _protean_cache:
        _protean_cache[date_str] = _download_protean(date_str)
    return {code: dict(info) for code, info in _protean_cache[date_str].items()}


def _download_protean(date_str):
    url = PROTEAN_URL.format(date_str=date_str)
    try:
        r = requests.get(url, verify=False, timeout=30)
        if r.status_code != 200 or len(r.content) < 100:
            return {}
        import zipfile as zf
        z = zf.ZipFile(BytesIO(r.content))
        out_file = pick_protean_member(z.namelist())
        if not out_file:
            logger.warning(f"Protean {date_str}: no .out file in ZIP ({z.namelist()})")
            return {}
        lines = z.open(out_file).read().decode('utf-8', errors='ignore').strip().split('\n')
        data = {}
        for line in lines:
            if not line.strip():
                continue
            record = parse_protean_line(line)
            if not record:
                # Skip just this line; one bad row must not discard the whole day's file
                logger.warning(f"Protean {date_str}: skipping malformed line: {line.strip()[:120]}")
                continue
            code = record.pop('code')
            record['source'] = 'protean'
            data[code] = record
        return data
    except Exception as e:
        logger.warning(f"Protean fetch failed for {date_str}: {e}")
        return {}


def _fetch_nps_trust():
    """Fetch latest NAV data from NPS Trust full dump. Returns {scheme_code: {nav, date, pfm_name, scheme_name}} or {}."""
    headers = {'User-Agent': 'Mozilla/5.0', 'Referer': 'https://npstrust.org.in/'}
    try:
        r = requests.get(DISCOVERY_URL, headers=headers, verify=False, timeout=30)
        if r.status_code != 200 or len(r.content) < 100:
            return {}
        df = pd.read_csv(StringIO(r.content.decode('utf-8', errors='ignore')), sep='\t')
        data = {}
        for _, row in df.iterrows():
            sc = clean_cell(row.get('SCHEME ID'))
            nav = parse_nav(row.get('NAV VALUE'))
            date_raw = clean_cell(row.get('DATE OF NAV'))
            pfm_name = clean_cell(row.get('PFM NAME'))
            scheme_name = clean_cell(row.get('SCHEME NAME'))
            if not sc or not nav:
                continue
            try:
                formatted_date = datetime.strptime(date_raw, '%Y-%m-%d').strftime(DATE_FORMAT)
            except ValueError:
                continue
            data[sc] = {'nav': nav, 'date': formatted_date, 'pfm_name': pfm_name,
                        'scheme_name': scheme_name, 'source': 'nps_trust'}
        return data
    except Exception as e:
        logger.warning(f"NPS Trust dump fetch failed: {e}")
        return {}


def fetch_and_fix_from_dump():
    """
    Primary daily NAV fetch using dual-source cross-validation:
    1. Protean ZIP (primary)  — 273 schemes, date-specific, historically correct
    2. NPS Trust full dump (secondary) — 262 schemes, cross-check and gap fill

    NAVs are cross-validated only when both scheme code and date match.
    If same-date values disagree, log a warning and use Protean.
    NPS Trust fills schemes missing from Protean, and dates newer than Protean's
    latest for a scheme (Protean's daily ZIP often lags NPS Trust by days).
    If a stored NAV differs from Protean for the same date, that date is overwritten
    with Protean's value. NPS Trust never overwrites an already-stored date.
    Returns (records for save_latest_data, newest Protean file's records, NPS Trust records).
    """
    today = datetime.now()

    # --- Source 1: Protean (fetch missing trading days, plus a recheck window) ---
    # Scan back past the newest stored date by PROTEAN_RECHECK_DAYS. NPS Trust can put
    # us ahead of Protean, and Protean files often appear days late; without this window
    # those late files (and Protean-only schemes on those dates) would never be fetched.
    logger.info("Fetching daily NAVs from Protean...")
    last_stored = _get_last_stored_date()
    scan_floor = (last_stored.date() - timedelta(days=PROTEAN_RECHECK_DAYS)) if last_stored else None
    protean_by_date = {}  # date_str -> {scheme_code -> info}
    for days_back in range(30):  # scan up to 30 days back
        candidate = today - timedelta(days=days_back)
        if scan_floor and candidate.date() < scan_floor:
            break
        if candidate.weekday() >= 5:  # skip weekends
            continue
        result = _fetch_protean(candidate)
        if result:
            protean_by_date[candidate.strftime(DATE_FORMAT)] = result
            logger.info(f"Protean: fetched {len(result)} records for {candidate.strftime('%d-%m-%Y')}")
        else:
            logger.debug(f"Protean: no file for {candidate.strftime('%d-%m-%Y')}")

    if not protean_by_date:
        logger.warning("Protean: no data found in lookback window")

    # Names are taken only from the NEWEST Protean file: older files (pre-April 2026)
    # lack the POP/DIRECT/GS variant suffixes.
    newest_protean = (
        protean_by_date[max(protean_by_date, key=lambda d: datetime.strptime(d, DATE_FORMAT))]
        if protean_by_date else {}
    )

    # --- Source 2: NPS Trust full dump ---
    logger.info("Fetching daily NAVs from NPS Trust full dump...")
    nps = _fetch_nps_trust()

    if not protean_by_date and not nps:
        logger.error("Both sources unavailable — skipping daily fetch")
        sys.exit(2)

    # --- Cross-validate records only when both scheme code and date match ---
    comparison = compare_nav_sources(protean_by_date, nps)
    mismatches = comparison['mismatches']
    shared_count = comparison['shared_count']
    different_date_count = len(comparison['different_date_schemes'])

    if protean_by_date and nps:
        if mismatches:
            logger.warning(
                f"NAV mismatch for {len(mismatches)} of {shared_count} same-date records:"
            )
            for scheme_code, date, p_nav, n_nav in mismatches[:20]:
                logger.warning(
                    f"  {scheme_code} on {date}: Protean={p_nav}, "
                    f"NPS Trust={n_nav} — using Protean value"
                )
            if len(mismatches) > 20:
                logger.warning(f"  ...and {len(mismatches) - 20} additional mismatches")
        elif shared_count:
            logger.info(f"Cross-validation passed: {shared_count} same-date records match perfectly")
        else:
            logger.info("No same-date records available for cross-validation")

        if different_date_count:
            logger.info(
                f"NPS Trust dates differ from Protean for {different_date_count} schemes "
                f"(newer NPS dates are saved, older ones ignored)"
            )
    elif not protean_by_date:
        logger.info("Protean unavailable — using NPS Trust as sole source (no cross-validation)")
    elif not nps:
        logger.info("NPS Trust unavailable — using Protean as sole source (no cross-validation)")

    # Group every record by its own date. Protean wins on overlapping dates; NPS Trust
    # supplies schemes Protean lacks and dates newer than Protean's latest.
    dates_to_save = group_records_by_date(protean_by_date, nps)

    if not dates_to_save:
        logger.warning("No data from either source — nothing to save")
        return [], newest_protean, nps

    # --- Save to scheme JSON files ---
    new_records = []
    fixes = 0

    for date_str, schemes in sorted(dates_to_save.items(), key=lambda x: datetime.strptime(x[0], DATE_FORMAT)):
        for scheme_code, info in schemes.items():
            nav_val = info['nav']
            formatted_date = info.get('date') or date_str

            if not formatted_date:
                continue

            pfm_code = f"PFM{scheme_code[2:5]}"
            scheme_file = os.path.join('data', f"{scheme_code}.json")

            if os.path.exists(scheme_file):
                try:
                    with open(scheme_file, 'r') as f:
                        scheme_data = json.load(f, object_pairs_hook=OrderedDict)
                except Exception:
                    scheme_data = OrderedDict()
            else:
                scheme_data = OrderedDict()

            if formatted_date in scheme_data:
                if scheme_data[formatted_date] == nav_val:
                    continue  # Already correct
                if info.get('source') != 'protean':
                    # Only Protean (authoritative, date-specific) may correct stored values
                    logger.warning(
                        f"Not overwriting {scheme_code} on {formatted_date} with NPS Trust value: "
                        f"stored={scheme_data[formatted_date]}, nps_trust={nav_val}"
                    )
                    continue

                # Stored value differs from source for this date — overwrite just this date.
                # (Previously this wiped every entry since CORRUPTION_START_DATE, which is
                # unsafe now that NPS Trust values can later be superseded by Protean.)
                logger.warning(
                    f"Correcting {scheme_code} on {formatted_date}: "
                    f"stored={scheme_data[formatted_date]}, source={nav_val}"
                )
                fixes += 1

            scheme_data[formatted_date] = nav_val
            sorted_data = OrderedDict(
                sorted(scheme_data.items(), key=lambda x: datetime.strptime(x[0], DATE_FORMAT), reverse=True)
            )
            with open(scheme_file, 'w') as f:
                json.dump(sorted_data, f, indent=4)

            new_records.append({
                "Date": formatted_date,
                "PFM Code": pfm_code,
                "PFM Name": info.get('pfm_name', ''),
                "Scheme Code": scheme_code,
                "Scheme Name": info.get('scheme_name', ''),
                "NAV": nav_val,
            })

    logger.info(f"Daily fetch complete: {len(new_records)} records saved, {fixes} fixes, {len(mismatches)} source mismatches")
    return new_records, newest_protean, nps


def sync_names_from_protean(newest_protean, nps_records):
    """Set Scheme/PFM names in data.json from the newest Protean file (see apply_protean_names)."""
    if not newest_protean:
        logger.info("Name sync skipped: no Protean data this run (names left unchanged)")
        return
    data_file = "data/data.json"
    with open(data_file) as f:
        data = json.load(f)
    changes = apply_protean_names(data, newest_protean, nps_records)
    if not changes:
        logger.info("Name sync: all names already match Protean")
        return
    for code, field, old, new in changes[:30]:
        logger.info(f"Name sync {code} {field}: '{old}' -> '{new}'")
    if len(changes) > 30:
        logger.info(f"  ...and {len(changes) - 30} more name changes")
    with open(data_file, 'w') as f:
        json.dump(data, f, indent=4)
    logger.info(f"Name sync: {len(changes)} name fields updated from Protean")


def get_pfm_scheme_mappings():
    """Extract PFM and Scheme mappings from existing data.json"""
    mappings = {}
    pfm_names = {}
    scheme_names = {}
    
    data_file = "data/data.json"
    if os.path.exists(data_file):
        try:
            with open(data_file, 'r') as f:
                data = json.load(f)
            
            for record in data:
                pfm_code = record["PFM Code"]
                scheme_code = record["Scheme Code"]
                pfm_name = record["PFM Name"]
                scheme_name = record["Scheme Name"]
                
                if pfm_code not in mappings:
                    mappings[pfm_code] = set()
                mappings[pfm_code].add(scheme_code)
                
                pfm_names[pfm_code] = pfm_name
                scheme_names[scheme_code] = scheme_name
            
            # Convert sets to lists
            for pfm_code in mappings:
                mappings[pfm_code] = list(mappings[pfm_code])
            
            logger.info(f"Loaded mappings for {len(mappings)} PFMs with {sum(len(schemes) for schemes in mappings.values())} total schemes")
            return mappings, pfm_names, scheme_names
            
        except Exception as e:
            logger.error(f"Error reading data.json: {e}")
    
    return {}, {}, {}

def get_existing_dates(scheme_code):
    """Get a set of all dates already present for a specific scheme"""
    scheme_file = os.path.join('data', f"{scheme_code}.json")
    existing_dates = set()
    
    if os.path.exists(scheme_file):
        try:
            with open(scheme_file, 'r') as f:
                scheme_data = json.load(f)
            if scheme_data:
                # Convert string dates to datetime objects for comparison
                for date_str in scheme_data.keys():
                    try:
                        dt = datetime.strptime(date_str, DATE_FORMAT)
                        existing_dates.add(dt)
                    except ValueError:
                        continue
        except Exception as e:
            logger.warning(f"Could not read existing dates for {scheme_code}: {e}")
            
    return existing_dates

def try_read_file_alternative(file_content):
    """Try to read file with different approaches - TSV, CSV, or Excel"""
    
    # Method 1: Try as TSV (tab-separated) file first
    try:
        logger.debug("Trying to read as TSV (tab-separated) file...")
        # Decode content to text
        text_content = file_content.decode('utf-8', errors='ignore')
        
        # Check if it starts with expected headers
        if text_content.startswith('ID\t') or 'DATE' in text_content[:100]:
            # Read as TSV
            df = pd.read_csv(StringIO(text_content), sep='\t')
            logger.debug("Successfully read as TSV file")
            return df
    except Exception as e:
        logger.debug(f"TSV approach failed: {str(e)[:100]}...")
    
    # Method 2: Try as CSV file
    try:
        logger.debug("Trying to read as CSV file...")
        text_content = file_content.decode('utf-8', errors='ignore')
        df = pd.read_csv(StringIO(text_content))
        logger.debug("Successfully read as CSV file")
        return df
    except Exception as e:
        logger.debug(f"CSV approach failed: {str(e)[:100]}...")
    
    # Method 3: Try with xlrd directly
    try:
        logger.debug("Trying direct xlrd approach...")
        import xlrd
        
        with tempfile.NamedTemporaryFile(delete=True, suffix='.xls') as tmp_file:
            tmp_file.write(file_content)
            tmp_file.flush()
            
            workbook = xlrd.open_workbook(tmp_file.name)
            sheet = workbook.sheet_by_index(0)
            
            data = []
            for row_idx in range(sheet.nrows):
                row_data = []
                for col_idx in range(sheet.ncols):
                    cell_value = sheet.cell_value(row_idx, col_idx)
                    if sheet.cell_type(row_idx, col_idx) == xlrd.XL_CELL_DATE:
                        date_tuple = xlrd.xldate_as_tuple(cell_value, workbook.datemode)
                        cell_value = datetime(*date_tuple)
                    row_data.append(cell_value)
                data.append(row_data)
            
            if data:
                df = pd.DataFrame(data[1:], columns=data[0] if data else None)
                logger.debug("Successfully read Excel with direct xlrd approach")
                return df
                    
    except Exception as e:
        logger.debug(f"Direct xlrd approach failed: {str(e)[:100]}...")
    
    # Method 4: Try openpyxl
    try:
        logger.debug("Trying openpyxl...")
        df = pd.read_excel(BytesIO(file_content), engine='openpyxl')
        logger.debug("Successfully read Excel with openpyxl")
        return df
    except Exception as e:
        logger.debug(f"openpyxl approach failed: {str(e)[:100]}...")
    
    # Method 5: Try calamine
    try:
        logger.debug("Trying calamine engine...")
        df = pd.read_excel(BytesIO(file_content), engine='calamine')
        logger.debug("Successfully read Excel with calamine")
        return df
    except Exception as e:
        logger.debug(f"calamine approach failed: {str(e)[:100]}...")
    
    raise Exception("All file reading methods failed")

def parse_date_string(date_str):
    """Parse a source date; returns (datetime, MM/DD/YYYY) or (None, None).

    Ambiguous slashed dates (both parts <= 12) are rejected rather than guessed;
    see nav_validation.parse_source_date.
    """
    current_date = parse_source_date(date_str)
    if current_date is None:
        return None, None
    return current_date, current_date.strftime(DATE_FORMAT)

def download_nav_excel(pfm_code, scheme_code, pfm_names, scheme_names, retry_count=3):
    """Download NAV data for a specific PFM and scheme from npstrust.org.in"""
    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
        'Accept': 'application/vnd.ms-excel,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet,text/plain,*/*',
        'Accept-Language': 'en-US,en;q=0.9',
        'Referer': 'https://npstrust.org.in/',
        'Accept-Encoding': 'gzip, deflate, br',
        'Connection': 'keep-alive'
    }
    
    params = {
        'navcatdataxls': pfm_code,
        'navyearselxls': '12',  # Latest data
        'navsubdataxls': scheme_code
    }
    
    for attempt in range(retry_count):
        try:
            logger.info(f"Downloading NAV data for {pfm_code}/{scheme_code} (attempt {attempt + 1})")
            response = requests.get(BASE_URL, params=params, headers=headers, verify=False, timeout=30)
            
            if response.status_code == 200 and len(response.content) > 0:
                content_type = response.headers.get('content-type', '').lower()
                logger.debug(f"Response content type: {content_type}, size: {len(response.content)} bytes")
                
                try:
                    df = try_read_file_alternative(response.content)
                    return parse_excel_data(df, pfm_code, scheme_code, pfm_names, scheme_names)
                except Exception as e:
                    logger.error(f"Error parsing file for {pfm_code}/{scheme_code}: {e}")
                    if attempt == retry_count - 1:
                        return []
            else:
                logger.warning(f"Failed to download data for {pfm_code}/{scheme_code}. Status: {response.status_code}")
                if attempt == retry_count - 1:
                    return []
                    
        except requests.RequestException as e:
            logger.error(f"Error downloading {pfm_code}/{scheme_code} (attempt {attempt + 1}): {e}")
            if attempt == retry_count - 1:
                return []
        
        # Wait before retry
        if attempt < retry_count - 1:
            time.sleep(2 ** attempt)  # Exponential backoff
    
    return []

def parse_excel_data(df, pfm_code, scheme_code, pfm_names, scheme_names):
    """Parse the data and extract NAV information"""
    data_list = []
    
    try:
        if df.empty:
            logger.warning(f"File is empty for {pfm_code}/{scheme_code}")
            return []
        
        # Get existing dates to prevent duplicates but allow backfill
        existing_dates = get_existing_dates(scheme_code)
        
        pfm_name = pfm_names.get(pfm_code, "Unknown PFM")
        scheme_name = scheme_names.get(scheme_code, "Unknown Scheme")
        
        logger.debug(f"Data shape for {pfm_code}/{scheme_code}: {df.shape}")
        
        # Find date and NAV columns
        date_col = None
        nav_col = None
        pfm_name_col = None
        scheme_name_col = None
        
        for i, col in enumerate(df.columns):
            col_str = str(col).lower().strip()
            if 'date' in col_str and 'nav' in col_str:
                date_col = i
            elif col_str == 'date of nav':
                date_col = i
            elif 'nav' in col_str and ('value' in col_str or col_str == 'nav value'):
                nav_col = i
            elif 'pfm' in col_str and 'name' in col_str:
                pfm_name_col = i
            elif 'scheme' in col_str and 'name' in col_str:
                scheme_name_col = i
        
        # Fallback to positional
        if date_col is None:
            date_col = 1 if len(df.columns) > 1 else 0
        if nav_col is None:
            nav_col = 6 if len(df.columns) > 6 else len(df.columns) - 1
        if pfm_name_col is None and len(df.columns) > 3:
            pfm_name_col = 3
        if scheme_name_col is None and len(df.columns) > 5:
            scheme_name_col = 5

        # Per-scheme endpoint returns DIRECT rows for old POP codes; keep only ours
        df = filter_rows_for_scheme(df, scheme_code)
        if df.empty:
            logger.warning(f"No rows for {scheme_code} itself in per-scheme response")
            return []
        
        # Try to get names from the data if available
        if not df.empty:
            try:
                if pfm_name_col is not None and not pd.isna(df.iloc[0, pfm_name_col]):
                    pfm_name = str(df.iloc[0, pfm_name_col])
                if scheme_name_col is not None and not pd.isna(df.iloc[0, scheme_name_col]):
                    scheme_name = str(df.iloc[0, scheme_name_col])
            except:
                pass
        
        new_records_count = 0
        
        # Process each row
        for index, row in df.iterrows():
            try:
                if len(row) <= max(date_col, nav_col):
                    continue
                
                date_val = row.iloc[date_col] if date_col < len(row) else None
                nav_val = row.iloc[nav_col] if nav_col < len(row) else None
                
                if pd.isna(date_val) or pd.isna(nav_val):
                    continue
                
                # Parse date
                if isinstance(date_val, datetime):
                    current_date = date_val
                    formatted_date = date_val.strftime(DATE_FORMAT)
                else:
                    current_date, formatted_date = parse_date_string(str(date_val))
                
                if not formatted_date or not current_date:
                    continue
                
                # FIX: Check if we specifically have this date, rather than if it's older than the latest
                # This allows backfilling of missing historical dates
                if current_date in existing_dates:
                    continue
                
                # Parse NAV value
                try:
                    nav_value = str(float(nav_val))
                except:
                    logger.debug(f"Could not parse NAV: {nav_val}")
                    continue
                
                scheme_data = {
                    "Date": formatted_date,
                    "PFM Code": pfm_code,
                    "PFM Name": pfm_name,
                    "Scheme Code": scheme_code,
                    "Scheme Name": scheme_name,
                    "NAV": nav_value
                }
                data_list.append(scheme_data)
                
                # Add to set to prevent duplicates within the same run/file
                existing_dates.add(current_date)
                new_records_count += 1
                
            except Exception as e:
                logger.debug(f"Error processing row {index} for {pfm_code}/{scheme_code}: {e}")
                continue
        
        logger.info(f"Extracted {new_records_count} NEW records for {pfm_code}/{scheme_code}")
        return data_list
        
    except Exception as e:
        logger.error(f"Error parsing data for {pfm_code}/{scheme_code}: {e}")
        return []

def update_scheme_json(new_data):
    """Update individual JSON files for schemes with only NEW data"""
    if not os.path.exists('data'):
        os.makedirs('data')
    
    schemes_updated = {}
    
    # Group new data by scheme
    for record in new_data:
        scheme_code = record["Scheme Code"]
        if scheme_code not in schemes_updated:
            schemes_updated[scheme_code] = []
        schemes_updated[scheme_code].append(record)
    
    # Update each scheme file
    for scheme_code, records in schemes_updated.items():
        scheme_file = os.path.join('data', f"{scheme_code}.json")
        
        try:
            # Load existing data
            if os.path.exists(scheme_file):
                with open(scheme_file, 'r') as f:
                    scheme_data = json.load(f, object_pairs_hook=OrderedDict)
            else:
                scheme_data = OrderedDict()
            
            # Add new records
            for record in records:
                scheme_data[record["Date"]] = record["NAV"]
            
            # Sort by date (newest first)
            sorted_scheme_data = OrderedDict(
                sorted(scheme_data.items(), key=lambda x: datetime.strptime(x[0], DATE_FORMAT), reverse=True)
            )
            
            # Save updated file
            with open(scheme_file, 'w') as f:
                json.dump(sorted_scheme_data, f, indent=4)
            
            logger.info(f"Updated {scheme_file} with {len(records)} new records")
        except Exception as e:
            logger.error(f"Error updating {scheme_file}: {e}")

def save_latest_data(new_data):
    """Save the latest NAV data to data.json"""
    root_file = "data/data.json"
    os.makedirs(os.path.dirname(root_file), exist_ok=True)
    
    try:
        existing_data = []
        if os.path.exists(root_file):
            with open(root_file, 'r') as json_file:
                existing_data = json.load(json_file)
        
        # Ties go to new_data so a same-date correction (e.g. Protean fixing an
        # NPS Trust value) reaches data.json, not just the scheme file.
        latest_data = merge_latest_records(existing_data, new_data)
        
        with open(root_file, 'w') as json_file:
            json.dump(latest_data, json_file, indent=4)
        
        logger.info(f"Latest data saved to {root_file} with {len(new_data)} new records")
    except Exception as e:
        logger.error(f"Error saving latest data: {e}")

def _load_histories():
    """Return {scheme_code: [dates]} for every data/SM*.json file."""
    histories = {}
    for fname in os.listdir('data'):
        if not (fname.startswith('SM') and fname.endswith('.json')):
            continue
        try:
            with open(os.path.join('data', fname)) as f:
                histories[fname[:-5]] = list(json.load(f).keys())
        except Exception as e:
            logger.warning(f"Gap repair: could not read {fname}: {e}")
    return histories


def _confirm_trading_days(dates, pfm_names, scheme_names):
    """Return the dates (no scheme has them yet) that a source shows were trading days.

    Protean having a file for the date is enough. Otherwise check the NPS Trust
    per-scheme history of GAP_REFERENCE_SCHEME. Dates neither source has are
    treated as holidays.
    """
    confirmed = []
    reference_dates = None
    for date in dates:
        protean = _fetch_protean(datetime.strptime(date, DATE_FORMAT))
        if any(info.get('date') == date for info in protean.values()):
            confirmed.append(date)
            continue
        if reference_dates is None:
            code = GAP_REFERENCE_SCHEME
            records = download_nav_excel(f"PFM{code[2:5]}", code, pfm_names, scheme_names, retry_count=1)
            reference_dates = {r['Date'] for r in records}
        if date in reference_dates:
            confirmed.append(date)
    if confirmed:
        logger.warning(f"Gap repair: {len(confirmed)} trading days missing for every scheme: {', '.join(confirmed)}")
    return confirmed


def repair_nav_gaps(window_days=GAP_WINDOW_DAYS):
    """Find recent trading days that active schemes are missing and fill them.

    Trading days come from the data (dates most schemes have), plus weekdays no
    scheme has that a source confirms. Sources for the NAVs, in order: the
    Protean file for that date, then the NPS Trust per-scheme history. Only
    missing dates are written; stored values are never overwritten here. Gaps no
    source has are logged and retried on later runs until they fall out of the window.
    """
    pfm_names, scheme_names = {}, {}
    with open('data/data.json') as f:
        for rec in json.load(f):
            pfm_names[rec['PFM Code']] = rec['PFM Name']
            scheme_names[rec['Scheme Code']] = rec['Scheme Name']

    histories = _load_histories()
    uncovered = find_uncovered_weekdays(histories, datetime.now(), window_days=window_days)
    confirmed = _confirm_trading_days(uncovered, pfm_names, scheme_names) if uncovered else []

    gaps = find_nav_gaps(histories, window_days=window_days, extra_trading_days=confirmed)
    if not gaps:
        logger.info("Gap repair: no missing trading days")
        return []

    total = sum(len(d) for d in gaps.values())
    logger.info(f"Gap repair: {total} missing scheme-days across {len(gaps)} schemes (last {window_days} days)")

    remaining = {code: set(dates) for code, dates in gaps.items()}
    repaired = []

    def take(code, date, nav, source):
        repaired.append({
            "Date": date,
            "PFM Code": f"PFM{code[2:5]}",
            "PFM Name": pfm_names.get(f"PFM{code[2:5]}", ''),
            "Scheme Code": code,
            "Scheme Name": scheme_names.get(code, ''),
            "NAV": nav,
        })
        remaining[code].discard(date)
        logger.info(f"Gap repair: {code} {date} = {nav} (from {source})")

    # 1. Protean file for each missing date
    for date in sorted({d for ds in gaps.values() for d in ds}, key=lambda d: datetime.strptime(d, DATE_FORMAT)):
        protean = _fetch_protean(datetime.strptime(date, DATE_FORMAT))
        for code, ds in remaining.items():
            info = protean.get(code)
            if date in ds and info and info.get('date') == date:
                take(code, date, info['nav'], 'Protean')

    # 2. NPS Trust per-scheme history for anything Protean didn't have
    still = {code: ds for code, ds in remaining.items() if ds}
    if still:
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as executor:
            futures = {
                executor.submit(download_nav_excel, f"PFM{code[2:5]}", code, pfm_names, scheme_names, retry_count=1): code
                for code in still
            }
            for future in concurrent.futures.as_completed(futures):
                code = futures[future]
                try:
                    records = future.result()
                except Exception as e:
                    logger.warning(f"Gap repair: NPS Trust per-scheme fetch failed for {code}: {e}")
                    continue
                for rec in records:
                    if rec['Date'] in remaining[code]:
                        take(code, rec['Date'], rec['NAV'], 'NPS Trust per-scheme')

    if repaired:
        update_scheme_json(repaired)
        save_latest_data(repaired)

    unresolved = {code: sorted(ds) for code, ds in remaining.items() if ds}
    logger.info(f"Gap repair: filled {len(repaired)} of {total}; {sum(len(d) for d in unresolved.values())} not available from any source yet")
    for code, ds in sorted(unresolved.items()):
        logger.info(f"  {code} still missing: {', '.join(ds)}")
    return repaired


def process_scheme(pfm_code, scheme_code, pfm_names, scheme_names):
    """Process a single scheme: download, extract, parse, and return new data only"""
    try:
        nav_data = download_nav_excel(pfm_code, scheme_code, pfm_names, scheme_names)
        
        if nav_data:
            logger.info(f"Found {len(nav_data)} new records for {pfm_code}/{scheme_code}")
            return nav_data
        else:
            logger.debug(f"No new NAV data for {pfm_code}/{scheme_code}")
            return []
    except Exception as e:
        logger.error(f"Error processing scheme {pfm_code}/{scheme_code}: {e}")
        return []

def _report_gap_repair_error(error):
    """Expose a gap-repair failure to the workflow, which opens an issue for it."""
    output = os.environ.get('GITHUB_OUTPUT')
    if output:
        message = ' '.join(str(error).split())[:500]
        with open(output, 'a') as f:
            f.write(f"gap_repair_error={type(error).__name__}: {message}\n")


def run_gap_repair(window_days):
    """Run gap repair without letting a bug in it stop the day's NAV commit."""
    try:
        return repair_nav_gaps(window_days)
    except Exception as e:
        logger.exception(f"Gap repair failed: {e}")
        _report_gap_repair_error(e)
        return []


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Fetch NPS NAVs and repair missing dates")
    parser.add_argument('--repair-only', action='store_true',
                        help="Only run gap repair (skip the daily fetch, scheme sync and backfill)")
    parser.add_argument('--gap-days', type=int, default=GAP_WINDOW_DAYS,
                        help=f"How many days back gap repair looks (default {GAP_WINDOW_DAYS})")
    args = parser.parse_args()

    if args.repair_only:
        repaired = run_gap_repair(args.gap_days)
        logger.info(f"Repair-only run complete: {len(repaired)} records added")
        sys.exit(0)

    logger.info("Starting NAV data fetch process...")

    # Step 1: Sync scheme list — fix names, auto-add new schemes, log dead ones
    new_schemes = sync_schemes_from_dump()

    # Step 2: Fetch today's NAVs from full dump (1 request, correct for all schemes)
    # Also repairs any corrupted entries caused by per-scheme endpoint remapping
    daily_records, newest_protean, nps_records = fetch_and_fix_from_dump()

    if daily_records:
        save_latest_data(daily_records)
        logger.info(f"Saved {len(daily_records)} daily NAV records")

    # Step 2b: Canonical scheme/PFM names from the newest Protean file
    sync_names_from_protean(newest_protean, nps_records)

    # Step 3: Backfill history for newly discovered schemes via per-scheme endpoint
    backfill_data = []
    if new_schemes:
        pfm_scheme_mappings, pfm_names, scheme_names = get_pfm_scheme_mappings()
        logger.info(f"Backfilling history for {len(new_schemes)} new schemes...")

        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as executor:
            future_to_scheme = {
                executor.submit(process_scheme, s['PFM Code'], s['Scheme Code'], pfm_names, scheme_names): s
                for s in new_schemes
            }
            for future in concurrent.futures.as_completed(future_to_scheme):
                s = future_to_scheme[future]
                try:
                    data = future.result()
                    backfill_data.extend(data)
                except Exception as exc:
                    logger.error(f"Backfill error for {s['Scheme Code']}: {exc}")

        if backfill_data:
            update_scheme_json(backfill_data)
            save_latest_data(backfill_data)
            logger.info(f"Backfilled {len(backfill_data)} historical records for {len(new_schemes)} new schemes")

    # Step 4: Fill recent trading days any active scheme is missing, from either source
    gap_records = run_gap_repair(args.gap_days)

    total = len(daily_records) + len(backfill_data) + len(gap_records)
    if total:
        logger.info(f"Script completed successfully. Total records processed: {total}")
    else:
        logger.info("No new data available. Files remain unchanged.")
