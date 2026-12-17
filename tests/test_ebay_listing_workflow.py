from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

import pytest

import ebay
from conftest import RecordingIOBridge


NS = "{urn:ebay:apis:eBLBaseComponents}"


def _add_item_success_xml(item_id: str = "287000111222", ack: str = "Success") -> bytes:
    return (
        f'<?xml version="1.0" encoding="utf-8"?>'
        f'<AddItemResponse xmlns="urn:ebay:apis:eBLBaseComponents">'
        f"<Ack>{ack}</Ack>"
        f"<ItemID>{item_id}</ItemID>"
        f"</AddItemResponse>"
    ).encode("utf-8")


def _add_item_failure_xml(*errors: tuple[str, str]) -> bytes:
    err_nodes = "".join(
        f"<Errors><ShortMessage>{ebay.esc_xml(s)}</ShortMessage>"
        f"<LongMessage>{ebay.esc_xml(l)}</LongMessage></Errors>"
        for s, l in errors
    )
    return (
        f'<?xml version="1.0" encoding="utf-8"?>'
        f'<AddItemResponse xmlns="urn:ebay:apis:eBLBaseComponents">'
        f"<Ack>Failure</Ack>{err_nodes}</AddItemResponse>"
    ).encode("utf-8")


class TestEbayPureHelpers:
    @pytest.mark.parametrize(
        "url,expected",
        [
            ("https://i.ebayimg.com/images/g/abc/s-l1600.jpg", True),
            ("https://ebayimg.com/img.jpg", True),
            ("https://evil-ebayimg.com/img.jpg", False),
            ("https://m.media-amazon.com/images/I/abc.jpg", False),
            ("", False),
        ],
    )
    def test_is_ebay_hosted_image_url(self, url, expected):
        assert ebay._is_ebay_hosted_image_url(url) is expected

    def test_ebay_rest_error_message_formats_all_payload_variants(self, make_http_response):
        r1 = make_http_response(
            status_code=400,
            json_data={"errors": {"errorId": 190204, "longMessage": "Download failed"}},
        )
        assert ebay._ebay_rest_error_message(r1) == "Download failed (error 190204)"

        r2 = make_http_response(
            status_code=401,
            json_data={"error_description": "Invalid access token"},
        )
        assert ebay._ebay_rest_error_message(r2) == "Invalid access token"

        r3 = make_http_response(status_code=503, text="Service Unavailable Upstream")
        assert ebay._ebay_rest_error_message(r3) == "Service Unavailable Upstream"

        r4 = make_http_response(status_code=504, text="")
        assert ebay._ebay_rest_error_message(r4) == "HTTP 504"

    def test_build_listing_open_url_respects_mode(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(ebay, "OPEN_LISTING_PAGE", "edit")
        assert "mode=ReviseItem&itemId=555666" in ebay._build_listing_open_url(" 555666 ")
        monkeypatch.setattr(ebay, "OPEN_LISTING_PAGE", "view")
        assert ebay._build_listing_open_url("555666") == "https://www.ebay.co.uk/itm/555666"

    @pytest.mark.parametrize(
        "msg,expected",
        [
            ("The item specific Brand is missing", "Brand"),
            ("Error: item specific Storage Capacity is missing", "Storage Capacity"),
            ("Add Colour to this listing", "Colour"),
            ("Department is required", "Department"),
            ("Please specify Size before listing", "Size"),
            ("", None),
            ("Totally unrelated server timeout", None),
        ],
    )
    def test_detect_missing_field(self, msg, expected):
        assert ebay._detect_missing_field(msg) == expected

    @pytest.mark.parametrize(
        "errors,expected_id",
        [
            ([{"short": "Duplicate", "long": "Matches existing listing (287289972584)."}], "287289972584"),
            ([{"short": "Item ID: 123456789012", "long": ""}], "123456789012"),
            ([{"short": "", "long": "See itemId=987654321000 for details"}], "987654321000"),
            ([{"short": "", "long": "An item you already have on eBay 111222333444"}], "111222333444"),
            ([], None),
            ([{"short": "Duplicate", "long": "No digits here"}], None),
        ],
    )
    def test_parse_duplicate_listing_item_id(self, errors, expected_id):
        assert ebay._parse_duplicate_listing_item_id(errors) == expected_id

    def test_logged_seller_note_history_reads_and_deduplicates_jsonl(self, tmp_path: Path):
        assert ebay._logged_seller_note_history("12345") is None
        logs_dir = tmp_path / "logs"
        logs_dir.mkdir()
        jsonl = logs_dir / "listings.jsonl"
        lines = [
            json.dumps({"ebay_response": "<ItemID>12345</ItemID>", "seller_note": "Shelf 1"}),
            "{corrupt json line with 12345",
            json.dumps({"ebay_response": "<ItemID>12345</ItemID>", "seller_note": "Shelf 1"}),
            json.dumps({"ebay_response": "<ItemID>12345</ItemID>", "seller_note": "Box 2"}),
            json.dumps({"ebay_response": "<ItemID>99999</ItemID>", "seller_note": "Other"}),
        ]
        jsonl.write_text("\n".join(lines) + "\n", encoding="utf-8")
        assert ebay._logged_seller_note_history("12345") == "Shelf 1\nBox 2"
        assert ebay._logged_seller_note_history("00000") is None

    def test_handle_duplicate_listing_cancel_skip_and_missing_id_prompt(self):
        # Missing ID + blank prompt -> duplicate_skipped
        io_blank = RecordingIOBridge(text_responses=[""])
        res_blank = ebay._handle_duplicate_listing(
            io=io_blank,
            existing_item_id=None,
            attempted_qty=1,
            attempted_note="",
            user_token="u",
            app_id="a",
            dev_id="d",
            cert_id="c",
        )
        assert res_blank == {"ok": True, "result": "duplicate_skipped", "existing_item_id": None}

        # Cancel -> ok: False
        io_cancel = RecordingIOBridge(choice_responses=["Cancel"])
        res_cancel = ebay._handle_duplicate_listing(
            io=io_cancel,
            existing_item_id="123456789012",
            attempted_qty=1,
            attempted_note="",
            user_token="u",
            app_id="a",
            dev_id="d",
            cert_id="c",
        )
        assert res_cancel["ok"] is False
        assert res_cancel["error"] == "duplicate_cancelled"

        # Skip -> ok: True, duplicate_skipped
        io_skip = RecordingIOBridge(choice_responses=["Skip (do not list)"])
        res_skip = ebay._handle_duplicate_listing(
            io=io_skip,
            existing_item_id="123456789012",
            attempted_qty=1,
            attempted_note="",
            user_token="u",
            app_id="a",
            dev_id="d",
            cert_id="c",
        )
        assert res_skip == {
            "ok": True,
            "result": "duplicate_skipped",
            "existing_item_id": "123456789012",
        }


class TestListOnEbayFullWorkflow:
    def test_happy_path_listing_builds_valid_xml_sanitises_banned_content_sets_note_and_logs_jsonl(
        self, sample_tokens_file: Path, make_http_response, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("SELLER_PAY_FEE", "false")
        long_title = (
            "Bialetti Moka Express Classic Italian Stovetop Espresso Maker "
            "6 Cup Aluminium Silver Kitchen Coffee Pot Extra Words"
        )
        assert len(long_title) > 80

        desc_img = "https://m.media-amazon.com/images/S/aplus/banner.__CR0,0,1464,600_PT0_SX1464_V1___.jpg"
        gallery_img = "https://m.media-amazon.com/images/I/MAIN.jpg"

        product = {
            "URL": "https://www.amazon.co.uk/dp/B0000AN3QI",
            "Title": long_title,
            "Price": 20.00,
            "discount_type": "percentage",
            "discount_value": 0.10,  # 20 -> 18, then >6 minus 1 -> 17.00
            "quantity": 3,
            "sellerNote": "Garage Rack 4",
            "imageUrls": [gallery_img],
            "productOverview": {
                "Brand": "Bialetti",
                "Retailer": "Sold by Amazon UK",  # Banned phrase -> stripped
            },
            "featuredBullets": [
                "Rich stovetop espresso. Includes 2-year warranty from manufacturer.",
                "Contact us on Amazon for customer service.",  # Entirely banned -> dropped
            ],
            "Product details": {
                "Material": "Aluminium",
                "Product Warranty": "2 years limited",  # Entire table row must be decomposed
                "FactsList": "Made in Italy; Contact customer support anytime",
            },
            "whatIsInTheBox": ["1 x Coffee Maker", "Amazon warranty card"],
            "importantInformation": "Hand wash only. Contact us for support.",
            "detailBullets": {"Model": "0001163"},
            "description": f'<p>Great coffee. Amazon exclusive.</p><img src="{desc_img}"/>',
            "customSpecifics": {"colour": "Silver"},
        }

        hosted_map = {
            gallery_img: "https://i.ebayimg.com/images/g/mainhash/s-l1600.jpg",
            desc_img: "https://i.ebayimg.com/00/s/NjAwWDE0NjQ=/z/BannerHash/$_1.JPG?set_id=8800005007",
        }
        note_ok_xml = (
            b'<SetUserNotesResponse xmlns="urn:ebay:apis:eBLBaseComponents">'
            b"<Ack>Success</Ack></SetUserNotesResponse>"
        )

        io = RecordingIOBridge()
        with (
            patch("ebay._host_images_on_ebay", return_value=hosted_map),
            patch("ebay.categoryTreeID", return_value="3"),
            patch("ebay.categoryID", return_value="20672"),
            patch("ebay.get_item_specifics", return_value={"Brand": "Bialetti", "Type": "Stovetop"}),
            patch(
                "requests.post",
                side_effect=[
                    make_http_response(content=_add_item_success_xml("287999888777")),
                    make_http_response(content=note_ok_xml),
                ],
            ) as mock_posts,
        ):
            result = ebay.list_on_ebay(product, io)

        assert result["ok"] is True
        assert result["item_id"] == "287999888777"
        assert io.log != ebay.list_on_ebay  # io.log restored
        assert mock_posts.call_count == 2

        # Inspect AddItem XML payload
        sent_xml = mock_posts.call_args_list[0].kwargs["data"].decode("utf-8")
        tree = ET.fromstring(sent_xml)
        title_text = tree.findtext(f".//{NS}Item/{NS}Title")
        assert len(title_text) == 80
        assert title_text == long_title[:80]
        assert tree.findtext(f".//{NS}Item/{NS}StartPrice") == "17.00"
        assert tree.findtext(f".//{NS}Item/{NS}Quantity") == "3"
        assert tree.findtext(f".//{NS}Item/{NS}PrimaryCategory/{NS}CategoryID") == "20672"

        desc_html = tree.findtext(f".//{NS}Item/{NS}Description")
        assert long_title in desc_html  # Full uncropped title inside HTML description
        assert "Rich stovetop espresso." in desc_html
        assert "Made in Italy" in desc_html
        assert "1 x Coffee Maker" in desc_html
        assert "Hand wash only." in desc_html
        # All banned phrases and warranty rows must be absent from final description
        for banned in ("warranty", "amazon", "customer support", "customer service", "contact us"):
            assert banned not in desc_html.lower()
        # Description image rewritten to upgraded s-l1600 eBay CDN URL
        assert "https://i.ebayimg.com/images/g/BannerHash/s-l1600.jpg" in desc_html
        assert "media-amazon.com" not in desc_html

        # Custom specifics mapped ('colour' -> 'Colour') and merged
        spec_pairs = {
            nv.findtext(f"{NS}Name"): nv.findtext(f"{NS}Value")
            for nv in tree.findall(f".//{NS}ItemSpecifics/{NS}NameValueList")
        }
        assert spec_pairs == {"Brand": "Bialetti", "Type": "Stovetop", "Colour": "Silver"}

        # Seller note set and listing page opened
        note_xml = mock_posts.call_args_list[1].kwargs["data"].decode("utf-8")
        assert "<NoteText>Garage Rack 4</NoteText>" in note_xml
        assert any("287999888777" in u for u in io.opened_urls)

        # Structured JSONL record saved
        jsonl_path = tmp_path / "logs" / "listings.jsonl"
        assert jsonl_path.exists()
        record = json.loads(jsonl_path.read_text(encoding="utf-8").strip())
        assert record["source_amazon_url"] == "https://www.amazon.co.uk/dp/B0000AN3QI"
        assert record["seller_note"] == "Garage Rack 4"
        assert len(record["logs"]) > 0

    def test_small_price_under_6_gbp_prompts_deduction_and_seller_pay_fee_applies(
        self, sample_tokens_file: Path, make_http_response, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("SELLER_PAY_FEE", "true")
        img = "https://m.media-amazon.com/images/I/SMALL.jpg"
        product = {
            "URL": "https://www.amazon.co.uk/dp/B0SMALL",
            "Title": "N/A",
            "Price": -1.0,
            "discount_type": "fixed",
            "discount_value": 0.50,
            "imageUrls": img,  # Single string imageUrls supported
        }
        # Prompts: 1) Title ("Manual Title"), 2) Price ("5.50" -> minus 0.50 voucher = 5.00), 3) <£6 take off ("1.00" -> 4.00)
        io = RecordingIOBridge(text_responses=["Manual Title", "5.50", "1.00"])
        with (
            patch("ebay._host_images_on_ebay", return_value={img: "https://i.ebayimg.com/images/g/s/s-l1600.jpg"}),
            patch("ebay.categoryTreeID", return_value="3"),
            patch("ebay.categoryID", return_value="100"),
            patch("ebay.get_item_specifics", return_value={}),
            patch(
                "ebay.requests.post",
                return_value=make_http_response(content=_add_item_success_xml("111000111000")),
            ) as mock_post,
        ):
            res = ebay._list_on_ebay_impl(product, io)

        assert res["ok"] is True
        sent_xml = mock_post.call_args.kwargs["data"].decode("utf-8")
        tree = ET.fromstring(sent_xml)
        assert tree.findtext(f".//{NS}Item/{NS}Title") == "Manual Title"
        start_price = float(tree.findtext(f".//{NS}Item/{NS}StartPrice"))
        assert start_price == pytest.approx(ebay.find_minimum_price(4.00))

    def test_early_validation_failures_missing_price_images_tokens_and_eps_failure(
        self, tmp_path: Path
    ):
        # 1. Missing price (user enters 0)
        io_price = RecordingIOBridge(text_responses=["0"])
        res_price = ebay._list_on_ebay_impl(
            {"Title": "Widget", "Price": -1.0, "imageUrls": ["https://m.media-amazon.com/a.jpg"]},
            io_price,
        )
        assert res_price["ok"] is False and res_price["error"] == "missing_price"

        # 2. Missing valid HTTPS images
        io_img = RecordingIOBridge()
        res_img = ebay._list_on_ebay_impl(
            {"Title": "Widget", "Price": 12.0, "imageUrls": ["http://insecure.example.com/a.jpg"]},
            io_img,
        )
        assert res_img["ok"] is False and res_img["error"] == "missing_images"

        # 3. Missing ebay_tokens.json
        res_tok = ebay._list_on_ebay_impl(
            {"Title": "Widget", "Price": 12.0, "imageUrls": ["https://m.media-amazon.com/a.jpg"]},
            RecordingIOBridge(),
        )
        assert res_tok == {"ok": False, "error": "missing_tokens"}

        # 4. All images skipped by EPS
        (tmp_path / "ebay_tokens.json").write_text(
            json.dumps(
                {
                    "user_token": {"access_token": "u"},
                    "application_token": {"access_token": "a"},
                }
            ),
            encoding="utf-8",
        )
        with (
            patch("ebay._host_images_on_ebay", return_value={}),
            patch("ebay.categoryTreeID", return_value="3"),
            patch("ebay.categoryID", return_value="100"),
            patch("ebay.get_item_specifics", return_value={}),
        ):
            res_eps = ebay._list_on_ebay_impl(
                {"Title": "Widget", "Price": 12.0, "imageUrls": ["https://m.media-amazon.com/a.jpg"]},
                RecordingIOBridge(),
            )
        assert res_eps["ok"] is False and res_eps["error"] == "image_upload_failed"

    def test_retry_loop_resolves_missing_specific_before_best_offer_conflict(
        self, sample_tokens_file: Path, make_http_response
    ):
        img = "https://m.media-amazon.com/images/I/RETRY.jpg"
        # Attempt 1: Both Best Offer conflict AND missing 'Style' -> resolves 'Style' first without prompting Best Offer
        attempt1 = make_http_response(
            content=_add_item_failure_xml(
                ("Best Offer warning", "If this item sells by a Best Offer, immediate payment cannot be required."),
                ("Missing specific", "The item specific Style is missing."),
            )
        )
        # Attempt 2: Only Best Offer conflict -> prompts choice -> user disables Best Offer
        attempt2 = make_http_response(
            content=_add_item_failure_xml(
                ("Best Offer conflict", "Best Offer cannot be combined with immediate payment."),
            )
        )
        # Attempt 3: Success
        attempt3 = make_http_response(content=_add_item_success_xml("999111222333"))

        io = RecordingIOBridge(
            text_responses=["Modern"],
            choice_responses=["Disable Best Offer"],
        )
        with (
            patch("ebay._host_images_on_ebay", return_value={img: "https://i.ebayimg.com/images/g/r/s-l1600.jpg"}),
            patch("ebay.categoryTreeID", return_value="3"),
            patch("ebay.categoryID", return_value="100"),
            patch("ebay.get_item_specifics", return_value={"Brand": "Acme"}),
            patch("ebay.requests.post", side_effect=[attempt1, attempt2, attempt3]) as mock_post,
        ):
            res = ebay._list_on_ebay_impl(
                {"Title": "Lamp", "Price": 15.0, "imageUrls": [img]},
                io,
            )

        assert res["ok"] is True
        assert res["item_id"] == "999111222333"
        assert mock_post.call_count == 3
        final_xml = mock_post.call_args_list[2].kwargs["data"].decode("utf-8")
        assert "<Name>Style</Name><Value>Modern</Value>" in final_xml
        assert "<BestOfferEnabled>false</BestOfferEnabled>" in final_xml

    def test_retry_loop_auto_truncates_overlong_field_and_handles_duplicate_policy(
        self, sample_tokens_file: Path, make_http_response
    ):
        img = "https://m.media-amazon.com/images/I/LEN.jpg"
        overlong_val = "SuperLongTypeDescriptionValue"
        attempt1 = make_http_response(
            content=_add_item_failure_xml(
                (
                    "Value too long",
                    f'Type\'s value of "{overlong_val}" is too long. Enter a value of no more than 10 characters.',
                )
            )
        )
        attempt2 = make_http_response(
            content=_add_item_failure_xml(
                (
                    "Duplicate listings policy",
                    "This listing violates the Duplicate listings policy (287123456789).",
                )
            )
        )

        # User accepts default on prompt_text -> auto-truncates to 10 chars; then skips duplicate on Attempt 2
        io = RecordingIOBridge(
            text_responses=[overlong_val],
            choice_responses=["Skip (do not list)"],
        )
        with (
            patch("ebay._host_images_on_ebay", return_value={img: "https://i.ebayimg.com/images/g/l/s-l1600.jpg"}),
            patch("ebay.categoryTreeID", return_value="3"),
            patch("ebay.categoryID", return_value="100"),
            patch("ebay.get_item_specifics", return_value={"Type": overlong_val}),
            patch("ebay.requests.post", side_effect=[attempt1, attempt2]) as mock_post,
        ):
            res = ebay._list_on_ebay_impl(
                {"Title": "Gadget", "Price": 15.0, "imageUrls": [img]},
                io,
            )

        assert res["ok"] is True
        assert res["ack"] == "DuplicateHandled"
        assert res["existing_item_id"] == "287123456789"
        retry_xml = mock_post.call_args_list[1].kwargs["data"].decode("utf-8")
        assert f"<Name>Type</Name><Value>{overlong_val[:10]}</Value>" in retry_xml

    def test_unrecognised_error_xml_parse_error_max_retries_and_cancelled_wrapper(
        self, sample_tokens_file: Path, make_http_response, tmp_path: Path
    ):
        img = "https://m.media-amazon.com/images/I/ERR.jpg"
        base_patches = (
            patch("ebay._host_images_on_ebay", return_value={img: "https://i.ebayimg.com/images/g/e/s-l1600.jpg"}),
            patch("ebay.categoryTreeID", return_value="3"),
            patch("ebay.categoryID", return_value="100"),
            patch("ebay.get_item_specifics", return_value={}),
        )

        with base_patches[0], base_patches[1], base_patches[2], base_patches[3]:
            # Unrecognised eBay error stops immediately on attempt 1
            unrec = make_http_response(
                content=_add_item_failure_xml(("Account suspended", "Seller account restricted."))
            )
            with patch("ebay.requests.post", return_value=unrec) as p1:
                r1 = ebay._list_on_ebay_impl({"Title": "X", "Price": 10.0, "imageUrls": [img]}, RecordingIOBridge())
            assert r1["ok"] is False and r1["ack"] == "Failure"
            assert p1.call_count == 1

            # Corrupt XML response -> parse_error
            bad_xml = make_http_response(content=b"<not-closed-xml")
            with patch("ebay.requests.post", return_value=bad_xml):
                r2 = ebay._list_on_ebay_impl({"Title": "X", "Price": 10.0, "imageUrls": [img]}, RecordingIOBridge())
            assert r2 == {"ok": False, "error": "parse_error"}

            # 4 consecutive handled failures -> max_retries
            missing_brand = make_http_response(
                content=_add_item_failure_xml(("Missing", "The item specific Brand is missing."))
            )
            io_retry = RecordingIOBridge(text_responses=["B1", "B2", "B3", "B4"])
            with patch("ebay.requests.post", return_value=missing_brand) as p3:
                r3 = ebay._list_on_ebay_impl({"Title": "X", "Price": 10.0, "imageUrls": [img]}, io_retry)
            assert r3 == {"ok": False, "error": "max_retries"}
            assert p3.call_count == 4

        # Wrapper catches cancellation exception and logs "Cancelled by user" to listings.jsonl
        with patch("ebay._list_on_ebay_impl", side_effect=RuntimeError("Operation cancelled by user.")):
            r_cancel = ebay.list_on_ebay({"Title": "Cancelled Item", "URL": "https://www.amazon.co.uk/dp/B01"}, RecordingIOBridge())
        assert r_cancel["ok"] is False and r_cancel["error"] == "exception"
        records = [
            json.loads(line)
            for line in (tmp_path / "logs" / "listings.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert records[-1]["status"] == "Cancelled by user"
