"""DNI normalization.

An Argentine DNI ("Documento Nacional de Identidad") is a national
identity number. In the wild we see every imaginable formatting of the
same number:

    "6897304"       — 7 digits, no formatting
    "06897304"      — 8 digits, zero-padded
    "06.897.304"    — dotted Argentine thousands format (common)
    "6.897.304"     — dotted without zero padding
    " 06897304 "    — with whitespace
    "06-897-304"    — hyphenated (rare)

The canonical form for storage and lookup is exactly 8 digits,
zero-padded, no separators: "06897304".

Normalization happens at every system boundary (Drive filename parser,
admin upload form, public lookup endpoint). The database and all
internal code assume the canonical form — never the "raw" form.
"""

import re

_DIGITS_RE = re.compile(r"\D+")

# Allowed characters in a DNI filename stem: digits, dots, hyphens, whitespace.
# Alphabetic characters indicate the file is not a certificate PDF.
_VALID_STEM_RE = re.compile(r"^[\d.\-\s]*$")


class InvalidDNIError(ValueError):
    """Raised when a string cannot be normalized to a valid DNI.

    Subclasses ValueError for compatibility with standard Python error
    handling, but typed distinctly so callers can catch it specifically
    (e.g., to map to a 400 response code vs. an unexpected 500).
    """


def normalize_dni(raw: str | None) -> str:
    """Normalize a DNI string to the canonical 8-digit form.

    Args:
        raw: Any string representation of a DNI, or None.

    Returns:
        An 8-character string of digits, e.g. "06897304".

    Raises:
        InvalidDNIError: If the input is None, empty, or does not
            contain 5–8 digits after stripping non-digits.

    Examples:
        >>> normalize_dni("06.897.304")
        '06897304'
        >>> normalize_dni("6897304")
        '06897304'
        >>> normalize_dni("12345")
        '00012345'
        >>> normalize_dni("12345678")
        '12345678'
    """
    if raw is None:
        raise InvalidDNIError("DNI cannot be None")

    # Strip all non-digit characters. This collapses dots, hyphens,
    # whitespace, and any other separator into nothing.
    digits = _DIGITS_RE.sub("", raw)

    if not digits:
        raise InvalidDNIError(f"DNI contains no digits: {raw!r}")

    if 5 <= len(digits) <= 8:
        return digits.zfill(8)

    raise InvalidDNIError(
        f"DNI input must contain 5–8 digits, got {len(digits)}: {raw!r}"
    )


def normalize_caja_dni_from_filename(filename: str) -> str:
    """Like normalize_dni_from_filename but handles the -caja suffix.

    Caja PDFs are named ``{DNI}-caja.pdf``. Strips the suffix before
    the strict stem check so ``08915244-caja.pdf`` → ``'08915244'``.
    """
    lower = filename.lower()
    if lower.endswith(".pdf"):
        stem = filename[: -len(".pdf")]
    else:
        stem = filename

    if stem.lower().endswith("-caja"):
        stem = stem[: -len("-caja")]

    if not _VALID_STEM_RE.match(stem):
        raise InvalidDNIError(
            f"Filename stem contains non-DNI characters: {stem!r}"
        )

    return normalize_dni(stem)


def normalize_dni_from_filename(filename: str) -> str:
    """Normalize a DNI extracted from a PDF filename.

    Drive stores certificates as `{DNI}.pdf`, with DNIs like
    "06.897.304.pdf" or "06.437.282.PDF" (case varies). This strips
    the extension in a case-insensitive way, then applies normalize_dni.

    Args:
        filename: The full filename including extension.

    Returns:
        The 8-digit normalized DNI.

    Raises:
        InvalidDNIError: If the stem doesn't yield a valid DNI.

    Examples:
        >>> normalize_dni_from_filename("06.897.304.pdf")
        '06897304'
        >>> normalize_dni_from_filename("06.437.282.PDF")
        '06437282'
        >>> normalize_dni_from_filename("README.pdf")
        Traceback (most recent call last):
            ...
        app.services.dni.InvalidDNIError: ...
    """
    # Case-insensitive extension strip. We don't use pathlib.Path.stem
    # because we want to handle weird cases like "06.897.304" (no
    # extension) or doubled extensions uniformly.
    lower = filename.lower()
    if lower.endswith(".pdf"):
        stem = filename[: -len(".pdf")]
    else:
        stem = filename

    if not _VALID_STEM_RE.match(stem):
        raise InvalidDNIError(
            f"Filename stem contains non-DNI characters: {stem!r}"
        )

    return normalize_dni(stem)
