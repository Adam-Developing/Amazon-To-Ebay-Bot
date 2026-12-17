import unittest

from bs4 import BeautifulSoup

from ebay import format_product_description_html, sanitize_description_html


class EbayDescriptionSanitizingTests(unittest.TestCase):
    def test_removes_entire_table_row_for_every_banned_phrase(self):
        banned_rows = [
            ("Product Warranty", "3 years"),
            ("Help", "Customer support is available"),
            ("Service", "Customer service details"),
            ("Questions", "Contact us for assistance"),
            ("Retailer", "Amazon"),
        ]
        rows_html = "".join(
            f"<tr><td><b>{label}</b></td><td>{value}</td></tr>"
            for label, value in banned_rows
        )
        html = (
            "<table><tr><td><b>Colour</b></td><td>Blue</td></tr>"
            f"{rows_html}"
            "<tr><td><b>Material</b></td><td>Steel</td></tr></table>"
        )

        result = BeautifulSoup(sanitize_description_html(html), "html.parser")
        rows = [row.get_text(" ", strip=True) for row in result.find_all("tr")]

        self.assertEqual(rows, ["Colour Blue", "Material Steel"])

    def test_removes_full_sentence_for_non_warranty_banned_phrase(self):
        html = "<p>Compact design. Contact us for more information. Lightweight.</p>"

        result = BeautifulSoup(sanitize_description_html(html), "html.parser")

        self.assertEqual(result.get_text(" ", strip=True), "Compact design. Lightweight.")

    def test_removes_warranty_sentence_but_keeps_surrounding_text(self):
        html = "<p>Built to last. Includes a two-year warranty. Easy to clean.</p>"

        result = BeautifulSoup(sanitize_description_html(html), "html.parser")

        self.assertEqual(result.get_text(" ", strip=True), "Built to last. Easy to clean.")

    def test_removes_plural_warranties_case_insensitively(self):
        html = "<p>Compact design. Extended WARRANTIES are available. Lightweight.</p>"

        result = BeautifulSoup(sanitize_description_html(html), "html.parser")

        self.assertEqual(result.get_text(" ", strip=True), "Compact design. Lightweight.")

    def test_formats_legacy_inline_banner_images_into_seamless_vertical_stack(self):
        legacy_html = (
            '<h2>Product Description</h2> \n\n'
            '   <img alt="Banner 1" src="https://m.media-amazon.com/images/S/aplus-media-library-service-media/1.__CR0,0,1464,600_PT0_SX1464_V1___.png"/>   \n'
            '   <span></span>\n'
            '   <img alt="Banner 2" src="https://m.media-amazon.com/images/S/aplus-media-library-service-media/2.__CR0,0,1464,600_PT0_SX1464_V1___.png"/>'
        )
        formatted = format_product_description_html(sanitize_description_html(legacy_html))
        soup = BeautifulSoup(formatted, "html.parser")

        self.assertIsNotNone(soup.find("h2"))
        wrapper = soup.find("div")
        self.assertIsNotNone(wrapper)
        self.assertEqual(wrapper.get("style"), "max-width: 1464px; margin: 0 auto;")

        imgs = wrapper.find_all("img")
        self.assertEqual(len(imgs), 2)
        for img in imgs:
            self.assertEqual(
                img.get("style"),
                "display: block; width: 100%; max-width: 100%; height: auto; margin: 0 auto;",
            )
        # Adjacent banner slices have no whitespace nodes between them
        self.assertEqual(list(wrapper.contents), imgs)

    def test_format_product_description_is_idempotent_on_multicolumn_flex_html(self):
        already_styled = (
            '<h2>Product Description</h2>'
            '<div style="max-width: 970px; margin: 0 auto;">'
            '<div style="display: flex; flex-wrap: wrap; gap: 16px; align-items: flex-start; justify-content: center; margin: 16px 0;">'
            '<div style="flex: 1 1 200px; min-width: 0; box-sizing: border-box; text-align: center;">'
            '<img alt="Col 1" src="https://m.media-amazon.com/images/S/aplus-media-library-service-media/c1._SX300_.png" '
            'style="display: block; max-width: 100%; height: auto; margin: 0 auto;"/>'
            '</div>'
            '</div>'
            '</div>'
        )
        self.assertEqual(format_product_description_html(already_styled), already_styled)


if __name__ == "__main__":
    unittest.main()
