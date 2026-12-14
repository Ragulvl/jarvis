"""Direct Gmail SMTP sending & IMAP Sent-folder verification (stdlib only, no browser scraping)."""
from __future__ import annotations

from email.header import decode_header
from email.message import EmailMessage
from email.utils import formatdate, getaddresses, make_msgid
import imaplib
import re
import smtplib
from typing import Any

DEFAULT_SMTP_HOST = "smtp.gmail.com"
DEFAULT_SMTP_PORT = 465
DEFAULT_IMAP_HOST = "imap.gmail.com"
DEFAULT_IMAP_PORT = 993

_EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")
_SENT_FALLBACK_FOLDERS = ("[Gmail]/Sent Mail", "[Google Mail]/Sent Mail", "Sent", "Sent Messages")


def normalize_app_password(raw: str | None) -> str:
    """Strip whitespace inside Google 16-character App Passwords (e.g. 'abcd efgh ijkl mnop')."""
    return re.sub(r"\s+", "", str(raw or ""))


def parse_recipients(raw_to: str | None) -> list[str]:
    """Extract and validate one or more recipient email addresses cleanly, blocking header injection."""
    text = str(raw_to or "").strip()
    if not text or "\r" in text or "\n" in text:
        return []
    pairs = getaddresses([text])
    valid: list[str] = []
    for _name, addr in pairs:
        cleaned = addr.strip()
        if cleaned and _EMAIL_RE.fullmatch(cleaned):
            valid.append(cleaned)
    return valid


def is_valid_email(raw_addr: str | None) -> bool:
    return len(parse_recipients(raw_addr)) == 1 and "," not in str(raw_addr or "")


def _clean_header_value(value: str | None) -> str:
    return re.sub(r"[\r\n]+", " ", str(value or "")).strip()


def _decode_mime(raw: str | None) -> str:
    if not raw:
        return ""
    parts: list[str] = []
    for chunk, charset in decode_header(str(raw)):
        if isinstance(chunk, bytes):
            parts.append(chunk.decode(charset or "utf-8", errors="replace"))
        else:
            parts.append(chunk)
    return "".join(parts).strip()


def _scrub_secret(msg: str, password: str) -> str:
    out = str(msg or "")
    for s in (password, normalize_app_password(password)):
        if s and len(s) >= 4 and s in out:
            out = out.replace(s, "[hidden]")
    return out


def _format_smtp_error(exc: Exception, password: str) -> str:
    msg = _scrub_secret(str(exc), password)
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return (
            "Gmail rejected the login. Make sure 2-Step Verification is enabled on your Google account "
            "and use a 16-character Google App Password (not your regular password)."
        )
    return msg or exc.__class__.__name__


def send_gmail(
    to: str,
    subject: str,
    body: str,
    *,
    address: str,
    app_password: str,
    smtp_host: str = DEFAULT_SMTP_HOST,
    smtp_port: int = DEFAULT_SMTP_PORT,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Send an email over SMTPS (SSL) and return sent=True ONLY after SMTP accepts delivery."""
    sender = str(address or "").strip()
    pw = normalize_app_password(app_password)
    if not sender or not _EMAIL_RE.fullmatch(sender):
        return {"ok": False, "sent": False, "transport": "gmail_smtp", "error": "Sender Gmail address is missing or invalid."}
    if not pw:
        return {"ok": False, "sent": False, "transport": "gmail_smtp", "error": "Gmail App Password is not configured."}
    recipients = parse_recipients(to)
    if not recipients:
        return {"ok": False, "sent": False, "transport": "gmail_smtp", "error": f"Invalid recipient email address: {to!r}."}

    clean_subject = _clean_header_value(subject) or "(No subject)"
    domain = sender.split("@", 1)[1]
    msg_id = make_msgid(domain=domain)
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = ", ".join(recipients)
    msg["Subject"] = clean_subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = msg_id
    msg.set_content(str(body or ""))

    host = str(smtp_host or DEFAULT_SMTP_HOST).strip() or DEFAULT_SMTP_HOST
    port = int(smtp_port or DEFAULT_SMTP_PORT)

    server: smtplib.SMTP_SSL | None = None
    try:
        server = smtplib.SMTP_SSL(host, port, timeout=timeout)
        server.login(sender, pw)
        refused = server.send_message(msg)
        if refused:
            return {
                "ok": False,
                "sent": False,
                "transport": "gmail_smtp",
                "error": f"SMTP refused recipient(s): {', '.join(refused.keys())}",
            }
        return {
            "ok": True,
            "sent": True,
            "transport": "gmail_smtp",
            "message_id": msg_id,
            "from": sender,
            "to": recipients,
            "subject": clean_subject,
        }
    except (smtplib.SMTPException, OSError, TimeoutError, ValueError) as exc:
        return {
            "ok": False,
            "sent": False,
            "transport": "gmail_smtp",
            "error": _format_smtp_error(exc, app_password),
        }
    finally:
        if server is not None:
            try:
                server.quit()
            except Exception:  # noqa: BLE001
                pass


def _quote_mailbox(name: str) -> str:
    cleaned = str(name or "").strip().strip('"')
    return f'"{cleaned}"' if (" " in cleaned or "[" in cleaned or "/" in cleaned) else cleaned


def _find_sent_mailbox(imap: imaplib.IMAP4_SSL) -> str | None:
    try:
        status, rows = imap.list()
        if status == "OK" and rows:
            for row in rows:
                text = row.decode("utf-8", errors="replace") if isinstance(row, bytes) else str(row)
                if "\\Sent" in text:
                    m = re.search(r'"([^"]+)"\s*$|([^\s]+)\s*$', text)
                    if m:
                        return (m.group(1) or m.group(2) or "").strip()
    except Exception:  # noqa: BLE001
        pass
    for candidate in _SENT_FALLBACK_FOLDERS:
        try:
            st, _ = imap.select(_quote_mailbox(candidate), readonly=True)
            if st == "OK":
                return candidate
        except Exception:  # noqa: BLE001
            continue
    return None


def list_sent_gmail(
    limit: int = 5,
    *,
    address: str,
    app_password: str,
    imap_host: str = DEFAULT_IMAP_HOST,
    imap_port: int = DEFAULT_IMAP_PORT,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Read the newest messages from Gmail's Sent folder over IMAP4_SSL (read-only)."""
    sender = str(address or "").strip()
    pw = normalize_app_password(app_password)
    if not sender or not _EMAIL_RE.fullmatch(sender):
        return {"ok": False, "transport": "gmail_imap", "error": "Sender Gmail address is missing or invalid.", "messages": []}
    if not pw:
        return {"ok": False, "transport": "gmail_imap", "error": "Gmail App Password is not configured.", "messages": []}

    cap = max(1, min(int(limit or 5), 25))
    host = str(imap_host or DEFAULT_IMAP_HOST).strip() or DEFAULT_IMAP_HOST
    port = int(imap_port or DEFAULT_IMAP_PORT)

    imap: imaplib.IMAP4_SSL | None = None
    try:
        imap = imaplib.IMAP4_SSL(host, port, timeout=timeout)
        imap.login(sender, pw)
        folder = _find_sent_mailbox(imap)
        if not folder:
            return {"ok": False, "transport": "gmail_imap", "error": "Could not find Gmail Sent folder.", "messages": []}
        st, _ = imap.select(_quote_mailbox(folder), readonly=True)
        if st != "OK":
            return {"ok": False, "transport": "gmail_imap", "error": f"Could not open Sent folder '{folder}'.", "messages": []}
        st, data = imap.search(None, "ALL")
        if st != "OK" or not data or not data[0]:
            return {"ok": True, "transport": "gmail_imap", "folder": folder, "messages": [], "count": 0}
        ids = data[0].split()
        recent_ids = list(reversed(ids[-cap:]))
        messages: list[dict[str, str]] = []
        from email import message_from_bytes

        for msg_num in recent_ids:
            fst, fdata = imap.fetch(msg_num, "(BODY.PEEK[HEADER.FIELDS (FROM TO SUBJECT DATE MESSAGE-ID)])")
            if fst != "OK" or not fdata:
                continue
            raw_hdr = b""
            for part in fdata:
                if isinstance(part, tuple) and len(part) >= 2 and isinstance(part[1], (bytes, bytearray)):
                    raw_hdr = bytes(part[1])
                    break
            if not raw_hdr:
                continue
            parsed = message_from_bytes(raw_hdr)
            messages.append({
                "to": _decode_mime(parsed.get("To")),
                "from": _decode_mime(parsed.get("From")),
                "subject": _decode_mime(parsed.get("Subject")),
                "date": _decode_mime(parsed.get("Date")),
                "message_id": _decode_mime(parsed.get("Message-ID")),
            })
        return {"ok": True, "transport": "gmail_imap", "folder": folder, "messages": messages, "count": len(messages)}
    except (imaplib.IMAP4.error, OSError, TimeoutError, ValueError) as exc:
        msg = _scrub_secret(str(exc), app_password)
        if "authentication" in msg.lower() or "invalid credentials" in msg.lower():
            msg = "Gmail IMAP rejected the login. Verify your Gmail address, 2-Step Verification, and 16-character App Password."
        return {"ok": False, "transport": "gmail_imap", "error": msg or exc.__class__.__name__, "messages": []}
    finally:
        if imap is not None:
            try:
                imap.logout()
            except Exception:  # noqa: BLE001
                pass


def test_gmail_connection(
    *,
    address: str,
    app_password: str,
    smtp_host: str = DEFAULT_SMTP_HOST,
    smtp_port: int = DEFAULT_SMTP_PORT,
    imap_host: str = DEFAULT_IMAP_HOST,
    imap_port: int = DEFAULT_IMAP_PORT,
    timeout: float = 12.0,
) -> dict[str, Any]:
    """Verify both Gmail SMTP and IMAP authentication cleanly without sending any email."""
    sender = str(address or "").strip()
    pw = normalize_app_password(app_password)
    if not sender or not _EMAIL_RE.fullmatch(sender):
        return {"ok": False, "smtp_ok": False, "imap_ok": False, "error": "Enter a valid Gmail address."}
    if not pw:
        return {"ok": False, "smtp_ok": False, "imap_ok": False, "error": "Enter your 16-character Google App Password."}

    smtp_ok = False
    imap_ok = False
    folder: str | None = None
    errors: list[str] = []

    server: smtplib.SMTP_SSL | None = None
    try:
        server = smtplib.SMTP_SSL(str(smtp_host or DEFAULT_SMTP_HOST).strip(), int(smtp_port or DEFAULT_SMTP_PORT), timeout=timeout)
        server.login(sender, pw)
        server.noop()
        smtp_ok = True
    except (smtplib.SMTPException, OSError, TimeoutError) as exc:
        errors.append(f"SMTP: {_format_smtp_error(exc, app_password)}")
    finally:
        if server is not None:
            try:
                server.quit()
            except Exception:  # noqa: BLE001
                pass

    imap: imaplib.IMAP4_SSL | None = None
    try:
        imap = imaplib.IMAP4_SSL(str(imap_host or DEFAULT_IMAP_HOST).strip(), int(imap_port or DEFAULT_IMAP_PORT), timeout=timeout)
        imap.login(sender, pw)
        folder = _find_sent_mailbox(imap)
        imap.noop()
        imap_ok = True
    except (imaplib.IMAP4.error, OSError, TimeoutError) as exc:
        errors.append(f"IMAP: {_scrub_secret(str(exc), app_password)}")
    finally:
        if imap is not None:
            try:
                imap.logout()
            except Exception:  # noqa: BLE001
                pass

    return {
        "ok": smtp_ok and imap_ok,
        "smtp_ok": smtp_ok,
        "imap_ok": imap_ok,
        "address": sender,
        "sent_folder": folder or "",
        "error": "; ".join(errors) if errors else "",
    }
