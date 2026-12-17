import unittest

from delivery import (
    apply_delivery_discount,
    classify_ebay_delivery,
    extract_ebay_large_letter_limits,
)


class EbayDeliveryTests(unittest.TestCase):
    def test_classifies_thin_package_as_large_letter(self):
        decision = classify_ebay_delivery({
            "Product details": {
                "Package Dimensions": "18.1 x 10.7 x 1.1 cm; 30 g",
            }
        })

        self.assertEqual(decision["package_type"], "large_letter")
        self.assertEqual(decision["discount_gbp"], 2.0)
        self.assertEqual(decision["dimensions_cm"], (18.1, 10.7, 1.1))
        self.assertEqual(decision["weight_g"], 30.0)

    def test_classifies_thick_package_as_other(self):
        decision = classify_ebay_delivery({
            "prodDetails": {
                "Package Dimensions": "12.5 x 9.7 x 6.9 cm; 320 g",
            }
        })

        self.assertEqual(decision["package_type"], "other")
        self.assertEqual(decision["discount_gbp"], 3.0)

    def test_classifies_unknown_dimensions_as_other(self):
        decision = classify_ebay_delivery({"Title": "Product without measurements"})

        self.assertEqual(decision["package_type"], "other")
        self.assertEqual(decision["discount_gbp"], 3.0)

    def test_converts_metric_weight_and_accepts_unknown_weight(self):
        weighted = classify_ebay_delivery({
            "productOverview": {
                "Item Dimensions": "17.7 x 11.5 x 1.5 centimetres",
                "Item Weight": "0.08 Kilograms",
            }
        })
        unweighted = classify_ebay_delivery({
            "productOverview": {
                "Item Dimensions": "17.7 x 11.5 x 1.5 centimetres",
            }
        })

        self.assertEqual(weighted["package_type"], "large_letter")
        self.assertEqual(weighted["weight_g"], 80.0)
        self.assertEqual(unweighted["package_type"], "large_letter")

    def test_weight_over_ebay_limit_is_not_large_letter(self):
        decision = classify_ebay_delivery({
            "Product details": {
                "Package Dimensions": "20 x 15 x 2 cm",
                "Item Weight": "1.2 kg",
            }
        })

        self.assertEqual(decision["package_type"], "other")

    def test_uses_ebay_metadata_weight_limit(self):
        decision = classify_ebay_delivery({
            "Product details": {
                "Package Dimensions": "20 x 15 x 2 cm; 800 g",
            }
        })

        self.assertEqual(decision["package_type"], "other")
        self.assertIn("750g", decision["reason"])

    def test_extracts_highest_large_letter_band_from_ebay_response(self):
        def service(description, max_weight, valid=True):
            return {
                "shippingService": "UK_RoyalMailSecondClassStandard",
                "description": description,
                "validForSellingFlow": valid,
                "packageLimits": {
                    "maxWeight": max_weight,
                    "minWeight": 0,
                    "weightUnit": "GRAM",
                    "maxLength": 35.3,
                    "maxWidth": 25,
                    "maxHeight": 2.5,
                    "dimensionUnit": "CENTIMETER",
                },
            }

        rules = extract_ebay_large_letter_limits({
            "shippingServices": [
                service("Royal Mail 2nd Class Large Letter", 100),
                service("Royal Mail 2nd Class Large Letter", 250),
                service("Royal Mail 2nd Class Large Letter", 750),
                service("Royal Mail 2nd Class", 20000),
                service("Royal Mail 2nd Class Large Letter", 5000, valid=False),
            ]
        })

        self.assertEqual(rules["max_dimensions_cm"], (35.3, 25.0, 2.5))
        self.assertEqual(rules["max_weight_g"], 750.0)
        self.assertEqual(rules["source"], "eBay GB Metadata API")

    def test_applies_requested_deductions_and_safe_floor(self):
        large_letter = classify_ebay_delivery({
            "Product details": {"Package Dimensions": "20 x 15 x 2 cm; 100 g"}
        })
        other = classify_ebay_delivery({})

        self.assertEqual(apply_delivery_discount(10.0, large_letter), (8.0, False))
        self.assertEqual(apply_delivery_discount(10.0, other), (7.0, False))
        self.assertEqual(apply_delivery_discount(2.0, other), (0.99, True))


if __name__ == "__main__":
    unittest.main()
