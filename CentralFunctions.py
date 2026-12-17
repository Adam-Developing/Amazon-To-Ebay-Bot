import os
import threading

import requests
import xml.etree.ElementTree as ET

from dotenv import load_dotenv
from ui_bridge import IOBridge  # added
from gemini_helper import suggest_item_specifics_with_gemini

load_dotenv()

_CATEGORY_TREE_CACHE = {}
_TAXONOMY_CACHE = {}
_METADATA_CACHE_LOCK = threading.Lock()
# ---- eBay aspect key mapping (edit here) ------------------------------------
# Left side: various inputs you might see (Amazon, bulk, user paste)
# Right side: the final eBay aspect name to send.
# --- Mapping: edit on the left; exact eBay aspect name on the right (case-sensitive) ---
EBAY_ASPECT_KEY_MAP = {
    "size name": "Size",
    "size": "Size",
    "style name": "Style",
    "style": "Style",
    "colour name": "Colour",
    "color name": "Colour",
    "colour": "Colour",
    "color": "Colour",
    "pattern": "Pattern",
    "material": "Material",
    "brand": "Brand",
    "model": "Model",
    "type": "Type",
    "variant": "Variant",
    "edition": "Edition",
    "ram": "RAM",
    "storage": "Storage Capacity",
    "capacity": "Capacity",
    "platform": "Platform",
    "connectivity": "Connectivity",
    "power": "Power",
    "wattage": "Wattage",
    "voltage": "Voltage",
    "length": "Length",
    "width": "Width",
    "height": "Height",
    "flavour": "Flavour",
    "flavor": "Flavour",
    "pack size": "Pack Size",
    "quantity per pack": "Quantity per Pack",
    "band size": "Band Size",
    "cup size": "Cup Size",
}

def _norm(s: str) -> str:
    import re
    s = (s or "").strip().lower()
    s = re.sub(r'[\u2010-\u2015]', '-', s)  # normalise dashes
    s = re.sub(r'[^a-z0-9\s/+.-]', '', s)
    s = re.sub(r'\s+', ' ', s)
    return s

def map_to_ebay_aspect_name(input_key: str) -> str | None:
    """Case-insensitive input, returns the exact-cased eBay aspect name or None."""
    k = _norm(input_key)
    if k in EBAY_ASPECT_KEY_MAP:
        return EBAY_ASPECT_KEY_MAP[k]
    for suffix in (" name", " option", " value"):
        if k.endswith(suffix):
            base = k[: -len(suffix)]
            if base in EBAY_ASPECT_KEY_MAP:
                return EBAY_ASPECT_KEY_MAP[base]
    return None

def map_one_dict(d: dict) -> dict:
    """Map a dict's keys; if no mapping exists, keep the exact original key."""
    out = {}
    for k, v in (d or {}).items():
        mapped = map_to_ebay_aspect_name(str(k))
        out[mapped if mapped else str(k)] = str(v)
    return out

def merge_specifics_in_order(*dicts: dict) -> dict:
    """
    Merge multiple specifics dicts in order; later dicts override earlier ones.
    Keys are compared case-sensitively (because eBay aspect names are case-sensitive).
    """
    merged = {}
    for d in dicts:
        for k, v in (d or {}).items():
            if v is None:
                continue
            merged[str(k)] = str(v)
    return merged

def categoryTreeID(access_token):
    """
    Fetches the default category tree ID from the eBay API for the GB marketplace.
    """
    with _METADATA_CACHE_LOCK:
        cached_tree_id = _CATEGORY_TREE_CACHE.get("EBAY_GB")
    if cached_tree_id is not None:
        return cached_tree_id

    headers = {
        'Authorization': 'Bearer ' + access_token,
    }

    params = {
        'marketplace_id': 'EBAY_GB',
    }

    try:
        response = requests.get(
            'https://api.ebay.com/commerce/taxonomy/v1/get_default_category_tree_id',
            params=params,
            headers=headers
        )

        response.raise_for_status()

        categoryJson = response.json()
        categoryTreeId = categoryJson["categoryTreeId"]

    except requests.exceptions.HTTPError as http_err:
        # Avoid printing; default to GB tree id 3
        categoryTreeId = 3

    except Exception:
        categoryTreeId = 3

    with _METADATA_CACHE_LOCK:
        _CATEGORY_TREE_CACHE["EBAY_GB"] = categoryTreeId
    return categoryTreeId


def categoryID(access_token, categoryTreeId, title_variable):
    headers = {
        'Authorization': 'Bearer ' + access_token,
    }

    params = {
        'q': title_variable,
    }

    # The category tree ID '3' is part of the URL
    url = f'https://api.ebay.com/commerce/taxonomy/v1/category_tree/{categoryTreeId}/get_category_suggestions'

    try:
        response = requests.get(url, params=params, headers=headers)

        # Raise an exception for bad status codes (4xx or 5xx)
        response.raise_for_status()

        suggestions = response.json().get('categorySuggestions', [])
        CategoryID = 14254
        if suggestions:
            try:
                CategoryID = suggestions[0]['category']['categoryId']
            except (TypeError, KeyError, IndexError):
                CategoryID = 14254


    except requests.exceptions.HTTPError:
        CategoryID = 14254

    except Exception:
        CategoryID = 14254
    return CategoryID




def get_item_specifics(token, category_tree_id, category_id, product_data, io: IOBridge) -> dict:
    """
    Pipeline:
      1) Fetch taxonomy to know allowed aspects for this category (exact eBay names).
      2) Collect inputs (bulk customSpecifics, additional paste, scraped data).
      3) Map all keys via EBAY_ASPECT_KEY_MAP; keep exact key when no mapping exists.
      4) Discard SCRAPED suggestions (details/overview) that are NOT in taxonomy (both optional+required).
      5) Merge in order so user-supplied overrides auto suggestions:
         filtered_details → filtered_overview → mapped_bulk → mapped_paste
      6) For taxonomy aspects:
         - If already present after merge, keep it; if SELECTION_ONLY and invalid, prompt to choose.
         - If required and still missing, prompt via io.
    """
    headers = {'Authorization': f'Bearer {token}'}

    try:
        io.log("--- Populating Item Specifics ---")

        # ---------- 1) Fetch taxonomy first ----------
        taxonomy_cache_key = (str(category_tree_id), str(category_id))
        with _METADATA_CACHE_LOCK:
            taxonomy = _TAXONOMY_CACHE.get(taxonomy_cache_key)

        if taxonomy is None:
            tx_resp = requests.get(
                f"https://api.ebay.com/commerce/taxonomy/v1/category_tree/{category_tree_id}/get_item_aspects_for_category",
                params={"category_id": category_id},
                headers=headers
            )
            tx_resp.raise_for_status()
            taxonomy = tx_resp.json()
            with _METADATA_CACHE_LOCK:
                _TAXONOMY_CACHE[taxonomy_cache_key] = taxonomy
        else:
            io.log("Using cached eBay taxonomy aspects.")

        allowed_aspects = {a['localizedAspectName'] for a in taxonomy.get('aspects', [])}

        # ---------- 2) Inputs ----------
        bulk_custom = product_data.get('customSpecifics', {}) or {}

        # Show existing for transparency inside the prompt
        existingCustomSpecifics = ""
        if bulk_custom:
            existingCustomSpecifics += "Existing custom specifics (raw):\n"
            for k, v in bulk_custom.items():
                existingCustomSpecifics += f"  - {k}: {v}\n"
        if os.getenv("CUSTOM_SPECIFICS", "False").lower() == "true":
            pasted_string = io.prompt_text(
                existingCustomSpecifics +
                "\nPaste additional custom specifics (e.g., Name: Value | Name: Value) or press Enter to continue:",
                default=""
            ).strip()
        else:
            pasted_string = ""

        pasted_dict = {}
        if pasted_string:
            for part in pasted_string.split('|'):
                if ':' in part:
                    k, v = part.split(':', 1)
                    k, v = k.strip(), v.strip()
                    if k and v:
                        pasted_dict[k] = v

        # Scraped suggestions (to be filtered by taxonomy)
        prod_details = product_data.get('prodDetails', {}) or {}
        prod_overview = product_data.get('productOverview', {}) or {}

        # ---------- 3) Map keys (unmapped keep exact) ----------
        mapped_bulk     = map_one_dict(bulk_custom)     # keep extras
        mapped_paste    = map_one_dict(pasted_dict)     # keep extras
        mapped_details  = map_one_dict(prod_details)    # will be filtered
        mapped_overview = map_one_dict(prod_overview)   # will be filtered

        # ---------- 4) Filter scraped suggestions NOT in taxonomy ----------
        filtered_details  = {k: v for k, v in mapped_details.items()  if k in allowed_aspects}
        filtered_overview = {k: v for k, v in mapped_overview.items() if k in allowed_aspects}

        # ---------- 5) Merge with precedence (user wins over scraped) ----------
        pre_merged = merge_specifics_in_order(
            filtered_details,
            filtered_overview,
            mapped_bulk,
            mapped_paste
        )

        # Start with merged values
        item_specifics = dict(pre_merged)

        def has_value_for(aspect_name: str) -> bool:
            return aspect_name in item_specifics and str(item_specifics[aspect_name]).strip() != ""

        # ---------- 6) Validate against taxonomy & prompt as needed ----------
        taxonomy_aspects = taxonomy.get('aspects', []) if taxonomy else []
        required_aspects = [a for a in taxonomy_aspects if (a.get('aspectConstraint', {}) or {}).get('aspectRequired', False)]

        # Only call Gemini for required aspects that still need a usable value.
        # Previously every listing paid the AI latency even when Amazon/custom
        # data had already supplied all required specifics.
        unresolved_required_aspects = []
        for aspect in required_aspects:
            name = aspect.get('localizedAspectName')
            if not name or not has_value_for(name):
                unresolved_required_aspects.append(aspect)
                continue

            mode = (aspect.get('aspectConstraint', {}) or {}).get('aspectMode')
            options = [ov.get('localizedValue') for ov in (aspect.get('aspectValues') or [])] or []
            if mode == 'SELECTION_ONLY' and options:
                current_value = str(item_specifics.get(name, ''))
                if not any(current_value.lower() == str(option or '').lower() for option in options):
                    unresolved_required_aspects.append(aspect)

        ai_suggestions = (
            suggest_item_specifics_with_gemini(product_data, unresolved_required_aspects)
            if unresolved_required_aspects
            else {}
        )
        if ai_suggestions:
            required_names = {a.get('localizedAspectName') for a in required_aspects}
            for k, v in ai_suggestions.items():
                if k in required_names and (k not in item_specifics or str(item_specifics.get(k, '')).strip() == ""):
                    item_specifics[k] = v

        for aspect in taxonomy.get('aspects', []):
            name = aspect['localizedAspectName']   # exact eBay casing
            mode = (aspect.get('aspectConstraint', {}) or {}).get('aspectMode')
            required = (aspect.get('aspectConstraint', {}) or {}).get('aspectRequired', False)
            options = [ov.get('localizedValue') for ov in (aspect.get('aspectValues') or [])] or []

            if has_value_for(name):
                val = item_specifics[name]
                # If selection-only, validate our value against allowed options
                if mode == 'SELECTION_ONLY' and options:
                    if not any(str(val).lower() == (str(opt) or "").lower() for opt in options):
                        # Try AI suggestion override if available (only if required)
                        if required:
                            ai_val = ai_suggestions.get(name)
                            if ai_val and any(str(ai_val).lower() == (str(opt) or "").lower() for opt in options):
                                item_specifics[name] = ai_val
                                continue
                        io.log(f"'{name}' must be selected from allowed values.")
                        choice = io.prompt_choice(f"Select a value for '{name}'", options)
                        if choice:
                            item_specifics[name] = choice
                continue

            # Missing value handling
            if required:
                if mode == 'SELECTION_ONLY' and options:
                    # Prefer AI suggestion
                    ai_val = ai_suggestions.get(name)
                    if ai_val and any(str(ai_val).lower() == (str(opt) or "").lower() for opt in options):
                        item_specifics[name] = ai_val
                    else:
                        choice = io.prompt_choice(f"Select a value for required aspect '{name}'", options)
                        if choice:
                            item_specifics[name] = choice
                else:
                    ai_val = ai_suggestions.get(name)
                    if ai_val:
                        item_specifics[name] = ai_val
                    else:
                        # FREE_TEXT mode: provide taxonomy options as suggestions to help user type
                        suggestions = options if options else []
                        val = io.prompt_text(f"Please enter a value for '{name}':", default="", options=suggestions).strip()
                        if val:
                            item_specifics[name] = val
            else:
                # Optional aspect not provided: do NOT prompt user. Use AI suggestion if available; otherwise leave unset.
                ai_val = ai_suggestions.get(name)
                if ai_val:
                    # For SELECTION_ONLY, only set if AI suggestion matches allowed options
                    if mode == 'SELECTION_ONLY' and options:
                        if any(str(ai_val).lower() == (str(opt) or "").lower() for opt in options):
                            item_specifics[name] = ai_val
                    else:
                        item_specifics[name] = ai_val

        io.log("--- Finished Populating Item Specifics ---")
        return item_specifics

    except requests.exceptions.HTTPError as e:
        io.log(f"API Error fetching aspects: {e.response.text if getattr(e, 'response', None) else str(e)}")
        return {}
    except Exception as e:
        io.log(f"An unexpected error occurred: {e}")
        return {}


def set_seller_note(item_id, note, user_token, app_id, dev_id, cert_id, io: IOBridge | None = None):
    """
    Sets a private seller note on an existing eBay item using SetUserNotes.
    """
    io = io or IOBridge()
    io.log(f"Adding private note to Item ID: {item_id}")

    endpoint = "https://api.ebay.com/ws/api.dll"
    headers = {
        "X-EBAY-API-CALL-NAME": "SetUserNotes",
        "X-EBAY-API-SITEID": "3",
        "X-EBAY-API-APP-NAME": app_id,
        "X-EBAY-API-DEV-NAME": dev_id,
        "X-EBAY-API-CERT-NAME": cert_id,
        "X-EBAY-API-COMPATIBILITY-LEVEL": "967",
        "Content-Type": "text/xml"
    }

    # Escape the note text for XML safety
    escaped_note = note.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')

    xml_body = f"""<?xml version="1.0" encoding="utf-8"?>
    <SetUserNotesRequest xmlns="urn:ebay:apis:eBLBaseComponents">
      <RequesterCredentials>
        <eBayAuthToken>{user_token}</eBayAuthToken>
      </RequesterCredentials>
      <ItemID>{item_id}</ItemID>
      <Action>AddOrUpdate</Action>
      <NoteText>{escaped_note}</NoteText>
    </SetUserNotesRequest>
    """

    try:
        response = requests.post(endpoint, data=xml_body.encode('utf-8'), headers=headers)
        tree = ET.fromstring(response.content)
        namespace = '{urn:ebay:apis:eBLBaseComponents}'
        ack_el = tree.find(f'{namespace}Ack')
        ack = ack_el.text if ack_el is not None else "Unknown"

        if ack in ['Success', 'Warning']:
            io.log("Successfully added/updated the seller note.")
            return True
        io.log("Failed to add seller note.")
        for error in tree.findall(f'{namespace}Errors'):
            short_message_el = error.find(f'{namespace}ShortMessage')
            short_message = short_message_el.text if short_message_el is not None else ""
            if short_message:
                io.log(f"Error: {short_message}")
        return False
    except Exception as e:
        io.log(f"An unexpected error occurred while setting the seller note: {e}")
        return False


def get_seller_note(item_id, user_token, app_id, dev_id, cert_id, io: IOBridge | None = None) -> str | None:
    """Fetch the current private seller note for an item, or None if eBay won't say.

    eBay has no supported call that returns a note for a single item, and
    GetMyeBaySelling's ActiveList never includes PrivateNotes (verified against
    the live API), so an item that has not sold yet always looks note-less there.
    Notes *are* returned for items in SoldList, so that is checked instead.

    Returns the note text when eBay actually returns one, otherwise None
    ("unknown"). Callers must not treat None as "no note", because SetUserNotes
    replaces the whole note and existing text would be lost.
    """
    io = io or IOBridge()

    endpoint = "https://api.ebay.com/ws/api.dll"
    headers = {
        "X-EBAY-API-CALL-NAME": "GetMyeBaySelling",
        "X-EBAY-API-SITEID": "3",
        "X-EBAY-API-APP-NAME": app_id,
        "X-EBAY-API-DEV-NAME": dev_id,
        "X-EBAY-API-CERT-NAME": cert_id,
        "X-EBAY-API-COMPATIBILITY-LEVEL": "1349",
        "Content-Type": "text/xml",
    }
    namespace = '{urn:ebay:apis:eBLBaseComponents}'
    target_id = str(item_id).strip()

    page_number = 1
    total_pages = 1
    try:
        while page_number <= total_pages and page_number <= 20:
            xml_body = f"""<?xml version="1.0" encoding="utf-8"?>
    <GetMyeBaySellingRequest xmlns="urn:ebay:apis:eBLBaseComponents">
      <RequesterCredentials>
        <eBayAuthToken>{user_token}</eBayAuthToken>
      </RequesterCredentials>
      <SoldList>
        <Include>true</Include>
        <IncludeNotes>true</IncludeNotes>
        <DurationInDays>60</DurationInDays>
        <Pagination>
          <EntriesPerPage>200</EntriesPerPage>
          <PageNumber>{page_number}</PageNumber>
        </Pagination>
      </SoldList>
    </GetMyeBaySellingRequest>
    """
            response = requests.post(endpoint, data=xml_body.encode("utf-8"), headers=headers, timeout=60)
            tree = ET.fromstring(response.content)
            ack_el = tree.find(f'{namespace}Ack')
            ack = ack_el.text if ack_el is not None else "Unknown"
            if ack not in ['Success', 'Warning']:
                messages = [
                    (e.findtext(f'{namespace}LongMessage') or e.findtext(f'{namespace}ShortMessage') or "").strip()
                    for e in tree.findall(f'{namespace}Errors')
                ]
                io.log(f"Could not read seller note for Item ID {item_id}: {'; '.join(m for m in messages if m) or ack}")
                return None

            sold_list = tree.find(f'{namespace}SoldList')
            if sold_list is None:
                break
            for item in sold_list.iter(f'{namespace}Item'):
                if (item.findtext(f'{namespace}ItemID') or "").strip() != target_id:
                    continue
                note = (item.findtext(f'{namespace}PrivateNotes') or "").strip()
                if note:
                    return note

            pages_text = sold_list.findtext(f'{namespace}PaginationResult/{namespace}TotalNumberOfPages')
            try:
                total_pages = int(pages_text) if pages_text else 1
            except ValueError:
                total_pages = 1
            page_number += 1

        io.log(f"eBay does not expose the current seller note for Item ID {item_id} (no recent sales).")
        return None
    except Exception as e:
        io.log(f"Failed to fetch seller note for Item ID {item_id}: {e}")
        return None


def revise_inventory_quantity(item_id: str, new_quantity: int, user_token, app_id, dev_id, cert_id,
                              io: IOBridge | None = None) -> bool:
    """Set a listing's available quantity using ReviseInventoryStatus.

    Returns True on Success/Warning.
    """
    io = io or IOBridge()
    if not item_id:
        return False
    try:
        new_quantity = int(new_quantity)
    except Exception:
        return False
    if new_quantity < 0:
        return False

    endpoint = "https://api.ebay.com/ws/api.dll"
    headers = {
        "X-EBAY-API-CALL-NAME": "ReviseInventoryStatus",
        "X-EBAY-API-SITEID": "3",
        "X-EBAY-API-APP-NAME": app_id,
        "X-EBAY-API-DEV-NAME": dev_id,
        "X-EBAY-API-CERT-NAME": cert_id,
        "X-EBAY-API-COMPATIBILITY-LEVEL": "967",
        "Content-Type": "text/xml",
    }

    xml_body = f"""<?xml version=\"1.0\" encoding=\"utf-8\"?>
    <ReviseInventoryStatusRequest xmlns=\"urn:ebay:apis:eBLBaseComponents\">
      <RequesterCredentials>
        <eBayAuthToken>{user_token}</eBayAuthToken>
      </RequesterCredentials>
      <InventoryStatus>
        <ItemID>{item_id}</ItemID>
        <Quantity>{new_quantity}</Quantity>
      </InventoryStatus>
    </ReviseInventoryStatusRequest>
    """

    try:
        io.log(f"Revising inventory quantity for Item ID {item_id} to {new_quantity}…")
        response = requests.post(endpoint, data=xml_body.encode("utf-8"), headers=headers)
        tree = ET.fromstring(response.content)
        namespace = '{urn:ebay:apis:eBLBaseComponents}'
        ack_el = tree.find(f'{namespace}Ack')
        ack = ack_el.text if ack_el is not None else "Unknown"
        if ack in ['Success', 'Warning']:
            io.log("Successfully revised inventory quantity.")
            return True
        io.log("Failed to revise inventory quantity.")
        for error in tree.findall(f'{namespace}Errors'):
            short_message_el = error.find(f'{namespace}ShortMessage')
            long_message_el = error.find(f'{namespace}LongMessage')
            short_message = short_message_el.text if short_message_el is not None else ""
            long_message = long_message_el.text if long_message_el is not None else ""
            if short_message or long_message:
                io.log(f"Error: {short_message} - {long_message}")
        return False
    except Exception as e:
        io.log(f"An unexpected error occurred while revising inventory quantity: {e}")
        return False


def get_item_available_quantity(item_id: str, user_token, app_id, dev_id, cert_id, io: IOBridge | None = None) -> int | None:
    """Fetch the current best-effort available quantity for a listing.

    Uses Trading API GetItem, and computes available quantity as:
      max(0, Quantity - SellingStatus.QuantitySold)

    Returns None if it can't be determined.
    NOTE: For multi-variation listings, this returns the top-level Quantity (if present),
    which may not reflect per-variation inventory. In that case we return None so the caller
    can decide how to proceed.
    """
    io = io or IOBridge()
    if not item_id:
        return None

    endpoint = "https://api.ebay.com/ws/api.dll"
    headers = {
        "X-EBAY-API-CALL-NAME": "GetItem",
        "X-EBAY-API-SITEID": "3",
        "X-EBAY-API-APP-NAME": app_id,
        "X-EBAY-API-DEV-NAME": dev_id,
        "X-EBAY-API-CERT-NAME": cert_id,
        "X-EBAY-API-COMPATIBILITY-LEVEL": "967",
        "Content-Type": "text/xml",
    }

    xml_body = f"""<?xml version=\"1.0\" encoding=\"utf-8\"?>
    <GetItemRequest xmlns=\"urn:ebay:apis:eBLBaseComponents\">
      <RequesterCredentials>
        <eBayAuthToken>{user_token}</eBayAuthToken>
      </RequesterCredentials>
      <ItemID>{item_id}</ItemID>
      <DetailLevel>ReturnAll</DetailLevel>
    </GetItemRequest>
    """

    try:
        io.log(f"Fetching current quantity for Item ID {item_id}…")
        response = requests.post(endpoint, data=xml_body.encode("utf-8"), headers=headers)
        tree = ET.fromstring(response.content)
        namespace = '{urn:ebay:apis:eBLBaseComponents}'
        ack_el = tree.find(f'{namespace}Ack')
        ack = ack_el.text if ack_el is not None else "Unknown"
        if ack not in ['Success', 'Warning']:
            for error in tree.findall(f'{namespace}Errors'):
                short_message_el = error.find(f'{namespace}ShortMessage')
                long_message_el = error.find(f'{namespace}LongMessage')
                short_message = short_message_el.text if short_message_el is not None else ""
                long_message = long_message_el.text if long_message_el is not None else ""
                if short_message or long_message:
                    io.log(f"GetItem error: {short_message} - {long_message}")
            return None

        # If variations exist, don't guess which variation to adjust.
        variations_el = tree.find(f'.//{namespace}Variations')
        if variations_el is not None and list(variations_el):
            io.log("Item appears to have variations; skipping auto quantity increase (needs variation match).")
            return None

        qty_el = tree.find(f'.//{namespace}Quantity')
        sold_el = tree.find(f'.//{namespace}SellingStatus/{namespace}QuantitySold')

        if qty_el is None or qty_el.text is None:
            return None

        try:
            qty = int(qty_el.text)
        except Exception:
            return None

        sold = 0
        if sold_el is not None and sold_el.text:
            try:
                sold = int(sold_el.text)
            except Exception:
                sold = 0

        return max(0, qty - sold)
    except Exception as e:
        io.log(f"An unexpected error occurred while fetching item quantity: {e}")
        return None


def increase_listing_quantity(item_id: str, delta_qty: int, user_token, app_id, dev_id, cert_id,
                             io: IOBridge | None = None) -> tuple[bool, int | None, int | None]:
    """Increase an existing listing's available quantity by delta_qty.

    Returns (success, old_available_qty, new_available_qty).

    If current quantity cannot be determined, returns (False, None, None).
    """
    io = io or IOBridge()
    try:
        delta_qty = int(delta_qty)
    except Exception:
        return False, None, None
    if delta_qty <= 0:
        return False, None, None

    current_avail = get_item_available_quantity(item_id, user_token, app_id, dev_id, cert_id, io)
    if current_avail is None:
        return False, None, None
    new_avail = current_avail + delta_qty
    ok = revise_inventory_quantity(item_id, new_avail, user_token, app_id, dev_id, cert_id, io)
    return ok, current_avail, new_avail


FIXED_FEE = float(os.getenv("EBAY_FIXED_FEE", "0.72"))


def calculate_ebay_fee(item_price):
    """
    Calculates the eBay selling fee using the global FIXED_FEE.

    Args:
        item_price (float): The final selling price of the item.

    Returns:
        float: The total calculated fee.
    """
    if item_price <= 0:
        return FIXED_FEE

    if item_price <= 300:
        variable_fee = item_price * 0.04
    else:
        tier_1_fee = 300 * 0.04
        portion_in_tier_2 = min(item_price, 4000) - 300
        tier_2_fee = portion_in_tier_2 * 0.02
        variable_fee = tier_1_fee + tier_2_fee

    return FIXED_FEE + variable_fee


def find_minimum_price(target_total):
    """
    Finds the minimum item price 'y' such that y + calculate_ebay_fee(y) >= target_total.
    This function uses the global FIXED_FEE.

    Args:
        target_total (float): The desired minimum total sum.

    Returns:
        float: The calculated minimum original item price.
    """
    # The crossover target where the price might exceed £300, dependent on the fixed fee.
    # Calculated from: 300 + fee(300) = 300 + (FIXED_FEE + 300 * 0.04) = 312 + FIXED_FEE
    crossover_target = 312 + FIXED_FEE

    # Get an initial estimate for the price based on the fee tier
    if target_total > crossover_target:
        # Tier 2 equation: y = (x - (FIXED_FEE + 6)) / 1.02
        # The constant part of the tier 2 fee is FIXED_FEE + (300*0.04) - (300*0.02) = FIXED_FEE + 6
        tier_2_base_fee = FIXED_FEE + 6
        initial_estimate = (target_total - tier_2_base_fee) / 1.02
    else:
        # Tier 1 equation: y = (x - FIXED_FEE) / 1.04
        initial_estimate = (target_total - FIXED_FEE) / 1.04

    # Start searching from the price rounded down to the nearest penny
    current_price = int(initial_estimate * 100) / 100.0

    # Iteratively increase the price by one penny until the total is met or exceeded
    while True:
        fee = calculate_ebay_fee(current_price)

        if current_price + fee >= target_total:
            return current_price

        current_price += 0.01

        # Safety break to prevent potential infinite loops
        if current_price > target_total:
            raise RuntimeError("Could not find a suitable price.")
