"""OTP and operational alert dispatch integrated with Project Lazarus (lazzarus-dispatch / SMTP)."""

from __future__ import annotations

import json
import logging
import smtplib
import ssl
from datetime import datetime, timezone
from email.message import EmailMessage
from typing import Literal

import httpx

from app.core.config import Settings, get_settings

log = logging.getLogger("bsh.otp")


class OTPDispatchError(Exception):
    """Raised when all configured OTP delivery channels fail."""


class OTPDispatcher:
    """Deliver verification OTPs and worker alerts via lazzarus-dispatch HTTP bridge, Lazarus SMTP or dev outbox."""

    def __init__(self, settings: Settings | None = None) -> None:
        """Bind dispatcher to runtime settings."""
        self.settings = settings or get_settings()

    def send_otp(
        self,
        *,
        phone_e164: str,
        email: str,
        username: str,
        code: str,
        purpose: str,
    ) -> Literal["sms", "email"]:
        """Dispatch an OTP according to BNS_OTP_CHANNEL (sms_with_email_fallback | email_only | sms_only)."""
        mode = self.settings.otp_channel
        subject = f"[BSH] Codigo de verificacion ({purpose})"
        body = (
            f"Hola {username},\n\n"
            f"Tu codigo de verificacion para BSH es: {code}\n"
            f"Caduca en {self.settings.otp_ttl_minutes} minutos.\n\n"
            "Si no solicitaste este acceso, ignora este mensaje.\n"
            "-- BSH // Project Lazarus"
        )

        if mode == "sms_only":
            self._deliver_sms_via_lazzarus(phone_e164=phone_e164, subject=subject, body=body, code=code)
            return "sms"

        if mode == "sms_with_email_fallback":
            try:
                self._deliver_sms_via_lazzarus(phone_e164=phone_e164, subject=subject, body=body, code=code)
                return "sms"
            except OTPDispatchError as exc:
                log.warning("SMS gateway unavailable, falling back to email OTP: %s", exc)
                self._deliver_email_via_lazzarus(to_email=email, username=username, subject=subject, body=body, code=code)
                return "email"

        self._deliver_email_via_lazzarus(to_email=email, username=username, subject=subject, body=body, code=code)
        return "email"

    def send_ops_alert(self, title: str, body: str, urgency: str = "P1_HIGH") -> bool:
        """Emit an operational alert (such as stalled ingest_jobs > 10m) to Project Lazarus Z-codes."""
        if self.settings.lazzarus_dispatch_url and self.settings.lazzarus_dispatch_api_key:
            try:
                resp = httpx.post(
                    f"{self.settings.lazzarus_dispatch_url.rstrip('/')}/v1/alerts",
                    headers={"Authorization": f"Bearer {self.settings.lazzarus_dispatch_api_key}"},
                    json={
                        "title": title,
                        "body": body,
                        "urgency": urgency,
                        "category": "operations",
                    },
                    timeout=10.0,
                )
                if resp.status_code < 400:
                    return True
            except httpx.HTTPError as exc:
                log.error("lazzarus-dispatch alert bridge failed: %s", exc)
        log.error("OPS_ALERT [%s] %s :: %s", urgency, title, body)
        return False

    def _deliver_sms_via_lazzarus(self, *, phone_e164: str, subject: str, body: str, code: str) -> None:
        """Route SMS via Lazarus SMTP-to-SMS gateway domain when configured, or dev outbox locally."""
        gateway = self.settings.lazzarus_sms_gateway_domain.strip()
        if gateway:
            digits = phone_e164.lstrip("+")
            sms_address = f"{digits}@{gateway}"
            self._deliver_email_via_lazzarus(
                to_email=sms_address,
                username=phone_e164,
                subject=subject,
                body=f"BSH codigo: {code} (valido {self.settings.otp_ttl_minutes}m)",
                code=code,
            )
            return
        if not self.settings.is_production:
            self._write_dev_outbox(channel="sms", target=phone_e164, code=code, subject=subject)
            return
        raise OTPDispatchError("Lazarus SMS gateway domain is not configured yet")

    def _deliver_email_via_lazzarus(
        self,
        *,
        to_email: str,
        username: str,
        subject: str,
        body: str,
        code: str,
    ) -> None:
        """Deliver outbound email via lazzarus-dispatch HTTP bridge, direct Lazarus SMTP or dev outbox."""
        if self.settings.lazzarus_dispatch_url and self.settings.lazzarus_dispatch_api_key:
            try:
                resp = httpx.post(
                    f"{self.settings.lazzarus_dispatch_url.rstrip('/')}/v1/external",
                    headers={"Authorization": f"Bearer {self.settings.lazzarus_dispatch_api_key}"},
                    json={
                        "to_email": to_email,
                        "recipient_name": username,
                        "subject": subject,
                        "body": body,
                        "cc_z_codes": [],
                    },
                    timeout=12.0,
                )
                if resp.status_code < 400:
                    return
                raise OTPDispatchError(f"lazzarus-dispatch returned HTTP {resp.status_code}")
            except httpx.HTTPError as exc:
                if not self.settings.smtp_host:
                    raise OTPDispatchError("lazzarus-dispatch bridge unreachable") from exc
                log.warning("lazzarus-dispatch HTTP bridge unreachable, using direct SMTP fallback")

        if self.settings.smtp_host and self.settings.smtp_user and self.settings.smtp_password:
            self._send_direct_smtp(to_email=to_email, subject=subject, body=body)
            return

        if not self.settings.is_production:
            self._write_dev_outbox(channel="email", target=to_email, code=code, subject=subject)
            return

        raise OTPDispatchError("Neither lazzarus-dispatch bridge nor LAZZARUS_SMTP_* credentials are configured")

    def _send_direct_smtp(self, *, to_email: str, subject: str, body: str) -> None:
        """Send an email envelope directly over SSL or STARTTLS using LAZZARUS_SMTP_* settings."""
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = f"{self.settings.smtp_sender_name} <{self.settings.smtp_user}>"
        msg["To"] = to_email
        msg.set_content(body)

        context = ssl.create_default_context()
        try:
            if self.settings.smtp_use_ssl:
                with smtplib.SMTP_SSL(
                    self.settings.smtp_host, self.settings.smtp_port, timeout=15, context=context
                ) as smtp:
                    smtp.login(self.settings.smtp_user, self.settings.smtp_password)
                    smtp.send_message(msg)
            else:
                with smtplib.SMTP(self.settings.smtp_host, self.settings.smtp_port, timeout=15) as smtp:
                    smtp.starttls(context=context)
                    smtp.login(self.settings.smtp_user, self.settings.smtp_password)
                    smtp.send_message(msg)
        except OSError as exc:
            raise OTPDispatchError("Direct SMTP delivery failed") from exc

    def _write_dev_outbox(self, *, channel: str, target: str, code: str, subject: str) -> None:
        """Append OTP envelope to a local development outbox file (disabled in production)."""
        outbox_dir = self.settings.storage_root.parent
        outbox_dir.mkdir(parents=True, exist_ok=True)
        outbox_file = outbox_dir / "otp_outbox.jsonl"
        record = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "channel": channel,
            "target": target,
            "subject": subject,
            "code": code,
        }
        with outbox_file.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
