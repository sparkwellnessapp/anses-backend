"""Unit tests for DNI normalization.

Pure function under test; no fixtures, no async, no DB. If this file
ever grows to need fixtures, the normalization has probably taken on
implicit state — refactor back to purity before adding fixtures.
"""

import pytest

from app.services.dni import (
    InvalidDNIError,
    normalize_dni,
    normalize_dni_from_filename,
)


class TestNormalizeDNI:
    """Tests for normalize_dni — the canonical normalizer."""

    @pytest.mark.parametrize(
        "raw, expected",
        [
            # 8-digit inputs, various formats
            ("06897304", "06897304"),
            ("06.897.304", "06897304"),
            ("06-897-304", "06897304"),
            ("06 897 304", "06897304"),
            (" 06897304 ", "06897304"),
            ("\t06897304\n", "06897304"),
            # 7-digit inputs get zero-padded
            ("6897304", "06897304"),
            ("6.897.304", "06897304"),
            ("1234567", "01234567"),
            # 6-digit inputs get zero-padded
            ("123456", "00123456"),
            # 5-digit inputs get zero-padded
            ("12345", "00012345"),
            # Mixed separators
            ("06.897-304", "06897304"),
            # Large DNIs still 8 digits
            ("92740581", "92740581"),
            ("92.740.581", "92740581"),
        ],
    )
    def test_valid_inputs_produce_canonical_8_digits(
        self, raw: str, expected: str
    ) -> None:
        assert normalize_dni(raw) == expected

    @pytest.mark.parametrize(
        "raw",
        [
            "",  # empty string
            "   ",  # whitespace only
            "abc",  # no digits
            "...",  # only separators
            "1234",  # too short (4 digits)
            "123456789",  # too long (9 digits)
            "12345678901234",  # way too long
        ],
    )
    def test_invalid_inputs_raise(self, raw: str) -> None:
        with pytest.raises(InvalidDNIError):
            normalize_dni(raw)

    def test_none_raises(self) -> None:
        with pytest.raises(InvalidDNIError):
            normalize_dni(None)  # type: ignore[arg-type]

    def test_result_is_always_8_chars(self) -> None:
        """Invariant: on success, result length is always exactly 8."""
        valid_inputs = ["12345", "123456", "6897304", "06897304", "06.897.304", "12345678"]
        for raw in valid_inputs:
            assert len(normalize_dni(raw)) == 8

    def test_result_is_always_all_digits(self) -> None:
        """Invariant: on success, result is all ASCII digits."""
        valid_inputs = ["6897304", "06.897.304", "12.345.678"]
        for raw in valid_inputs:
            assert normalize_dni(raw).isdigit()

    def test_invalid_dni_error_is_value_error(self) -> None:
        """InvalidDNIError subclasses ValueError for broad compatibility."""
        with pytest.raises(ValueError):
            normalize_dni("abc")


class TestNormalizeDNIFromFilename:
    """Tests for filename-based extraction."""

    @pytest.mark.parametrize(
        "filename, expected",
        [
            # Real examples from the Drive folder
            ("06.897.304.pdf", "06897304"),
            ("03.870.578.pdf", "03870578"),
            ("09.969.418.pdf", "09969418"),
            ("92.740.581.pdf", "92740581"),
            # Case-insensitive extension
            ("06.437.282.PDF", "06437282"),
            ("06.437.282.Pdf", "06437282"),
            # No extension
            ("06.897.304", "06897304"),
            # 7-digit
            ("6.897.304.pdf", "06897304"),
        ],
    )
    def test_valid_filenames(self, filename: str, expected: str) -> None:
        assert normalize_dni_from_filename(filename) == expected

    @pytest.mark.parametrize(
        "filename",
        [
            "README.pdf",
            "notes.pdf",
            "DNI 06.000.000 a 06.999.999.pdf",  # folder-name-like
            ".pdf",  # extension only
            "",
        ],
    )
    def test_invalid_filenames_raise(self, filename: str) -> None:
        with pytest.raises(InvalidDNIError):
            normalize_dni_from_filename(filename)
