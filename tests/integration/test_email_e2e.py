"""End-to-end email delivery over a real socket to a local SMTP sink.

Proves the full wire path — MIME assembly, smtplib dialogue, multi-recipient
envelope, newsletter HTML payload — without external credentials. The sink
speaks plain SMTP (no STARTTLS), so the test disables smtp_starttls, which
is exactly what that setting exists for.
"""

from __future__ import annotations

import socketserver
import threading

from app.config import Settings
from app.delivery.email import send_email
from app.delivery.newsletter import render_newsletter_html
from tests.unit.test_newsletter import SYNTHETIC_BRIEF


class _SmtpSinkHandler(socketserver.StreamRequestHandler):
    """Just enough SMTP to accept one message and record it."""

    def handle(self) -> None:
        sink = self.server  # type: ignore[assignment]
        self.wfile.write(b"220 sink ready\r\n")
        while True:
            line = self.rfile.readline()
            if not line:
                break
            verb = line.strip().upper()
            if verb.startswith((b"EHLO", b"HELO")):
                self.wfile.write(b"250 sink\r\n")
            elif verb.startswith(b"MAIL FROM"):
                sink.mail_from = line.strip().decode()
                self.wfile.write(b"250 OK\r\n")
            elif verb.startswith(b"RCPT TO"):
                sink.rcpt_to.append(line.strip().decode())
                self.wfile.write(b"250 OK\r\n")
            elif verb.startswith(b"DATA"):
                self.wfile.write(b"354 go ahead\r\n")
                chunks = []
                while True:
                    data_line = self.rfile.readline()
                    if data_line in (b".\r\n", b".\n", b""):
                        break
                    chunks.append(data_line)
                sink.message = b"".join(chunks)
                self.wfile.write(b"250 accepted\r\n")
            elif verb.startswith(b"QUIT"):
                self.wfile.write(b"221 bye\r\n")
                break
            else:
                self.wfile.write(b"250 OK\r\n")


class _SmtpSink(socketserver.TCPServer):
    allow_reuse_address = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _SmtpSinkHandler)
        self.mail_from: str = ""
        self.rcpt_to: list[str] = []
        self.message: bytes = b""


def test_newsletter_delivery_over_the_wire():
    sink = _SmtpSink()
    port = sink.server_address[1]
    thread = threading.Thread(target=sink.handle_request, daemon=True)
    thread.start()
    try:
        settings = Settings(
            _env_file=None,
            enable_email=True,
            smtp_host="127.0.0.1",
            smtp_port=port,
            smtp_starttls=False,
            email_from="brief@localhost",
            email_to="reader1@localhost, reader2@localhost",
        )
        html = render_newsletter_html(SYNTHETIC_BRIEF)
        assert send_email("Dimon Brief — wire test", html, settings) is True
        thread.join(timeout=5)
    finally:
        sink.server_close()

    assert "brief@localhost" in sink.mail_from
    assert len(sink.rcpt_to) == 2
    assert any("reader1@localhost" in r for r in sink.rcpt_to)
    assert any("reader2@localhost" in r for r in sink.rcpt_to)
    import email as email_lib
    from email.header import decode_header, make_header

    payload = sink.message.decode("utf-8", errors="replace")
    parsed = email_lib.message_from_string(payload)
    # Non-ASCII subjects are RFC2047-encoded on the wire; decode before asserting.
    subject = str(make_header(decode_header(parsed["Subject"])))
    assert subject == "Dimon Brief — wire test"
    html_part = None
    for part in parsed.walk():
        if part.get_content_type() == "text/html":
            html_part = part.get_payload(decode=True)
    assert html_part is not None
    decoded = html_part.decode("utf-8")
    assert "DIMON BRIEF" in decoded
    assert "Synthetic Headline About a Synthetic Day" in decoded
