"""Check the exact Mailpit recipient, single capability and private signup evidence."""
from contextlib import contextmanager, redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import StringIO
import json
import runpy
from pathlib import Path
import threading
import unittest
from urllib.parse import parse_qs, urlsplit

MAIL = runpy.run_path(str(Path(__file__).with_name("captured_mail.py")))
EMAIL = "qs-" + "0" * 24 + "@example.test"
TOKEN = "f" * 43
LINK = MAIL["ORIGIN"] + "/verify-email#token=" + TOKEN


def message(address=EMAIL, link=LINK, **fields):
    return {"ID": "test-id", "Subject": MAIL["SUBJECT"], "To": [{"Address": address}],
            "Text": "Confirm this signup:\n\n" + link + "\n", **fields}


@contextmanager
def capture(summaries, full, *statuses):
    """Answer with each status in turn, then keep the last one (200 by default)."""
    statuses = list(statuses) or [200]
    paths = []
    class Api(BaseHTTPRequestHandler):
        def do_GET(self):
            paths.append(self.path)
            payload = full if self.path == "/api/v1/message/test-id" else {"messages": summaries}
            self.send_response(statuses.pop(0) if len(statuses) > 1 else statuses[0])
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode())
        def log_message(self, *args):
            pass
    with HTTPServer(("127.0.0.1", 0), Api) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .01})
        thread.start()
        try:
            yield server.server_port, paths
        finally:
            server.shutdown()
            thread.join()


class CapturedMail(unittest.TestCase):
    def test_search_is_scoped_and_substring_matches_cannot_select_another_message(self):
        with capture([message("x" + EMAIL), message()], message()) as (port, paths):
            self.assertEqual(MAIL["captured_link"](port, EMAIL), LINK)
            self.assertEqual(parse_qs(urlsplit(paths[0]).query)["query"], [f'to:"{EMAIL}"'])
            self.assertEqual(paths[1:], ["/api/v1/message/test-id"])

    def test_malformed_or_ambiguous_messages_fail_without_private_data_in_errors(self):
        for summaries, full in (
                ([message(), message()], message()),
                ([message(ID="../other")], message()),
                ([message()], message("other@example.test")),
                ([message()], message(ID="different")),
                ([message()], message(Cc=[{"Address": "other@example.test"}])),
                ([message()], message(Subject="Reset your Permesi password")),
                ([message()], message(link=LINK + "\n" + LINK)),
                ([message()], message(link=LINK.replace("localhost", "localhost.invalid"))),
                ([message()], message(link=LINK.replace("#", "?"))),
                ([message()], message(link=LINK + "&next=other")),
                ([message()], message(link=LINK.replace("/verify-email", "/reset-password")))):
            with self.subTest(), capture(summaries, full) as (port, _):
                with self.assertRaises(RuntimeError) as error:
                    MAIL["captured_link"](port, EMAIL)
                self.assertNotIn(TOKEN, str(error.exception))
                self.assertNotIn(EMAIL, str(error.exception))

    def test_foreign_recipient_and_origin_never_make_a_mailbox_request(self):
        with capture([], {}) as (port, paths):
            for email, origin in (("operator@outside.invalid", MAIL["ORIGIN"]),
                                  (EMAIL, "http://localhost:8080")):
                with self.assertRaises(ValueError):
                    MAIL["captured_link"](port, email, origin)
            self.assertFalse(paths)

    def test_registration_binding_is_required_and_errors_are_redacted(self):
        account = "PASS: real OPAQUE signup/finish 201; pending-account email=" + EMAIL
        binding = "permesi_signup=" + "a" * 43
        line = "pending-account binding=" + binding
        self.assertEqual(MAIL["signup_account"](account + "\n" + line), (EMAIL, binding))
        prefixed = "__Host-" + binding
        self.assertEqual(MAIL["signup_account"](account + "\npending-account binding=" + prefixed), (EMAIL, prefixed))
        for evidence in (account, line, account + "\n" + line + "\n" + line, account + "\n" + line[:-1]):
            with self.assertRaises(RuntimeError) as error:
                MAIL["signup_account"](evidence)
            self.assertNotIn(EMAIL, str(error.exception))
            self.assertNotIn(binding, str(error.exception))

    def test_mailpit_errors_fail_closed(self):
        with capture([], {}, 403) as (port, paths):
            with self.assertRaisesRegex(RuntimeError, r"Mailpit request failed \(HTTP 403\)"):
                MAIL["captured_link"](port, EMAIL)
            self.assertEqual(len(paths), 1)

    def test_a_passing_mailpit_error_is_reported_and_retried(self):
        for statuses in ((500, 200), (200, 404, 200)):
            with self.subTest(statuses), capture([message()], message(), *statuses) as (port, _):
                with redirect_stdout(StringIO()) as output:
                    self.assertEqual(MAIL["captured_link"](port, EMAIL), LINK)
                self.assertIn(f"(HTTP {max(statuses)}); retrying", output.getvalue())
                self.assertNotIn(EMAIL, output.getvalue())

    def test_a_lasting_mailpit_error_fails_at_the_deadline_with_its_status(self):
        with capture([], {}, 500) as (port, paths), redirect_stdout(StringIO()):
            with self.assertRaisesRegex(RuntimeError, r"Timed out .* \(HTTP 500\)"):
                MAIL["captured_link"](port, EMAIL, timeout=1.5)
            self.assertGreater(len(paths), 1)


if __name__ == "__main__":
    unittest.main()
