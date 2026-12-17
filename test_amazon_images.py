import sys
import types
import unittest


# The application declares these in requirements.txt. Lightweight stubs let
# the extractor's pure parsing logic run in minimal development environments.
if "requests" not in sys.modules:
    try:
        __import__("requests")
    except ModuleNotFoundError:
        sys.modules["requests"] = types.ModuleType("requests")
if "bs4" not in sys.modules:
    try:
        __import__("bs4")
    except ModuleNotFoundError:
        bs4_stub = types.ModuleType("bs4")
        bs4_stub.BeautifulSoup = object
        sys.modules["bs4"] = bs4_stub

from amazon import get_image_urls


class FakeTag:
    def __init__(self, attrs=None, string=""):
        self.attrs = attrs or {}
        self.string = string

    def get(self, key, default=None):
        return self.attrs.get(key, default)

    def get_text(self):
        return self.string


class FakePage:
    def __init__(self, images=(), scripts=(), aplus_images=()):
        self.images = list(images)
        self.scripts = list(scripts)
        self.aplus_images = list(aplus_images)

    def select(self, selector):
        if selector == '#aplus img, #aplus_feature_div img':
            return self.aplus_images
        return self.images

    def find_all(self, name):
        return self.scripts if name == 'script' else []


class AmazonImageTests(unittest.TestCase):
    def test_extracts_current_gallery_markup_at_original_size(self):
        page = FakePage(images=[
            FakeTag({
                "data-old-hires":
                    "https://m.media-amazon.com/images/I/MAIN._AC_SL1500_.jpg",
            }),
            FakeTag({
                "data-a-dynamic-image": (
                    '{"https://m.media-amazon.com/images/I/ALT._SX100_.jpg":[100,100],'
                    '"https://m.media-amazon.com/images/I/ALT._SL1500_.jpg":[1500,1500]}'
                ),
            }),
        ])

        self.assertEqual(get_image_urls(page), [
            "https://m.media-amazon.com/images/I/MAIN.jpg",
            "https://m.media-amazon.com/images/I/ALT.jpg",
        ])

    def test_extracts_legacy_image_script(self):
        page = FakePage(scripts=[FakeTag(string=(
            'var data={"colorImages":{"initial":['
            '{"hiRes":"https://m.media-amazon.com/images/I/ONE._SL1500_.jpg",'
            '"large":"https://m.media-amazon.com/images/I/TWO._SX679_.jpg"}'
            ']}}; // ImageBlockATF'
        ))])

        self.assertEqual(get_image_urls(page), [
            "https://m.media-amazon.com/images/I/ONE.jpg",
            "https://m.media-amazon.com/images/I/TWO.jpg",
        ])

    def test_uses_aplus_media_only_as_last_resort(self):
        page = FakePage(aplus_images=[FakeTag({
            "src": (
                "https://m.media-amazon.com/images/S/aplus-media-library-service-media/"
                "16d24e99-3f9f-4f2c-b668-1d95e35e6a96."
                "__CR0,0,1464,600_PT0_SX1464_V1___.png"
            ),
        })])

        self.assertEqual(get_image_urls(page), [
            "https://m.media-amazon.com/images/S/aplus-media-library-service-media/"
            "16d24e99-3f9f-4f2c-b668-1d95e35e6a96.png",
        ])


if __name__ == "__main__":
    unittest.main()
