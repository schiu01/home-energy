"""Account helpers and upload checks (no database needed)."""
import unittest

from greenbutton import auth, parser
from greenbutton.server import parse_upload


class PasswordTests(unittest.TestCase):
    def test_hash_roundtrip(self):
        h = auth.hash_password("correct horse battery")
        self.assertTrue(h.startswith("scrypt$"))
        self.assertTrue(auth.verify_password("correct horse battery", h))
        self.assertFalse(auth.verify_password("correct horse batterY", h))
        self.assertNotEqual(h, auth.hash_password("correct horse battery"))  # salted

    def test_bad_stored_hash(self):
        self.assertFalse(auth.verify_password("x", "not-a-hash"))
        self.assertFalse(auth.verify_password("x", "bcrypt$1$2$3$aa$bb"))

    def test_rules(self):
        self.assertEqual(auth.check_username("  Jane.Doe "), "jane.doe")
        for bad in ("ab", "a b", "-lead", "x" * 33, "jane@home"):
            with self.assertRaises(auth.AuthError):
                auth.check_username(bad)
        for bad in ("s1!", "abcdefg1!"[:7], "password1", "password!", "12345678", "pass word1"):
            with self.assertRaises(auth.AuthError, msg=bad):
                auth.check_password(bad)
        with self.assertRaises(auth.AuthError):
            auth.check_password("jane-doe1", "jane-doe1")
        for good in ("passw0rd!", "abc-1234", "Hydro#2026", "café€9xy"):
            auth.check_password(good, "jane")
        for _ in range(50):
            auth.check_password(auth.generate_password())


class UploadTests(unittest.TestCase):
    def test_refuses_non_xml_and_dtd(self):
        with self.assertRaises(parser.ParseError):
            parse_upload(b"date,kwh\n")
        with self.assertRaises(parser.ParseError):
            parse_upload(b'<?xml version="1.0"?><!DOCTYPE a [<!ENTITY x "y">]><a>&x;</a>')
        with self.assertRaises(parser.ParseError):
            parse_upload(b"<feed><broken></feed>")
        with self.assertRaises(parser.ParseError):
            parse_upload(b"<feed></feed>")  # valid XML, but no usage data


if __name__ == "__main__":
    unittest.main()
