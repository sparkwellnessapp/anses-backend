"""Gmail API email sender using domain-wide delegation.

One-time GCP setup (see deployment notes):
  1. Enable Gmail API in GCP project.
  2. In Google Workspace Admin: Security → API Controls → Domain-wide Delegation.
     Add the service account's client ID with scope:
     https://www.googleapis.com/auth/gmail.send
  3. Store the service account JSON key in Secret Manager as `gmail_sa_key`.
  4. Grant the Cloud Run SA roles/secretmanager.secretAccessor on `gmail_sa_key`.
"""

import base64
import json
import logging
from email.mime.text import MIMEText

from google.oauth2 import service_account
from googleapiclient.discovery import build

from app.config import settings
from app.services.secret_manager_client import get_latest

log = logging.getLogger(__name__)

_GMAIL_SCOPES = ["https://www.googleapis.com/auth/gmail.send"]
_RESET_SUBJECT = "Restablecer contraseña — Sistema de Certificados"
_RESET_BODY = """\
Hola,

Recibimos una solicitud para restablecer la contraseña del sistema de
certificados. Para continuar, abrí el siguiente enlace:

{reset_link}

Este enlace es válido por una hora y solo puede usarse una vez. Si no
solicitaste el cambio, ignorá este correo.

Consulado General de Tel Aviv
"""


def _build_service():
    key_info = json.loads(get_latest(settings.gmail_sa_key_secret_name))
    creds = service_account.Credentials.from_service_account_info(
        key_info,
        scopes=_GMAIL_SCOPES,
        subject=settings.gmail_sender_email,
    )
    return build("gmail", "v1", credentials=creds, cache_discovery=False)


def send_password_reset_email(to: str, reset_link: str) -> None:
    body = _RESET_BODY.format(reset_link=reset_link)
    msg = MIMEText(body, "plain", "utf-8")
    msg["to"] = to
    msg["from"] = settings.gmail_sender_email
    msg["subject"] = _RESET_SUBJECT
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode("utf-8")
    _build_service().users().messages().send(userId="me", body={"raw": raw}).execute()
    log.info("Password reset email sent to %s", to)
