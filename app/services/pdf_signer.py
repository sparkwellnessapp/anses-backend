"""PDF stamping service.

Stamps an unsigned PDF with a consultant signature PNG and the consulate
seal PNG, placed as a centered pair on the FIRST page of the document.

Layout (left → right, horizontally centered together):
  [  signature  ] [gap] [ seal ]

The two rects are sized so that PyMuPDF's keep_proportion=True can scale
each image to fit without distortion.

Vertical calibration:
    Run this against the real unsigned cert to find the exact y offset of
    "Firma Autoridad", then adjust _STAMP_Y0 so the pair sits just above it:

        import fitz
        doc = fitz.open("unsigned.pdf")
        hits = doc[0].search_for("Firma Autoridad")
        print(hits)  # list of fitz.Rect; use hits[0].y0 as your reference

    The production cert page is ~596 pt tall (not standard A4 842 pt).
    Current calibration: pair top at _STAMP_Y0=405 (≈68% from top).
    To re-calibrate: run page.search_for("Firma Autoridad") and set
    _STAMP_Y0 to (hit.y0 - _STAMP_H - 5).

All coordinates are in PDF points (72 pt = 1 inch), origin at top-left of
the page with y increasing downward.
"""

from __future__ import annotations

import fitz  # PyMuPDF

# PNG magic bytes — used to validate inputs before opening with fitz.
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

# ---------------------------------------------------------------------------
# Stamp geometry — adjust after calibrating against the real cert.
# ---------------------------------------------------------------------------

# Width of the signature rect (pt). The image is scaled to fit with
# keep_proportion=True, so this is a maximum bounding width.
_SIG_W: float = 153

# Width of the seal rect (pt). The seal is roughly square.
_SEAL_W: float = 81

# Horizontal gap between the two rects (pt).
# NEGATIVE values make the seal rect start inside the transparent right-padding
# of the signature PNG, closing the visual gap between the two elements.
# The PNG's own transparent margin is the dominant gap — not this constant.
# Tune this until the two elements appear visually adjacent.
_PAIR_GAP: float = -25

# Height shared by both rects (pt).
_STAMP_H: float = 95

# Vertical position of the TOP edge of the SEAL rect, measured from the
# top of the page (pt). The production cert page is ~596 pt tall (not A4).
# Used for ANSES documents. Caja documents use a different value (see stamp_pdf).
_STAMP_Y0_ANSES: float = 345
_STAMP_Y0_CAJA: float = 500

# Independent vertical offset for the SIGNATURE rect only (pt).
# Negative = move up relative to the seal. Positive = move down.
_SIG_Y_OFFSET: float = -12


class PNGValidationError(ValueError):
    """Raised when bytes passed as a PNG asset are not valid PNG."""


def _validate_png(data: bytes, label: str) -> None:
    if not data.startswith(_PNG_MAGIC):
        raise PNGValidationError(f"{label} does not start with PNG magic bytes")


def stamp_pdf(
    pdf_bytes: bytes,
    *,
    signature_png: bytes,
    seal_png: bytes,
    document_type: str = "anses",
) -> bytes:
    """Stamp an unsigned PDF and return the stamped PDF bytes.

    Places the signature on the left and the seal immediately to its right,
    both horizontally centered together on the FIRST page of the document.

    Args:
        pdf_bytes:     Raw bytes of the unsigned PDF.
        signature_png: Raw bytes of the consultant signature PNG.
        seal_png:      Raw bytes of the consulate seal PNG.
        document_type: "caja" or "anses" — controls vertical stamp position.

    Returns:
        Raw bytes of the stamped PDF, ready for GCS upload.

    Raises:
        PNGValidationError: If either image is not a valid PNG.
        fitz.FileDataError: If pdf_bytes is not a valid PDF.
    """
    _validate_png(signature_png, "signature")
    _validate_png(seal_png, "seal")

    stamp_y0 = _STAMP_Y0_CAJA if document_type == "caja" else _STAMP_Y0_ANSES
    stamp_y1 = stamp_y0 + _STAMP_H

    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    page = doc[0]  # always stamp the first page
    pw = page.rect.width

    # Center the signature+seal pair horizontally on the page.
    pair_w = _SIG_W + _PAIR_GAP + _SEAL_W
    x0 = (pw - pair_w) / 2

    sig_rect = fitz.Rect(
        x0,
        stamp_y0 + _SIG_Y_OFFSET,
        x0 + _SIG_W,
        stamp_y1 + _SIG_Y_OFFSET,
    )
    seal_rect = fitz.Rect(
        x0 + _SIG_W + _PAIR_GAP,
        stamp_y0,
        x0 + _SIG_W + _PAIR_GAP + _SEAL_W,
        stamp_y1,
    )

    # Insert signature (left) then seal (right).
    # keep_proportion=True: image is scaled to fit inside the rect without
    # distortion; transparent areas in the PNG are preserved.
    page.insert_image(sig_rect, stream=signature_png, keep_proportion=True)
    page.insert_image(seal_rect, stream=seal_png, keep_proportion=True)

    out = doc.tobytes(deflate=True)
    doc.close()
    return out
