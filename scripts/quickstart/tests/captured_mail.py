"""Read one synthetic signup from the owned, loopback-only Mailpit capture.

The caller supplies the Kubernetes port-forward, the generated recipient and the
expected frontend origin. The capability is used only in memory. HTTP redirects,
provider URLs, mailbox bodies and private registration output never enter logs.
"""
from contextlib import closing
import http.client
import json
import os
import re
import time
from urllib.parse import urlencode


ORIGIN = "https://localhost:7443"
SUBJECT = "Verify your Permesi email address"
RECIPIENT = r"(?:qs-[a-f0-9]{24}|browser-[a-f0-9]{16})@example\.test"
TOKEN = r"[A-Za-z0-9_-]{43}"


class Unavailable(RuntimeError):
    """Mailpit did not answer this request; a later one may succeed."""


def signup_account(output):
    """Require one synthetic identity and its binding from the private signup pipe."""
    emails = re.findall(r"pending-account email=(" + RECIPIENT + r")$", output, re.MULTILINE)
    bindings = re.findall(r"^pending-account binding=((?:__Host-)?permesi_signup=" + TOKEN + r")$", output, re.MULTILINE)
    if len(emails) != 1 or len(bindings) != 1:
        raise RuntimeError("Signup did not return one synthetic account and its browser binding")
    return emails[0], bindings[0]


def recipients(message):
    return [entry["Address"].lower() for field in ("To", "Cc", "Bcc") for entry in (message.get(field) or [])]


def captured_link(port, recipient, origin=ORIGIN, timeout=90):
    """Wait for exactly one message, then validate its full record and fragment URL."""
    if not re.fullmatch(RECIPIENT, recipient) or origin != ORIGIN:
        raise ValueError("Unexpected signup recipient or origin")
    def read(path):
        try:
            with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=5)) as client:
                client.request("GET", "/api/v1/" + path)
                response = client.getresponse()
                body = response.read(512 * 1024 + 1)
        except (OSError, http.client.HTTPException) as error:
            raise Unavailable(f"Private Mailpit request failed ({type(error).__name__})") from None
        if response.status != 200:
            refused = response.status in (401, 403)
            raise (RuntimeError if refused else Unavailable)(f"Private Mailpit request failed (HTTP {response.status})")
        if len(body) > 512 * 1024:
            raise RuntimeError("Private Mailpit response exceeded the size limit")
        return json.loads(body)
    path = "search?" + urlencode({"query": f'to:"{recipient}"', "limit": 50})
    deadline = time.monotonic() + timeout
    problems = []
    while time.monotonic() < deadline:
        try:
            found = read(path)["messages"]
            matches = [message for message in found if recipient in recipients(message)]
            if len(matches) > 1:
                raise RuntimeError("Multiple messages matched the unique signup")
            if matches:
                identifier = matches[0]["ID"]
                if not re.fullmatch(r"[a-zA-Z0-9-]{1,128}", identifier):
                    raise RuntimeError("Invalid capture message identifier")
                message = read("message/" + identifier)
        except Unavailable as error:
            if str(error) not in problems:
                problems.append(str(error))
                print(("::warning::" if os.environ.get("GITHUB_ACTIONS") else "WARN: ") + f"{error}; retrying", flush=True)
            time.sleep(1)
            continue
        if matches:
            if (message["ID"] != identifier or recipients(message) != [recipient]
                    or message.get("Subject") != SUBJECT):
                raise RuntimeError("Captured message did not belong to the original signup")
            lines = [line for line in message.get("Text", "").splitlines() if "://" in line]
            pattern = re.escape(origin + "/verify-email#token=") + TOKEN
            if len(lines) != 1 or not re.fullmatch(pattern, lines[0]):
                raise RuntimeError("Invalid signup link in the captured message")
            return lines[0]
        time.sleep(.25)
    raise RuntimeError("; ".join(["Timed out waiting for the original signup message", *problems]))
