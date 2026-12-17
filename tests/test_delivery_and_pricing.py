from __future__ import annotations

from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET

import pytest
import requests

import CentralFunctions
import delivery
from conftest import RecordingIOBridge


class TestDeliveryUnitsMetadataAndBoundaries:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("353 x 250 x 25 mm", (35.3, 25.0, 2.5)),
            ("10 × 20 × 5 millimetres", (2.0, 1.0, 0.5)),
            ("10 x 5 x 1 inches", (25.4, 12.7, 2.54)),
            ('2 x 4 x 1 "', (10.16, 5.08, 2.54)),
            ("no dimensions here", None),
        ],
    )
    def test_parse_dimensions_cm_conversions(self, raw, expected):
        parsed = delivery._parse_dimensions_cm(raw)
        if expected is None:
            assert parsed is None
        else:
            assert parsed == pytest.approx(expected)

    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("250 g", 250.0),
            ("0.75 kilograms", 750.0),
            ("1.5 kilogrammes", 1500.0),
            ("1 lb", 453.59237),
            ("10 oz", 283.49523125),
            ("weight unknown", None),
        ],
    )
    def test_parse_weight_g_conversions(self, raw, expected):
        parsed = delivery._parse_weight_g(raw)
        if expected is None:
            assert parsed is None
        else:
            assert parsed == pytest.approx(expected)

    def test_extract_measurements_prefers_package_over_product_and_flat_fields(self):
        data = {
            "prodDetails": {
                "Item Dimensions": "50 x 40 x 30 cm",
                "Package Dimensions": "30 x 20 x 2 cm",
            },
            "productOverview": {
                "Item Weight": "900 g",
                "Package Weight": "400 g",
            },
        }
        decision = delivery.classify_ebay_delivery(data)
        assert decision["package_type"] == "large_letter"
        assert decision["dimensions_cm"] == (30.0, 20.0, 2.0)
        assert decision["weight_g"] == 400.0

        flat_decision = delivery.classify_ebay_delivery(
            {"Package Dimensions": "35.3 x 25.0 x 2.5 cm; 750 g"}
        )
        assert flat_decision["package_type"] == "large_letter"
        assert flat_decision["reason"] == "the dimensions and weight fit eBay's Large Letter band"

    def test_exact_boundary_overflow_switches_to_parcel(self):
        over_depth = delivery.classify_ebay_delivery(
            {"Package Dimensions": "35.3 x 25.0 x 2.51 cm; 750 g"}
        )
        assert over_depth["package_type"] == "other"
        assert "exceeds Large Letter dimensions" in over_depth["reason"]

        over_weight = delivery.classify_ebay_delivery(
            {"Package Dimensions": "35.3 x 25.0 x 2.5 cm; 750.1 g"}
        )
        assert over_weight["package_type"] == "other"
        assert "750g" in over_weight["reason"]

    def test_extract_ebay_large_letter_limits_raises_when_no_matching_service(self):
        with pytest.raises(ValueError, match="no valid Large Letter limits"):
            delivery.extract_ebay_large_letter_limits({"shippingServices": []})

        with pytest.raises(ValueError, match="no valid Large Letter limits"):
            delivery.extract_ebay_large_letter_limits(
                {
                    "shippingServices": [
                        {
                            "shippingService": "UK_RoyalMailSecondClassStandard",
                            "description": "Royal Mail 2nd Class Large Letter",
                            "validForSellingFlow": True,
                            "packageLimits": {
                                "dimensionUnit": "INCH",
                                "weightUnit": "GRAM",
                                "maxLength": 10,
                                "maxWidth": 8,
                                "maxHeight": 1,
                                "maxWeight": 500,
                            },
                        }
                    ]
                }
            )

    def test_get_ebay_large_letter_limits_caches_and_validates_token(
        self, make_http_response, monkeypatch: pytest.MonkeyPatch
    ):
        with pytest.raises(ValueError, match="application token is required"):
            delivery.get_ebay_large_letter_limits("")

        payload = {
            "shippingServices": [
                {
                    "shippingService": "UK_RoyalMailSecondClassStandard",
                    "description": "Royal Mail 2nd Class Large Letter",
                    "validForSellingFlow": True,
                    "packageLimits": {
                        "dimensionUnit": "CENTIMETER",
                        "weightUnit": "GRAM",
                        "maxLength": 35.3,
                        "maxWidth": 25.0,
                        "maxHeight": 2.5,
                        "maxWeight": 750.0,
                    },
                }
            ]
        }
        calls = []

        def fake_get(url, headers=None, timeout=None):
            calls.append((url, headers, timeout))
            return make_http_response(json_data=payload)

        clock = [1000.0]
        monkeypatch.setattr(delivery.time, "monotonic", lambda: clock[0])

        first = delivery.get_ebay_large_letter_limits("app-tok", http_get=fake_get)
        second = delivery.get_ebay_large_letter_limits("app-tok", http_get=fake_get)
        assert first["max_weight_g"] == 750.0
        assert second == first
        assert len(calls) == 1

        # Advance past TTL -> refetches
        clock[0] += delivery.EBAY_METADATA_CACHE_SECONDS + 1
        delivery.get_ebay_large_letter_limits("app-tok", http_get=fake_get)
        assert len(calls) == 2


class TestPricingMathAndAspectMapping:
    def test_calculate_ebay_fee_tiers(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(CentralFunctions, "FIXED_FEE", 0.72)
        assert CentralFunctions.calculate_ebay_fee(0) == pytest.approx(0.72)
        assert CentralFunctions.calculate_ebay_fee(-5) == pytest.approx(0.72)
        assert CentralFunctions.calculate_ebay_fee(100.0) == pytest.approx(0.72 + 4.0)
        assert CentralFunctions.calculate_ebay_fee(300.0) == pytest.approx(0.72 + 12.0)
        assert CentralFunctions.calculate_ebay_fee(500.0) == pytest.approx(0.72 + 12.0 + 4.0)
        assert CentralFunctions.calculate_ebay_fee(4000.0) == pytest.approx(0.72 + 12.0 + 74.0)
        # Above £4000, portion_in_tier_2 is capped at 4000 - 300 = 3700
        assert CentralFunctions.calculate_ebay_fee(5000.0) == pytest.approx(0.72 + 12.0 + 74.0)

    @pytest.mark.parametrize(
        "target_total",
        [1.50, 5.00, 19.99, 75.25, 299.99, 312.71, 312.72, 312.73, 315.00, 850.00, 3999.99, 4500.00],
    )
    def test_find_minimum_price_satisfies_minimality_invariant(
        self, target_total: float, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(CentralFunctions, "FIXED_FEE", 0.72)
        price = CentralFunctions.find_minimum_price(target_total)
        assert price + CentralFunctions.calculate_ebay_fee(price) >= target_total - 1e-9
        one_penny_less = round(price - 0.01, 2)
        assert one_penny_less + CentralFunctions.calculate_ebay_fee(one_penny_less) < target_total

    def test_aspect_mapping_and_case_sensitive_merge(self):
        assert CentralFunctions._norm("  Size\u2013Range! ") == "size-range"
        assert CentralFunctions.map_to_ebay_aspect_name("  Color   Name! ") == "Colour"
        assert CentralFunctions.map_to_ebay_aspect_name("Storage Option") == "Storage Capacity"
        assert CentralFunctions.map_to_ebay_aspect_name("Flavor Value") == "Flavour"
        assert CentralFunctions.map_to_ebay_aspect_name("Unmapped Custom Key") is None

        mapped = CentralFunctions.map_one_dict({"color": "Red", "CustomField": 42})
        assert mapped == {"Colour": "Red", "CustomField": "42"}

        merged = CentralFunctions.merge_specifics_in_order(
            {"Brand": "ScrapedBrand", "Colour": "Blue"},
            {"Colour": "Navy", "Size": None},
            {"Brand": "OverrideBrand"},
        )
        assert merged == {"Brand": "OverrideBrand", "Colour": "Navy"}


class TestCentralFunctionsTaxonomyAndTradingAPI:
    def test_category_tree_id_and_category_id_fallbacks(self, make_http_response):
        with patch(
            "CentralFunctions.requests.get",
            return_value=make_http_response(status_code=500, raise_http_error=True),
        ):
            assert CentralFunctions.categoryTreeID("tok") == 3

        CentralFunctions._CATEGORY_TREE_CACHE.clear()
        with patch("CentralFunctions.requests.get", side_effect=RuntimeError("boom")):
            assert CentralFunctions.categoryTreeID("tok") == 3

        # categoryID success, malformed suggestion fallback, and HTTP error fallback
        good_resp = make_http_response(
            json_data={"categorySuggestions": [{"category": {"categoryId": "99887"}}]}
        )
        with patch("CentralFunctions.requests.get", return_value=good_resp):
            assert CentralFunctions.categoryID("tok", 3, "Espresso Maker") == "99887"

        malformed_resp = make_http_response(
            json_data={"categorySuggestions": [{"unexpected": {}}]}
        )
        with patch("CentralFunctions.requests.get", return_value=malformed_resp):
            assert CentralFunctions.categoryID("tok", 3, "Espresso Maker") == 14254

        with patch(
            "CentralFunctions.requests.get",
            return_value=make_http_response(status_code=403, raise_http_error=True),
        ):
            assert CentralFunctions.categoryID("tok", 3, "Espresso Maker") == 14254

    def test_get_item_specifics_filters_scraped_merges_user_paste_and_resolves_ai_and_prompts(
        self, make_http_response, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("CUSTOM_SPECIFICS", "true")
        taxonomy = {
            "aspects": [
                {
                    "localizedAspectName": "Brand",
                    "aspectConstraint": {"aspectRequired": True, "aspectMode": "FREE_TEXT"},
                },
                {
                    "localizedAspectName": "Type",
                    "aspectConstraint": {"aspectRequired": True, "aspectMode": "SELECTION_ONLY"},
                    "aspectValues": [
                        {"localizedValue": "Stovetop"},
                        {"localizedValue": "Electric"},
                    ],
                },
                {
                    "localizedAspectName": "Colour",
                    "aspectConstraint": {"aspectRequired": True, "aspectMode": "SELECTION_ONLY"},
                    "aspectValues": [
                        {"localizedValue": "Silver"},
                        {"localizedValue": "Black"},
                    ],
                },
                {
                    "localizedAspectName": "Model",
                    "aspectConstraint": {"aspectRequired": True, "aspectMode": "FREE_TEXT"},
                    "aspectValues": [{"localizedValue": "Moka Express"}],
                },
                {
                    "localizedAspectName": "Material",
                    "aspectConstraint": {"aspectRequired": False, "aspectMode": "FREE_TEXT"},
                },
            ]
        }
        product_data = {
            "prodDetails": {
                "Brand": "DetailsBrand",
                "Manufacturer": "NotInTaxonomyShouldBeFiltered",
                "Type": "InvalidScrapedType",
            },
            "productOverview": {"Brand": "OverviewBrand"},
            "customSpecifics": {"ExtraUserField": "KeptEvenOutsideTaxonomy"},
        }
        # First prompt_text is CUSTOM_SPECIFICS paste; second prompt_text is missing FREE_TEXT 'Model'.
        # prompt_choice is called for 'Colour' because AI returns an invalid choice for Colour.
        io = RecordingIOBridge(
            text_responses=["Brand: PastedBrand | ExtraPaste: CustomVal", "Moka 6-Cup"],
            choice_responses=["Silver"],
        )

        with (
            patch(
                "CentralFunctions.requests.get",
                return_value=make_http_response(json_data=taxonomy),
            ),
            patch(
                "CentralFunctions.suggest_item_specifics_with_gemini",
                return_value={"Type": "Stovetop", "Colour": "NeonPink"},
            ) as mock_gemini,
        ):
            specifics = CentralFunctions.get_item_specifics("tok", "3", "555", product_data, io)

        # Gemini was called only for unresolved required aspects (Type had invalid selection; Colour & Model were missing)
        unresolved_names = [
            a["localizedAspectName"] for a in mock_gemini.call_args.args[1]
        ]
        assert unresolved_names == ["Type", "Colour", "Model"]
        assert "Brand" not in unresolved_names

        assert specifics["Brand"] == "PastedBrand"
        assert "Manufacturer" not in specifics
        assert specifics["ExtraUserField"] == "KeptEvenOutsideTaxonomy"
        assert specifics["ExtraPaste"] == "CustomVal"
        assert specifics["Type"] == "Stovetop"  # Resolved by AI override of invalid selection
        assert specifics["Colour"] == "Silver"  # Resolved by prompt_choice fallback
        assert specifics["Model"] == "Moka 6-Cup"  # Resolved by prompt_text fallback
        assert "Material" not in specifics  # Optional missing aspect never prompts

    def test_get_item_specifics_returns_empty_dict_on_http_error(self, make_http_response):
        io = RecordingIOBridge()
        with patch(
            "CentralFunctions.requests.get",
            return_value=make_http_response(status_code=502, text="Bad Gateway", raise_http_error=True),
        ):
            assert CentralFunctions.get_item_specifics("tok", "3", "555", {}, io) == {}
        assert any("API Error fetching aspects" in m for m in io.logs)

    def test_set_seller_note_escapes_xml_and_handles_success_and_failure(
        self, make_http_response
    ):
        io = RecordingIOBridge()
        ok_xml = (
            b'<SetUserNotesResponse xmlns="urn:ebay:apis:eBLBaseComponents">'
            b"<Ack>Success</Ack></SetUserNotesResponse>"
        )
        with patch(
            "CentralFunctions.requests.post",
            return_value=make_http_response(content=ok_xml),
        ) as mock_post:
            assert CentralFunctions.set_seller_note(
                "111222333444", "Box <A> & 'B'", "u-tok", "app", "dev", "cert", io
            ) is True

        sent_xml = mock_post.call_args.kwargs["data"].decode("utf-8")
        ET.fromstring(sent_xml)  # Must be well-formed XML
        assert "Box &lt;A&gt; &amp; 'B'" in sent_xml

        fail_xml = (
            b'<SetUserNotesResponse xmlns="urn:ebay:apis:eBLBaseComponents">'
            b"<Ack>Failure</Ack>"
            b"<Errors><ShortMessage>Invalid item</ShortMessage></Errors>"
            b"</SetUserNotesResponse>"
        )
        with patch(
            "CentralFunctions.requests.post",
            return_value=make_http_response(content=fail_xml),
        ):
            assert CentralFunctions.set_seller_note(
                "111222333444", "Note", "u-tok", "app", "dev", "cert", io
            ) is False

    def test_get_seller_note_paginates_sold_list_and_handles_missing_or_error(
        self, make_http_response
    ):
        page1 = b"""<?xml version="1.0" encoding="utf-8"?>
        <GetMyeBaySellingResponse xmlns="urn:ebay:apis:eBLBaseComponents">
          <Ack>Success</Ack>
          <SoldList>
            <OrderTransactionArray>
              <OrderTransaction><Transaction><Item><ItemID>999000111222</ItemID><PrivateNotes>Other item</PrivateNotes></Item></Transaction></OrderTransaction>
            </OrderTransactionArray>
            <PaginationResult><TotalNumberOfPages>2</TotalNumberOfPages></PaginationResult>
          </SoldList>
        </GetMyeBaySellingResponse>"""
        page2 = b"""<?xml version="1.0" encoding="utf-8"?>
        <GetMyeBaySellingResponse xmlns="urn:ebay:apis:eBLBaseComponents">
          <Ack>Success</Ack>
          <SoldList>
            <OrderTransactionArray>
              <OrderTransaction><Transaction><Item><ItemID>123456789012</ItemID><PrivateNotes>  Loft Box 7  </PrivateNotes></Item></Transaction></OrderTransaction>
            </OrderTransactionArray>
            <PaginationResult><TotalNumberOfPages>2</TotalNumberOfPages></PaginationResult>
          </SoldList>
        </GetMyeBaySellingResponse>"""

        io = RecordingIOBridge()
        with patch(
            "CentralFunctions.requests.post",
            side_effect=[make_http_response(content=page1), make_http_response(content=page2)],
        ) as mock_post:
            note = CentralFunctions.get_seller_note(
                "123456789012", "u-tok", "app", "dev", "cert", io
            )
        assert note == "Loft Box 7"
        assert mock_post.call_count == 2

        # Not in SoldList -> None
        no_match = b"""<?xml version="1.0" encoding="utf-8"?>
        <GetMyeBaySellingResponse xmlns="urn:ebay:apis:eBLBaseComponents">
          <Ack>Success</Ack><SoldList><PaginationResult><TotalNumberOfPages>1</TotalNumberOfPages></PaginationResult></SoldList>
        </GetMyeBaySellingResponse>"""
        with patch("CentralFunctions.requests.post", return_value=make_http_response(content=no_match)):
            assert CentralFunctions.get_seller_note("123456789012", "u", "a", "d", "c", io) is None

        # Failure Ack -> None
        err_xml = b"""<?xml version="1.0" encoding="utf-8"?>
        <GetMyeBaySellingResponse xmlns="urn:ebay:apis:eBLBaseComponents">
          <Ack>Failure</Ack><Errors><LongMessage>Auth expired</LongMessage></Errors>
        </GetMyeBaySellingResponse>"""
        with patch("CentralFunctions.requests.post", return_value=make_http_response(content=err_xml)):
            assert CentralFunctions.get_seller_note("123456789012", "u", "a", "d", "c", io) is None

    def test_inventory_quantity_inspection_revision_and_increment(self, make_http_response):
        io = RecordingIOBridge()
        assert CentralFunctions.revise_inventory_quantity("", 5, "u", "a", "d", "c", io) is False
        assert CentralFunctions.revise_inventory_quantity("123", -1, "u", "a", "d", "c", io) is False
        assert CentralFunctions.revise_inventory_quantity("123", "bad", "u", "a", "d", "c", io) is False  # type: ignore[arg-type]
        assert CentralFunctions.get_item_available_quantity("", "u", "a", "d", "c", io) is None
        assert CentralFunctions.increase_listing_quantity("123", 0, "u", "a", "d", "c", io) == (False, None, None)

        # Multi-variation listing returns None so variation inventory isn't corrupted
        variations_xml = b"""<?xml version="1.0" encoding="utf-8"?>
        <GetItemResponse xmlns="urn:ebay:apis:eBLBaseComponents">
          <Ack>Success</Ack>
          <Item>
            <Quantity>10</Quantity>
            <Variations><Variation><SKU>V1</SKU></Variation></Variations>
          </Item>
        </GetItemResponse>"""
        with patch("CentralFunctions.requests.post", return_value=make_http_response(content=variations_xml)):
            assert CentralFunctions.get_item_available_quantity("123", "u", "a", "d", "c", io) is None

        # Standard single-SKU GetItem (Quantity 7, Sold 3 -> Available 4) + ReviseInventoryStatus (+2 -> 6)
        get_item_xml = b"""<?xml version="1.0" encoding="utf-8"?>
        <GetItemResponse xmlns="urn:ebay:apis:eBLBaseComponents">
          <Ack>Success</Ack>
          <Item>
            <Quantity>7</Quantity>
            <SellingStatus><QuantitySold>3</QuantitySold></SellingStatus>
          </Item>
        </GetItemResponse>"""
        revise_ok_xml = b"""<?xml version="1.0" encoding="utf-8"?>
        <ReviseInventoryStatusResponse xmlns="urn:ebay:apis:eBLBaseComponents">
          <Ack>Warning</Ack>
        </ReviseInventoryStatusResponse>"""
        with patch(
            "CentralFunctions.requests.post",
            side_effect=[
                make_http_response(content=get_item_xml),
                make_http_response(content=revise_ok_xml),
            ],
        ) as mock_post:
            ok, old_q, new_q = CentralFunctions.increase_listing_quantity(
                "123456789012", 2, "u", "a", "d", "c", io
            )

        assert (ok, old_q, new_q) == (True, 4, 6)
        revise_body = mock_post.call_args_list[1].kwargs["data"].decode("utf-8")
        assert "<Quantity>6</Quantity>" in revise_body
