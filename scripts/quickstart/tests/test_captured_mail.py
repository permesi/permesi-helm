"""Check the exact Mailpit recipient, single capability and private signup evidence."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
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
def capture(summaries, full, status=200):
    paths = []
    class Api(BaseHTTPRequestHandler):
        def do_GET(self):
            paths.append(self.path)
            payload = full if self.path == "/api/v1/message/test-id" else {"messages": summaries}
            self.send_response(status)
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
        for evidence in (account, line, account + "\n" + line + "\n" + line, account + "\n" + line[:-1]):
            with self.assertRaises(RuntimeError) as error:
                MAIL["signup_account"](evidence)
            self.assertNotIn(EMAIL, str(error.exception))
            self.assertNotIn(binding, str(error.exception))

    def test_mailpit_errors_fail_closed(self):
        with capture([], {}, 403) as (port, paths):
            with self.assertRaisesRegex(RuntimeError, "Mailpit request failed"):
                MAIL["captured_link"](port, EMAIL)
            self.assertEqual(len(paths), 1)


if __name__ == "__main__":
    unittest.main()
