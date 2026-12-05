import unittest
from unittest.mock import patch

from short_address_search import investigate_address_scope

STREET = "Jalan Desa Temiang 1"


class ShortAddressTests(unittest.TestCase):
    def test_web_alias_cannot_consume_an_explicit_door_number(self):
        fields = {"houseNumber": "2", "postcode": "70200", "locality": "Temiang",
                  "street": "Jalan Lama No. 14", "city": None, "state": None}
        with patch.dict("os.environ", {"OPENAI_API_KEY": "fixture"}), \
                patch("short_address_search.ask_vision", return_value=fields), \
                patch("short_address_search.lookup_public_street") as public:
            result = investigate_address_scope("2 Jalan Lama No. 14 Temiang 70200")
        self.assertNotEqual(result.get("houseNumber"), "2")
        public.assert_not_called()

    def test_shorthand_keeps_street_undecided_even_with_no_model(self):
        with patch.dict("os.environ", {"OPENAI_API_KEY": ""}):
            result = investigate_address_scope("14 Temiang 70200")
        self.assertEqual((result["status"], result["houseNumber"], result["postcode"]), ("candidates", "14", "70200"))
        self.assertFalse(result["streetSpecified"])
        self.assertTrue(result["requireStreetChoice"])
        self.assertIn(STREET, [candidate["street"] for candidate in result["candidates"]])

    def test_model_cannot_invent_a_jalan_or_override_the_postcode(self):
        fields = {"houseNumber": "14", "postcode": "70200", "locality": "Temiang",
                  "street": STREET, "city": None, "state": None}
        with patch.dict("os.environ", {"OPENAI_API_KEY": "fixture"}), \
                patch("short_address_search.ask_vision", return_value=fields) as extract, \
                patch("short_address_search.lookup_public_street") as public:
            result = investigate_address_scope("14 Temiang 70200")
            self.assertEqual(investigate_address_scope("14 Temiang 43000")["status"], "outside_survey")
        self.assertEqual(extract.call_count, 1)
        public.assert_not_called()
        self.assertTrue(result["requireStreetChoice"])

    def test_web_sources_are_advisory_and_only_searched_for_an_explicit_alias(self):
        fields = {"houseNumber": "14", "postcode": "70200", "locality": "Temiang",
                  "street": "Jalan Lama", "city": None, "state": None}
        source = {"url": "https://example.org/street-list", "title": "Street directory"}
        with patch.dict("os.environ", {"OPENAI_API_KEY": "fixture"}), \
                patch("short_address_search.ask_vision", return_value=fields), \
                patch("short_address_search.lookup_public_street", return_value={STREET: source}) as public:
            result = investigate_address_scope("14 Jalan Lama Temiang 70200")
        public.assert_called_once()
        self.assertNotIn("14", public.call_args.args[0])
        self.assertTrue(result["requireStreetChoice"])
        self.assertEqual(result["candidates"][0]["publicSource"], source)
