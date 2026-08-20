"""A small ParaBank stand-in, so the whole system runs with no network and no Docker.

Static files alone would not be enough. Three of the four error classes only exist
if the application can *react*: a session that can expire, a query that legitimately
matches nothing, and an account that does not exist. So this serves the HTML in
``fixtures/parabank/`` but branches on a session cookie and on query parameters,
which is the least dynamism that makes the error taxonomy testable offline.

Serving over HTTP rather than opening ``file://`` URLs keeps the offline path honest:
navigation, the allowlist's host and port checks and route interception all behave
the way they do against a live application.

Deliberately not simulated here: slow responses and 500s. Those are injected at the
network layer by ``replay/injection.py``, so the same fault can be aimed at the real
ParaBank without the fixture needing to know about it.
"""

from __future__ import annotations

import threading
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

PAGES = Path(__file__).resolve().parents[1] / "fixtures" / "parabank"

SESSION_COOKIE = "JSESSIONID"
VALID_SESSION = "FIXTURESESSION0001"

#: Accounts belonging to the fixture's single logged-in customer.
ACCOUNTS: dict[str, dict[str, str]] = {
    "13566": {"balance": "$2,345.67", "type": "CHECKING"},
    "13677": {"balance": "$100.00", "type": "SAVINGS"},
    "13788": {"balance": "$550.25", "type": "CHECKING"},
}

#: (account, date, description, amount)
TRANSACTIONS: list[tuple[str, str, str, str]] = [
    ("13566", "08-01-2026", "Funds Transfer Sent", "500.00"),
    ("13566", "08-04-2026", "Bill Payment to Utilities", "125.40"),
    ("13566", "08-09-2026", "Funds Transfer Received", "250.00"),
    ("13677", "08-02-2026", "Account Opened", "100.00"),
    ("13788", "08-06-2026", "Funds Transfer Received", "550.25"),
]

NEW_ACCOUNT_ID = "14455"

SESSION_EXPIRED_NOTICE = '<p class="error">Your session has expired. Please log in again.</p>'

#: Pages that require a logged-in session. Requesting one without a cookie renders
#: the login page with an expiry notice, which is what the session_timeout fault
#: injection walks into.
PROTECTED = {"overview.htm", "openaccount.htm", "findtrans.htm", "transaction.htm", "activity.htm"}


def _render(name: str, **slots: str) -> str:
    html = (PAGES / name).read_text(encoding="utf-8")
    for key, value in slots.items():
        html = html.replace(f"%%{key.upper()}%%", value)
    # Any slot the caller did not fill is emptied rather than left showing a marker.
    while "%%" in html:
        start = html.index("%%")
        end = html.find("%%", start + 2)
        if end == -1:
            break
        html = html[:start] + html[end + 2 :]
    return html


def _account_options() -> str:
    return "".join(f'<option value="{a}">{a}</option>' for a in ACCOUNTS)


def _open_account_form() -> str:
    return f"""
  <h1 class="title">Open New Account</h1>
  <form id="openAccountForm" action="openaccount.htm" method="get">
    <table class="form">
      <tr>
        <td>What type of account would you like to open?</td>
        <td><select id="type" name="type">
              <option value="CHECKING">CHECKING</option>
              <option value="SAVINGS">SAVINGS</option>
            </select></td>
      </tr>
      <tr>
        <td>A minimum of $100.00 is required. Please choose an existing account to transfer from:</td>
        <td><select id="fromAccountId" name="fromAccountId">{_account_options()}</select></td>
      </tr>
      <tr><td colspan="2"><input type="submit" class="button" value="Open New Account"></td></tr>
    </table>
  </form>"""


def _open_account_confirmation(account_type: str) -> str:
    return f"""
  <h1 class="title">Account Opened!</h1>
  <p>Congratulations, your account is now open.</p>
  <p>Your new {account_type} account number:
     <a href="activity.htm?id={NEW_ACCOUNT_ID}" id="newAccountId">{NEW_ACCOUNT_ID}</a></p>"""


def _transaction_results(account: str, amount: str) -> str:
    rows = [t for t in TRANSACTIONS if t[0] == account and (not amount or t[3] == amount)]
    if not rows:
        return f"""
  <h1 class="title">Transaction Results</h1>
  <p id="noResultsMessage" class="error">No transactions found.</p>
  <p>No transactions matched an amount of ${amount} on account {account}.</p>"""
    body = "".join(
        f'<tr><td>{d}</td><td><a href="transaction.htm?id={i}">{desc}</a></td><td>${amt}</td></tr>'
        for i, (_, d, desc, amt) in enumerate(rows)
    )
    return f"""
  <h1 class="title">Transaction Results</h1>
  <table id="transactionTable" class="table">
    <thead><tr><th>Date</th><th>Transaction</th><th>Amount</th></tr></thead>
    <tbody>{body}</tbody>
  </table>"""


def _activity(account: str) -> str:
    info = ACCOUNTS[account]
    rows = "".join(
        f"<tr><td>{d}</td><td>{desc}</td><td>${amt}</td></tr>"
        for (a, d, desc, amt) in TRANSACTIONS
        if a == account
    )
    return f"""
  <h1 class="title">Account Details</h1>
  <table class="form">
    <tr><td>Account Number:</td><td><b>{account}</b></td></tr>
    <tr><td>Account Type:</td><td>{info['type']}</td></tr>
    <tr><td>Balance:</td><td>{info['balance']}</td></tr>
    <tr><td>Available Amount:</td><td>{info['balance']}</td></tr>
  </table>
  <h2>Account Activity</h2>
  <table id="transactionTable" class="table">
    <thead><tr><th>Date</th><th>Transaction</th><th>Amount</th></tr></thead>
    <tbody>{rows or '<tr><td colspan="3">No transactions found.</td></tr>'}</tbody>
  </table>"""


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args) -> None:  # keep test output readable
        return

    def _has_session(self) -> bool:
        raw = self.headers.get("Cookie")
        if not raw:
            return False
        jar = SimpleCookie(raw)
        return SESSION_COOKIE in jar and jar[SESSION_COOKIE].value == VALID_SESSION

    def _reply(self, html: str, status: int = 200, set_session: bool = False) -> None:
        body = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        # A cached page would make a replay's second run differ from its first.
        self.send_header("Cache-Control", "no-store")
        if set_session:
            self.send_header("Set-Cookie", f"{SESSION_COOKIE}={VALID_SESSION}; Path=/")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 - http.server's naming
        parsed = urlparse(self.path)
        query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        parts = [p for p in parsed.path.split("/") if p]

        if not parts or parts[0] != "parabank":
            self._reply("<h1>Not Found</h1>", status=404)
            return

        name = parts[1] if len(parts) > 1 else "index.htm"

        # Submitting the login form is a GET to overview.htm carrying credentials.
        if "username" in query:
            self._reply(_render("overview.htm"), set_session=True)
            return

        if name in PROTECTED and not self._has_session():
            self._reply(_render("index.htm", message=SESSION_EXPIRED_NOTICE))
            return

        if name in ("", "index.htm"):
            self._reply(_render("index.htm"))
        elif name == "overview.htm":
            self._reply(_render("overview.htm"))
        elif name == "openaccount.htm":
            content = (
                _open_account_confirmation(query["type"]) if "type" in query else _open_account_form()
            )
            self._reply(_render("openaccount.htm", content=content))
        elif name == "findtrans.htm":
            self._reply(_render("findtrans.htm"))
        elif name == "transaction.htm":
            account = (query.get("accountId") or "").strip()
            if account and account not in ACCOUNTS:
                self._reply(_render("error.htm", message=f"The account number {account} does not exist."))
            else:
                self._reply(
                    _render(
                        "transaction.htm",
                        content=_transaction_results(account or "13566", (query.get("amount") or "").strip()),
                    )
                )
        elif name == "activity.htm":
            account = (query.get("id") or "").strip()
            if account not in ACCOUNTS:
                self._reply(_render("error.htm", message=f"The account number {account} does not exist."))
            else:
                self._reply(_render("transaction.htm", content=_activity(account)))
        elif name == "logout.htm":
            self._reply(_render("index.htm", message="<p>You have been logged out.</p>"))
        else:
            self._reply(_render("error.htm", message=f"No page named {name}."))


class FixtureServer:
    """The fixture site on an ephemeral localhost port."""

    def __init__(self, host: str = "127.0.0.1", port: int = 0) -> None:
        if not PAGES.exists():
            raise FileNotFoundError(f"fixture pages not found: {PAGES}")
        self._httpd = ThreadingHTTPServer((host, port), _Handler)
        self._thread: threading.Thread | None = None
        self.host, self.port = self._httpd.server_address[0], self._httpd.server_address[1]

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}/parabank"

    def url(self, page: str) -> str:
        return f"{self.base_url}/{page.lstrip('/')}"

    def start(self) -> "FixtureServer":
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def __enter__(self) -> "FixtureServer":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()


if __name__ == "__main__":  # pragma: no cover - manual inspection
    with FixtureServer(port=8081) as server:
        print(f"fixture ParaBank on {server.url('index.htm')}  (ctrl-c to stop)")
        try:
            threading.Event().wait()
        except KeyboardInterrupt:
            pass
