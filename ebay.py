# ebay.py
from __future__ import annotations
import json
import os
import re
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests
from typing import Dict, Any
from dotenv import load_dotenv
from ui_bridge import IOBridge
from CentralFunctions import (
    categoryTreeID,
    categoryID,
    get_item_specifics,
    set_seller_note,
    get_seller_note,
    increase_listing_quantity,
    find_minimum_price,
    map_one_dict,
)
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

load_dotenv()

OPEN_LISTING_PAGE = os.getenv("OPEN_LISTING_PAGE", "edit").strip().lower()
EBAY_MEDIA_IMAGE_ENDPOINT = "https://apim.ebay.com/commerce/media/v1_beta/image/create_image_from_url"
EBAY_MEDIA_REQUEST_TIMEOUT_SECONDS = 60
EBAY_IMAGE_UPLOAD_WORKERS = 8
# eBay's image fetcher intermittently fails to download valid Amazon images
# (error 190204), especially when many are requested at once. Retry with backoff.
EBAY_IMAGE_UPLOAD_RETRY_DELAYS = (2.0, 5.0)
_RETRYABLE_EBAY_IMAGE_ERROR_IDS = ("190204",)


class EbayImageHostingError(RuntimeError):
    """Raised when an image cannot be copied to eBay Picture Services."""

    def __init__(self, message: str, source_url: str, retryable: bool = False):
        super().__init__(message)
        self.source_url = source_url
        self.retryable = retryable


def _is_ebay_hosted_image_url(url: str) -> bool:
    """Return whether a URL already points at eBay's image CDN."""
    try:
        hostname = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return hostname == "ebayimg.com" or hostname.endswith(".ebayimg.com")


def _ebay_rest_error_message(response: requests.Response) -> str:
    """Extract an actionable message from an eBay REST API error response."""
    try:
        payload = response.json()
    except (ValueError, TypeError):
        payload = None

    messages = []
    if isinstance(payload, dict):
        errors = payload.get("errors", [])
        if isinstance(errors, dict):
            errors = [errors]
        if isinstance(errors, list):
            for error in errors:
                if not isinstance(error, dict):
                    continue
                message = error.get("longMessage") or error.get("message")
                if message:
                    error_id = error.get("errorId")
                    messages.append(f"{message} (error {error_id})" if error_id else str(message))

        fallback = payload.get("error_description") or payload.get("message")
        if fallback and not messages:
            messages.append(str(fallback))

    if messages:
        return "; ".join(messages)

    text = str(getattr(response, "text", "") or "").strip()
    return text[:500] if text else f"HTTP {response.status_code}"


def _upload_image_to_ebay(source_url: str, user_token: str) -> str:
    """Copy one externally hosted image to EPS, retrying transient failures."""
    if _is_ebay_hosted_image_url(source_url):
        return source_url

    attempts = len(EBAY_IMAGE_UPLOAD_RETRY_DELAYS) + 1
    for attempt in range(attempts):
        try:
            return _upload_image_to_ebay_once(source_url, user_token)
        except EbayImageHostingError as exc:
            retryable = getattr(exc, "retryable", False)
            if not retryable or attempt >= attempts - 1:
                if attempt:
                    raise EbayImageHostingError(
                        f"{exc} (after {attempt + 1} attempts)", source_url
                    ) from exc
                raise
            time.sleep(EBAY_IMAGE_UPLOAD_RETRY_DELAYS[attempt])
    raise EbayImageHostingError("eBay Picture Services upload failed.", source_url)


def _upload_image_to_ebay_once(source_url: str, user_token: str) -> str:
    """Single attempt to copy one externally hosted image to EPS."""
    headers = {
        "Authorization": f"Bearer {user_token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    try:
        response = requests.post(
            EBAY_MEDIA_IMAGE_ENDPOINT,
            headers=headers,
            json={"imageUrl": source_url},
            timeout=EBAY_MEDIA_REQUEST_TIMEOUT_SECONDS,
        )
    except requests.RequestException as exc:
        raise EbayImageHostingError(
            f"Could not contact eBay Picture Services: {exc}", source_url, retryable=True
        ) from exc

    if response.status_code != 201:
        detail = _ebay_rest_error_message(response)
        retryable = (
            response.status_code == 429
            or response.status_code >= 500
            or any(error_id in detail for error_id in _RETRYABLE_EBAY_IMAGE_ERROR_IDS)
        )
        raise EbayImageHostingError(
            f"eBay Picture Services rejected the image: {detail}",
            source_url,
            retryable=retryable,
        )

    try:
        payload = response.json()
    except (ValueError, TypeError) as exc:
        raise EbayImageHostingError(
            "eBay Picture Services returned an invalid response.",
            source_url,
        ) from exc

    ebay_url = payload.get("imageUrl") if isinstance(payload, dict) else None
    if not isinstance(ebay_url, str) or not _is_ebay_hosted_image_url(ebay_url):
        raise EbayImageHostingError(
            "eBay Picture Services did not return an eBay-hosted image URL.",
            source_url,
        )
    return ebay_url.strip()


def _host_images_on_ebay(source_urls: list[str], user_token: str, io: IOBridge) -> dict[str, str]:
    """Upload distinct source URLs to EPS and return source-to-eBay URL mappings.

    An image that still fails after retries is logged (with its URL and eBay's
    reason) and left out of the mapping, so one bad image does not abort the
    whole listing. Callers decide whether the remaining images are sufficient.
    """
    distinct_urls = list(dict.fromkeys(source_urls))
    mapping: dict[str, str] = {}
    total = len(distinct_urls)
    if not total:
        return mapping

    worker_count = min(EBAY_IMAGE_UPLOAD_WORKERS, total)
    io.log(
        f"Copying {total} image(s) to eBay Picture Services "
        f"with {worker_count} parallel upload(s)…"
    )
    failed: list[str] = []
    with ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="ebay-image") as executor:
        futures = {
            executor.submit(_upload_image_to_ebay, source_url, user_token): source_url
            for source_url in distinct_urls
        }
        completed = 0
        try:
            for future in as_completed(futures):
                source_url = futures[future]
                try:
                    mapping[source_url] = future.result()
                except EbayImageHostingError as exc:
                    failed.append(source_url)
                    io.log(f"WARNING: Skipping image {source_url} — {exc}")
                    continue
                completed += 1
                io.log(f"Hosted {completed}/{total} image(s) on eBay…")
        except Exception:
            for pending in futures:
                pending.cancel()
            raise

    if failed:
        io.log(f"{len(mapping)}/{total} image(s) hosted by eBay; {len(failed)} skipped.")
    else:
        io.log(f"All {total} image(s) are hosted by eBay.")
    return mapping


def _description_image_urls(html: str) -> list[str]:
    """Collect externally hosted image sources from listing-description HTML."""
    if not html:
        return []
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    urls = []
    for image in soup.find_all("img"):
        source_url = str(image.get("src", "") or "").strip()
        if re.match(r"^https://", source_url, re.IGNORECASE):
            urls.append(source_url)
    return list(dict.fromkeys(urls))


def _ebay_description_image_url(url: str) -> str:
    """Return a high-resolution (up to 1600px) eBay CDN URL for HTML descriptions.

    eBay Picture Services (`create_image_from_url`) often returns a 400px-500px
    default URL (`/.../z/<HASH>/$_1.JPG?set_id=8800005007` or `/images/g/<HASH>/s-l500.jpg`).
    While `<PictureURL>` in `AddItem` expects the raw EPS URL, embedding that URL
    directly inside `<Description>` `<img src="...">` renders a small thumbnail.
    Upgrading to `/images/g/<HASH>/s-l1600.<ext>` serves up to 1600px cleanly.
    """
    u = (url or "").strip()
    if not u or not _is_ebay_hosted_image_url(u):
        return u

    legacy_match = re.match(
        r"^(https?://[^/]+)/00/s/[^/]+/z/(?P<hash>[^/?#]+)/\$_\d+\.(?P<ext>[A-Za-z0-9]+)(?:[?#].*)?$",
        u,
        re.IGNORECASE,
    )
    if legacy_match:
        host = legacy_match.group(1)
        img_hash = legacy_match.group("hash")
        ext = legacy_match.group("ext").lower()
        if ext == "jpeg":
            ext = "jpg"
        return f"{host}/images/g/{img_hash}/s-l1600.{ext}"

    def _upgrade_sl(match: re.Match) -> str:
        prefix = match.group(1)
        size = int(match.group(2))
        return f"{prefix}{max(size, 1600)}"

    return re.sub(
        r"(/images/g/[^/?#]+/s-l)(\d+)(?=\.[A-Za-z0-9]+(?:[?#]|$))",
        _upgrade_sl,
        u,
        count=1,
        flags=re.IGNORECASE,
    )


def _replace_description_image_urls(html: str, hosted_urls: dict[str, str]) -> str:
    """Replace description image sources with high-res eBay CDN URLs and discard external sources."""
    if not html:
        return html
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    for image in list(soup.find_all("img")):
        source_url = str(image.get("src", "") or "").strip()
        ebay_url = hosted_urls.get(source_url)
        if ebay_url:
            image["src"] = _ebay_description_image_url(ebay_url)
            # Prevent lazy-loading/srcset attributes from retaining an Amazon URL.
            for attribute in ("srcset", "data-src", "data-old-hires", "data-a-dynamic-image"):
                image.attrs.pop(attribute, None)
        elif _is_ebay_hosted_image_url(source_url):
            image["src"] = _ebay_description_image_url(source_url)
            for attribute in ("srcset", "data-src", "data-old-hires", "data-a-dynamic-image"):
                image.attrs.pop(attribute, None)
        else:
            # Do not leave an externally hosted image in the final eBay description.
            image.extract()
    return "".join(str(child) for child in soup.contents).strip()


def _build_listing_open_url(item_id: str) -> str:
    item_id = str(item_id).strip()
    if OPEN_LISTING_PAGE == "view":
        return f"https://www.ebay.co.uk/itm/{item_id}"
    return f"https://www.ebay.co.uk/sl/list?mode=ReviseItem&itemId={item_id}&ReturnURL=https%3A%2F%2Fwww.ebay.co.uk%2Fsh%2Flst%2Factive%3Foffset%3D0"


# Helper: choose the most actionable part of an eBay error message
def _choose_error_message(short: str, long: str) -> str:
    """
    Prefer the more detailed/last part of the error. Strategy:
    - If long exists and is different, prefer long.
    - If combined (short + ' - ' + long) contains ' - ', take the last segment.
    - Otherwise fall back to the last sentence (split on .!?), trim and return.
    """
    s = (short or "").strip()
    l = (long or "").strip()
    combined = " - ".join([p for p in [s, l] if p])
    # If combined contains ' - ' prefer the last segment
    if ' - ' in combined:
        candidate = combined.split(' - ')[-1].strip()
    else:
        candidate = combined or s or l
    # If candidate contains multiple sentences, prefer the last non-empty sentence
    sentences = re.split(r'[.!?]\s*', candidate)
    for sent in reversed(sentences):
        if sent and sent.strip():
            return sent.strip()
    return candidate


# Helper: detect a missing item specific field from a message
def _detect_missing_field(message: str) -> str | None:
    """
    Try multiple patterns to extract the missing field name, returning the field if found.
    """
    if not message:
        return None
    m = re.search(r"item specific\s+(?P<field>[A-Za-z0-9 _-]+)\s+is missing", message, re.IGNORECASE)
    if m:
        return m.group('field').strip()
    m = re.search(r"^The item specific (?P<field>[A-Za-z0-9 _-]+) is missing", message, re.IGNORECASE)
    if m:
        return m.group('field').strip()
    m = re.search(r"Add (?P<field>[A-Za-z0-9 _-]+) to this listing", message, re.IGNORECASE)
    if m:
        return m.group('field').strip()
    m = re.search(r"(?P<field>[A-Za-z0-9 _-]+) is required", message, re.IGNORECASE)
    if m:
        return m.group('field').strip()
    # Try a looser heuristic: look for "Type" or "Brand" capitalised words often used for specifics
    m = re.search(r"\b(Type|Brand|Model|Colour|Color|Size|Material|Condition)\b", message, re.IGNORECASE)
    if m:
        return m.group(0).strip()
    return None


def _parse_duplicate_listing_item_id(errors: list[dict]) -> str | None:
    """Best-effort extraction of the *existing* eBay ItemID from a duplicate listing policy error."""
    hay = "\n".join(
        [str(e.get("short", "") or "") + "\n" + str(e.get("long", "") or "") for e in (errors or [])]
    )
    if not hay.strip():
        return None

    # Common pattern in the message: "... (287289972584)."
    m = re.search(r"\((\d{9,15})\)", hay)
    if m:
        return m.group(1)

    # Sometimes: "Item ID: 123..." or "itemId=123..."
    m = re.search(r"\bitem\s*id\b\s*[:#]?\s*(\d{9,15})", hay, re.IGNORECASE)
    if m:
        return m.group(1)
    m = re.search(r"itemId=(\d{9,15})", hay, re.IGNORECASE)
    if m:
        return m.group(1)

    # Fallback: pick a long-ish digit run near 'already have on eBay'
    m = re.search(r"already have on ebay[^\d]*(\d{9,15})", hay, re.IGNORECASE)
    if m:
        return m.group(1)
    return None


def _logged_seller_note_history(item_id: str) -> str | None:
    """Rebuild an item's note from local listing logs (fallback when eBay can't be read).

    Returns the distinct notes recorded for this item in listing order, or None if
    the item never appears in the log.
    """
    log_path = Path("logs") / "listings.jsonl"
    item_id = str(item_id or "").strip()
    if not item_id or not log_path.exists():
        return None
    notes: list[str] = []
    found = False
    try:
        with log_path.open("r", encoding="utf-8") as handle:
            for line in handle:
                if item_id not in line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                found = True
                note = str(record.get("seller_note") or "").strip()
                if note and note not in notes:
                    notes.append(note)
    except OSError:
        return None
    return "\n".join(notes) if found else None


def _handle_duplicate_listing(
    *,
    io: IOBridge,
    existing_item_id: str | None,
    attempted_qty: int,
    attempted_note: str,
    user_token: str,
    app_id: str,
    dev_id: str,
    cert_id: str,
) -> Dict[str, Any]:
    """Prompt for how to resolve a duplicate listing policy error.

    Options:
      - Skip (do nothing)
      - Increase quantity only
      - Append note only
      - Increase quantity + append note
    """
    if not existing_item_id:
        existing_item_id = io.prompt_text(
            "Duplicate listing detected, but existing Item ID could not be parsed. Enter existing eBay Item ID (or blank to skip):",
            default="",
        ).strip()
        if not existing_item_id:
            return {"ok": True, "result": "duplicate_skipped", "existing_item_id": None}

    # Ask once per duplicate
    choice = io.prompt_choice(
        f"Duplicate listing detected. Existing eBay ItemID: {existing_item_id}.\nChoose what to do:",
        [
            "Skip (do not list)",
            "Increase existing listing quantity only",
            "Append note to existing listing only",
            "Increase quantity + append note",
            "Cancel",
        ],
    )

    if choice in (None, "Cancel"):
        return {"ok": False, "error": "duplicate_cancelled", "existing_item_id": existing_item_id}
    if choice == "Skip (do not list)":
        io.log(f"Skipping duplicate listing; leaving existing item {existing_item_id} unchanged.")
        return {"ok": True, "result": "duplicate_skipped", "existing_item_id": existing_item_id}

    do_qty = choice in ("Increase existing listing quantity only", "Increase quantity + append note")
    do_note = choice in ("Append note to existing listing only", "Increase quantity + append note")

    success_qty = None
    success_note = None
    updated_quantity = None
    updated_note = None

    if do_qty:
        ok, old_qty, new_qty = increase_listing_quantity(
            existing_item_id,
            attempted_qty,
            user_token,
            app_id,
            dev_id,
            cert_id,
            io,
        )
        success_qty = ok
        if ok:
            updated_quantity = new_qty
            io.log(f"Quantity increased for {existing_item_id}: {old_qty} -> {new_qty} (+{attempted_qty}).")
        else:
            io.log(
                f"Could not automatically increase quantity for {existing_item_id} by {attempted_qty}. "
                f"(This may be a variations listing, or quantity could not be fetched.)"
            )

    if do_note and attempted_note:
        new_note = attempted_note.strip()
        existing_note = get_seller_note(existing_item_id, user_token, app_id, dev_id, cert_id, io)
        if existing_note is None:
            existing_note = _logged_seller_note_history(existing_item_id)
            if existing_note is not None:
                io.log("Using the note history saved in logs/listings.jsonl instead.")
        if existing_note is None:
            # Never overwrite a note we could not read: SetUserNotes replaces the whole note.
            success_note = False
            io.log(
                f"WARNING: Seller note NOT changed on {existing_item_id} because its current note could not be read. "
                f"Add this manually: {new_note}"
            )
        else:
            existing_lines = [line.strip() for line in existing_note.splitlines() if line.strip()]
            if new_note in existing_lines:
                io.log(f"Seller note on {existing_item_id} already contains: {new_note}")
                success_note = True
            else:
                updated_note = (existing_note.rstrip() + "\n" + new_note).strip() if existing_note else new_note
                success_note = set_seller_note(existing_item_id, updated_note, user_token, app_id, dev_id, cert_id, io)
                if success_note:
                    io.log(f"Seller note on {existing_item_id} is now: {updated_note!r}")

    io.open_url(_build_listing_open_url(existing_item_id))

    return {
        "ok": True,
        "result": "duplicate_handled",
        "existing_item_id": existing_item_id,
        "quantity_updated": bool(success_qty) if success_qty is not None else False,
        "note_appended": bool(success_note) if success_note is not None else False,
        "updated_quantity": updated_quantity,
    }


BANNED_PHRASES = [
    r"warrant(?:y|ies)",
    r"customer support",
    r"customer service",
    r"contact us",
    r"amazon",
]
_BANNED_RE = re.compile(
    r"(?i)(" + "|".join([fr"\b{p}\b" if p.isalpha() else p for p in BANNED_PHRASES]) + r")"
)

# Rough sentence splitter: splits on ., !, ? followed by whitespace.
# Keeps punctuation attached to the sentence.
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")


def _sanitize_text_block(text: str) -> str:
    """
    Remove any sentence that contains a banned phrase.
    Works on plain text; if simple HTML is present, it still removes any matching sentences heuristically.
    """
    if not text:
        return text or ""
    # Quick accept: if nothing matches, return original to avoid mangling spacing.
    if not _BANNED_RE.search(text):
        return text

    # Split into sentences, filter, and rejoin with a single space.
    parts = _SENTENCE_SPLIT_RE.split(text.strip())
    kept = [s for s in parts if not _BANNED_RE.search(s)]
    return " ".join(kept).strip()


def sanitize_description_html(html_str: str) -> str:
    if not html_str:
        return ""
    try:
        from bs4 import BeautifulSoup, NavigableString
        soup = BeautifulSoup(html_str, "html.parser")

        # A table row is a single fact, even when its label and value are split
        # across several cells/text nodes. Remove the complete row if any of its
        # visible text contains a banned phrase instead of leaving orphaned cells.
        for row in list(soup.find_all("tr")):
            if _BANNED_RE.search(row.get_text(" ", strip=True)):
                row.decompose()
        
        # We find all NavigableString elements
        for text_node in list(soup.find_all(string=True)):
            # Ignore comments or text node that is just whitespace
            if not isinstance(text_node, NavigableString) or not text_node.strip():
                continue
            
            # Check if the text matches the banned regex
            if _BANNED_RE.search(text_node):
                # Split text into sentences
                parts = _SENTENCE_SPLIT_RE.split(text_node)
                kept = [s for s in parts if not _BANNED_RE.search(s)]
                # Rejoin the sentences
                new_text = " ".join(kept).strip()
                # If the kept text is empty, we can extract (remove) the text node
                if not new_text:
                    text_node.extract()
                else:
                    # Replace the text of the node
                    text_node.replace_with(new_text)
                    
        # Clean up empty parent tags if they ended up empty after stripping text
        # e.g., if a <span> or <p> has no children/text left, but keep tags wrapping media/br
        for _ in range(3):
            for tag in list(soup.find_all(True)):
                if tag.name in ['br', 'img']:
                    continue
                if not tag.contents:
                    tag.extract()
                    continue
                # If tag contains only whitespace text nodes (no visible content, no images, no brs)
                has_visible_media = tag.find(['img', 'br']) is not None
                if not has_visible_media and not tag.get_text(strip=True):
                    tag.extract()

        return "".join([str(c) for c in soup.contents]).strip()
    except Exception:
        return html_str


def _extract_image_width_hint(url: str) -> int | None:
    """Extract intended display width from Amazon image URL modifiers when available."""
    if not url:
        return None
    m = re.search(r"_S[XLY](\d+)_", url, re.IGNORECASE)
    if m:
        return int(m.group(1))
    m = re.search(r"_SR(\d+),(\d+)_", url, re.IGNORECASE)
    if m:
        return int(m.group(1))
    m = re.search(r"__CR\d+,\d+,(\d+),(\d+)_", url, re.IGNORECASE)
    if m:
        return int(m.group(1))
    return None


def format_product_description_html(html_str: str) -> str:
    """Ensure product description images have responsive block/column inline styles.

    This normalizes legacy/unformatted description HTML (such as pre-scraped JSON
    files with bare `<img>` tags separated by whitespace) so full-width A+ banners
    stack vertically edge-to-edge instead of rendering side-by-side as small inline
    images, while remaining idempotent on already-styled HTML from `amazon.py`.
    """
    if not html_str or "<img" not in html_str.lower():
        return html_str
    try:
        from bs4 import BeautifulSoup, NavigableString, Tag

        soup = BeautifulSoup(html_str, "html.parser")
        placeholder_tokens = ("grey-pixel.gif", "spacer.gif", "transparent-pixel", "1x1")

        def _is_placeholder(u: str) -> bool:
            low = (u or "").strip().lower()
            return (not low) or low.startswith("data:") or any(t in low for t in placeholder_tokens)

        for img in list(soup.find_all("img")):
            src = (img.get("src") or "").strip()
            if _is_placeholder(src):
                fallback = (
                    img.get("data-src")
                    or img.get("data-lazy-src")
                    or img.get("data-src-la")
                    or img.get("data-a-lazy-src")
                    or img.get("data-old-hires")
                    or ""
                ).strip()
                if fallback.startswith("//"):
                    fallback = "https:" + fallback
                if fallback and not _is_placeholder(fallback) and re.match(r"^https?://", fallback, re.IGNORECASE):
                    src = fallback
                    img["src"] = src
                else:
                    img.extract()
                    continue

            existing_style = (img.get("style") or "").strip()
            if "display" in existing_style.lower():
                continue

            in_flex_col = any(
                "flex:" in (anc.get("style") or "").lower()
                for anc in img.parents
                if isinstance(anc, Tag) and anc.name == "div"
            )
            if in_flex_col:
                img["style"] = "display: block; max-width: 100%; height: auto; margin: 0 auto;"
            else:
                w_hint = _extract_image_width_hint(src)
                if w_hint is None or w_hint >= 900:
                    img["style"] = "display: block; width: 100%; max-width: 100%; height: auto; margin: 0 auto;"
                else:
                    img["style"] = "display: block; max-width: 100%; height: auto; margin: 12px auto;"

        if not soup.find("img"):
            return "".join(str(c) for c in soup.contents).strip()

        # Unwrap unstyled image-only <p> tags outside flex columns so <p> margins don't split stacked banners
        for p in list(soup.find_all("p")):
            if p.get("style"):
                continue
            if p.find("img") and not p.get_text(strip=True) and not p.find("br"):
                in_flex_col = any(
                    "flex:" in (anc.get("style") or "").lower()
                    for anc in p.parents
                    if isinstance(anc, Tag) and anc.name == "div"
                )
                if not in_flex_col:
                    p.unwrap()

        # Prune empty inline/block tags (e.g. stray <span></span> between images)
        for _ in range(2):
            for tag in list(soup.find_all(True)):
                if tag.name in ("img", "br"):
                    continue
                if not tag.find(["img", "br"]) and not tag.get_text(strip=True):
                    tag.extract()

        # Remove pure-whitespace text nodes between adjacent block/image siblings
        block_like = {"div", "p", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "table", "img"}
        for text_node in list(soup.find_all(string=True)):
            if isinstance(text_node, NavigableString) and not text_node.strip():
                prev_sib = text_node.previous_sibling
                next_sib = text_node.next_sibling
                prev_is_block = prev_sib is None or (isinstance(prev_sib, Tag) and prev_sib.name in block_like)
                next_is_block = next_sib is None or (isinstance(next_sib, Tag) and next_sib.name in block_like)
                if prev_is_block and next_is_block:
                    text_node.extract()

        has_max_width_wrapper = any(
            "max-width" in (d.get("style") or "").lower()
            for d in soup.find_all("div", recursive=False)
        )
        if not has_max_width_wrapper:
            hints = [
                w for w in (_extract_image_width_hint(im.get("src") or "") for im in soup.find_all("img"))
                if w is not None
            ]
            if (
                not hints
                or max(hints) >= 1200
                or sum(1 for w in hints if 600 <= w <= 850) >= 2
            ):
                max_w = 1464
            else:
                max_w = 970

            top_nodes = [n for n in list(soup.contents) if not (isinstance(n, NavigableString) and not n.strip())]
            leading_header_html = ""
            if (
                top_nodes
                and isinstance(top_nodes[0], Tag)
                and top_nodes[0].name in ("h1", "h2", "h3", "h4", "h5", "h6")
                and top_nodes[0].get_text(strip=True).lower() in ("product description", "description")
            ):
                leading_header_html = str(top_nodes[0])
                top_nodes = top_nodes[1:]

            body_inner = "".join(str(n) for n in top_nodes).strip()
            if body_inner:
                return f'{leading_header_html}<div style="max-width: {max_w}px; margin: 0 auto;">{body_inner}</div>'

        return "".join(str(c) for c in soup.contents).strip()
    except Exception:
        return html_str


def esc_xml(s: str) -> str:
    return (s or "").replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')


def _list_on_ebay_impl(data: Dict[str, Any], io: IOBridge) -> Dict[str, Any]:
    io.log("Preparing eBay listing payload…")

    amazon_open = False

    raw_title = data.get('Title', 'N/A')
    # Preserve the full title for the HTML description, but keep a cropped
    # version (80 chars) for the eBay <Title> field which has length limits.
    full_title = raw_title or 'N/A'
    if len(full_title) > 80:
        cropped_title = full_title[:80]
    else:
        cropped_title = full_title
    title_for_ebay = esc_xml(cropped_title)
    title_for_description = esc_xml(full_title)
    tempDeal_variable = bool(data.get('tempDeal', False))

    if full_title == 'N/A':
        amazonUrl = data.get("URL", "Unknown")
        if amazonUrl != "Unknown":
            io.open_url(amazonUrl)
            amazon_open = True
        entered_title = io.prompt_text('What is the title:', default="").strip()
        full_title = entered_title or full_title
        # update cropped/escaped versions
        if len(full_title) > 80:
            cropped_title = full_title[:80]
        else:
            cropped_title = full_title
        title_for_ebay = esc_xml(cropped_title)
        title_for_description = esc_xml(full_title)

    try:
        price_variable = float(data.get('Price', -1.0))
    except Exception:
        price_variable = -1.0

    if price_variable == -1.0:
        if not amazon_open:
            amazonUrl = data.get("URL", "Unknown")
            if amazonUrl != "Unknown":
                io.open_url(amazonUrl)
                amazon_open = True
        entered = io.prompt_text("What is the price:", default="").strip()
        try:
            price_variable = float(entered)
        except Exception:
            price_variable = -1.0

    if price_variable <= 0:
        message = "No valid price was found on Amazon or entered, so the item was not listed."
        io.log(f"Listing stopped: {message}")
        return {"ok": False, "error": "missing_price", "message": message}

    discount_value = data.get('discount_value', -1.0)
    try:
        discount_value_variable = float(discount_value)
    except (TypeError, ValueError):
        discount_value_variable = -1.0
    discount_type_variable = data.get("discount_type", "percentage")

    if discount_value_variable != -1.0:
        if discount_type_variable == "percentage":
            price_variable = price_variable - (price_variable * discount_value_variable)
        elif discount_type_variable == "fixed":
            price_variable = price_variable - discount_value_variable

    # Ensure Amazon page is open before manual price adjustments (<6 etc)
    if not amazon_open:
        amazonUrl = data.get("URL", "Unknown")
        if amazonUrl != "Unknown":
            io.open_url(amazonUrl)
            amazon_open = True

    if price_variable > 6:
        price_variable -= 1
    elif 0 < price_variable < 6:
        # Price is small — ask how much to take off (original behavior).
        # Include the sell price suggestion in brackets (formatted to 2 decimals).
        suggested = f"{price_variable:.2f}"
        prompt = f"Price is less than £6, what should we take off? (Currently at: £{suggested})"
        off = io.prompt_text(prompt, default="0").strip()
        try:
            price_variable -= float(off)
            # Round to 2 decimals to keep prices neat
            price_variable = round(price_variable, 2)
        except Exception:
            # ignore invalid input and leave price_variable as-is
            pass

    if os.getenv("SELLER_PAY_FEE", "false").lower() == "true":
        price_variable = find_minimum_price(price_variable)

    # Quantity & Seller note (prefer JSON if present)
    try:
        ebayQuantity = int(data.get('quantity', 1))
    except Exception:
        qtxt = io.prompt_text("What is the quantity:", default="1").strip()
        try:
            ebayQuantity = int(qtxt)
        except Exception:
            ebayQuantity = 1
    seller_note = str(data.get('sellerNote', '') or "").strip()

    raw_image_urls = data.get('imageUrls', []) or []
    if isinstance(raw_image_urls, str):
        raw_image_urls = [raw_image_urls]
    elif not isinstance(raw_image_urls, (list, tuple)):
        raw_image_urls = []

    image_urls_array = []
    seen_image_urls = set()
    for value in raw_image_urls:
        if not isinstance(value, str):
            continue
        url = value.strip()
        if not re.match(r"^https://", url, re.IGNORECASE):
            continue
        if url not in seen_image_urls:
            seen_image_urls.add(url)
            image_urls_array.append(url)

    if not image_urls_array:
        message = (
            "No product photos were extracted from Amazon. Re-scrape the item "
            "before listing; eBay requires at least one photo."
        )
        io.log(f"Listing stopped: {message}")
        return {"ok": False, "error": "missing_images", "message": message}

    # --- HTML Description ---
    # --- HTML Description ---
    # Use the full title in the HTML description so it is not cropped there.
    html_description = f"<h1>{title_for_description}</h1> <br>"

    product_overview = data.get('productOverview', {}) or {}
    if product_overview:
        html_description += '<table style="border: none; border-collapse: collapse;">'
        for key, value in product_overview.items():
            safe_val = _sanitize_text_block(str(value))
            if not safe_val:
                continue  # skip empty after sanitising
            html_description += (
                f'<tr><td style="border: none;"><b>{esc_xml(str(key))}:</b></td>'
                f'<td style="border: none;">{esc_xml(safe_val)}</td></tr>'
            )
        html_description += '</table><br>'

    featured_bullets = data.get('featuredBullets', []) or []
    if featured_bullets:
        # Filter bullets that contain banned phrases (and sanitize sentences inside)
        cleaned_bullets = []
        for item in featured_bullets:
            if not item:
                continue
            if _BANNED_RE.search(item):
                # Either drop whole bullet, or sanitise the sentences and keep if anything remains.
                sanitised = _sanitize_text_block(item)
                if sanitised:
                    cleaned_bullets.append(sanitised)
            else:
                cleaned_bullets.append(item)
        if cleaned_bullets:
            html_description += '<ul>'
            for item in cleaned_bullets:
                html_description += f'<li>{esc_xml(item)}</li>'
            html_description += '</ul><br>'

    # Product description
    product_desc_html = ""
    amazon_description = data.get('description', '') or ''
    if amazon_description:
        safe_description = sanitize_description_html(amazon_description)
        safe_description = format_product_description_html(safe_description)
        if safe_description:
            from bs4 import BeautifulSoup
            try:
                temp_soup = BeautifulSoup(safe_description, 'html.parser')
                has_desc_header = False
                for h in temp_soup.find_all(['h1', 'h2', 'h3', 'h4', 'h5', 'h6']):
                    h_text = h.get_text(strip=True).lower()
                    if h_text in ['description', 'product description']:
                        has_desc_header = True
                        break
            except Exception:
                has_desc_header = False

            if not has_desc_header:
                product_desc_html += '<h3>Product Description</h3>'
            product_desc_html += f'{safe_description}<br><br>'

    # Prefer unified Product details; fallback to legacy prodDetails
    product_details = data.get('Product details', {}) or {}
    prod_details = data.get('prodDetails', {}) or {}
    if product_details or prod_details:
        # Merge for display so both sources show; Product details entries take precedence
        merged = dict(prod_details)
        merged.update({k: v for k, v in product_details.items() if k != 'FactsList'})
        if merged:
            html_description += '<h3>Product details</h3>'
            html_description += '<table style="background-color: #f2f2f2; border: 1px solid black; border-collapse: collapse; color: black;">'
            for key, value in merged.items():
                safe_val = _sanitize_text_block(str(value))
                if not safe_val:
                    continue
                html_description += (
                    f'<tr><td style="border: 1px solid black; padding: 5px;"><b>{esc_xml(str(key))}</b></td>'
                    f'<td style="border: 1px solid black; padding: 5px;">{esc_xml(safe_val)}</td></tr>'
                )
            html_description += '</table>'
        # Optional bullets list under product details
        facts_list = product_details.get('FactsList', '') or ''
        if isinstance(facts_list, str) and facts_list.strip():
            # Split on ';' used in scraper and render as bullets
            bullets = [b.strip() for b in facts_list.split(';') if b and b.strip()]
            cleaned = []
            for b in bullets:
                t = _sanitize_text_block(b)
                if t:
                    cleaned.append(t)
            if cleaned:
                html_description += '<ul>'
                for b in cleaned:
                    html_description += f'<li>{esc_xml(b)}</li>'
                html_description += '</ul>'

    # New: What's in the box section
    whats_in_box = data.get('whatIsInTheBox', []) or []
    if isinstance(whats_in_box, list) and whats_in_box:
        # Sanitize each entry and drop empty ones
        cleaned = []
        for x in whats_in_box:
            t = _sanitize_text_block(str(x))
            if t:
                cleaned.append(t)
        if cleaned:
            html_description += '<br><h3>What is in the box:</h3>'
            html_description += '<ul>'
            for x in cleaned:
                html_description += f'<li>{esc_xml(x)}</li>'
            html_description += '</ul>'

    important_information = data.get('importantInformation', "") or ""
    if important_information:
        safe_info = _sanitize_text_block(important_information)
        if safe_info:
            html_description += safe_info

    detail_Bullets = data.get('detailBullets', {}) or {}
    if detail_Bullets:
        html_description += '<table style="border: none; border-collapse: collapse;">'
        for key, value in detail_Bullets.items():
            safe_val = _sanitize_text_block(str(value))
            if not safe_val:
                continue
            html_description += (
                f'<tr><td style="border: none;"><b>{esc_xml(str(key))}</b></td>'
                f'<td style="border: none;">{esc_xml(safe_val)}</td></tr>'
            )
        html_description += '</table><br>'

    if product_desc_html:
        html_description += product_desc_html

    # Run a final pass over the complete eBay description. This catches rows
    # assembled above whose key contains a banned phrase even when the value
    # does not.
    html_description = sanitize_description_html(html_description)

    # --- Credentials & tokens ---
    app_id = os.getenv("EBAY_CLIENT_ID")
    cert_id = os.getenv("EBAY_CLIENT_SECRET")
    dev_id = os.getenv("EBAY_DEV_ID")

    try:
        with open('ebay_tokens.json', 'r', encoding='utf-8') as f:
            tokens = json.load(f)
        user_token = tokens['user_token']['access_token']
        applicationToken = tokens['application_token']['access_token']
    except (FileNotFoundError, KeyError) as e:
        io.log(
            f"ERROR: Token file (ebay_tokens.json) is missing or malformed: {e}. Use the GUI to initialize tokens first.")
        return {"ok": False, "error": "missing_tokens"}

    # Image hosting and eBay category/specific discovery are independent, so
    # run the image work in the background while the main thread performs the
    # category work (and any user prompts). This removes their serial latency.
    description_image_urls = _description_image_urls(html_description)
    media_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ebay-media-batch")
    hosted_images_future = media_executor.submit(
        _host_images_on_ebay,
        image_urls_array + description_image_urls,
        user_token,
        io,
    )

    try:
        # Category & specifics discovery
        categoryTree = categoryTreeID(applicationToken)
        # Use the full title when trying to detect the category (more context helps).
        catID = categoryID(applicationToken, categoryTree, full_title)
        if not amazon_open:
            amazonUrl = data.get("URL", "Unknown")
            if amazonUrl != "Unknown":
                io.open_url(amazonUrl)
                amazon_open = True

        itemSpecifics = get_item_specifics(applicationToken, categoryTree, catID, data, io)

        # Both branches must finish before building the AddItem payload.
        hosted_image_urls = hosted_images_future.result()
    except EbayImageHostingError as exc:
        message = str(exc)
        io.log(f"Listing stopped: {message}")
        return {
            "ok": False,
            "error": "image_upload_failed",
            "message": message,
            "source_url": exc.source_url,
        }
    finally:
        media_executor.shutdown(wait=True, cancel_futures=True)

    image_urls_array = [hosted_image_urls[url] for url in image_urls_array if url in hosted_image_urls]
    if not image_urls_array:
        message = (
            "eBay could not download any of the Amazon product photos "
            "(see the WARNING lines above for each URL and reason)."
        )
        io.log(f"Listing stopped: {message}")
        return {"ok": False, "error": "image_upload_failed", "message": message}
    html_description = _replace_description_image_urls(html_description, hosted_image_urls)

    # Merge in custom specifics from JSON
    custom_json_specifics = data.get('customSpecifics', {}) or {}
    if isinstance(custom_json_specifics, dict):
        itemSpecifics.update(map_one_dict(custom_json_specifics))

    # Prepare mutable flags that may be changed if eBay returns policy conflicts
    auto_pay = True
    best_offer_enabled = True

    # Helper to build XML body from current variables (rebuilds item specifics each attempt)
    def build_xml_body():
        item_specifics_xml = "<ItemSpecifics>"
        for name, value in itemSpecifics.items():
            escaped_value = esc_xml(str(value))
            item_specifics_xml += f"<NameValueList><Name>{esc_xml(str(name))}</Name><Value>{escaped_value}</Value></NameValueList>"
        item_specifics_xml += "</ItemSpecifics>"

        picture_xml = ""
        if image_urls_array:
            picture_xml += "<PictureDetails>"
            for url in image_urls_array:
                picture_xml += f"<PictureURL>{esc_xml(url)}</PictureURL>"
            picture_xml += "</PictureDetails>"

        best_offer_fragment = f"<BestOfferDetails><BestOfferEnabled>{'true' if best_offer_enabled else 'false'}</BestOfferEnabled></BestOfferDetails>"
        auto_pay_fragment = f"<AutoPay>{'true' if auto_pay else 'false'}</AutoPay>"

        xml = f"""<?xml version="1.0" encoding="utf-8"?>
<AddItemRequest xmlns="urn:ebay:apis:eBLBaseComponents">
  <RequesterCredentials>
    <eBayAuthToken>{user_token}</eBayAuthToken>
  </RequesterCredentials>
  <Item>
    <Title>{title_for_ebay}</Title>
    <Description><![CDATA[{html_description}]]></Description>
    <PrimaryCategory><CategoryID>{catID}</CategoryID></PrimaryCategory>
    <StartPrice>{price_variable:.2f}</StartPrice>
    <CategoryMappingAllowed>true</CategoryMappingAllowed>
    <Country>GB</Country>
    <Currency>GBP</Currency>
    <ConditionID>1000</ConditionID>
    {item_specifics_xml}
    <DispatchTimeMax>3</DispatchTimeMax>
    <ListingDuration>GTC</ListingDuration>
    <ListingType>FixedPriceItem</ListingType>
    <Location>Birmingham</Location>
    <PostalCode>B14 6PA</PostalCode>
    <Quantity>{ebayQuantity}</Quantity>
    {auto_pay_fragment}
    {best_offer_fragment}
    {picture_xml}
    <ReturnPolicy><ReturnsAcceptedOption>ReturnsNotAccepted</ReturnsAcceptedOption></ReturnPolicy>
    <ShippingDetails>
      <ShippingType>Flat</ShippingType>
      <ShippingServiceOptions>
        <ShippingService>UK_RoyalMailSecondClassStandard</ShippingService>
        <ShippingServiceCost>0.00</ShippingServiceCost>
        <ShippingServiceAdditionalCost>0.00</ShippingServiceAdditionalCost>
        <FreeShipping>true</FreeShipping>
        <ShippingServicePriority>1</ShippingServicePriority>
      </ShippingServiceOptions>
      <ShippingServiceOptions>
        <ShippingService>UK_CollectInPerson</ShippingService>
        <ShippingServiceCost>0.00</ShippingServiceCost>
        <ShippingServiceAdditionalCost>0.00</ShippingServiceAdditionalCost>
        <ShippingServicePriority>2</ShippingServicePriority>
      </ShippingServiceOptions>
    </ShippingDetails>
  </Item>
</AddItemRequest>
"""
        return xml

    # Attempt loop: try to submit, and if eBay reports actionable errors (field-specific), prompt user and retry
    max_attempts = 4
    attempt = 0
    while attempt < max_attempts:
        attempt += 1
        xml_body = build_xml_body()

        endpoint = "https://api.ebay.com/ws/api.dll"
        headers = {
            "X-EBAY-API-CALL-NAME": "AddItem",
            "X-EBAY-API-SITEID": "3",
            "X-EBAY-API-APP-NAME": app_id,
            "X-EBAY-API-DEV-NAME": dev_id,
            "X-EBAY-API-CERT-NAME": cert_id,
            "X-EBAY-API-COMPATIBILITY-LEVEL": "967",
            "Content-Type": "text/xml"
        }

        io.log("Sending eBay AddItem request…")
        response = requests.post(endpoint, data=xml_body.encode('utf-8'), headers=headers)
        io.log(f"HTTP Status Code: {response.status_code}")

        result: Dict[str, Any] = {"ok": False, "status": response.status_code, "response": response.text}

        try:
            tree = ET.fromstring(response.content)
            namespace = '{urn:ebay:apis:eBLBaseComponents}'
            ack_el = tree.find(f'{namespace}Ack')
            ack = ack_el.text if ack_el is not None else "Unknown"

            if ack in ['Success', 'Warning']:
                io.log(f"API Call successful: {ack}")
                item_id_element = tree.find(f'{namespace}ItemID')
                if item_id_element is not None:
                    item_id = item_id_element.text
                    io.log(f"New Item ID: {item_id}")
                    if seller_note:
                        set_seller_note(item_id, seller_note, user_token, app_id, dev_id, cert_id, io)
                    open_mode = "viewing" if OPEN_LISTING_PAGE == "view" else "edit"
                    io.log(f"Opening the listing {open_mode} page…")
                    io.open_url(_build_listing_open_url(item_id))
                    result.update({"ok": True, "ack": ack, "item_id": item_id})
                else:
                    io.log("Listing succeeded, but no ItemID found in response.")
                    result.update({"ok": True, "ack": ack, "item_id": None})
                return result
            else:
                # Parse errors and try to handle actionable ones
                io.log(f"API Call failed with status: {ack}")
                errors = []
                for error in tree.findall(f'{namespace}Errors'):
                    short_message_el = error.find(f'{namespace}ShortMessage')
                    long_message_el = error.find(f'{namespace}LongMessage')
                    short_message = short_message_el.text if short_message_el is not None else ""
                    long_message = long_message_el.text if long_message_el is not None else ""
                    io.log(f"Error: {short_message} - {long_message}")
                    errors.append({"short": short_message, "long": long_message})

                # Pre-scan errors to see if there's any actionable problem other than Best Offer/AutoPay conflicts.
                # If so, we'll skip prompting about Best Offer and handle the other errors first.
                has_other_actionable = False
                has_duplicate_policy = False
                for e in errors:
                    _short = e.get('short', '') or ''
                    _long = e.get('long', '') or ''
                    _actionable = _choose_error_message(_short, _long)
                    if re.search(r"Duplicate listings policy", (_actionable + ' ' + _short + ' ' + _long), re.IGNORECASE):
                        has_duplicate_policy = True
                        has_other_actionable = True
                        break
                    # Missing specific
                    if _detect_missing_field(_actionable):
                        has_other_actionable = True
                        break
                    # Field length/value errors
                    if re.search(r"(?P<field>[\w ]+)'s value of \"(?P<value>.+?)\" is too (long|short)", _long,
                                 re.IGNORECASE):
                        has_other_actionable = True
                        break
                    # Generic 'too many characters' pattern
                    if re.search(r'"(?P<val>.{10,})" has too many characters|too many characters.*\"(?P<val2>.+?)\"',
                                 _long, re.IGNORECASE):
                        has_other_actionable = True
                        break

                # If duplicate policy is present, handle it immediately (before Best Offer prompt)
                if has_duplicate_policy:
                    existing_item_id = _parse_duplicate_listing_item_id(errors)
                    dup_result = _handle_duplicate_listing(
                        io=io,
                        existing_item_id=existing_item_id,
                        attempted_qty=ebayQuantity,
                        attempted_note=seller_note,
                        user_token=user_token,
                        app_id=app_id,
                        dev_id=dev_id,
                        cert_id=cert_id,
                    )
                    if dup_result.get("ok"):
                        return {
                            "ok": True,
                            "ack": "DuplicateHandled",
                            "duplicate": True,
                            "existing_item_id": dup_result.get("existing_item_id"),
                            **dup_result,
                        }
                    return {"ok": False, "ack": ack, "errors": errors, **dup_result}

                # Try to detect field-specific errors like: "Type's value of \"...\" is too long. Enter a value of no more than 65 characters."
                handled_any = False
                for err in errors:
                    long = err.get('long', '') or ''
                    short = err.get('short', '') or ''

                    # Prefer the most actionable fragment for decision-making
                    actionable = _choose_error_message(short, long)

                    # Detect missing specifics first
                    missing = _detect_missing_field(actionable)
                    if missing:
                        # Ask the user for the missing specific and insert into itemSpecifics
                        prompt = f"eBay reports a missing item specific: '{missing}'. Please provide a value for '{missing}':"
                        value = io.prompt_text(prompt, default="").strip()
                        if not value:
                            io.log(f"User did not provide a value for required specific '{missing}'; aborting.")
                            return {"ok": False, "ack": ack, "errors": errors}
                        # Find a matching key (case-insensitive) or add new
                        matched = None
                        for k in list(itemSpecifics.keys()):
                            if k.lower() == missing.lower() or missing.lower() in k.lower() or k.lower() in missing.lower():
                                matched = k
                                break
                        if matched:
                            itemSpecifics[matched] = value
                        else:
                            itemSpecifics[missing] = value
                        io.log(f"Added missing item specific '{missing}': '{value}'. Retrying.")
                        handled_any = True
                        break

                    # Best Offer vs AutoPay conflict (use actionable text)
                    if re.search(r"Best Offer.*immediate payment|immediate payment.*Best Offer",
                                 actionable + ' ' + short, re.IGNORECASE):
                        # If there are other actionable errors, skip resolving Best Offer now so we can address them first.
                        if has_other_actionable:
                            io.log(
                                "Skipping Best Offer/AutoPay policy prompt because other actionable errors are present; resolving those first.")
                            continue
                        choice = io.prompt_choice(
                            "eBay reports a policy conflict: If this item sells by a Best Offer, you will not be able to require immediate payment.\nChoose how to proceed:",
                            ["Disable Best Offer", "Disable Immediate Payment", "Cancel"]
                        )
                        if choice == "Disable Best Offer":
                            best_offer_enabled = False
                            io.log("User chose to disable Best Offer and retry.")
                            handled_any = True
                            break
                        elif choice == "Disable Immediate Payment":
                            auto_pay = False
                            io.log("User chose to disable immediate payment (AutoPay) and retry.")
                            handled_any = True
                            break
                        else:
                            io.log("User cancelled while resolving policy conflict.")
                            return {"ok": False, "ack": ack, "errors": errors}

                    # Duplicate listings policy
                    if re.search(r"Duplicate listings policy", actionable + ' ' + short + ' ' + long, re.IGNORECASE):
                        existing_item_id = _parse_duplicate_listing_item_id(errors)
                        dup_result = _handle_duplicate_listing(
                            io=io,
                            existing_item_id=existing_item_id,
                            attempted_qty=ebayQuantity,
                            attempted_note=seller_note,
                            user_token=user_token,
                            app_id=app_id,
                            dev_id=dev_id,
                            cert_id=cert_id,
                        )
                        # If user handled it (or skipped) we consider this item processed.
                        # If user cancelled, treat as failure.
                        if dup_result.get("ok"):
                            return {
                                "ok": True,
                                "ack": "DuplicateHandled",
                                "duplicate": True,
                                "existing_item_id": dup_result.get("existing_item_id"),
                                **dup_result,
                            }
                        return {"ok": False, "ack": ack, "errors": errors, **dup_result}

                    # Field length or value errors (use 'long' original matching as before)
                    m = re.search(r"(?P<field>[\w ]+)'s value of \"(?P<value>.+?)\" is too (?P<issue>long|short)", long,
                                  re.IGNORECASE)
                    if m:
                        field = m.group('field').strip()
                        current_value = m.group('value')
                        # Try to extract a max length constraint if present
                        max_m = re.search(r"Enter a value of no more than (?P<max>\d+) characters", long, re.IGNORECASE)
                        max_len = int(max_m.group('max')) if max_m else None
                        prompt = f"eBay error for field '{field}': {short} - {long}\nEnter a new value for '{field}':"
                        default = current_value
                        if max_len:
                            prompt += f" (max {max_len} characters)"
                        new_val = io.prompt_text(prompt, default=default).strip()
                        if new_val == default and len(default) > (max_len or 1000):
                            # If user didn't change and it's still too long, truncate to allowed length
                            if max_len:
                                new_val = default[:max_len]
                                io.log(f"Automatically truncating value for '{field}' to {max_len} characters.")
                        if not new_val:
                            io.log(f"User provided empty value for '{field}'; aborting.")
                            return {"ok": False, "ack": ack, "errors": errors}

                        # Assign the corrected value into the right place
                        fname_lower = field.lower()
                        if fname_lower == 'title':
                            # Update both the full/title shown in description and the cropped eBay title
                            full_title = new_val
                            if len(full_title) > 80:
                                cropped_title = full_title[:80]
                            else:
                                cropped_title = full_title
                            title_for_description = esc_xml(full_title)
                            title_for_ebay = esc_xml(cropped_title)
                        elif fname_lower in ('price', 'startprice'):
                            try:
                                price_variable = float(new_val)
                            except Exception:
                                io.log(f"Provided value for '{field}' is not a valid number: {new_val}")
                                return {"ok": False, "ack": ack, "errors": errors}
                        elif fname_lower in ('quantity',):
                            try:
                                ebayQuantity = int(new_val)
                            except Exception:
                                io.log(f"Provided value for '{field}' is not a valid integer: {new_val}")
                                return {"ok": False, "ack": ack, "errors": errors}
                        else:
                            # Treat as an item specific: update existing key if case-insensitive match, else add new
                            matched = None
                            for k in list(itemSpecifics.keys()):
                                if k.lower() == fname_lower or fname_lower in k.lower() or k.lower() in fname_lower:
                                    matched = k
                                    break
                            if matched:
                                itemSpecifics[matched] = new_val
                            else:
                                # Create/update the raw field name
                                itemSpecifics[field] = new_val
                        handled_any = True
                        break

                    # Generic 'too many characters' fallback: try to find a quoted value in the message
                    q = re.search(r'"(?P<val>.{10,})" has too many characters|too many characters.*\"(?P<val2>.+?)\"',
                                  long, re.IGNORECASE)
                    if q:
                        current_value = q.group('val') if q.group('val') else q.group('val2')
                        prompt = f"eBay reports a value that's too long: {short} - {long}\nPlease provide a corrected value (current shown):"
                        new_val = io.prompt_text(prompt, default=current_value).strip()
                        if not new_val:
                            return {"ok": False, "ack": ack, "errors": errors}
                        # Attempt to place into item specifics (best-effort)
                        # If we can find which specific matches current_value, replace it
                        replaced = False
                        for k, v in list(itemSpecifics.items()):
                            if str(v) == current_value:
                                itemSpecifics[k] = new_val
                                replaced = True
                                break
                        if not replaced:
                            itemSpecifics[f'Corrected'] = new_val
                        handled_any = True
                        break

                if not handled_any:
                    io.log("Unrecognised eBay errors; not prompting for corrections.")
                    return {"ok": False, "ack": ack, "errors": errors}
                # If we handled an error, loop will retry building xml and resubmitting
        except ET.ParseError:
            io.log("Could not parse the XML response from eBay.")
            return {"ok": False, "error": "parse_error"}

    # If we exhausted attempts
    io.log("Exceeded maximum retries attempting to correct eBay errors.")
    return {"ok": False, "error": "max_retries"}


def list_on_ebay(data: Dict[str, Any], io: IOBridge) -> Dict[str, Any]:
    """
    Wrapper around the original listing implementation that captures all logs
    emitted through `io.log` and saves a JSON-lines log record to
    `logs/listings.jsonl` containing:
      - timestamp
      - source_amazon_url
      - title
      - ebay_link (if available)
      - status
      - ebay_response
      - seller_note
      - logs (list of timestamped log lines)
    This wrapper restores `io.log` after the run and ensures the log file
    directory exists.
    """
    logs_accum: list[str] = []
    original_log = getattr(io, "log", lambda m: None)

    # ensure 'result' is always defined for the finally block
    result: Dict[str, Any] = {"ok": False, "error": "not_started"}

    def _capture_log(msg: str) -> None:
        try:
            ts = datetime.now(timezone.utc).isoformat()
            logs_accum.append(f"{ts} {msg}")
        except Exception:
            # ensure logging never breaks listing flow
            pass
        try:
            original_log(msg)
        except Exception:
            pass

    # Install capture
    io.log = _capture_log

    try:
        try:
            # Call the real implementation (renamed below)
            result = _list_on_ebay_impl(data, io)
        except Exception as exc:
            # Ensure we capture unexpected exceptions and return a dict-shaped error
            import traceback

            try:
                setattr(io, "suppress_cancellation", True)
                original_log(f"Exception during listing: {exc}")
                original_log(traceback.format_exc())
            except Exception:
                pass
            result = {"ok": False, "error": "exception", "exception": str(exc), "trace": traceback.format_exc()}
    finally:
        # Restore original log function
        try:
            io.log = original_log
        except Exception:
            pass

        # Build a normalized record and append to logs/listings.jsonl
        try:
            setattr(io, "suppress_cancellation", True)
            safe_result: Dict[str, Any] = result if isinstance(result, dict) else {"ok": False, "error": "unknown"}
            amazon_url = data.get("URL") if isinstance(data, dict) else None
            title = (data.get("Title") or data.get("title") or None) if isinstance(data, dict) else None
            seller_note = (data.get("sellerNote") or "") if isinstance(data, dict) else ""

            ebay_link = None
            is_cancelled = False
            if safe_result.get("exception") and "Operation cancelled" in str(safe_result.get("exception")):
                is_cancelled = True
            elif safe_result.get("error") == "exception" and "Operation cancelled" in str(safe_result.get("exception")):
                is_cancelled = True

            if is_cancelled:
                status = "Cancelled by user"
            else:
                status = safe_result.get("status") or safe_result.get("ack") or safe_result.get("error") or str(safe_result.get("ok"))
            response_text = safe_result.get("response") or None

            record = {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "source_amazon_url": amazon_url,
                "title": title,
                "ebay_link": ebay_link,
                "status": status,
                "ebay_response": response_text,
                "seller_note": seller_note,
                "logs": logs_accum,
            }

            logs_dir = Path("logs")
            logs_dir.mkdir(exist_ok=True)
            log_file = logs_dir / "listings.jsonl"
            with open(log_file, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception as e:
            try:
                original_log(f"Failed saving listing log: {e}")
            except Exception:
                pass

    return result
