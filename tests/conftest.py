"""Pytest fixtures generating synthetic PDFs for LabBuddy tests."""

import os
from pathlib import Path

import pytest
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas
from reportlab.platypus import Table, TableStyle

# Snapshot shell GROQ_API_KEY before any test module imports litellm (which runs load_dotenv).
SHELL_GROQ_API_KEY: str = os.environ.get("GROQ_API_KEY", "").strip()
SHELL_HAS_GROQ_API_KEY: bool = bool(SHELL_GROQ_API_KEY)

SAMPLE_TABLE_DATA = [
    ["Test", "Result", "Unit", "Reference Range"],
    ["Hemoglobin", "14.2", "g/dL", "13.0 - 17.0"],
    ["Fasting Glucose", "95", "mg/dL", "70 - 100"],
    ["Total Cholesterol", "182", "mg/dL", "< 200"],
    ["TSH", "2.1", "mIU/L", "0.4 - 4.0"],
]


@pytest.fixture
def synthetic_report_pdf(tmp_path: Path) -> Path:
    """Create a synthetic digital blood-report PDF with a gridded table."""
    pdf_path = tmp_path / "synthetic_report.pdf"
    pdf_canvas = canvas.Canvas(str(pdf_path), pagesize=A4)
    pdf_canvas.setFont("Helvetica", 12)
    pdf_canvas.drawString(50, 780, "City Diagnostics Laboratory")
    pdf_canvas.drawString(50, 755, "Patient: Synthetic Test Case")
    pdf_canvas.drawString(50, 735, "Collection Date: 05/12/2026")
    pdf_canvas.drawString(50, 715, "Report Date: 06/12/2026")

    table = Table(SAMPLE_TABLE_DATA, colWidths=[140, 80, 80, 140])
    table.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 1, colors.black),
                ("FONTNAME", (0, 0), (-1, -1), "Helvetica"),
                ("FONTSIZE", (0, 0), (-1, -1), 10),
            ]
        )
    )
    table.wrapOn(pdf_canvas, 440, 400)
    table.drawOn(pdf_canvas, 50, 560)
    pdf_canvas.save()
    return pdf_path


@pytest.fixture
def blank_pdf(tmp_path: Path) -> Path:
    """Create a blank one-page PDF with no extractable text."""
    pdf_path = tmp_path / "blank_scan.pdf"
    pdf_canvas = canvas.Canvas(str(pdf_path), pagesize=A4)
    pdf_canvas.showPage()
    pdf_canvas.save()
    return pdf_path


@pytest.fixture
def fake_pdf(tmp_path: Path) -> Path:
    """Create a plain-text file renamed with a .pdf extension."""
    pdf_path = tmp_path / "not_really.pdf"
    pdf_path.write_text("This is plain text, not a PDF.", encoding="utf-8")
    return pdf_path


@pytest.fixture
def truncated_pdf(tmp_path: Path) -> Path:
    """Create a corrupted PDF that starts with %PDF but is cut off mid-stream."""
    pdf_path = tmp_path / "truncated.pdf"
    pdf_path.write_bytes(b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog")
    return pdf_path


@pytest.fixture
def encrypted_pdf(tmp_path: Path) -> Path:
    """Create a password-protected PDF using reportlab encryption."""
    pdf_path = tmp_path / "encrypted.pdf"
    pdf_canvas = canvas.Canvas(str(pdf_path), pagesize=A4, encrypt="secret123")
    pdf_canvas.drawString(50, 750, "Protected report")
    pdf_canvas.save()
    return pdf_path


@pytest.fixture
def borderless_report_pdf(tmp_path: Path) -> Path:
    """Create a borderless report aligned with spaces and no table lines."""
    pdf_path = tmp_path / "borderless_report.pdf"
    pdf_canvas = canvas.Canvas(str(pdf_path), pagesize=A4)
    pdf_canvas.setFont("Courier", 10)
    lines = [
        "Metro Pathology Clinic",
        "Collection Date: 10/11/2026",
        "",
        "Test                   Result  Flag  Unit     Reference Range",
        "Haemoglobin            11.2    L     g/dL     13.0 - 17.0",
        "Total Cholesterol      182           mg/dL    < 200",
        "Fasting Glucose        95            mg/dL    70 - 100",
        "TSH                    2.4           mIU/L    0.4 - 4.0",
    ]
    y_position = 780
    for line in lines:
        pdf_canvas.drawString(40, y_position, line)
        y_position -= 18
    pdf_canvas.save()
    return pdf_path


MIXED_TABLE_DATA = [
    ["Test", "Result", "Flag", "Unit", "Reference Range"],
    ["Hemoglobin", "14.2", "", "g/dL", "13.0 - 17.0"],
    ["Mystery Marker X", "5.0", "", "U/L", "1.0 - 10.0"],
    ["Fasting Glucose", "95", "", "", "70 - 100"],
    ["LDL Cholesterol", "115", "", "mg/dL", "Optimal: <100\nNear optimal: 100-129"],
    ["TSH", "<0.5", "", "mIU/L", "0.4 - 4.0"],
    ["Total Cholesterol", "240", "H", "mg/dL", "< 200"],
]


@pytest.fixture
def mixed_report_pdf(tmp_path: Path) -> Path:
    """Create a gridded report mixing valid, flagged, and review-needed rows."""
    pdf_path = tmp_path / "mixed_report.pdf"
    pdf_canvas = canvas.Canvas(str(pdf_path), pagesize=A4)
    pdf_canvas.setFont("Helvetica", 12)
    pdf_canvas.drawString(50, 780, "Sunrise Diagnostics Lab")
    pdf_canvas.drawString(50, 760, "Collection Date: 12/11/2026")

    table = Table(MIXED_TABLE_DATA, colWidths=[120, 60, 45, 65, 160])
    table.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 1, colors.black),
                ("FONTNAME", (0, 0), (-1, -1), "Helvetica"),
                ("FONTSIZE", (0, 0), (-1, -1), 9),
            ]
        )
    )
    table.wrapOn(pdf_canvas, 450, 400)
    table.drawOn(pdf_canvas, 50, 520)
    pdf_canvas.save()
    return pdf_path
# conftest