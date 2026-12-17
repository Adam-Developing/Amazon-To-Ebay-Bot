import unittest
import threading
from unittest.mock import Mock, patch

import requests

from ebay import (
    EBAY_MEDIA_IMAGE_ENDPOINT,
    EbayImageHostingError,
    _description_image_urls,
    _ebay_description_image_url,
    _host_images_on_ebay,
    _replace_description_image_urls,
    _upload_image_to_ebay,
)


class _IO:
    def __init__(self):
        self.messages = []

    def log(self, message):
        self.messages.append(message)


class EbayImageHostingTests(unittest.TestCase):
    @patch("ebay.requests.post")
    def test_uploads_external_url_and_returns_ebay_url(self, post):
        response = Mock(status_code=201)
        response.json.return_value = {
            "imageUrl": "https://i.ebayimg.com/images/g/example/s-l1600.jpg",
            "expirationDate": "2026-09-21T12:00:00Z",
        }
        post.return_value = response

        result = _upload_image_to_ebay(
            "https://m.media-amazon.com/images/I/example.jpg",
            "user-token",
        )

        self.assertEqual(result, "https://i.ebayimg.com/images/g/example/s-l1600.jpg")
        post.assert_called_once_with(
            EBAY_MEDIA_IMAGE_ENDPOINT,
            headers={
                "Authorization": "Bearer user-token",
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
            json={"imageUrl": "https://m.media-amazon.com/images/I/example.jpg"},
            timeout=60,
        )

    @patch("ebay.requests.post")
    def test_does_not_reupload_an_ebay_hosted_url(self, post):
        url = "https://i.ebayimg.com/images/g/already-hosted/s-l1600.jpg"

        self.assertEqual(_upload_image_to_ebay(url, "user-token"), url)
        post.assert_not_called()

    @patch("ebay.time.sleep")
    @patch("ebay.requests.post")
    def test_surfaces_ebay_image_error(self, post, sleep):
        response = Mock(status_code=400, text="")
        response.json.return_value = {
            "errors": [{"errorId": 190204, "message": "No valid image can be downloaded."}]
        }
        post.return_value = response

        with self.assertRaisesRegex(EbayImageHostingError, "190204"):
            _upload_image_to_ebay("https://example.com/missing.jpg", "user-token")
        # 190204 is often transient, so it is retried before giving up.
        self.assertEqual(post.call_count, 3)

    @patch("ebay.time.sleep")
    @patch("ebay.requests.post")
    def test_retries_transient_190204_then_succeeds(self, post, sleep):
        failure = Mock(status_code=400, text="")
        failure.json.return_value = {
            "errors": [{"errorId": 190204, "message": "No valid image can be downloaded."}]
        }
        success = Mock(status_code=201)
        success.json.return_value = {"imageUrl": "https://i.ebayimg.com/images/g/ok/s-l1600.jpg"}
        post.side_effect = [failure, success]

        result = _upload_image_to_ebay("https://example.com/flaky.jpg", "user-token")

        self.assertEqual(result, "https://i.ebayimg.com/images/g/ok/s-l1600.jpg")
        self.assertEqual(post.call_count, 2)

    @patch("ebay.time.sleep")
    @patch("ebay.requests.post")
    def test_does_not_retry_non_transient_errors(self, post, sleep):
        response = Mock(status_code=400, text="")
        response.json.return_value = {"errors": [{"errorId": 190200, "message": "Bad request."}]}
        post.return_value = response

        with self.assertRaises(EbayImageHostingError):
            _upload_image_to_ebay("https://example.com/bad.jpg", "user-token")
        self.assertEqual(post.call_count, 1)

    @patch("ebay._upload_image_to_ebay")
    def test_skips_failed_image_and_logs_its_url(self, upload):
        def fake_upload(url, token):
            if "bad" in url:
                raise EbayImageHostingError("eBay Picture Services rejected the image: nope", url)
            return url.replace("example.com", "i.ebayimg.com")

        upload.side_effect = fake_upload
        io = _IO()

        mapping = _host_images_on_ebay(
            ["https://example.com/good.jpg", "https://example.com/bad.jpg"],
            "user-token",
            io,
        )

        self.assertEqual(mapping, {"https://example.com/good.jpg": "https://i.ebayimg.com/good.jpg"})
        self.assertTrue(any("https://example.com/bad.jpg" in m and "nope" in m for m in io.messages))

    @patch("ebay.requests.post")
    def test_rejects_a_non_ebay_url_in_the_success_response(self, post):
        response = Mock(status_code=201)
        response.json.return_value = {"imageUrl": "https://example.com/not-ebay.jpg"}
        post.return_value = response

        with self.assertRaisesRegex(EbayImageHostingError, "eBay-hosted"):
            _upload_image_to_ebay("https://example.com/source.jpg", "user-token")

    @patch("ebay.time.sleep")
    @patch("ebay.requests.post", side_effect=requests.Timeout("timed out"))
    def test_wraps_network_errors(self, post, sleep):
        with self.assertRaisesRegex(EbayImageHostingError, "Could not contact"):
            _upload_image_to_ebay("https://example.com/image.jpg", "user-token")

    @patch("ebay._upload_image_to_ebay")
    def test_hosts_each_distinct_image_once(self, upload):
        upload.side_effect = lambda url, token: url.replace("example.com", "i.ebayimg.com")
        io = _IO()

        mapping = _host_images_on_ebay(
            [
                "https://example.com/one.jpg",
                "https://example.com/one.jpg",
                "https://example.com/two.jpg",
            ],
            "user-token",
            io,
        )

        self.assertEqual(len(mapping), 2)
        self.assertEqual(upload.call_count, 2)
        self.assertIn("All 2 image(s) are hosted by eBay.", io.messages)

    @patch("ebay._upload_image_to_ebay")
    def test_hosts_images_in_parallel(self, upload):
        lock = threading.Lock()
        two_started = threading.Event()
        active = 0
        peak_active = 0

        def fake_upload(url, token):
            nonlocal active, peak_active
            with lock:
                active += 1
                peak_active = max(peak_active, active)
                if active >= 2:
                    two_started.set()
            if not two_started.wait(timeout=1):
                self.fail("Image uploads did not overlap")
            with lock:
                active -= 1
            return url.replace("example.com", "i.ebayimg.com")

        upload.side_effect = fake_upload

        mapping = _host_images_on_ebay(
            [f"https://example.com/{index}.jpg" for index in range(4)],
            "user-token",
            _IO(),
        )

        self.assertEqual(len(mapping), 4)
        self.assertGreaterEqual(peak_active, 2)

    def test_rewrites_description_images_to_ebay(self):
        amazon_url = "https://m.media-amazon.com/images/I/description.jpg"
        ebay_url = "https://i.ebayimg.com/images/g/description/s-l1600.jpg"
        html = (
            f'<p>Details</p><img src="{amazon_url}" '
            f'srcset="{amazon_url} 2x" data-src="{amazon_url}">'
        )

        self.assertEqual(_description_image_urls(html), [amazon_url])
        rewritten = _replace_description_image_urls(html, {amazon_url: ebay_url})

        self.assertIn(ebay_url, rewritten)
        self.assertNotIn("media-amazon.com", rewritten)
        self.assertNotIn("srcset", rewritten)
        self.assertNotIn("data-src", rewritten)

    def test_removes_description_image_that_was_not_hosted(self):
        html = '<p>Keep this</p><img src="http://example.com/insecure.jpg">'

        rewritten = _replace_description_image_urls(html, {})

        self.assertIn("Keep this", rewritten)
        self.assertNotIn("<img", rewritten)

    def test_upgrades_legacy_and_thumbnail_ebay_urls_for_description_html(self):
        legacy_jpg = "https://i.ebayimg.com/00/s/NjAwWDE0NjQ=/z/Abc123XYZ/$_1.JPG?set_id=8800005007"
        legacy_png = "https://i.ebayimg.com/00/s/NjAwWDE0NjQ=/z/PngHash99/$_1.PNG?set_id=8800005007"
        thumb_500 = "https://i.ebayimg.com/images/g/ThumbHash/s-l500.jpg"
        already_large = "https://i.ebayimg.com/images/g/LargeHash/s-l2400.jpg"

        self.assertEqual(
            _ebay_description_image_url(legacy_jpg),
            "https://i.ebayimg.com/images/g/Abc123XYZ/s-l1600.jpg",
        )
        self.assertEqual(
            _ebay_description_image_url(legacy_png),
            "https://i.ebayimg.com/images/g/PngHash99/s-l1600.png",
        )
        self.assertEqual(
            _ebay_description_image_url(thumb_500),
            "https://i.ebayimg.com/images/g/ThumbHash/s-l1600.jpg",
        )
        self.assertEqual(_ebay_description_image_url(already_large), already_large)

        src_a = "https://m.media-amazon.com/images/S/aplus-media-library-service-media/a.__CR0,0,1464,600_PT0_SX1464_V1___.png"
        src_b = "https://m.media-amazon.com/images/S/aplus-media-library-service-media/b.__CR0,0,1464,600_PT0_SX1464_V1___.jpg"
        style = "display: block; width: 100%; max-width: 100%; height: auto; margin: 0 auto;"
        html = f'<div style="max-width: 1464px; margin: 0 auto;"><img src="{src_a}" style="{style}"/><img src="{src_b}" style="{style}"/></div>'

        rewritten = _replace_description_image_urls(
            html,
            {src_a: legacy_png, src_b: thumb_500},
        )
        self.assertIn("https://i.ebayimg.com/images/g/PngHash99/s-l1600.png", rewritten)
        self.assertIn("https://i.ebayimg.com/images/g/ThumbHash/s-l1600.jpg", rewritten)
        self.assertNotIn("$_1.PNG", rewritten)
        self.assertNotIn("s-l500.jpg", rewritten)
        self.assertIn(style, rewritten)


if __name__ == "__main__":
    unittest.main()
