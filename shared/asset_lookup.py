import os
import csv
import re


_BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ASSET_CSV_PATH = os.path.join(_BASE_DIR, "device_assests", "Asset Management - Sheet1.csv")
LOCAL_ASSET_CSV_PATH = os.path.join(_BASE_DIR, "device_assests", "Asset Management.local.csv")
ALLOWED_APPS_CSV_PATH = os.path.join(_BASE_DIR, "device_assests", "Allowed_Applications.csv")
LOCAL_ALLOWED_APPS_CSV_PATH = os.path.join(_BASE_DIR, "device_assests", "Allowed_Applications.local.csv")


def _resolve_asset_csv(csv_path: str | None = None) -> str:
    if csv_path:
        return csv_path
    env_override = os.environ.get("ELONE_ASSET_CSV", "").strip()
    if env_override and os.path.exists(env_override):
        return env_override
    if not os.environ.get("PYTEST_CURRENT_TEST") and os.path.exists(LOCAL_ASSET_CSV_PATH):
        return LOCAL_ASSET_CSV_PATH
    return ASSET_CSV_PATH


def _resolve_allowed_apps_csv() -> str:
    env_override = os.environ.get("ELONE_ALLOWED_APPS_CSV", "").strip()
    if env_override and os.path.exists(env_override):
        return env_override
    if not os.environ.get("PYTEST_CURRENT_TEST") and os.path.exists(LOCAL_ALLOWED_APPS_CSV_PATH):
        return LOCAL_ALLOWED_APPS_CSV_PATH
    return ALLOWED_APPS_CSV_PATH


def list_all_assets(csv_path: str | None = None) -> list[dict]:
    """Load normalized device/employee rows from Asset Management CSV."""
    path = _resolve_asset_csv(csv_path)
    if not path or not os.path.exists(path):
        return []
    rows: list[dict] = []
    try:
        with open(path, mode="r", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            for row in reader:
                clean_row = {k.strip(): (v.strip() if v else "") for k, v in row.items() if k}
                os_raw = clean_row.get("DV_OS", "windows").lower()
                target_os = "windows" if "win" in os_raw else "linux" if "linux" in os_raw else "macos"
                rows.append({
                    "emp_id": clean_row.get("EMP_ID", "").strip(),
                    "employee_name": clean_row.get("EMP_NAME", "").strip(),
                    "email": clean_row.get("EMP_MAIL", "").strip(),
                    "device_id": clean_row.get("DV_ID", "").strip(),
                    "target_os": target_os,
                    "hostname": clean_row.get("DV_IP", "").strip(),
                    "username": clean_row.get("DV_USER", "").strip(),
                    "password": clean_row.get("DV_PASS", "").strip(),
                })
    except Exception as e:
        print(f"[Warning] Asset CSV load failed: {e}")
    return rows


def lookup_asset_by_identifier(identifier: str) -> dict | None:
    """Look up a device asset record by emp_id, email, full/unique name, or hostname."""
    if not identifier:
        return None
    clean_id = str(identifier).strip().lower()
    if not clean_id:
        return None
    rows = list_all_assets()
    for asset in rows:
        if clean_id in (
            asset["emp_id"].lower(),
            asset["email"].lower(),
            asset["employee_name"].lower(),
            asset["hostname"].lower(),
        ):
            return dict(asset)
    # Match unique first-name token if at least 4 chars
    if len(clean_id) >= 4:
        first_matches = [
            asset for asset in rows
            if asset["employee_name"] and asset["employee_name"].split()[0].lower() == clean_id
        ]
        if len(first_matches) == 1:
            return dict(first_matches[0])
    return None


def lookup_credentials_for_host(hostname: str) -> tuple[str | None, str | None]:
    """Return (username, password) for an execution adapter targeting hostname."""
    if not hostname:
        return None, None
    clean = hostname.strip().lower()
    for asset in list_all_assets():
        if asset["hostname"].strip().lower() == clean:
            return asset.get("username") or None, asset.get("password") or None
    return None, None


def is_application_allowed(emp_id: str, app_or_exe: str) -> bool:
    """Checks if an app or executable is approved in Allowed_Applications.csv for emp_id."""
    apps_csv = _resolve_allowed_apps_csv()
    if not emp_id or not app_or_exe or not os.path.exists(apps_csv):
        return True  # Fallback to allowed if CSV is missing

    clean_emp = str(emp_id).strip().lower()
    clean_target = str(app_or_exe).strip().lower()
    clean_target_no_ext = clean_target.rsplit(".", 1)[0] if "." in clean_target else clean_target

    try:
        with open(apps_csv, mode="r", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            for row in reader:
                clean_row = {k.strip(): (v.strip() if v else "") for k, v in row.items() if k and v}
                row_emp = clean_row.get("EMP_ID", "").strip().lower()
                app_name = clean_row.get("ALLOWED_APP_NAME", "").strip().lower()
                exe_name = clean_row.get("ALLOWED_EXECUTABLE", "").strip().lower()
                status = clean_row.get("POLICY_STATUS", "").strip().lower()

                row_values_lower = [str(v).strip().lower() for v in row.values() if v]

                if row_emp == clean_emp:
                    # Check if target matches app_name, exe_name, or any field in the row
                    matches_target = (
                        clean_target in app_name or clean_target in exe_name or
                        app_name in clean_target or exe_name in clean_target or
                        clean_target_no_ext in app_name or clean_target_no_ext in exe_name or
                        any(clean_target in val or clean_target_no_ext in val for val in row_values_lower)
                    )

                    is_approved = status == "approved" or "approved" in row_values_lower

                    if matches_target and is_approved:
                        return True
    except Exception as e:
        print(f"[Warning] Allowed applications lookup failed: {e}")

    return False


def extract_and_lookup_asset(ticket_raw: str, existing_entities: dict = None) -> dict:
    """Extracts email or emp_id from ticket text or existing_entities and resolves asset details.

    Returns enriched entities dict.
    """
    entities = dict(existing_entities) if existing_entities else {}

    # 1. Try lookup from existing entities
    search_keys = ["email", "emp_id", "employee_id", "employee_name", "hostname"]
    for key in search_keys:
        val = entities.get(key)
        if val:
            asset = lookup_asset_by_identifier(val)
            if asset:
                entities.update(asset)
                print(f"[AssetLookup] Found asset for {key}='{val}': {asset}")
                return entities

    # 2. Extract email, emp_id, hostname, or employee name from ticket_raw
    if ticket_raw:
        email_match = re.search(r"[\w\.-]+@[\w\.-]+\.\w+", ticket_raw)
        if email_match:
            email = email_match.group(0)
            asset = lookup_asset_by_identifier(email)
            if asset:
                entities.update(asset)
                print(f"[AssetLookup] Found asset for extracted email '{email}': {asset}")
                return entities

        emp_match = re.search(r"\bEL-\d{3}\b", ticket_raw, re.IGNORECASE)
        if emp_match:
            emp_id = emp_match.group(0).upper()
            asset = lookup_asset_by_identifier(emp_id)
            if asset:
                entities.update(asset)
                print(f"[AssetLookup] Found asset for extracted emp_id '{emp_id}': {asset}")
                return entities

        for asset in list_all_assets():
            host = asset["hostname"]
            if host and " " not in host and re.search(rf"\b{re.escape(host)}\b", ticket_raw, re.IGNORECASE):
                entities.update(asset)
                print(f"[AssetLookup] Found asset for extracted host '{host}': {asset}")
                return entities

        for asset in list_all_assets():
            emp_name = asset["employee_name"]
            if emp_name and len(emp_name) >= 4 and re.search(rf"\b{re.escape(emp_name)}\b", ticket_raw, re.IGNORECASE):
                entities.update(asset)
                print(f"[AssetLookup] Found asset for extracted name '{emp_name}': {asset}")
                return entities
            first = emp_name.split()[0] if emp_name else ""
            if len(first) >= 4 and re.search(rf"\b{re.escape(first)}\b", ticket_raw, re.IGNORECASE):
                matched = lookup_asset_by_identifier(first)
                if matched:
                    entities.update(matched)
                    print(f"[AssetLookup] Found asset for extracted name '{first}': {matched}")
                    return entities

    # Fallback default if not found
    if "hostname" not in entities:
        print(f"[AssetLookup] No matching asset found in CSV. Using fallback.")

    return entities

