"""User- and AI-supplied text must reach the exported PDF as plain text."""

import io

import pytest
from PIL import Image
from pypdf import PdfReader

from services.pdf_export_service import generate_contract_pdf


def _render(**overrides):
    contract = {"title": "Master Agreement", "status": "active", **overrides}
    return PdfReader(io.BytesIO(generate_contract_pdf(contract)))


def _text(reader):
    return "".join(page.extract_text() for page in reader.pages)


def test_image_tag_does_not_embed_a_local_file(tmp_path):
    secret = tmp_path / "secret.png"
    Image.new("RGB", (8, 8), "red").save(secret)
    payload = f'<img src="{secret}" width="80" height="80"/>'

    reader = _render(title=payload, aiAnalysis={"summary": payload})

    assert not any(page.images for page in reader.pages)
    assert "<img" in _text(reader)


@pytest.mark.parametrize("payload", ["Fees < 5% & <b>unclosed", "</para><font>"])
def test_markup_in_any_analysis_field_is_printed_literally(payload):
    reader = _render(
        title=payload,
        aiAnalysis={
            "summary": payload,
            "parties": [payload],
            "keyTerms": [payload],
            "risks": [
                {"risk": payload, "severity": payload, "recommendation": payload}
            ],
            "recommendations": [payload],
        },
    )

    assert payload.split()[0] in _text(reader)


def test_unexpected_analysis_shapes_still_export():
    reader = _render(
        title=None,
        aiAnalysis={
            "keyTerms": [{"term": "Net 30"}],
            "risks": ["Plain string risk", {"risk": None, "severity": None}],
        },
    )

    text = _text(reader)
    assert "Net 30" in text
    assert "Plain string risk" in text
