# amazon.py
from __future__ import annotations
import requests
import json
import re
from html import unescape
from typing import Dict, Any, Optional
from bs4 import BeautifulSoup
from ui_bridge import IOBridge

headers = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:66.0) Gecko/20100101 Firefox/66.0",
    "Accept-Encoding": "gzip, deflate",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "DNT": "1",
    "Connection": "close",
    "Upgrade-Insecure-Requests": "1"
}

IGNORED_KEYS = {k.lower() for k in {'ASIN','Customer Reviews','Best Sellers Rank','Date First Available'}}

# Preferred ID order to try for product info tables
_ID_ORDER = ['prodDetails', 'tech']


def handle_table(page, id):
    parent = page.find(id=id)
    if not parent:
        return {}
    prod_info = parent.find_all('tr')
    prod_info_dict = {}
    for info in prod_info:
        th = info.find('th')
        td = info.find('td')
        if not th or not td:
            continue
        key = th.text.strip()
        if key.lower() not in IGNORED_KEYS:
            value = td.text.strip().encode("ascii", "ignore").decode()
            prod_info_dict[key] = value
    return prod_info_dict


def handle_alt_table(page, id):
    prod_info = (page.find(id=id).find_all('tr'))
    prod_info_dict = {}
    for info in prod_info:
        try:
            key = info.contents[1].text.strip()
            value = info.contents[3].text.strip().encode("ascii", "ignore").decode()
            prod_info_dict[key] = value
        except (AttributeError, IndexError):
            continue
    return prod_info_dict


def handle_list(page, id):
    parent_div = page.find(id=id)
    if not parent_div:
        return {}
    prod_info = parent_div.find_all('ul')
    if not prod_info:
        return {}
    prod_info_list = prod_info[0].find_all('li')
    prod_info_dict = {}
    for info in prod_info_list:
        try:
            raw_key_text = info.span.contents[1].text
            cleaned_text = re.sub(r'[^\w\s:]', '', raw_key_text)
            key = cleaned_text.replace(':', '').strip()
            if key and key.lower() not in IGNORED_KEYS:
                raw_value_text = info.span.contents[3].text
                value = " ".join(raw_value_text.split())
                prod_info_dict[key] = value
        except (AttributeError, IndexError):
            continue
    return prod_info_dict


def handle_html_content(page, id):
    element = page.find(id=id)
    return str(element) if element else None

# New: parse product facts expander section
# Example XPath: //*[@id="productFactsDesktopExpander"]/div[1]/div
# Amazon markup typically contains multiple div.product-facts-detail entries with left/right columns.

def get_product_facts(page, id='productFactsDesktopExpander') -> Dict[str, str]:
    facts: Dict[str, str] = {}
    try:
        root = page.find(id=id)
        if not root:
            return facts
        # Each detail row is typically a div with class 'product-facts-detail'
        for row in root.find_all('div', class_='product-facts-detail'):
            try:
                left = row.find('div', class_='a-col-left') or row.select_one('.a-col-left')
                right = row.find('div', class_='a-col-right') or row.select_one('.a-col-right')
                # Labels and values are generally nested spans; use get_text to be robust
                key = left.get_text(separator=' ', strip=True) if left else ''
                value = right.get_text(separator=' ', strip=True) if right else ''
                key = (key or '').strip()
                value = (value or '').strip()
                if not key or not value:
                    continue
                # Clean up: remove non-word punctuation except spaces and basic separators
                key_clean = re.sub(r'[^\w\s-]', '', key).strip()
                # Normalise whitespace in value
                value_clean = re.sub(r'\s+', ' ', value)
                if key_clean and key_clean.lower() not in IGNORED_KEYS:
                    facts[key_clean] = value_clean.encode("ascii", "ignore").decode()
            except Exception:
                continue
        return facts
    except Exception:
        return facts

# New: parse product facts UL list under the expander section
# XPath: //*[@id="productFactsDesktopExpander"]/div[1]/ul

def get_product_facts_list(page, id='productFactsDesktopExpander') -> list[str]:
    items: list[str] = []
    try:
        root = page.find(id=id)
        if not root:
            return items
        # Target the first child div then ul within it, or any ul fallback
        first_div = None
        for child in root.find_all(recursive=False):
            if child.name == 'div':
                first_div = child
                break
        ul = None
        if first_div:
            ul = first_div.find('ul')
        if not ul:
            # Fallback: any UL directly under root
            ul = root.find('ul')
        if not ul:
            return items
        for li in ul.find_all('li'):
            span = li.find('span')
            text = span.get_text(separator=' ', strip=True) if span else li.get_text(separator=' ', strip=True)
            text = (text or '').strip()
            if text:
                text = re.sub(r"\s+", " ", text)
                items.append(text)
        # Deduplicate while preserving order
        seen = set()
        deduped = []
        for t in items:
            if t not in seen:
                deduped.append(t)
                seen.add(t)
        return deduped
    except Exception:
        return items

def _normalise_amazon_image_url(value: Any) -> str:
    """Return a stable, full-size Amazon media URL suitable for eBay."""
    if not isinstance(value, str):
        return ""

    url = unescape(value).strip().replace(r"\/", "/")
    if url.startswith("//"):
        url = f"https:{url}"
    if not re.match(r"^https?://", url, re.IGNORECASE):
        return ""
    if "grey-pixel" in url.lower() or "spacer.gif" in url.lower():
        return ""

    # Amazon inserts resize/crop instructions between the image id and suffix,
    # e.g. IMAGE._AC_SL1500_.jpg. Removing them requests the original image.
    url = re.sub(
        r"\._[^/?]*_\.(?=[a-z0-9]{2,5}(?:[?#]|$))",
        ".",
        url,
        flags=re.IGNORECASE,
    )
    return url


def get_image_urls(page):
    """Extract Amazon's product-gallery images, preferring original-size URLs."""
    urls = []
    seen = set()

    def add_url(value: Any) -> None:
        url = _normalise_amazon_image_url(value)
        if url and url not in seen:
            seen.add(url)
            urls.append(url)

    def add_tag_urls(tag) -> None:
        # data-old-hires is the most reliable current Amazon gallery field.
        add_url(tag.get("data-old-hires"))

        dynamic_images = tag.get("data-a-dynamic-image")
        if isinstance(dynamic_images, str) and dynamic_images.strip():
            try:
                candidates = json.loads(unescape(dynamic_images))
            except (TypeError, ValueError, json.JSONDecodeError):
                candidates = {}
            if isinstance(candidates, dict):
                # Start with the largest rendition. Normalisation/deduplication
                # collapses resized variants of the same physical image.
                def dimensions(entry):
                    size = entry[1]
                    if isinstance(size, (list, tuple)) and len(size) >= 2:
                        try:
                            return int(size[0]) * int(size[1])
                        except (TypeError, ValueError):
                            pass
                    return 0

                for candidate, _ in sorted(
                    candidates.items(), key=dimensions, reverse=True
                ):
                    add_url(candidate)

        for attr in ("src", "data-src", "data-lazy-src", "data-a-lazy-src"):
            add_url(tag.get(attr))

    # Current desktop/mobile markup. Some alternate images are lazy-loaded
    # divs, not img tags, so select by data attribute as well.
    try:
        gallery_tags = page.select(
            "#imageBlock [data-old-hires], "
            "#imageBlock [data-a-dynamic-image], "
            "#altImages [data-old-hires], "
            "#altImages [data-a-dynamic-image], "
            "#landingImage"
        )
    except Exception:
        gallery_tags = []

    for tag in gallery_tags:
        add_tag_urls(tag)
    if urls:
        return urls

    # Legacy pages keep the gallery in an ImageBlockATF script. Extract the
    # URL fields directly because the surrounding object is JavaScript rather
    # than valid JSON (and commonly wraps the array in A.$.parseJSON()).
    try:
        scripts = page.find_all("script")
    except Exception:
        scripts = []

    image_field_re = re.compile(
        r"[\"'](?:hiRes|large)[\"']\s*:\s*"
        r"(?P<quote>[\"'])(?P<url>.*?)(?P=quote)",
        re.IGNORECASE,
    )
    for script in scripts:
        content = getattr(script, "string", None)
        if content is None:
            try:
                content = script.get_text()
            except Exception:
                content = ""
        if not content or "ImageBlockATF" not in content:
            continue
        for match in image_field_re.finditer(content):
            add_url(match.group("url"))
    if urls:
        return urls

    # A+ content is not the product gallery, but is a better final fallback
    # than sending an eBay AddItem request without any photo at all.
    try:
        aplus_tags = page.select("#aplus img, #aplus_feature_div img")
    except Exception:
        aplus_tags = []
    for tag in aplus_tags:
        add_tag_urls(tag)

    return urls


def get_info(page, ids=None):
    # Avoid mutable default; use module order if none provided
    id_order = list(ids) if ids is not None else list(_ID_ORDER)
    for id in id_order:
        try:
            match id:
                case 'prodDetails':
                    return handle_table(page, id)
                case 'tech':
                    return handle_alt_table(page, id)
        except AttributeError:
            continue
    return {}


def get_product_overview(page, id='productOverview_feature_div'):
    overview_dict = {}
    try:
        overview_section = page.find(id=id)
        if overview_section:
            for info in overview_section.find_all('tr'):
                key = info.contents[1].text.strip()
                value = info.contents[3].text.strip().encode("ascii", "ignore").decode()
                overview_dict[key] = value
    except (AttributeError, IndexError):
        pass
    return overview_dict


def get_whats_in_the_box(page) -> list[str]:
    """Extract texts under the Amazon 'What's in the box' list.
    XPath equivalent: //*[@id="witb-content-list"]/li/span
    Returns a list of strings (cleaned), or empty list if none found.
    """
    try:
        container = page.find(id='witb-content-list')
        if not container:
            return []
        items = []
        for li in container.find_all('li'):
            # Prefer span within li; fallback to li text
            span = li.find('span')
            text = span.get_text(separator=' ', strip=True) if span else li.get_text(separator=' ', strip=True)
            text = (text or '').strip()
            if text:
                # Normalise whitespace
                text = re.sub(r"\s+", " ", text)
                items.append(text)
        # Deduplicate while preserving order
        seen = set()
        deduped = []
        for t in items:
            if t not in seen:
                deduped.append(t)
                seen.add(t)
        return deduped
    except Exception:
        return []

_DESCRIPTION_PLACEHOLDER_TOKENS = (
    "grey-pixel.gif",
    "spacer.gif",
    "transparent-pixel",
    "1x1",
)


def _is_placeholder_description_img(url: str) -> bool:
    u = (url or "").strip().lower()
    if not u or u.startswith("data:"):
        return True
    return any(tok in u for tok in _DESCRIPTION_PLACEHOLDER_TOKENS)


def _extract_amazon_image_width_hint(url: str) -> Optional[int]:
    """Extract the intended pixel display width encoded in an Amazon image URL."""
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


def _resolve_description_img_src(img_tag) -> str:
    """Return the real HTTPS/HTTP image URL for a description <img>, or ''."""
    candidates = [
        img_tag.get("src"),
        img_tag.get("data-src"),
        img_tag.get("data-lazy-src"),
        img_tag.get("data-src-la"),
        img_tag.get("data-a-lazy-src"),
        img_tag.get("data-old-hires"),
    ]
    chosen = ""
    for cand in candidates:
        val = (cand or "").strip()
        if val and not _is_placeholder_description_img(val):
            chosen = val
            break

    if not chosen:
        dyn = (img_tag.get("data-a-dynamic-image") or "").strip()
        if dyn:
            try:
                dyn_map = json.loads(unescape(dyn))
                if isinstance(dyn_map, dict) and dyn_map:
                    best_url = max(
                        dyn_map.items(),
                        key=lambda kv: (
                            (kv[1][0] * kv[1][1])
                            if isinstance(kv[1], (list, tuple)) and len(kv[1]) >= 2
                            else 0
                        ),
                    )[0]
                    if best_url and not _is_placeholder_description_img(best_url):
                        chosen = best_url.strip()
            except Exception:
                pass

    if not chosen:
        ns = img_tag.find("noscript") or img_tag.find_next_sibling("noscript")
        if ns:
            ns_img = ns.find("img")
            if ns_img:
                ns_src = (ns_img.get("src") or "").strip()
                if ns_src and not _is_placeholder_description_img(ns_src):
                    chosen = ns_src

    if chosen.startswith("//"):
        chosen = "https:" + chosen
    if not chosen or _is_placeholder_description_img(chosen):
        return ""
    if not re.match(r"^https?://", chosen, re.IGNORECASE):
        return ""
    return chosen


def get_product_description(page) -> str:
    """Extract and clean the standard product description from the page,
    excluding any A+ content/From the manufacturer sections unless A+ itself
    carries the Product Description heading. Preserves full-width vertical
    banner stacking as well as multi-column A+ layouts using inline CSS.
    """
    try:
        candidates = []

        # 1. First look for `#aplus` or `#aplus_feature_div` carrying a "Product Description" header
        aplus_div = page.find(id='aplus_feature_div') or page.find(id='aplus')
        if aplus_div:
            headers = aplus_div.find_all(['h1', 'h2', 'h3', 'h4', 'h5', 'h6'])
            if any("product description" in h.get_text(strip=True).lower() for h in headers):
                candidates.append(aplus_div.find(id='aplus') or aplus_div)

        # 2. Standard productDescription
        prod_desc_div = page.find(id='productDescription')
        if prod_desc_div:
            candidates.append(prod_desc_div)

        # 3. Book description
        book_div = page.find(id='bookDescription_feature_div')
        if book_div:
            candidates.append(book_div.find('div', class_='a-expander-content') or book_div)

        # 4. PQV fallback
        pqv_el = page.find(id='pqv-description')
        if pqv_el:
            candidates.append(pqv_el)

        if not candidates:
            return ""

        from bs4 import Comment, NavigableString, Tag

        def _clean_candidate(desc_el) -> str:
            text_content = desc_el.get_text(strip=True)
            has_content = bool(text_content and not text_content.startswith("<!--")) or bool(desc_el.find('img'))
            if not has_content:
                return ""

            # Parse an isolated subtree so we never mutate `page` and always have `new_tag`
            el_copy = BeautifulSoup(str(desc_el), 'html.parser')

            # Remove comments
            for comment in list(el_copy.find_all(string=lambda t: isinstance(t, Comment))):
                comment.extract()

            # Extract script/style first, then resolve lazy-loaded <img> sources before removing <noscript>
            for tag in list(el_copy.find_all(['style', 'script'])):
                tag.extract()

            for img in list(el_copy.find_all('img')):
                if img.find_parent('noscript'):
                    continue
                resolved_src = _resolve_description_img_src(img)
                if resolved_src:
                    img['src'] = resolved_src
                else:
                    img.unwrap()

            for tag in list(el_copy.find_all('noscript')):
                tag.extract()

            # Format aplus-carousel-actions properly (convert navigation tabs to styled horizontal bar)
            for actions_div in list(el_copy.find_all(class_=lambda x: x and 'aplus-carousel-actions' in x)):
                labels = []
                for btn in actions_div.find_all(class_=lambda x: x and ('carousel-label' in x or 'accent2' in x)):
                    txt = btn.get_text(strip=True)
                    if txt and txt not in labels:
                        labels.append(txt)
                if not labels:
                    for btn in actions_div.find_all('button'):
                        txt = btn.get_text(strip=True)
                        if txt and txt not in labels:
                            labels.append(txt)
                if labels:
                    new_bar = el_copy.new_tag('p')
                    new_bar['style'] = "background-color: #111; color: #fff; padding: 12px 20px; text-align: center; margin: 15px 0; border-radius: 4px;"
                    for label in labels:
                        span = el_copy.new_tag('span')
                        span['style'] = "margin: 0 15px; display: inline-block; font-weight: bold; font-size: 16px; color: #fff; font-family: Arial, sans-serif;"
                        span.string = label
                        new_bar.append(span)
                    actions_div.replace_with(new_bar)
                else:
                    actions_div.extract()

            # Extract (delete entirely) comparison charts, cross-sell tables, video widgets, and popovers
            for tag in list(el_copy.find_all(True)):
                classes = tag.get('class') or []
                classes_str = " ".join(classes).lower()
                id_val = (tag.get('id') or '').lower()
                if any(
                    term in classes_str or term in id_val
                    for term in [
                        'comparison',
                        'apm-tablemodule',
                        'add-to-cart',
                        'video',
                        'player',
                        'popover',
                        'vjs-',
                        'apm-sidewide',
                    ]
                ):
                    tag.extract()

            # Extract carousel control buttons and pagination elements to avoid leaking next/prev labels, while keeping the slide images
            for tag in list(el_copy.find_all(True)):
                classes = tag.get('class') or []
                if any(c in classes for c in [
                    'a-carousel-left', 'a-carousel-right',
                    'aplus-pagination-wrapper', 'aplus-carousel-nav',
                    'a-carousel-goto-prevpage', 'a-carousel-goto-nextpage',
                    'aplus-pagination-dots'
                ]):
                    tag.extract()

            # Determine target container max-width before stripping Amazon classes
            has_premium_class = False
            has_aplus_class = False
            for tag in el_copy.find_all(True):
                cls_str = " ".join(tag.get('class') or []).lower()
                tid = (tag.get('id') or '').lower()
                if 'premium' in cls_str or 'premium' in tid:
                    has_premium_class = True
                if 'aplus' in cls_str or 'aplus' in tid or 'apm-' in cls_str:
                    has_aplus_class = True

            img_width_hints = [
                w for w in (
                    _extract_amazon_image_width_hint(img.get('src') or '')
                    for img in el_copy.find_all('img')
                )
                if w is not None
            ]
            if (
                has_premium_class
                or (img_width_hints and max(img_width_hints) >= 1200)
                or sum(1 for w in img_width_hints if 600 <= w <= 850) >= 2
            ):
                max_container_width = 1464
            elif has_aplus_class or img_width_hints:
                max_container_width = 970
            else:
                max_container_width = 1464

            def _has_meaningful_content(node) -> bool:
                if not isinstance(node, Tag):
                    return bool(str(node).strip())
                return bool(node.find('img')) or bool(node.get_text(strip=True))

            def _contains_full_width_banner(node) -> bool:
                if not isinstance(node, Tag):
                    return False
                banner_tokens = (
                    'apm-hero-image',
                    'background-image',
                    'aplus-3p-fixed-width',
                    'premium-background-wrapper',
                    'aplus-card-image',
                )
                for t in [node] + list(node.find_all(True)):
                    cls_s = " ".join(t.get('class') or []).lower()
                    if any(bt in cls_s for bt in banner_tokens):
                        return True
                imgs = [node] if node.name == 'img' else list(node.find_all('img'))
                for im in imgs:
                    w = _extract_amazon_image_width_hint(im.get('src') or '')
                    if w is not None and w >= 900:
                        return True
                return False

            def _apply_flex_row_styles(row_tag, col_tags):
                ncols = len(col_tags)
                min_basis = {2: '260px', 3: '200px', 4: '160px'}.get(ncols, '200px')
                # Center vertically when a 2-column row pairs an image column with a text column
                if ncols == 2:
                    img_flags = [bool(c.find('img')) and not bool(c.get_text(strip=True)) for c in col_tags]
                    align_items = 'center' if sum(img_flags) == 1 else 'flex-start'
                else:
                    align_items = 'flex-start'

                row_tag.name = 'div'
                row_tag['data-ebay-layout'] = 'row'
                row_tag['style'] = (
                    f"display: flex; flex-wrap: wrap; gap: 16px; "
                    f"align-items: {align_items}; justify-content: center; margin: 16px 0;"
                )
                for col in col_tags:
                    col_cls = " ".join(col.get('class') or []).lower()
                    col.name = 'div'
                    col['data-ebay-layout'] = 'col'
                    center_text = (
                        ncols >= 3
                        or 'center' in col_cls
                        or not col.get_text(strip=True)
                    )
                    align_css = " text-align: center;" if center_text else ""
                    col['style'] = f"flex: 1 1 {min_basis}; min-width: 0; box-sizing: border-box;{align_css}"

            # Convert multi-column A+ layout tables (e.g. apm-fourthcol-table / apm-eventhirdcol-table) to flex rows
            for table in reversed(list(el_copy.find_all('table'))):
                if not table.find('img') or _contains_full_width_banner(table):
                    continue
                own_rows = [
                    tr for tr in table.find_all('tr')
                    if tr.find_parent('table') == table and _has_meaningful_content(tr)
                ]
                if not (1 <= len(own_rows) <= 3):
                    continue
                row_cells = [
                    [cell for cell in tr.find_all(['th', 'td'], recursive=False)]
                    for tr in own_rows
                ]
                ncols = len(row_cells[0]) if row_cells else 0
                if not (2 <= ncols <= 4) or any(len(rc) != ncols for rc in row_cells):
                    continue

                row_div = el_copy.new_tag('div')
                col_divs = []
                for col_idx in range(ncols):
                    col_div = el_copy.new_tag('div')
                    for r_idx in range(len(row_cells)):
                        cell = row_cells[r_idx][col_idx]
                        for child in list(cell.contents):
                            col_div.append(child.extract())
                    if _has_meaningful_content(col_div):
                        col_divs.append(col_div)
                        row_div.append(col_div)

                if len(col_divs) >= 2:
                    _apply_flex_row_styles(row_div, col_divs)
                    table.replace_with(row_div)

            # Convert multi-column A+ <div> layouts (Standard A+ & Premium A+) to flex rows (bottom-up)
            outer_module_classes = {
                'aplus-module',
                'celwidget',
                'aplus-v2',
                'aplus-standard',
                'aplus-module-wrapper',
                'a-carousel-container',
                'a-carousel-viewport',
                'a-carousel-row',
                'a-carousel-row-inner',
            }
            row_class_tokens = (
                'apm-flex',
                'aplus-cols',
                'two-column',
                'three-column',
                'four-column',
                'a-ws-row',
                'premium-aplus-column-row',
            )
            col_class_tokens = (
                'apm-flex-item',
                'apm-lefthalfcol',
                'apm-righthalfcol',
                'apm-leftimage',
                'apm-rightimage',
                'apm-sidemodule-image',
                'apm-sidemodule-text',
                'apm-fourthcol',
                'apm-thirdcol',
                'apm-eventhirdcol',
                'apm-centerthirdcol',
                'apm-rightthirdcol',
                'apm-lefttwothirdswrap',
                'a-span6',
                'a-span4',
                'a-span3',
                'a-ws-span',
                'aplus-col-',
                'premium-aplus-column',
            )

            for div in reversed(list(el_copy.find_all('div'))):
                if div.get('data-ebay-layout') or div.find(attrs={'data-ebay-layout': True}):
                    continue
                div_classes = [c.lower() for c in (div.get('class') or [])]
                if any(c in outer_module_classes for c in div_classes):
                    continue
                if _contains_full_width_banner(div):
                    continue

                direct_tags = list(div.find_all(recursive=False))
                meaningful_children = [c for c in direct_tags if _has_meaningful_content(c)]
                if not (2 <= len(meaningful_children) <= 4):
                    continue
                if any(
                    any(mc in outer_module_classes for mc in (c.get('class') or []))
                    for c in meaningful_children
                ):
                    continue

                div_cls_str = " ".join(div_classes)
                # A column item itself (e.g. apm-flex-item-third-width, apm-fourthcol) is never a row container
                if any(tok in div_cls_str for tok in col_class_tokens):
                    continue
                is_explicit_row = (
                    'apm-flex' in div_classes
                    or any(tok in div_cls_str for tok in row_class_tokens if tok != 'apm-flex')
                )
                col_matched_count = sum(
                    1 for c in meaningful_children
                    if any(tok in " ".join(c.get('class') or []).lower() for tok in col_class_tokens)
                )
                is_explicit_cols = col_matched_count >= 2

                is_two_col_feature = False
                if len(meaningful_children) == 2 and div.find('img'):
                    if 'apm-sidemodule' in div_cls_str:
                        is_two_col_feature = True
                    elif all(c.name == 'div' for c in meaningful_children):
                        sub_imgs = div.find_all('img')
                        sub_hints = [_extract_amazon_image_width_hint(im.get('src') or '') for im in sub_imgs]
                        if sub_hints and all(w is not None and 200 <= w <= 850 for w in sub_hints):
                            is_two_col_feature = True

                if not (is_explicit_row or is_explicit_cols or is_two_col_feature):
                    continue

                # Drop empty spacer/clearfix children inside this row
                for c in direct_tags:
                    if c not in meaningful_children:
                        c.extract()

                # Preserve visual left/right order when Amazon used float:right on the first DOM child
                if len(meaningful_children) == 2:
                    c0_cls = " ".join(meaningful_children[0].get('class') or []).lower()
                    c1_cls = " ".join(meaningful_children[1].get('class') or []).lower()
                    right_tokens = ('imageright', 'floatright', 'righthalfcol', 'rightthirdcol', 'rightimage')
                    if any(rt in c0_cls for rt in right_tokens) and 'right' not in c1_cls:
                        div.append(meaningful_children[0].extract())
                        meaningful_children = [meaningful_children[1], meaningful_children[0]]

                _apply_flex_row_styles(div, meaningful_children)

            # Convert carousel lists/slides cleanly instead of leaking list bullets or inline-wrapping slides
            for tag in list(el_copy.find_all(['ol', 'ul', 'li'])):
                classes = tag.get('class') or []
                classes_str = " ".join(classes).lower()
                if 'carousel' in classes_str:
                    if tag.name == 'li':
                        if not _has_meaningful_content(tag):
                            tag.extract()
                        elif tag.get_text(strip=True):
                            tag.name = 'div'
                            tag['data-ebay-layout'] = 'slide'
                            tag['style'] = 'margin: 12px 0;'
                        else:
                            tag.unwrap()
                    else:
                        tag.unwrap()

            # Preserve bold styling on <span class="a-text-bold"> before stripping classes
            for span in list(el_copy.find_all('span')):
                span_cls = " ".join(span.get('class') or []).lower()
                if 'a-text-bold' in span_cls or 'apm-text-bold' in span_cls:
                    span.name = 'strong'

            allowed_tags = {
                'div', 'p', 'br', 'b', 'i', 'strong', 'em', 'span',
                'ul', 'ol', 'li', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'img'
            }

            # Unwrap non-allowed tags, unwrap redundant wrapper divs/image-only paragraphs, and style <img>
            for tag in list(el_copy.find_all(True)):
                if tag.name not in allowed_tags:
                    tag.unwrap()
                    continue

                if tag.name == 'div':
                    layout_role = tag.get('data-ebay-layout')
                    if layout_role in ('row', 'col', 'slide') and tag.get('style'):
                        tag.attrs = {'style': tag['style'], 'data-ebay-layout': layout_role}
                    else:
                        tag.unwrap()
                elif tag.name == 'img':
                    src_val = (tag.get('src') or '').strip()
                    if not src_val or _is_placeholder_description_img(src_val):
                        tag.extract()
                        continue
                    alt_val = tag.get('alt') or ''
                    in_col = tag.find_parent(attrs={'data-ebay-layout': 'col'}) is not None
                    if in_col:
                        img_style = "display: block; max-width: 100%; height: auto; margin: 0 auto;"
                    else:
                        w_hint = _extract_amazon_image_width_hint(src_val)
                        if w_hint is None or w_hint >= 900:
                            img_style = "display: block; width: 100%; max-width: 100%; height: auto; margin: 0 auto;"
                        else:
                            img_style = "display: block; max-width: 100%; height: auto; margin: 12px auto;"
                    tag.attrs = {'src': src_val, 'alt': alt_val, 'style': img_style}
                elif tag.name == 'p':
                    style_val = tag.get('style') or ''
                    if 'background-color' in style_val:
                        # Keep custom styled carousel navigation bar
                        tag.attrs = {'style': style_val}
                    elif tag.find('img') and not tag.get_text(strip=True) and not tag.find('br'):
                        in_col = tag.find_parent(attrs={'data-ebay-layout': 'col'}) is not None
                        if in_col:
                            tag.attrs = {'style': 'margin: 0 0 8px;'}
                        else:
                            # Unwrap image-only <p> outside columns so browser <p> margins don't split stacked banners
                            tag.unwrap()
                    else:
                        tag.attrs = {}
                elif tag.name == 'span' and tag.get('style') and 'margin' in tag.get('style'):
                    tag.attrs = {'style': tag['style']}
                else:
                    tag.attrs = {}

            # Remove temporary data-ebay-layout markers and prune empty tags
            for tag in list(el_copy.find_all(True)):
                tag.attrs.pop('data-ebay-layout', None)

            for _ in range(3):
                for tag in list(el_copy.find_all(True)):
                    if tag.name in ('img', 'br'):
                        continue
                    if not tag.find(['img', 'br']) and not tag.get_text(strip=True):
                        tag.extract()

            # Remove pure-whitespace text nodes between block/image siblings so consecutive banners stack seamlessly
            block_like = {'div', 'p', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'ul', 'ol', 'img'}
            for text_node in list(el_copy.find_all(string=True)):
                if isinstance(text_node, NavigableString) and not text_node.strip():
                    prev_sib = text_node.previous_sibling
                    next_sib = text_node.next_sibling
                    prev_is_block = prev_sib is None or (isinstance(prev_sib, Tag) and prev_sib.name in block_like)
                    next_is_block = next_sib is None or (isinstance(next_sib, Tag) and next_sib.name in block_like)
                    if prev_is_block and next_is_block:
                        text_node.extract()

            plain_txt = el_copy.get_text(" ", strip=True).lower()
            if not el_copy.find('img') and plain_txt in ("", "product description", "description"):
                return ""

            # Wrap visual descriptions (containing images or multi-column flex rows) in a centered max-width container,
            # keeping any leading "Product Description" heading aligned at the top outside the container.
            has_visual_layout = bool(el_copy.find('img')) or bool(el_copy.find('div'))
            if has_visual_layout:
                top_nodes = [n for n in list(el_copy.contents) if not (isinstance(n, NavigableString) and not n.strip())]
                leading_header_html = ""
                if (
                    top_nodes
                    and isinstance(top_nodes[0], Tag)
                    and top_nodes[0].name in ('h1', 'h2', 'h3', 'h4', 'h5', 'h6')
                    and top_nodes[0].get_text(strip=True).lower() in ('product description', 'description')
                ):
                    leading_header_html = str(top_nodes[0])
                    top_nodes = top_nodes[1:]

                body_inner = "".join(str(n) for n in top_nodes).strip()
                if body_inner:
                    wrapper_style = f"max-width: {max_container_width}px; margin: 0 auto;"
                    return f'{leading_header_html}<div style="{wrapper_style}">{body_inner}</div>'

            return "".join([str(c) for c in el_copy.contents]).strip()

        for cand in candidates:
            cleaned = _clean_candidate(cand)
            if cleaned:
                return cleaned
        return ""
    except Exception:
        return ""

# Public API

def scrape_amazon(url: str, note: str = "", quantity: Optional[int] = None, custom_specifics: Optional[Dict[str, str]] = None, io: Optional[IOBridge] = None) -> Dict[str, Any]:
    """Scrape an Amazon product page and return a product dict."""
    io = io or IOBridge()
    custom_specifics = custom_specifics or {}

    io.log("Sending Page Request")
    page_request = requests.get(url, headers=headers)
    io.log("Parsing page data")
    page_content = page_request.text
    page = BeautifulSoup(page_content, "html.parser")
    io.log("Page data parsed")

    # Optionally write page for debugging
    try:
        with open("website.html", "w", encoding="utf-8") as f:
            f.write(page_content)
    except Exception:
        pass

    prod_info_dict: Dict[str, Any] = {}
    prod_info_dict['URL'] = url
    prod_info_dict['prodDetails'] = get_info(page, _ID_ORDER)

    # Include Product facts under a unified 'Product details' heading if available
    product_facts = get_product_facts(page)
    product_facts_list = get_product_facts_list(page)
    try:
        if product_facts or product_facts_list:
            merged_details = dict(prod_info_dict.get('prodDetails', {}))
            merged_details.update(product_facts)
            if product_facts_list:
                # Store as a single string inside Product details to satisfy typing of detail dict
                merged_details['FactsList'] = '; '.join(product_facts_list)
            prod_info_dict['Product details'] = merged_details
        elif prod_info_dict.get('prodDetails'):
            prod_info_dict['Product details'] = dict(prod_info_dict['prodDetails'])
    except Exception:
        if product_facts or product_facts_list:
            fallback = dict(product_facts)
            if product_facts_list:
                fallback['FactsList'] = '; '.join(product_facts_list)
            prod_info_dict['Product details'] = fallback

    try:
        featuredBullets_list = page.find(id='feature-bullets')
        bullet_points = featuredBullets_list.find_all('li') if featuredBullets_list else []
        featuredBullets_array = [
            point.find('span', class_='a-list-item').get_text(strip=True)
            for point in bullet_points if point.find('span', class_='a-list-item')
        ]
        prod_info_dict['featuredBullets'] = featuredBullets_array
    except Exception:
        prod_info_dict['featuredBullets'] = []

    # New: What's in the box
    prod_info_dict['whatIsInTheBox'] = get_whats_in_the_box(page)

    prod_info_dict['importantInformation'] = handle_html_content(page, 'important-information')
    prod_info_dict['description'] = get_product_description(page)

    title_element = page.find(id='productTitle')
    raw_title = getattr(title_element, 'text', '') if title_element else ""
    title_text = raw_title.strip() if raw_title else ""
    if title_text:
        prod_info_dict['Title'] = title_text.encode("ascii", "ignore").decode()
    else:
        prod_info_dict['Title'] = "N/A"

    try:
        price_str = None
        price_span = page.select_one('#corePrice_feature_div .a-price')
        if price_span:
            price_offscreen = price_span.find('span', class_='a-offscreen')
            if price_offscreen:
                price_str = price_offscreen.text.strip()
            else:
                whole_span = price_span.find('span', class_='a-price-whole')
                fraction_span = price_span.find('span', class_='a-price-fraction')
                if whole_span and fraction_span:
                    price_str = f"{whole_span.text.strip()}{fraction_span.text.strip()}"
        if price_str:
            cleaned_price_str = re.sub(r'[^\d.]', '', price_str)
            try:
                prod_info_dict['Price'] = float(cleaned_price_str)
            except (ValueError, TypeError):
                prod_info_dict['Price'] = "N/A"
        else:
            prod_info_dict['Price'] = -1.0
    except Exception:
        prod_info_dict['Price'] = -1.0

    try:
        deal_badge_element = page.find(class_="dealBadge")
        prod_info_dict['tempDeal'] = bool(deal_badge_element)
    except Exception:
        prod_info_dict['tempDeal'] = False

    try:
        coupon_element = page.find(class_="couponLabelText")
        if coupon_element:
            voucher_text = coupon_element.get_text(strip=True)
            cleaned_text = re.sub(r'apply|voucher|terms|shop|items|\|', '', voucher_text, flags=re.IGNORECASE).strip()
            if '%' in cleaned_text:
                value_str = cleaned_text.replace('%', '').strip()
                if value_str:
                    prod_info_dict['discount_type'] = 'percentage'
                    prod_info_dict['discount_value'] = float(value_str) / 100.0
            elif '£' in cleaned_text:
                value_str = cleaned_text.replace('£', '').strip()
                if value_str:
                    prod_info_dict['discount_type'] = 'fixed'
                    prod_info_dict['discount_value'] = float(value_str)
    except Exception:
        pass

    prod_info_dict['productOverview'] = get_product_overview(page)
    details = handle_list(page, 'detailBullets_feature_div')
    if details:
        prod_info_dict['detailBullets'] = details
    prod_info_dict['imageUrls'] = get_image_urls(page)
    image_count = len(prod_info_dict['imageUrls'])
    if image_count:
        io.log(f"Found {image_count} Amazon product photo(s)")
    else:
        io.log(
            "Warning: no Amazon product photos were found; the page may be "
            "blocked or use unsupported markup"
        )

    # Carry-through values from bulk parser (if provided)
    if isinstance(custom_specifics, dict) and custom_specifics:
        try:
            # Ensure JSON serializable strings
            prod_info_dict['customSpecifics'] = {str(k): str(v) for k, v in custom_specifics.items()}
        except Exception:
            pass

    if note:
        prod_info_dict['sellerNote'] = note

    if quantity is not None:
        try:
            prod_info_dict['quantity'] = int(quantity)
        except Exception:
            pass

    io.log("Amazon scrape complete")
    return prod_info_dict
