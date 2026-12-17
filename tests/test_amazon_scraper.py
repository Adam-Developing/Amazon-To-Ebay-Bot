from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from bs4 import BeautifulSoup

import amazon
from conftest import RecordingIOBridge


class TestAmazonTableAndFactExtractors:
    def test_handle_table_extracts_valid_rows_and_ignores_blocked_keys_and_non_ascii(self):
        html = """
        <div id="prodDetails">
          <table>
            <tr><th>Brand</th><td>  Acme™  </td></tr>
            <tr><th>ASIN</th><td>B08N5WRWNW</td></tr>
            <tr><th>Customer Reviews</th><td>4.8 out of 5</td></tr>
            <tr><th>Best Sellers Rank</th><td>#10 in Home</td></tr>
            <tr><th>Date First Available</th><td>1 Jan 2025</td></tr>
            <tr><th>Material</th><td>Stainless\u200e Steel</td></tr>
            <tr><td>Missing Header</td></tr>
          </table>
        </div>
        """
        page = BeautifulSoup(html, "html.parser")
        assert amazon.handle_table(page, "prodDetails") == {
            "Brand": "Acme",
            "Material": "Stainless Steel",
        }
        assert amazon.handle_table(page, "nonExistent") == {}

    def test_handle_alt_table_parses_tech_table_and_skips_short_rows(self):
        html = """
        <table id="tech">
          <tr>\n<td>Wattage</td>\n<td>1200W™</td>\n</tr>
          <tr><td>Incomplete</td></tr>
        </table>
        """
        page = BeautifulSoup(html, "html.parser")
        assert amazon.handle_alt_table(page, "tech") == {"Wattage": "1200W"}

    def test_handle_list_parses_detail_bullets_and_filters_ignored_keys(self):
        html = """
        <div id="detailBullets_feature_div">
          <ul>
            <li><span>\n<span>Manufacturer : </span>\n<span>  Acme   Corp  </span>\n</span></li>
            <li><span>\n<span>ASIN : </span>\n<span>B099999999</span>\n</span></li>
            <li><span><span>Malformed</span></span></li>
          </ul>
        </div>
        """
        page = BeautifulSoup(html, "html.parser")
        assert amazon.handle_list(page, "detailBullets_feature_div") == {
            "Manufacturer": "Acme Corp"
        }
        assert amazon.handle_list(page, "missing") == {}
        empty_ul_page = BeautifulSoup('<div id="detailBullets_feature_div"></div>', "html.parser")
        assert amazon.handle_list(empty_ul_page, "detailBullets_feature_div") == {}

    def test_handle_html_content_returns_markup_or_none(self):
        page = BeautifulSoup('<div id="important-information"><p>Keep dry</p></div>', "html.parser")
        assert amazon.handle_html_content(page, "important-information") == (
            '<div id="important-information"><p>Keep dry</p></div>'
        )
        assert amazon.handle_html_content(page, "absent") is None

    def test_get_product_facts_and_facts_list_deduplicate_and_filter(self):
        html = """
        <div id="productFactsDesktopExpander">
          <div>
            <div class="product-facts-detail">
              <div class="a-col-left"><span>Fabric Type:</span></div>
              <div class="a-col-right"><span>100%   Cotton™</span></div>
            </div>
            <div class="product-facts-detail">
              <div class="a-col-left"><span>ASIN</span></div>
              <div class="a-col-right"><span>B012345678</span></div>
            </div>
            <div class="product-facts-detail">
              <div class="a-col-left"><span>Empty Value</span></div>
              <div class="a-col-right"><span>   </span></div>
            </div>
            <ul>
              <li><span>Machine   washable</span></li>
              <li><span>Machine washable</span></li>
              <li>Breathable weave</li>
            </ul>
          </div>
        </div>
        """
        page = BeautifulSoup(html, "html.parser")
        assert amazon.get_product_facts(page) == {"Fabric Type": "100% Cotton"}
        assert amazon.get_product_facts_list(page) == ["Machine washable", "Breathable weave"]

    def test_get_product_facts_list_falls_back_to_root_ul_or_empty(self):
        fallback_page = BeautifulSoup(
            '<div id="productFactsDesktopExpander"><ul><li><span>Fact A</span></li></ul></div>',
            "html.parser",
        )
        assert amazon.get_product_facts_list(fallback_page) == ["Fact A"]
        empty_page = BeautifulSoup("<div></div>", "html.parser")
        assert amazon.get_product_facts(empty_page) == {}
        assert amazon.get_product_facts_list(empty_page) == []

    def test_get_info_respects_id_order_and_get_product_overview_and_witb(self):
        tech_only = BeautifulSoup(
            '<table id="tech"><tr>\n<td>Voltage</td>\n<td>240V</td>\n</tr></table>',
            "html.parser",
        )
        assert amazon.get_info(tech_only, ids=["tech"]) == {"Voltage": "240V"}
        assert amazon.get_info(tech_only, ids=["unknown"]) == {}

        overview_html = """
        <div id="productOverview_feature_div">
          <table>
            <tr>\n<td>Brand</td>\n<td>Bialetti™</td>\n</tr>
            <tr>\n<td>Colour</td>\n<td>Silver</td>\n</tr>
          </table>
        </div>
        <ul id="witb-content-list">
          <li><span>1 x   Coffee Maker</span></li>
          <li><span>1 x Coffee Maker</span></li>
          <li>Instruction Manual</li>
        </ul>
        """
        page = BeautifulSoup(overview_html, "html.parser")
        assert amazon.get_product_overview(page) == {"Brand": "Bialetti", "Colour": "Silver"}
        assert amazon.get_whats_in_the_box(page) == ["1 x Coffee Maker", "Instruction Manual"]
        assert amazon.get_whats_in_the_box(BeautifulSoup("<div/>", "html.parser")) == []


class TestAmazonImageNormalizationAndDescriptionHelpers:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            (None, ""),
            (12345, ""),
            ("", ""),
            ("data:image/gif;base64,R0lGODlh", ""),
            ("/relative/image.jpg", ""),
            ("https://images-na.ssl-images-amazon.com/images/G/01/grey-pixel.gif", ""),
            ("https://m.media-amazon.com/images/G/01/ui/loadIndicators/spacer.gif", ""),
            (
                "//m.media-amazon.com/images/I/71abc._AC_SL1500_.jpg",
                "https://m.media-amazon.com/images/I/71abc.jpg",
            ),
            (
                r"https:\/\/m.media-amazon.com\/images\/I\/81xyz._SX679_.png?foo=1&amp;bar=2",
                "https://m.media-amazon.com/images/I/81xyz.png?foo=1&bar=2",
            ),
            (
                "https://m.media-amazon.com/images/S/aplus/banner.__CR0,0,1464,600_PT0_SX1464_V1___.jpg",
                "https://m.media-amazon.com/images/S/aplus/banner.jpg",
            ),
        ],
    )
    def test_normalise_amazon_image_url(self, raw, expected):
        assert amazon._normalise_amazon_image_url(raw) == expected

    @pytest.mark.parametrize(
        "url,expected_width",
        [
            ("", None),
            ("https://m.media-amazon.com/images/I/plain.jpg", None),
            ("https://m.media-amazon.com/images/I/pic._SX300_.jpg", 300),
            ("https://m.media-amazon.com/images/I/pic._SL1500_.jpg", 1500),
            ("https://m.media-amazon.com/images/I/pic._SR970,300_.jpg", 970),
            ("https://m.media-amazon.com/images/S/aplus/pic.__CR0,0,1464,600_.png", 1464),
        ],
    )
    def test_extract_amazon_image_width_hint(self, url, expected_width):
        assert amazon._extract_amazon_image_width_hint(url) == expected_width

    def test_resolve_description_img_src_handles_dynamic_json_and_noscript(self):
        dyn_soup = BeautifulSoup(
            '<img src="data:image/gif;base64,AAA" '
            'data-a-dynamic-image="{&quot;https://m.media-amazon.com/small.jpg&quot;:[100,100],'
            '&quot;https://m.media-amazon.com/large.jpg&quot;:[800,600]}"/>',
            "html.parser",
        )
        assert (
            amazon._resolve_description_img_src(dyn_soup.find("img"))
            == "https://m.media-amazon.com/large.jpg"
        )

        ns_soup = BeautifulSoup(
            '<div><img src="https://m.media-amazon.com/grey-pixel.gif"/>'
            '<noscript><img src="//m.media-amazon.com/real-banner.png"/></noscript></div>',
            "html.parser",
        )
        assert (
            amazon._resolve_description_img_src(ns_soup.find("img"))
            == "https://m.media-amazon.com/real-banner.png"
        )

    def test_get_image_urls_deduplicates_and_handles_invalid_dynamic_json(self):
        html = """
        <div id="imageBlock">
          <img id="landingImage"
               data-a-dynamic-image="not-valid-json"
               data-lazy-src="https://m.media-amazon.com/images/I/FIRST._AC_SX500_.jpg"/>
        </div>
        <div id="altImages">
          <img data-old-hires="https://m.media-amazon.com/images/I/FIRST._AC_SL1500_.jpg"/>
          <img data-old-hires="" data-src="//m.media-amazon.com/images/I/SECOND._AC_SY400_.jpg"/>
        </div>
        """
        page = BeautifulSoup(html, "html.parser")
        assert amazon.get_image_urls(page) == [
            "https://m.media-amazon.com/images/I/FIRST.jpg",
            "https://m.media-amazon.com/images/I/SECOND.jpg",
        ]

    def test_get_product_description_fallbacks_sanitisation_and_carousel_bars(self):
        # A+ without "Product Description" header must NOT steal precedence from #productDescription
        html = """
        <div id="aplus">
          <h2>From the manufacturer</h2>
          <p>Brand story that should be skipped when standard description exists.</p>
        </div>
        <div id="productDescription">
          <!-- hidden comment -->
          <style>.bad { color: red; }</style>
          <script>alert('xss')</script>
          <p><span class="a-text-bold">Rich espresso</span> at home.</p>
          <div class="aplus-carousel-actions">
            <button>Step 1</button>
            <button>Step 2</button>
          </div>
          <ul class="a-carousel">
            <li class="a-carousel-card"><p>Grind beans finely.</p></li>
          </ul>
          <div class="a-carousel-goto-nextpage">Next</div>
          <div class="video-player-wrapper"><p>Watch video</p></div>
        </div>
        """
        page = BeautifulSoup(html, "html.parser")
        cleaned = amazon.get_product_description(page)
        assert "From the manufacturer" not in cleaned
        assert "alert(" not in cleaned
        assert "Watch video" not in cleaned
        assert "Next" not in cleaned
        assert "<strong>Rich espresso</strong>" in cleaned
        assert "Step 1" in cleaned and "Step 2" in cleaned
        assert "Grind beans finely." in cleaned

    def test_get_product_description_book_and_pqv_fallbacks_and_empty_header(self):
        book_page = BeautifulSoup(
            '<div id="bookDescription_feature_div">'
            '<div class="a-expander-content"><p>A gripping thriller.</p></div>'
            "</div>",
            "html.parser",
        )
        assert amazon.get_product_description(book_page) == "<p>A gripping thriller.</p>"

        pqv_page = BeautifulSoup(
            '<div id="pqv-description"><p>Quick view summary.</p></div>',
            "html.parser",
        )
        assert amazon.get_product_description(pqv_page) == "<p>Quick view summary.</p>"

        header_only = BeautifulSoup(
            '<div id="productDescription"><h2>Product Description</h2></div>',
            "html.parser",
        )
        assert amazon.get_product_description(header_only) == ""


class TestScrapeAmazonEndToEnd:
    def test_scrape_amazon_full_page_with_percentage_voucher_and_carry_through_fields(
        self, make_http_response, tmp_path: Path
    ):
        html = """
        <html>
          <body>
            <span id="productTitle">  Bialetti Moka Express™ 6 Cup  </span>
            <div id="corePrice_feature_div">
              <span class="a-price"><span class="a-offscreen">£29.99</span></span>
            </div>
            <span class="dealBadge">Limited time deal</span>
            <span class="couponLabelText">Apply 10% voucher | Shop items | Terms</span>
            <div id="feature-bullets">
              <ul>
                <li><span class="a-list-item">Classic Italian stovetop</span></li>
                <li><span class="a-list-item">Aluminium body</span></li>
              </ul>
            </div>
            <ul id="witb-content-list">
              <li><span>1 x Moka Express</span></li>
            </ul>
            <div id="important-information"><p>Hand wash only.</p></div>
            <div id="productDescription"><p>Authentic espresso maker.</p></div>
            <div id="prodDetails">
              <table>
                <tr><th>Brand</th><td>Bialetti</td></tr>
                <tr><th>Package Dimensions</th><td>20 x 14 x 10 cm; 560 g</td></tr>
              </table>
            </div>
            <div id="productFactsDesktopExpander">
              <div>
                <div class="product-facts-detail">
                  <div class="a-col-left"><span>Capacity</span></div>
                  <div class="a-col-right"><span>6 Cups</span></div>
                </div>
                <ul><li><span>Made in Italy</span></li></ul>
              </div>
            </div>
            <div id="productOverview_feature_div">
              <table><tr>\n<td>Colour</td>\n<td>Silver</td>\n</tr></table>
            </div>
            <div id="detailBullets_feature_div">
              <ul><li><span>\n<span>Model Number : </span>\n<span>0001163</span>\n</span></li></ul>
            </div>
            <div id="imageBlock">
              <img id="landingImage" data-old-hires="https://m.media-amazon.com/images/I/MOKA._AC_SL1500_.jpg"/>
            </div>
          </body>
        </html>
        """
        io = RecordingIOBridge()
        with patch("amazon.requests.get", return_value=make_http_response(text=html)) as mock_get:
            result = amazon.scrape_amazon(
                "https://www.amazon.co.uk/dp/B0000AN3QI",
                note="Shelf B2",
                quantity=4,
                custom_specifics={"Size": "6 Cup"},
                io=io,
            )

        mock_get.assert_called_once()
        assert result["URL"] == "https://www.amazon.co.uk/dp/B0000AN3QI"
        assert result["Title"] == "Bialetti Moka Express 6 Cup"
        assert result["Price"] == 29.99
        assert result["tempDeal"] is True
        assert result["discount_type"] == "percentage"
        assert result["discount_value"] == pytest.approx(0.10)
        assert result["featuredBullets"] == ["Classic Italian stovetop", "Aluminium body"]
        assert result["whatIsInTheBox"] == ["1 x Moka Express"]
        assert result["Product details"]["Brand"] == "Bialetti"
        assert result["Product details"]["Capacity"] == "6 Cups"
        assert result["Product details"]["FactsList"] == "Made in Italy"
        assert result["productOverview"] == {"Colour": "Silver"}
        assert result["detailBullets"] == {"Model Number": "0001163"}
        assert result["imageUrls"] == ["https://m.media-amazon.com/images/I/MOKA.jpg"]
        assert result["customSpecifics"] == {"Size": "6 Cup"}
        assert result["sellerNote"] == "Shelf B2"
        assert result["quantity"] == 4
        assert (tmp_path / "website.html").exists()
        assert any("Found 1 Amazon product photo(s)" in m for m in io.logs)

    def test_scrape_amazon_handles_whole_fraction_price_fixed_voucher_and_missing_photos(
        self, make_http_response
    ):
        html = """
        <html>
          <body>
            <div id="corePrice_feature_div">
              <span class="a-price">
                <span class="a-price-whole">14.</span>
                <span class="a-price-fraction">50</span>
              </span>
            </div>
            <span class="couponLabelText">Apply £2.50 voucher Terms</span>
          </body>
        </html>
        """
        io = RecordingIOBridge()
        with patch("amazon.requests.get", return_value=make_http_response(text=html)):
            result = amazon.scrape_amazon("https://www.amazon.co.uk/dp/B000000000", io=io)

        assert result["Title"] == "N/A"
        assert result["Price"] == 14.50
        assert result["tempDeal"] is False
        assert result["discount_type"] == "fixed"
        assert result["discount_value"] == pytest.approx(2.50)
        assert result["imageUrls"] == []
        assert any("Warning: no Amazon product photos were found" in m for m in io.logs)

    def test_scrape_amazon_sets_negative_one_when_price_missing(self, make_http_response):
        html = "<html><body><span id='productTitle'>No Price Widget</span></body></html>"
        with patch("amazon.requests.get", return_value=make_http_response(text=html)):
            result = amazon.scrape_amazon("https://www.amazon.co.uk/dp/B0NOPRICE1")
        assert result["Price"] == -1.0
