from __future__ import annotations

import pytest

from bulk_parser import (
    _find_product_url,
    _parse_specifics_line,
    _split_blocks,
    _urls_in_line,
    parse_bulk_items,
)


class TestBulkParserInternalsAndEdgeCases:
    @pytest.mark.parametrize(
        "line,expected",
        [
            ("Size: Large", {"Size": "Large"}),
            ("colour name: Midnight Blue", {"colour name": "Midnight Blue"}),
            ("Star Wars: A New Hope Blu-ray", {}),
            ("Custom One: Alpha | Custom Two: Beta", {"Custom One": "Alpha", "Custom Two": "Beta"}),
            ("BrokenSegment | Colour: Red | EmptyVal:", {"Colour": "Red"}),
            ("NoColonAtAll", {}),
        ],
    )
    def test_parse_specifics_line(self, line, expected):
        assert _parse_specifics_line(line) == expected

    def test_split_blocks_supports_numbered_item_and_legacy_j_separators(self):
        raw = """
        1.
        First item
        https://www.amazon.co.uk/dp/B000000001

        Item 2)
        Second item
        https://www.amazon.co.uk/dp/B000000002
        JJJJJJ
        Third item
        https://www.amazon.co.uk/dp/B000000003
        """
        blocks = _split_blocks(raw)
        assert len(blocks) == 3
        assert blocks[0][0] == "First item"
        assert blocks[1][0] == "Second item"
        assert blocks[2][0] == "Third item"

    def test_urls_in_line_deduplicates_markdown_and_strips_trailing_punctuation(self):
        line = (
            "Check [https://www.amazon.co.uk/dp/B08N5WRWNW]"
            "(https://www.amazon.co.uk/dp/B08N5WRWNW), and "
            "https://smile.amazon.com/gp/product/B099999999;."
        )
        assert _urls_in_line(line) == [
            "https://www.amazon.co.uk/dp/B08N5WRWNW",
            "https://smile.amazon.com/gp/product/B099999999",
        ]

    def test_find_product_url_handles_asin_fallback_and_ignores_x_fnsku_codes(self):
        url, start, end = _find_product_url(["Shelf box X001ABCDEF", "Widget b0abc12345"])
        assert url == "https://www.amazon.co.uk/dp/B0ABC12345"
        assert (start, end) == (0, 2)

        no_url, s2, e2 = _find_product_url(["Only stock code X001ABCDEF", "Note: top shelf"])
        assert (no_url, s2, e2) == ("", None, None)

    def test_parse_bulk_items_handles_url_first_multiple_notes_qty_variants_and_code_lines(self):
        text = """
        Bulk Text:
        1 -
        https://www.amazon.co.uk/dp/B011111111
        QTY = 5
        Note: Box 12
        Note: Box 12
        Note Fragile sticker
        SKU-998877
        Colour: Black | Connectivity: Bluetooth
        Wireless Headphones Pro

        2 -
        Quantity - 2
        Star Wars: Episode V Collector Tin
        https://www.amazon.co.uk/dp/B022222222
        """
        items = parse_bulk_items(text)
        assert len(items) == 2

        first = items[0]
        assert first["url"] == "https://www.amazon.co.uk/dp/B011111111"
        assert first["quantity"] == 5
        assert first["note"] == "Box 12 \n Fragile sticker"
        assert first["custom_specifics"] == {"Colour": "Black", "Connectivity": "Bluetooth"}
        assert first["title"] == "Wireless Headphones Pro"

        second = items[1]
        assert second["url"] == "https://www.amazon.co.uk/dp/B022222222"
        assert second["quantity"] == 2
        assert second["note"] == ""
        assert second["custom_specifics"] == {}
        assert second["title"] == "Star Wars: Episode V Collector Tin"

    def test_parse_bulk_items_returns_empty_list_for_blank_or_url_less_input(self):
        assert parse_bulk_items("") == []
        assert parse_bulk_items("   \n\n  ") == []
        assert parse_bulk_items("1\nNote: Nothing valid here\nQuantity: 4") == []
