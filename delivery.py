from __future__ import annotations

import re
import time
from typing import Any, Dict, Iterable, Mapping, Optional, Tuple


# Last-known values returned by eBay's GB Metadata API. They are only used if
# eBay is temporarily unavailable; normal listing runs refresh these rules
# from get_shipping_services and cache them for the batch.
EBAY_FALLBACK_LARGE_LETTER_LIMITS = {
    "max_dimensions_cm": (35.3, 25.0, 2.5),
    "max_weight_g": 750.0,
    "service_code": "UK_RoyalMailSecondClassStandard",
    "description": "Royal Mail 2nd Class Large Letter",
    "source": "cached eBay GB metadata fallback",
}
LARGE_LETTER_DISCOUNT_GBP = 2.0
OTHER_DELIVERY_DISCOUNT_GBP = 3.0
MINIMUM_LISTING_PRICE_GBP = 0.99
EBAY_METADATA_CACHE_SECONDS = 6 * 60 * 60


_EBAY_RULES_CACHE: Dict[str, Any] = {}
_EBAY_RULES_CACHE_UNTIL = 0.0


_DIMENSIONS_RE = re.compile(
    r"(?P<a>\d+(?:\.\d+)?)\s*[x×]\s*"
    r"(?P<b>\d+(?:\.\d+)?)\s*[x×]\s*"
    r"(?P<c>\d+(?:\.\d+)?)\s*"
    r"(?P<unit>millimet(?:er|re)s?|mm|centimet(?:er|re)s?|cm|inches?|in|\")",
    re.IGNORECASE,
)
_WEIGHT_RE = re.compile(
    r"(?P<value>\d+(?:\.\d+)?)\s*"
    r"(?P<unit>kilograms?|kilogrammes?|kg|grams?|grammes?|g|pounds?|lbs?|ounces?|oz)\b",
    re.IGNORECASE,
)


def _normalise_key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(value).lower()).strip()


def _product_fields(data: Mapping[str, Any]) -> Iterable[Tuple[str, str]]:
    """Yield Amazon product-detail fields in their useful precedence order."""
    section_names = (
        "Product details",
        "prodDetails",
        "productOverview",
        "detailBullets",
    )
    seen = set()
    for section_name in section_names:
        section = data.get(section_name)
        if not isinstance(section, Mapping):
            continue
        for key, value in section.items():
            marker = (_normalise_key(key), str(value))
            if marker in seen:
                continue
            seen.add(marker)
            yield str(key), str(value)

    # Also support package fields supplied directly by imported JSON.
    for key, value in data.items():
        if isinstance(value, (str, int, float)):
            yield str(key), str(value)


def _parse_dimensions_cm(value: str) -> Optional[Tuple[float, float, float]]:
    match = _DIMENSIONS_RE.search(value or "")
    if not match:
        return None

    dimensions = [float(match.group(name)) for name in ("a", "b", "c")]
    unit = match.group("unit").lower()
    if unit.startswith("mm") or unit.startswith("millimet"):
        dimensions = [number / 10.0 for number in dimensions]
    elif unit in {"in", "inch", "inches", '"'}:
        dimensions = [number * 2.54 for number in dimensions]

    return tuple(sorted(dimensions, reverse=True))


def _parse_weight_g(value: str) -> Optional[float]:
    match = _WEIGHT_RE.search(value or "")
    if not match:
        return None

    number = float(match.group("value"))
    unit = match.group("unit").lower()
    if unit.startswith("kg") or unit.startswith("kilogram"):
        return number * 1000.0
    if unit.startswith("lb") or unit.startswith("pound"):
        return number * 453.59237
    if unit.startswith("oz") or unit.startswith("ounce"):
        return number * 28.349523125
    return number


def _extract_measurements(
    data: Mapping[str, Any],
) -> Tuple[Optional[Tuple[float, float, float]], Optional[float], str]:
    fields = list(_product_fields(data))
    dimensions = None
    dimension_source = ""

    # Packaged dimensions are more useful than bare product dimensions.
    for preferred_key in ("package dimensions", "product dimensions", "item dimensions"):
        for key, value in fields:
            if _normalise_key(key) != preferred_key:
                continue
            parsed = _parse_dimensions_cm(value)
            if parsed:
                dimensions = parsed
                dimension_source = key
                break
        if dimensions:
            break

    weight_g = None
    for preferred_key in ("package weight", "item package weight", "product weight", "item weight"):
        for key, value in fields:
            if _normalise_key(key) != preferred_key:
                continue
            parsed = _parse_weight_g(value)
            if parsed is not None:
                weight_g = parsed
                break
        if weight_g is not None:
            break

    # Amazon commonly appends weight to the Package Dimensions value.
    if weight_g is None and dimension_source:
        for key, value in fields:
            if key == dimension_source:
                weight_g = _parse_weight_g(value)
                if weight_g is not None:
                    break

    return dimensions, weight_g, dimension_source


def extract_ebay_large_letter_limits(
    payload: Mapping[str, Any],
    service_code: str = "UK_RoyalMailSecondClassStandard",
) -> Dict[str, Any]:
    """Extract Large Letter rules from an eBay get_shipping_services response."""
    services = payload.get("shippingServices", [])
    if not isinstance(services, list):
        services = []

    matching = []
    for service in services:
        if not isinstance(service, Mapping):
            continue
        if service.get("shippingService") != service_code:
            continue
        if service.get("validForSellingFlow") is not True:
            continue
        if "large letter" not in str(service.get("description", "")).lower():
            continue
        limits = service.get("packageLimits")
        if not isinstance(limits, Mapping):
            continue
        if str(limits.get("dimensionUnit", "")).upper() != "CENTIMETER":
            continue
        if str(limits.get("weightUnit", "")).upper() != "GRAM":
            continue
        try:
            dimensions = tuple(sorted((
                float(limits["maxLength"]),
                float(limits["maxWidth"]),
                float(limits["maxHeight"]),
            ), reverse=True))
            max_weight_g = float(limits["maxWeight"])
        except (KeyError, TypeError, ValueError):
            continue
        matching.append((service, dimensions, max_weight_g))

    if not matching:
        raise ValueError(
            f"eBay returned no valid Large Letter limits for {service_code}"
        )

    # eBay returns one row per weight band. Dimensions are the same, and the
    # largest maxWeight is the service's complete Large Letter limit.
    service, dimensions, _ = matching[0]
    return {
        "max_dimensions_cm": dimensions,
        "max_weight_g": max(row[2] for row in matching),
        "service_code": service_code,
        "description": str(service.get("description", "Large Letter")),
        "source": "eBay GB Metadata API",
    }


def get_ebay_large_letter_limits(
    application_token: str,
    http_get=None,
) -> Dict[str, Any]:
    """Retrieve and cache eBay's current GB Large Letter limits."""
    global _EBAY_RULES_CACHE, _EBAY_RULES_CACHE_UNTIL

    now = time.monotonic()
    if _EBAY_RULES_CACHE and now < _EBAY_RULES_CACHE_UNTIL:
        return dict(_EBAY_RULES_CACHE)
    if not application_token:
        raise ValueError("an eBay application token is required for delivery metadata")

    if http_get is None:
        import requests
        http_get = requests.get

    response = http_get(
        "https://api.ebay.com/sell/metadata/v1/shipping/marketplace/"
        "EBAY_GB/get_shipping_services",
        headers={
            "Authorization": f"Bearer {application_token}",
            "Accept-Language": "en-GB",
        },
        timeout=20,
    )
    response.raise_for_status()
    rules = extract_ebay_large_letter_limits(response.json())
    _EBAY_RULES_CACHE = dict(rules)
    _EBAY_RULES_CACHE_UNTIL = now + EBAY_METADATA_CACHE_SECONDS
    return rules


def classify_ebay_delivery(
    data: Mapping[str, Any],
    ebay_limits: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Classify scraped measurements using limits supplied by eBay."""
    dimensions, weight_g, source = _extract_measurements(data)
    limits = dict(ebay_limits or EBAY_FALLBACK_LARGE_LETTER_LIMITS)
    max_length, max_width, max_depth = limits["max_dimensions_cm"]
    max_weight_g = float(limits["max_weight_g"])

    dimensions_fit = bool(
        dimensions
        and dimensions[0] <= max_length
        and dimensions[1] <= max_width
        and dimensions[2] <= max_depth
    )
    weight_fits = weight_g is None or weight_g <= max_weight_g
    is_large_letter = dimensions_fit and weight_fits

    if dimensions is None:
        reason = "no usable package dimensions were found"
    elif not dimensions_fit:
        reason = "the package exceeds Large Letter dimensions"
    elif not weight_fits:
        reason = f"the package exceeds eBay's {max_weight_g:g}g Large Letter limit"
    elif weight_g is None:
        reason = "the dimensions fit Large Letter; weight was not supplied"
    else:
        reason = "the dimensions and weight fit eBay's Large Letter band"

    return {
        "package_type": "large_letter" if is_large_letter else "other",
        "label": "Large Letter" if is_large_letter else "Parcel / other",
        "discount_gbp": (
            LARGE_LETTER_DISCOUNT_GBP
            if is_large_letter
            else OTHER_DELIVERY_DISCOUNT_GBP
        ),
        "dimensions_cm": dimensions,
        "weight_g": weight_g,
        "source": source,
        "rules_source": limits.get("source", "eBay metadata"),
        "service_code": limits.get("service_code"),
        "reason": reason,
    }


def apply_delivery_discount(
    price: float,
    decision: Mapping[str, Any],
) -> Tuple[float, bool]:
    """Apply the requested delivery deduction and keep an eBay-safe floor."""
    deduction = float(decision.get("discount_gbp", OTHER_DELIVERY_DISCOUNT_GBP))
    adjusted = round(float(price) - deduction, 2)
    if adjusted < MINIMUM_LISTING_PRICE_GBP:
        return MINIMUM_LISTING_PRICE_GBP, True
    return adjusted, False
