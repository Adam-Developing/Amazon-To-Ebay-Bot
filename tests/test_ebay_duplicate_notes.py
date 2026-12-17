import unittest
from unittest.mock import patch

from ebay import _handle_duplicate_listing


class _IO:
    def __init__(self, choice):
        self.choice = choice
        self.messages = []

    def log(self, message):
        self.messages.append(message)

    def prompt_choice(self, prompt, options):
        return self.choice

    def prompt_text(self, prompt, default=""):
        return default

    def open_url(self, url):
        pass


def _run(io, existing_note, logged_note=None):
    with patch("ebay.get_seller_note", return_value=existing_note), \
         patch("ebay._logged_seller_note_history", return_value=logged_note), \
         patch("ebay.set_seller_note", return_value=True) as set_note, \
         patch("ebay.increase_listing_quantity", return_value=(True, 2, 3)):
        result = _handle_duplicate_listing(
            io=io,
            existing_item_id="123456789012",
            attempted_qty=1,
            attempted_note="White box",
            user_token="t",
            app_id="a",
            dev_id="d",
            cert_id="c",
        )
    return result, set_note


class DuplicateNoteTests(unittest.TestCase):
    def test_appends_to_existing_note(self):
        io = _IO("Increase quantity + append note")
        result, set_note = _run(io, "Attic shelf")

        set_note.assert_called_once()
        self.assertEqual(set_note.call_args.args[1], "Attic shelf\nWhite box")
        self.assertTrue(result["note_appended"])
        self.assertTrue(result["quantity_updated"])

    def test_uses_local_log_when_ebay_note_cannot_be_read(self):
        io = _IO("Append note to existing listing only")
        result, set_note = _run(io, None, logged_note="Attic shelf")

        self.assertEqual(set_note.call_args.args[1], "Attic shelf\nWhite box")
        self.assertTrue(result["note_appended"])

    def test_never_overwrites_a_note_it_could_not_read(self):
        io = _IO("Increase quantity + append note")
        result, set_note = _run(io, None, logged_note=None)

        set_note.assert_not_called()
        self.assertFalse(result["note_appended"])
        self.assertTrue(any("White box" in m and "manually" in m for m in io.messages))

    def test_does_not_duplicate_a_note_already_present(self):
        io = _IO("Append note to existing listing only")
        result, set_note = _run(io, "Attic shelf\nWhite box")

        set_note.assert_not_called()
        self.assertTrue(result["note_appended"])


if __name__ == "__main__":
    unittest.main()
