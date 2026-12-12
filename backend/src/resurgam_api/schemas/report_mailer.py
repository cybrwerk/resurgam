import uuid
from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from resurgam_api.alert_mailer import MAX_RECIPIENTS, validate_recipients


class ReportMailerSettingsOut(BaseModel):
    """A customer's report mailer: the Recovery Evidence PDF, mailed on a schedule."""

    enabled: bool = Field(
        description="Whether the scheduled report is mailed for this customer. Off by default. Needs at least one "
        "recipient and working mail delivery (System Settings -> Mail)."
    )
    recipients: list[str] = Field(
        description="Addresses that receive the report (one mail, all recipients in To). Empty if never configured."
    )
    frequency: Literal["monthly", "quarterly"] = Field(
        description="'monthly': the previous calendar month, sent in the following month. 'quarterly': the "
        "previous calendar quarter (Jan-Mar, Apr-Jun, ...), sent in the first month of the next quarter."
    )
    send_day: int = Field(
        description="Day of the month (1-28, UTC) the report is sent on. The mailer checks every 15 minutes, so the "
        "mail goes out early that day."
    )
    framework: bool = Field(
        description="Include the ISO 27001, SOC 2 and ISO 9001 control references in the PDF, like the "
        "'framework' option of the Recovery Evidence download."
    )
    next_period_from: date | None = Field(
        description="First day of the period the next scheduled mail covers. Null while the mailer is off."
    )
    next_period_to: date | None = Field(description="Last day of that period. Null while the mailer is off.")
    next_send_on: date | None = Field(
        description="When the next scheduled mail is due (UTC). Can be today or in the past while a failed send is "
        "being retried. Null while the mailer is off."
    )
    last_period_to: date | None = Field(
        description="Last day of the last period that was mailed, or that was skipped because it was already due "
        "when the mailer was switched on."
    )
    last_attempt_at: datetime | None = Field(description="When the mailer last tried to send a report.")
    last_sent_at: datetime | None = Field(
        description="When the last scheduled report was delivered to the mail server."
    )
    last_error: str | None = Field(
        description="Why the last attempt failed (mail not configured, SMTP error), or null after a successful send. "
        "After a failure the mailer retries every hour with the same archived PDF."
    )
    last_report_id: uuid.UUID | None = Field(
        description="Report archive entry (`GET /reporting/recovery-evidence/history`) of the last scheduled attempt."
    )


class UpdateReportMailerSettingsRequest(BaseModel):
    enabled: bool = Field(default=False, description="Mail the report on schedule. Requires at least one recipient.")
    recipients: list[str] = Field(
        default_factory=list,
        description=f"Recipient addresses, at most {MAX_RECIPIENTS}. Duplicates are removed.",
        examples=[["it-manager@customer.example", "reports@msp.example"]],
    )
    frequency: Literal["monthly", "quarterly"] = Field(
        default="monthly", description="'monthly' = previous calendar month, 'quarterly' = previous calendar quarter."
    )
    send_day: int = Field(default=1, ge=1, le=28, description="Day of the month to send on, 1-28 (UTC).")
    framework: bool = Field(default=False, description="Add ISO 27001 / SOC 2 / ISO 9001 control references.")

    @field_validator("recipients")
    @classmethod
    def _recipients(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for address in value:
            address = address.strip()
            if address and address.lower() not in {c.lower() for c in cleaned}:
                cleaned.append(address)
        return validate_recipients(cleaned)

    @model_validator(mode="after")
    def _enabled_requires_recipient(self) -> "UpdateReportMailerSettingsRequest":
        if self.enabled and not self.recipients:
            raise ValueError("at least one recipient is required to enable the report mailer")
        return self


class SendReportNowRequest(BaseModel):
    recipients: list[str] | None = Field(
        default=None,
        description="Send to these addresses instead of the saved recipients. Omitted or null: the saved recipients.",
    )
    date_from: date | None = Field(
        default=None,
        description="First day of the period. Omitted: the last full period for the saved frequency (the one most "
        "recently due).",
    )
    date_to: date | None = Field(default=None, description="Last day of the period. Give both dates or neither.")

    @field_validator("recipients")
    @classmethod
    def _recipients(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        return validate_recipients([a.strip() for a in value if a.strip()])

    @model_validator(mode="after")
    def _both_dates(self) -> "SendReportNowRequest":
        if (self.date_from is None) != (self.date_to is None):
            raise ValueError("give both date_from and date_to, or neither")
        if self.date_from and self.date_to and self.date_from > self.date_to:
            raise ValueError("date_from must not be after date_to")
        return self


class SendReportNowResponse(BaseModel):
    sent: bool = Field(description="True if the mail server accepted the mail.")
    recipients: list[str] = Field(description="Where the report was sent (or was attempted).")
    date_from: date = Field(description="First day of the period the report covers.")
    date_to: date = Field(description="Last day of the period the report covers.")
    report_id: uuid.UUID = Field(
        description="Report archive entry of the generated PDF -- archived even if sending failed."
    )
    attached: bool = Field(
        description="Whether the PDF was attached. Larger than 10 MB: the mail points to the report archive instead."
    )
    error: str | None = Field(description="Why sending failed, or null on success.")
