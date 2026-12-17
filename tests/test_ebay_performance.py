import unittest
import threading
from unittest.mock import Mock, mock_open, patch

import CentralFunctions
import ebay


class _IO:
    def __init__(self):
        self.messages = []

    def log(self, message):
        self.messages.append(message)

    def prompt_text(self, prompt, default="", options=None):
        return default

    def prompt_choice(self, prompt, options):
        return options[0] if options else None

    def open_url(self, url):
        pass


class EbayPerformanceTests(unittest.TestCase):
    def setUp(self):
        CentralFunctions._CATEGORY_TREE_CACHE.clear()
        CentralFunctions._TAXONOMY_CACHE.clear()

    def tearDown(self):
        CentralFunctions._CATEGORY_TREE_CACHE.clear()
        CentralFunctions._TAXONOMY_CACHE.clear()

    @patch("CentralFunctions.requests.get")
    def test_reuses_the_gb_category_tree_id(self, get):
        response = Mock()
        response.json.return_value = {"categoryTreeId": "3"}
        get.return_value = response

        first = CentralFunctions.categoryTreeID("token-one")
        second = CentralFunctions.categoryTreeID("token-two")

        self.assertEqual(first, "3")
        self.assertEqual(second, "3")
        get.assert_called_once()

    @patch("CentralFunctions.suggest_item_specifics_with_gemini")
    @patch("CentralFunctions.requests.get")
    def test_caches_taxonomy_and_skips_unneeded_gemini_calls(self, get, suggest):
        response = Mock()
        response.json.return_value = {
            "aspects": [
                {
                    "localizedAspectName": "Brand",
                    "aspectConstraint": {
                        "aspectRequired": True,
                        "aspectMode": "FREE_TEXT",
                    },
                }
            ]
        }
        get.return_value = response
        product = {"productOverview": {"Brand": "Acme"}}
        io = _IO()

        first = CentralFunctions.get_item_specifics("token", "3", "123", product, io)
        second = CentralFunctions.get_item_specifics("token", "3", "123", product, io)

        self.assertEqual(first["Brand"], "Acme")
        self.assertEqual(second["Brand"], "Acme")
        get.assert_called_once()
        suggest.assert_not_called()
        self.assertIn("Using cached eBay taxonomy aspects.", io.messages)

    def test_listing_overlaps_media_and_item_specific_work(self):
        media_started = threading.Event()
        specifics_started = threading.Event()
        source_url = "https://example.com/source.jpg"
        ebay_url = "https://i.ebayimg.com/images/g/example/s-l1600.jpg"

        def host_images(urls, token, io):
            media_started.set()
            if not specifics_started.wait(timeout=1):
                self.fail("Item-specific work did not overlap media hosting")
            return {source_url: ebay_url}

        def get_specifics(token, tree_id, category_id, product, io):
            specifics_started.set()
            if not media_started.wait(timeout=1):
                self.fail("Media hosting did not start before item-specific work")
            return {"Brand": "Acme"}

        add_item_response = Mock(
            status_code=200,
            text="<response />",
            content=(
                b'<AddItemResponse xmlns="urn:ebay:apis:eBLBaseComponents">'
                b'<Ack>Success</Ack><ItemID>123456789012</ItemID></AddItemResponse>'
            ),
        )
        token_file = mock_open(
            read_data=(
                '{"user_token":{"access_token":"user-token"},'
                '"application_token":{"access_token":"app-token"}}'
            )
        )

        with (
            patch("builtins.open", token_file),
            patch("ebay._host_images_on_ebay", side_effect=host_images),
            patch("ebay.categoryTreeID", return_value="3"),
            patch("ebay.categoryID", return_value="123"),
            patch("ebay.get_item_specifics", side_effect=get_specifics),
            patch("ebay.requests.post", return_value=add_item_response),
        ):
            result = ebay._list_on_ebay_impl(
                {
                    "URL": "https://www.amazon.co.uk/dp/example",
                    "Title": "Example product",
                    "Price": 10.0,
                    "imageUrls": [source_url],
                },
                _IO(),
            )

        self.assertTrue(result["ok"])
        self.assertTrue(media_started.is_set())
        self.assertTrue(specifics_started.is_set())


if __name__ == "__main__":
    unittest.main()
