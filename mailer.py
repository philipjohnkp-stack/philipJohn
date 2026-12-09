from __future__ import annotations

import logging
import re
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import make_msgid

from sql_assistant import AssistantError, read_config


LOGGER = logging.getLogger(__name__)
GMAIL_APP_PASSWORD_LENGTH = 16


def _smtp_log(level: int, status: str, message: str, *args: object) -> None:
    LOGGER.log(
        level,
        message,
        *args,
        extra={"action": "email.smtp", "status": status},
    )


class DeliveryUncertain(AssistantError):
    pass


def _gmail_credentials() -> tuple[str, str]:
    config = read_config()
    username = config.get("SMTP_USERNAME", "").strip() or config.get("GMAIL_USERNAME", "").strip()
    password = config.get("SMTP_APP_PASSWORD", "").replace(" ", "") or config.get("GMAIL_APP_PASSWORD", "").replace(" ", "")
    return username, password


def email_ready() -> bool:
    username, password = _gmail_credentials()
    return bool(username and password)


def validate_recipient(value: object) -> str:
    if (
        not isinstance(value, str) or len(value) > 254
        or not re.fullmatch(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\.[A-Za-z]{2,}", value.strip())
        or "\r" in value or "\n" in value
    ):
        raise AssistantError("Enter one valid recipient email address.")
    return value.strip()


def send_report(title: str, pdf: bytes, recipient: str | None = None) -> None:
    _smtp_log(logging.INFO, "started", "SMTP report send attempt started")
    username, password = _gmail_credentials()
    if not re.fullmatch(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", username):
        _smtp_log(logging.ERROR, "failed", "Gmail SMTP sender address is missing or invalid")
        raise AssistantError("Gmail delivery is not configured. The owner must update the email settings.")
    if not re.fullmatch(rf"[A-Za-z0-9]{{{GMAIL_APP_PASSWORD_LENGTH}}}", password):
        _smtp_log(
            logging.ERROR, "failed",
            "Gmail SMTP app password has invalid format (expected %d alphanumeric characters)",
            GMAIL_APP_PASSWORD_LENGTH,
        )
        raise AssistantError(
            f"Gmail requires the {GMAIL_APP_PASSWORD_LENGTH}-character app password generated for this account. "
            "Use that value in SMTP_APP_PASSWORD, not the regular Gmail password. No email was sent."
        )
    message = EmailMessage()
    message["From"] = username
    message["To"] = validate_recipient(recipient if recipient is not None else username)
    message["Subject"] = "Business report: " + title.replace("\r", " ").replace("\n", " ")[:140]
    message["Message-ID"] = make_msgid()
    message.set_content("Your reviewed business report is attached as a PDF.")
    message.add_attachment(pdf, maintype="application", subtype="pdf", filename="Sage Analyse Report.pdf")
    client = None
    stage = "connecting to smtp.gmail.com:587"
    try:
        client = smtplib.SMTP("smtp.gmail.com", 587, timeout=20)
        stage = "negotiating STARTTLS on port 587"
        client.ehlo()
        client.starttls(context=ssl.create_default_context())
        client.ehlo()
        stage = "authenticating over STARTTLS"
        try:
            client.login(username, password)
        except smtplib.SMTPServerDisconnected as error:
            _smtp_log(logging.ERROR, "failed", "Gmail SMTP %s failed (%s)", stage, type(error).__name__)
            _smtp_log(
                logging.WARNING, "retrying",
                "Gmail closed the STARTTLS connection during authentication; retrying with implicit TLS",
            )
            client.close()
            stage = "connecting to smtp.gmail.com:465 with implicit TLS"
            client = smtplib.SMTP_SSL(
                "smtp.gmail.com", 465, timeout=20, context=ssl.create_default_context()
            )
            stage = "authenticating over implicit TLS"
            try:
                client.ehlo()
                client.login(username, password)
            except smtplib.SMTPServerDisconnected as retry_error:
                _smtp_log(
                    logging.ERROR, "failed", "Gmail SMTP %s failed (%s)",
                    stage, type(retry_error).__name__,
                )
                raise AssistantError(
                    "Gmail closed the connection during sign-in on both secure connection methods. "
                    "The site owner must verify the Gmail address, 2-Step Verification, and app password. "
                    "No email was sent."
                ) from retry_error
        stage = "submitting the PDF"
        try:
            refused = client.send_message(message)
        except (smtplib.SMTPServerDisconnected, OSError) as error:
            _smtp_log(
                logging.ERROR, "unknown", "Gmail SMTP %s failed (%s); delivery acknowledgement is unknown",
                stage, type(error).__name__,
            )
            raise DeliveryUncertain("Delivery could not be confirmed. Check Gmail before attempting another send.") from error
        if refused:
            raise smtplib.SMTPRecipientsRefused(refused)
        _smtp_log(logging.INFO, "success", "Gmail accepted the PDF for delivery")
    except DeliveryUncertain:
        raise
    except smtplib.SMTPAuthenticationError as error:
        _smtp_log(
            logging.ERROR, "failed",
            "Gmail SMTP %s was rejected (smtp_code=%s)",
            stage,
            error.smtp_code,
        )
        raise AssistantError("Gmail rejected the login. Use a Gmail app password, not your normal password.") from error
    except (smtplib.SMTPException, OSError) as error:
        _smtp_log(
            logging.ERROR, "failed",
            "Gmail SMTP %s failed (%s, smtp_code=%s)",
            stage,
            type(error).__name__,
            getattr(error, "smtp_code", None),
        )
        raise AssistantError("Gmail could not accept the report. Check the email connection and try again.") from error
    finally:
        if client is not None:
            client.close()
