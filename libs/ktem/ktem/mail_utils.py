"""Mail-Versand fuer Wissensluecken-Reports."""
import smtplib
import ssl
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.base import MIMEBase
from email import encoders
from datetime import datetime
import logging

logger = logging.getLogger(__name__)


def send_gap_report(
    smtp_host: str,
    smtp_port: int,
    smtp_user: str,
    smtp_password: str,
    sender: str,
    recipient: str,
    csv_path: str,
    gap_count: int = 0,
    group_info: str = "",
) -> bool:
    """Sendet den Wissensluecken-CSV-Report per E-Mail."""
    try:
        msg = MIMEMultipart()
        msg["From"] = sender
        msg["To"] = recipient
        datum = datetime.now().strftime("%d.%m.%Y")
        subject = f"Kaidoku Wissensluecken {datum}"
        if group_info:
            subject = f"Kaidoku Wissensluecken {group_info} - {datum}"
        msg["Subject"] = subject

        count_line = ""
        if gap_count and gap_count > 0:
            groups_hint = f" in {group_info}" if group_info else ""
            count_line = f"<p>Es wurden <b>{gap_count} Wissensluecken</b>{groups_hint} gefunden (siehe CSV-Anhang).</p>"  # noqa: E501

        html_body = f"""<html><body style="font-family: Arial, Helvetica, sans-serif; font-size: 10pt;">
<p>Anbei der Wissensluecken-Report vom {datum}.</p>
{count_line}
<p>Diese E-Mail wurde automatisch von kaidoku erstellt.</p>
</body></html>"""
        msg.attach(MIMEText(html_body, "html", "utf-8"))

        if csv_path:
            with open(csv_path, "rb") as f:
                part = MIMEBase("application", "octet-stream")
                part.set_payload(f.read())
                encoders.encode_base64(part)
                part.add_header(
                    "Content-Disposition",
                    f'attachment; filename="Wissensluecken_{datum}.csv"',
                )
                msg.attach(part)

        context = ssl.create_default_context()
        with smtplib.SMTP(smtp_host, smtp_port, timeout=30) as server:
            server.starttls(context=context)
            server.login(smtp_user, smtp_password)
            server.sendmail(sender, recipient, msg.as_string())

        logger.info(f"Wissensluecken-Mail gesendet an {recipient}")
        return True

    except Exception as e:
        logger.error(f"Mail-Versand fehlgeschlagen: {e}")
        return False
