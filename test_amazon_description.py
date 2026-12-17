import unittest

from bs4 import BeautifulSoup

from amazon import get_product_description


class AmazonDescriptionLayoutTests(unittest.TestCase):
    def test_stacks_full_width_aplus_banners_edge_to_edge_and_resolves_lazy_srcs(self):
        html = """
        <div id="aplus_feature_div">
          <div id="aplus" class="aplus-v2 desktop celwidget">
            <h2>Product Description</h2>
            <div class="celwidget aplus-module premium-module-2-fullbackground-text aplus-premium">
              <div class="premium-background-wrapper">
                <div class="background-image">
                  <img alt="Slice 1"
                       src="https://images-na.ssl-images-amazon.com/images/G/01/x-locale/common/grey-pixel.gif"
                       data-src="https://m.media-amazon.com/images/S/aplus-media-library-service-media/slice1.__CR0,0,1464,600_PT0_SX1464_V1___.png">
                  <noscript>
                    <img alt="Slice 1" src="https://m.media-amazon.com/images/S/aplus-media-library-service-media/slice1.__CR0,0,1464,600_PT0_SX1464_V1___.png"/>
                  </noscript>
                </div>
              </div>
            </div>
            <div class="celwidget aplus-module premium-module-2-fullbackground-text aplus-premium">
              <div class="premium-background-wrapper">
                <div class="background-image">
                  <img alt="Slice 2"
                       src="https://m.media-amazon.com/images/S/aplus-media-library-service-media/slice2.__CR0,0,1464,600_PT0_SX1464_V1___.png"/>
                </div>
              </div>
            </div>
          </div>
        </div>
        """
        page = BeautifulSoup(html, "html.parser")
        result_html = get_product_description(page)
        soup = BeautifulSoup(result_html, "html.parser")

        self.assertNotIn("grey-pixel.gif", result_html)
        wrapper = soup.find("div")
        self.assertIsNotNone(wrapper)
        self.assertIn("max-width: 1464px", wrapper["style"])

        imgs = wrapper.find_all("img")
        self.assertEqual(len(imgs), 2)
        for img in imgs:
            self.assertEqual(
                img.get("style"),
                "display: block; width: 100%; max-width: 100%; height: auto; margin: 0 auto;",
            )
        # Ensure no whitespace text node sits between consecutive banner slices
        self.assertEqual(list(wrapper.contents), imgs)

    def test_preserves_multi_column_aplus_flex_modules_without_stretching_column_icons(self):
        html = """
        <div id="aplus">
          <h2>Product Description</h2>
          <div class="celwidget aplus-module module-11 aplus-standard">
            <div class="aplus-module-wrapper apm-fixed-width">
              <div class="apm-sidemodule aplus-module-content">
                <div class="apm-hero-image">
                  <img alt="Hero" src="https://m.media-amazon.com/images/S/aplus-media-library-service-media/hero.__CR0,0,970,300_PT0_SX970_V1___.jpg"/>
                </div>
              </div>
            </div>
          </div>
          <div class="celwidget aplus-module module-9 aplus-standard">
            <div class="aplus-module-wrapper apm-fixed-width">
              <div class="apm-flex">
                <div class="apm-flex-item-third-width">
                  <p class="apm-text-center">
                    <img alt="Col 1" src="https://m.media-amazon.com/images/S/aplus-media-library-service-media/c1.__CR0,0,300,300_PT0_SX300_V1___.png"/>
                  </p>
                  <h4>Feature One</h4>
                </div>
                <div class="apm-flex-item-third-width">
                  <p class="apm-text-center">
                    <img alt="Col 2" src="https://m.media-amazon.com/images/S/aplus-media-library-service-media/c2.__CR0,0,300,300_PT0_SX300_V1___.png"/>
                  </p>
                  <h4>Feature Two</h4>
                </div>
                <div class="apm-flex-item-third-width">
                  <p class="apm-text-center">
                    <img alt="Col 3" src="https://m.media-amazon.com/images/S/aplus-media-library-service-media/c3.__CR0,0,300,300_PT0_SX300_V1___.png"/>
                  </p>
                  <h4>Feature Three</h4>
                </div>
              </div>
            </div>
          </div>
          <div class="celwidget aplus-module module-5 aplus-standard">
            <div class="apm-tablemodule">
              <img alt="Cross sell" src="https://m.media-amazon.com/images/S/aplus-media-library-service-media/xsell.__CR0,0,150,300_PT0_SX150_V1___.png"/>
            </div>
          </div>
        </div>
        """
        page = BeautifulSoup(html, "html.parser")
        result_html = get_product_description(page)
        soup = BeautifulSoup(result_html, "html.parser")

        self.assertNotIn("xsell", result_html)
        wrapper = soup.find("div")
        self.assertIn("max-width: 970px", wrapper["style"])

        hero_img = wrapper.find("img", alt="Hero")
        self.assertIn("width: 100%;", hero_img["style"])

        flex_rows = [
            d for d in wrapper.find_all("div", recursive=False)
            if "display: flex" in (d.get("style") or "")
        ]
        self.assertEqual(len(flex_rows), 1)
        cols = flex_rows[0].find_all("div", recursive=False)
        self.assertEqual(len(cols), 3)
        for col in cols:
            self.assertIn("flex: 1 1 200px", col["style"])
            col_img = col.find("img")
            self.assertIsNotNone(col_img)
            self.assertEqual(
                col_img["style"],
                "display: block; max-width: 100%; height: auto; margin: 0 auto;",
            )

    def test_reorders_float_right_sidemodule_and_merges_multicolumn_aplus_table(self):
        html = """
        <div id="aplus">
          <h2>Product Description</h2>
          <div class="celwidget aplus-module module-3 aplus-standard">
            <div class="apm-sidemodule aplus-module-content">
              <div class="apm-sidemodule-imageright">
                <img alt="RightImg" src="https://m.media-amazon.com/images/S/aplus-media-library-service-media/right.__CR0,0,300,300_PT0_SX300_V1___.jpg"/>
              </div>
              <div class="apm-sidemodule-textleft">
                <h3>Left Heading</h3>
                <p>Left copy text.</p>
              </div>
            </div>
          </div>
          <div class="celwidget aplus-module module-4 aplus-standard">
            <table class="apm-fixed-width apm-fourthcol-table">
              <tr>
                <th><img alt="T1" src="https://m.media-amazon.com/images/S/aplus-media-library-service-media/t1._SX220_.jpg"/></th>
                <th><img alt="T2" src="https://m.media-amazon.com/images/S/aplus-media-library-service-media/t2._SX220_.jpg"/></th>
              </tr>
              <tr>
                <td><p>Caption 1</p></td>
                <td><p>Caption 2</p></td>
              </tr>
            </table>
          </div>
        </div>
        """
        page = BeautifulSoup(html, "html.parser")
        result_html = get_product_description(page)
        soup = BeautifulSoup(result_html, "html.parser")

        wrapper = soup.find("div")
        flex_rows = [
            d for d in wrapper.find_all("div", recursive=False)
            if "display: flex" in (d.get("style") or "")
        ]
        self.assertEqual(len(flex_rows), 2)

        # Row 1: textleft comes first, imageright second
        side_cols = flex_rows[0].find_all("div", recursive=False)
        self.assertEqual(len(side_cols), 2)
        self.assertIn("Left Heading", side_cols[0].get_text())
        self.assertIsNotNone(side_cols[1].find("img", alt="RightImg"))

        # Row 2: table columns keep each image paired with its own caption
        table_cols = flex_rows[1].find_all("div", recursive=False)
        self.assertEqual(len(table_cols), 2)
        self.assertIsNotNone(table_cols[0].find("img", alt="T1"))
        self.assertIn("Caption 1", table_cols[0].get_text())
        self.assertIsNotNone(table_cols[1].find("img", alt="T2"))
        self.assertIn("Caption 2", table_cols[1].get_text())


if __name__ == "__main__":
    unittest.main()
