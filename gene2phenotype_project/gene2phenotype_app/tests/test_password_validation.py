from string import punctuation

from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.test import SimpleTestCase


class PasswordValidationTest(SimpleTestCase):
    def test_rejects_missing_required_characters(self):
        cases = [
            (
                "saffronriver42!",
                "This password must contain at least one uppercase letter.",
            ),
            (
                "SaffronRiver42",
                "This password must contain at least one special character.",
            ),
            ("SaffronRiver!", "This password must contain at least one digit."),
            (
                "Saffron River42",
                "This password must contain at least one special character.",
            ),
        ]
        for password, message in cases:
            with self.subTest(password=password):
                with self.assertRaises(ValidationError) as error:
                    validate_password(password)
                self.assertEqual(error.exception.messages, [message])

    def test_reports_all_missing_requirements(self):
        with self.assertRaises(ValidationError) as error:
            validate_password("saffronriver")
        self.assertEqual(
            error.exception.messages,
            [
                "This password must contain at least one uppercase letter.",
                "This password must contain at least one special character.",
                "This password must contain at least one digit.",
            ],
        )

    def test_accepts_punctuation_as_special_characters(self):
        for character in punctuation:
            with self.subTest(character=character):
                validate_password(f"SaffronRiver42{character}")

    def test_still_rejects_short_passwords(self):
        with self.assertRaises(ValidationError) as error:
            validate_password("xY3!")
        self.assertEqual(
            error.exception.messages,
            ["This password is too short. It must contain at least 8 characters."],
        )
