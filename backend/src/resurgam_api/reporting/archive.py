"""Generate a Recovery Evidence PDF and archive it in `report_history` -- the one path both the
download endpoint (`api/v1/reporting.py`) and the report mailer (`report_mailer.py`) use, so a
mailed report is archived and verifiable exactly like a downloaded one."""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from datetime import date

from sqlalchemy.orm import Session

from resurgam_api.branding import get_branding_settings
from resurgam_api.models.report_history import ReportHistory, ReportHistoryContent
from resurgam_api.models.tenancy import Customer
from resurgam_api.reporting.framework_mapping import FRAMEWORK_SECTION_CONTROLS
from resurgam_api.reporting.pdf import render_recovery_evidence_pdf
from resurgam_api.reporting.recovery_evidence import compute_recovery_evidence_report
from resurgam_api.schemas.reporting import RecoveryEvidenceReportOut


@dataclass
class ArchivedReport:
    history: ReportHistory
    report: RecoveryEvidenceReportOut
    pdf: bytes

    @property
    def filename(self) -> str:
        return f"recovery-evidence-{self.report.customer_match_code}-{self.report.date_to}.pdf"


def build_report(
    db: Session,
    customer: Customer,
    date_from: date,
    date_to: date,
    framework: bool,
    user_id: uuid.UUID | None,
) -> RecoveryEvidenceReportOut:
    report = compute_recovery_evidence_report(db, customer, date_from, date_to, user_id)
    if framework:
        report.framework = True
        report.section_controls = FRAMEWORK_SECTION_CONTROLS
    return report


def generate_and_archive_pdf(
    db: Session,
    customer: Customer,
    date_from: date,
    date_to: date,
    *,
    framework: bool,
    user_id: uuid.UUID | None,
) -> ArchivedReport:
    """Renders the PDF and stores its exact bytes and SHA-256 in `report_history` (flushed, not
    committed -- the caller commits). `user_id` is None for a scheduled report."""
    report = build_report(db, customer, date_from, date_to, framework, user_id)
    # Generated before rendering so it can be printed on every page; the SHA-256 below is a hash
    # of the rendered bytes and so can never appear inside the file itself.
    report_id = uuid.uuid4()
    pdf_bytes = render_recovery_evidence_pdf(report, branding=get_branding_settings(db), report_id=report_id)
    history = ReportHistory(
        id=report_id,
        report_type="recovery_evidence",
        customer_id=customer.id,
        date_from=report.date_from,
        date_to=report.date_to,
        framework=framework,
        generated_by_user_id=user_id,
        sha256_checksum=hashlib.sha256(pdf_bytes).hexdigest(),
    )
    db.add(history)
    db.flush()
    db.add(ReportHistoryContent(report_history_id=history.id, pdf_content=pdf_bytes))
    db.flush()
    return ArchivedReport(history=history, report=report, pdf=pdf_bytes)
