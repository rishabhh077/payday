"""PayDay's checks. Run: python tests.py (SQLite). With TEST_DATABASE_URL set, the same checks run against that Postgres."""
import os
import re
import tempfile
from datetime import date, timedelta

os.environ.pop("PAYDAY_SEND_TO_CLIENTS", None)  # tests start in test mode
# Never the real database, even if DATABASE_URL is exported in this terminal: the tests add accounts and cancel
# reminders. Postgres runs only from TEST_DATABASE_URL, which CI points at a throwaway database.
os.environ.pop("DATABASE_URL", None)
if os.environ.get("TEST_DATABASE_URL"):
    os.environ["DATABASE_URL"] = os.environ["TEST_DATABASE_URL"]
    os.environ.setdefault("SECRET_KEY", "tests-only-not-a-secret")
os.environ["PAYDAY_DB"] = os.path.join(tempfile.mkdtemp(), "test.db")
import app as payday  # noqa: E402

def sqlite_only(fn):
    """For checks about the SQLite file itself; reported as skipped, never as passed, on a Postgres run."""
    fn.skip = payday.POSTGRES
    return fn


GOOD = dict(client_name="Kavya Rao", client_email="kavya@example.com", amount="48000.50",
            currency="INR", description="Brand identity", due_date="2026-11-20")


def client(email="owner@example.com"):
    """A test client signed in as `email`, creating the account on first use."""
    c = payday.app.test_client()
    with c.session_transaction() as s:
        s["csrf"] = "t"
    if not rows("SELECT 1 FROM users WHERE email=?", email):
        # Created directly: signing in has its own tests.
        db = payday.connect()
        db.execute("INSERT INTO users (email, password_hash, created_at) VALUES (?, ?, ?)",
                   (email, payday.secrets.token_hex(32), payday.now()))
        db.commit()
        db.close()
    uid, token = rows("SELECT id, password_hash FROM users WHERE email=?", email)[0]
    with c.session_transaction() as s:
        s["uid"], s["pw"], s["csrf"] = uid, payday.session_fingerprint(token), "t"
    return c


def post(c, url, **data):
    return c.post(url, data={**data, "_csrf": "t"})


def rows(sql, *args):
    db = payday.connect()
    out = db.execute(sql, args).fetchall()
    db.close()
    return out


def test_validation():
    for field, bad in [("amount", "0"), ("amount", "-5"), ("amount", "abc"), ("amount", "NaN"), ("amount", "Infinity"), ("amount", "1e20"), ("amount", "1e999999"),
                       ("client_email", "not-an-email"), ("due_date", "2026-02-30"), ("client_name", "")]:
        _, errors = payday.parse_invoice({**GOOD, field: bad})
        assert field in errors, (field, bad)
    v, errors = payday.parse_invoice(GOOD)
    assert not errors and v["amount"] == 4800050  # stored in minor units


def test_create_edit_pay():
    c = client()
    assert post(c, "/invoices/new", **{**GOOD, "amount": "0"}).status_code == 400
    assert post(c, "/invoices/new", **GOOD).status_code == 302
    inv = rows("SELECT * FROM invoices")[0]
    assert inv["amount"] == 4800050 and inv["status"] == "open"
    post(c, f"/invoices/{inv['id']}/edit", **{**GOOD, "client_name": "K. Rao"})
    assert rows("SELECT client_name FROM invoices")[0][0] == "K. Rao"
    post(c, f"/invoices/{inv['id']}/paid", paid_on="2026-11-15")
    paid = rows("SELECT * FROM invoices")[0]
    assert paid["status"] == "paid" and paid["paid_on"] == "2026-11-15"
    assert post(c, f"/invoices/{inv['id']}/edit", **GOOD).status_code == 400  # F2


def test_list_splits_overdue_and_sorts():
    c = client()
    today = date.today()
    for name, offset in [("Later", 9), ("Late", -4), ("Soon", 2), ("Later still", 30)]:
        post(c, "/invoices/new", **{**GOOD, "client_name": name, "due_date": (today + timedelta(days=offset)).isoformat()})
    page = c.get("/invoices").get_data(as_text=True)
    order = [page.index(n) for n in ("Late<", "Soon<", "Later<", "Later still<")]
    assert order == sorted(order), order
    assert "K. Rao" not in page  # paid invoices leave the unpaid list
    assert "K. Rao" in c.get("/invoices?tab=paid").get_data(as_text=True)


def test_delete_or_archive():
    c = client()
    a, b = [r["id"] for r in rows("SELECT id FROM invoices WHERE status='open' ORDER BY id LIMIT 2")]
    post(c, f"/invoices/{a}/delete")
    assert not rows("SELECT 1 FROM invoices WHERE id=?", a)
    db = payday.connect()
    db.execute("INSERT INTO reminders (invoice_id, type, scheduled_for, status, created_at) VALUES (?, 'before_due', 'x', 'sent', 'x')", (b,))
    db.commit()
    db.close()
    post(c, f"/invoices/{b}/delete")  # F4: has a sent reminder, so it is archived
    assert rows("SELECT status FROM invoices WHERE id=?", b)[0][0] == "archived"


def test_csrf():
    assert client().post("/invoices/new", data=GOOD).status_code == 400


def anon():
    c = payday.app.test_client()
    with c.session_transaction() as s:
        s["csrf"] = "t"
    return c


def test_login_required():
    c = anon()
    for url in ("/", "/dashboard", "/settings", "/invoices", "/invoices/new", "/invoices/1", "/invoices/1/edit"):
        r = c.get(url)
        assert r.status_code == 302 and "/login" in r.headers["Location"], url
    for url in ("/invoices/new", "/settings", "/invoices/1/paid", "/invoices/1/archive", "/invoices/1/delete", "/invoices/1/remind", "/invoices/1/reopen"):
        assert "/login" in post(c, url, **GOOD).headers["Location"], url
    assert c.get("/login").status_code == 200 and c.get("/signup").headers["Location"].endswith("/login")


def test_logout():
    c = client("a@example.com")
    assert post(c, "/logout").status_code == 302
    assert c.get("/invoices").status_code == 302
    assert c.get("/logout").status_code == 405  # sign-out is POST only


def test_users_see_only_their_own_invoices():
    ann, ben = client("ann@example.com"), client("ben@example.com")
    post(ann, "/invoices/new", **{**GOOD, "client_name": "Ann Secret Client"})
    mine = rows("SELECT id FROM invoices WHERE client_name='Ann Secret Client'")[0][0]
    assert "Ann Secret Client" in ann.get("/invoices").get_data(as_text=True)
    assert "Ann Secret Client" not in ben.get("/invoices").get_data(as_text=True)
    for tab in ("paid", "archived"):
        assert "Ann Secret Client" not in ben.get(f"/invoices?tab={tab}").get_data(as_text=True)
    # Every way to reach, change, or remove someone else's invoice is a 404 and changes nothing.
    assert ben.get(f"/invoices/{mine}").status_code == 404
    assert ben.get(f"/invoices/{mine}/edit").status_code == 404
    for action in ("edit", "paid", "archive", "delete", "remind", "reopen"):
        assert post(ben, f"/invoices/{mine}/{action}", **{**GOOD, "client_name": "Hacked"}).status_code == 404, action
    row = rows("SELECT * FROM invoices WHERE id=?", mine)[0]
    assert row["client_name"] == "Ann Secret Client" and row["status"] == "open"
    assert row["user_id"] == rows("SELECT id FROM users WHERE email='ann@example.com'")[0][0]
    # A new invoice belongs to whoever creates it, whatever the form says.
    post(ben, "/invoices/new", **{**GOOD, "client_name": "Ben Client", "user_id": "1"})
    owner = rows("SELECT u.email FROM invoices i JOIN users u ON u.id=i.user_id WHERE client_name='Ben Client'")[0][0]
    assert owner == "ben@example.com"


# --- Phase 3: reminders ---

def _post_invoice(c, due):
    post(c, "/invoices/new", **{**GOOD, "client_name": "Rem", "due_date": due})
    return rows("SELECT MAX(id) FROM invoices")[0][0]


def _reminders(inv_id):
    return {r["type"]: r for r in rows("SELECT * FROM reminders WHERE invoice_id=?", inv_id)}


def test_reminders_created_at_10am_local():
    c = client("rem1@example.com")
    inv = _post_invoice(c, "2099-06-10")
    r = _reminders(inv)
    # Default zone Asia/Kolkata (UTC+5:30): 10:00 local = 04:30 UTC.
    assert r["before_due"]["scheduled_for"] == "2099-06-07T04:30:00+00:00"
    assert r["after_due"]["scheduled_for"] == "2099-06-11T04:30:00+00:00"
    assert all(x["status"] == "pending" and x["sent_at"] is None for x in r.values())
    assert "Scheduled for" in c.get(f"/invoices/{inv}").get_data(as_text=True)


def test_past_before_due_is_skipped():
    c = client("rem2@example.com")
    inv = _post_invoice(c, "2020-01-10")
    r = _reminders(inv)
    assert "before_due" not in r and "after_due" in r


def test_edit_moves_reminders_without_duplicates():
    c = client("rem3@example.com")
    inv = _post_invoice(c, "2099-06-10")
    post(c, f"/invoices/{inv}/edit", **{**GOOD, "client_name": "Rem", "due_date": "2099-07-01"})
    assert len(rows("SELECT * FROM reminders WHERE invoice_id=?", inv)) == 2
    assert _reminders(inv)["after_due"]["scheduled_for"] == "2099-07-02T04:30:00+00:00"


def test_paid_and_archived_cancel_reminders():
    c = client("rem4@example.com")
    a, b = _post_invoice(c, "2099-08-10"), _post_invoice(c, "2099-08-11")
    post(c, f"/invoices/{a}/paid")
    post(c, f"/invoices/{b}/archive")
    for inv in (a, b):
        assert {x["status"] for x in _reminders(inv).values()} == {"cancelled"}


def test_delete_removes_reminders():
    c = client("rem5@example.com")
    inv = _post_invoice(c, "2099-09-10")
    post(c, f"/invoices/{inv}/delete")
    assert rows("SELECT * FROM reminders WHERE invoice_id=?", inv) == []


# --- Phase 4: sending ---

def _make_due(inv, kind="before_due"):
    """Pretend the reminder's time has arrived. Other tests' leftovers are cancelled so they cannot send."""
    db = payday.connect()
    db.execute("UPDATE reminders SET status='cancelled' WHERE status='pending' AND invoice_id != ?", (inv,))
    db.execute("UPDATE reminders SET scheduled_for='2000-01-01T00:00:00+00:00' WHERE invoice_id=? AND type=?", (inv, kind))
    db.commit()
    db.close()


class _Outbox:
    def __init__(self, fail=False):
        self.msgs, self.fail = [], fail

    def __call__(self, msg):
        if self.fail:
            raise payday.SendError("boom")
        self.msgs.append(msg)


def _with_outbox(outbox):
    saved = payday.smtp_send
    payday.smtp_send = outbox
    return saved


def test_due_reminder_goes_to_owner_only_and_only_once():
    c = client("send1@example.com")
    inv = _post_invoice(c, "2099-06-10")
    box = _Outbox()
    saved = _with_outbox(box)
    try:
        _make_due(inv, "none")  # clears other tests' leftovers; nothing of ours is due yet
        assert payday.send_due_reminders() == (0, 0)
        _make_due(inv)
        assert payday.send_due_reminders() == (1, 0)
        assert payday.send_due_reminders() == (0, 0)  # never twice
    finally:
        payday.smtp_send = saved
    assert len(box.msgs) == 1
    m = box.msgs[0]
    assert m["To"] == "send1@example.com" and "kavya@example.com" in m.get_content()
    r = _reminders(inv)
    assert r["before_due"]["status"] == "sent" and r["before_due"]["sent_at"]
    assert r["after_due"]["status"] == "pending"


def test_paid_invoice_is_not_sent():
    c = client("send2@example.com")
    inv = _post_invoice(c, "2099-06-10")
    _make_due(inv)
    post(c, f"/invoices/{inv}/paid")
    box = _Outbox()
    saved = _with_outbox(box)
    try:
        assert payday.send_due_reminders() == (0, 0)
    finally:
        payday.smtp_send = saved
    assert box.msgs == []


def test_marked_paid_between_claim_and_send_sends_nothing():
    """The window the review found: the claim has happened, the mail has not gone out yet."""
    c = client("race1@example.com")
    inv = _post_invoice(c, "2099-06-10")
    _make_due(inv)
    box, real_build, real_send = _Outbox(), payday.build_message, payday.smtp_send

    def paid_mid_send(*args, **kwargs):
        assert post(c, f"/invoices/{inv}/paid").status_code == 302  # lands between the claim and the SMTP call
        return real_build(*args, **kwargs)

    payday.build_message, payday.smtp_send = paid_mid_send, box
    try:
        assert payday.send_due_reminders() == (0, 0)
    finally:
        payday.build_message, payday.smtp_send = real_build, real_send
    assert box.msgs == []  # nothing went out
    r = _reminders(inv)["before_due"]
    assert r["status"] == "cancelled" and "no longer open" in r["last_error"]
    assert _attempts(inv) == []  # no attempt was made, so the send history stays empty


# --- Phase 5: safety ---

T0 = "2001-01-01T00:00:00+00:00"


def _at(hours):
    from datetime import datetime, timedelta
    return (datetime.fromisoformat(T0) + timedelta(hours=hours)).isoformat(timespec="seconds")


def _run(box, at):
    saved = _with_outbox(box)
    try:
        return payday.send_due_reminders(at=at)
    finally:
        payday.smtp_send = saved


def test_failed_send_retries_hourly_then_fails_and_shows_on_dashboard():
    c = client("safe1@example.com")
    inv = _post_invoice(c, "2099-06-10")
    _make_due(inv)
    bad = _Outbox(fail=True)
    assert _run(bad, T0) == (0, 1)
    r = _reminders(inv)["before_due"]
    assert r["status"] == "pending" and r["attempts"] == 1 and r["scheduled_for"] == _at(1) and r["last_error"] == "boom"
    assert "Attempt 1 failed, trying again" in c.get(f"/invoices/{inv}").get_data(as_text=True)
    assert "did not send" not in c.get("/dashboard").get_data(as_text=True)  # still retrying, not failed
    assert _run(bad, _at(0.5)) == (0, 0)  # too early: an hour has not passed
    assert _run(bad, _at(1)) == (0, 1) and _reminders(inv)["before_due"]["attempts"] == 2
    assert _run(bad, _at(2)) == (0, 1)  # third and last try
    r = _reminders(inv)["before_due"]
    assert r["status"] == "failed" and r["attempts"] == 3 and r["sent_at"] is None
    assert _run(bad, _at(9)) == (0, 0)  # never a fourth try
    page = c.get("/dashboard").get_data(as_text=True)
    assert "did not send" in page and "Could not send after 3 attempts" in page and "boom" in page
    assert "after 3 attempts" in c.get(f"/invoices/{inv}").get_data(as_text=True)
    assert "Could not send after 3 attempts" not in client("safe2@example.com").get("/dashboard").get_data(as_text=True)  # other users never see it


def test_retry_that_works_sends_once():
    c = client("safe3@example.com")
    inv = _post_invoice(c, "2099-06-10")
    _make_due(inv)
    assert _run(_Outbox(fail=True), T0) == (0, 1)
    good = _Outbox()
    assert _run(good, _at(1)) == (1, 0)
    assert _run(good, _at(2)) == (0, 0)  # run twice, no duplicate
    assert len(good.msgs) == 1
    r = _reminders(inv)["before_due"]
    assert r["status"] == "sent" and r["attempts"] == 2 and r["last_error"] is None


def test_paid_invoice_stops_retries():
    c = client("safe4@example.com")
    inv = _post_invoice(c, "2099-06-10")
    _make_due(inv)
    assert _run(_Outbox(fail=True), T0) == (0, 1)
    post(c, f"/invoices/{inv}/paid")
    assert _run(_Outbox(), _at(1)) == (0, 0)
    assert _reminders(inv)["before_due"]["status"] == "cancelled"


def test_dashboard_totals_and_overdue():
    c = client("safe5@example.com")
    assert "Nothing is waiting" in c.get("/dashboard").get_data(as_text=True)
    post(c, "/invoices/new", **{**GOOD, "client_name": "Late Co", "due_date": "2020-01-10", "amount": "100"})
    post(c, "/invoices/new", **{**GOOD, "client_name": "Fine Co", "due_date": "2099-01-10", "amount": "50"})
    page = c.get("/dashboard").get_data(as_text=True)
    assert "INR 150.00</span> across 2" in page and "INR 100.00</span> is late" in page and "Late Co" in page and "Fine Co" not in page
    assert c.get("/").status_code == 302 and c.get("/").headers["Location"].endswith("/dashboard")
    assert anon().get("/dashboard").status_code == 302


def test_sent_invoice_is_archived_not_deleted():
    c = client("send4@example.com")
    inv = _post_invoice(c, "2099-06-10")
    _make_due(inv)
    saved = _with_outbox(_Outbox())
    try:
        payday.send_due_reminders()
    finally:
        payday.smtp_send = saved
    post(c, f"/invoices/{inv}/delete")
    assert rows("SELECT status FROM invoices WHERE id=?", inv)[0][0] == "archived"


def test_smtp_not_configured_fails_cleanly():
    for k in ("SMTP_HOST",):
        os.environ.pop(k, None)
    try:
        payday.smtp_send(payday.EmailMessage())
        assert False
    except payday.SendError as e:
        assert "SMTP_HOST" in str(e)


def test_real_smtp_conversation():
    """Talk to a tiny local SMTP server to check the real smtplib path."""
    import socketserver
    import threading
    got = []

    class H(socketserver.StreamRequestHandler):
        def handle(self):
            w = lambda t: self.wfile.write((t + "\r\n").encode())
            w("220 test")
            while True:
                line = self.rfile.readline().decode().strip()
                if not line:
                    return
                cmd = line.upper()
                if cmd.startswith("EHLO") or cmd.startswith("HELO"):
                    w("250 ok")
                elif cmd == "DATA":
                    w("354 go")
                    body = []
                    while (l := self.rfile.readline().decode().rstrip("\r\n")) != ".":
                        body.append(l)
                    got.append("\n".join(body))
                    w("250 queued")
                elif cmd == "QUIT":
                    w("221 bye")
                    return
                else:
                    w("250 ok")

    srv = socketserver.TCPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    os.environ.update(SMTP_HOST="127.0.0.1", SMTP_PORT=str(srv.server_address[1]),
                      SMTP_SECURITY="none", SMTP_FROM="payday@example.com")
    try:
        user = {"email": "me@example.com", "name": "Me"}
        inv = {"client_name": "Kavya", "client_email": "k@example.com", "amount": 1000, "currency": "INR",
               "description": "", "due_date": "2099-01-01"}
        payday.smtp_send(payday.build_message(user, inv, "after_due"))
    finally:
        srv.shutdown()
        for k in ("SMTP_HOST", "SMTP_PORT", "SMTP_SECURITY", "SMTP_FROM"):
            os.environ.pop(k, None)
    assert got and "To: me@example.com" in got[0] and "From: payday@example.com" in got[0]


# --- Phase 6: settings, editable text, manual send ---

SETTINGS = dict(name="Prithvi", time_zone="Asia/Kolkata", before_due="", after_due="")


def _sent_text(c, inv, kind="before_due"):
    """Make a reminder due, send it through a fake outbox, and return the message that went out."""
    _make_due(inv, kind)
    box = _Outbox()
    _run(box, T0)
    assert len(box.msgs) == 1
    return box.msgs[0]


def test_settings_validation():
    c = client("set1@example.com")
    assert c.get("/settings").status_code == 200
    for field, bad in [("time_zone", "Mars/Olympus"), ("name", "x" * 101), ("before_due", "Hi {nope}"), ("after_due", "x" * 2001)]:
        r = post(c, "/settings", **{**SETTINGS, field: bad})
        assert r.status_code == 400 and 'aria-invalid="true"' in r.get_data(as_text=True), field
    assert rows("SELECT time_zone FROM users WHERE email='set1@example.com'")[0][0] == "Asia/Kolkata"  # nothing saved


def test_custom_text_name_and_default_reset():
    c = client("set2@example.com")
    assert post(c, "/settings", **{**SETTINGS, "before_due": "Dear {client_name}: {currency} {amount} is due {due_date}."}).status_code == 302
    inv = _post_invoice(c, "2099-06-10")
    msg = _sent_text(c, inv)
    body = msg.get_content()
    assert "Dear Rem: INR 48,000.50 is due 10 Jun 2099." in body and "Thanks,\nPrithvi" in body
    assert "friendly reminder" not in body  # custom text replaced the default
    # Clearing the box goes back to the default, and the stored row is removed.
    post(c, "/settings", **SETTINGS)
    assert rows("SELECT * FROM templates WHERE user_id=(SELECT id FROM users WHERE email='set2@example.com')") == []
    assert "Dear {client_name}" not in c.get("/settings").get_data(as_text=True)
    inv2 = _post_invoice(c, "2099-06-11")
    assert "friendly reminder" in _sent_text(c, inv2).get_content()


def test_client_name_cannot_inject_variables():
    assert payday.fill("Hi {client_name}, {amount}", "{amount}", "1", "INR", "d") == "Hi {amount}, 1"


def test_templates_are_per_user():
    ann, ben = client("set3@example.com"), client("set4@example.com")
    post(ann, "/settings", **{**SETTINGS, "before_due": "Ann's private wording"})
    assert "Ann's private wording" not in ben.get("/settings").get_data(as_text=True)
    assert "friendly reminder" in _sent_text(ben, _post_invoice(ben, "2099-06-12")).get_content()


def test_time_zone_change_moves_pending_reminders():
    c = client("set5@example.com")
    inv = _post_invoice(c, "2099-06-10")
    assert _reminders(inv)["before_due"]["scheduled_for"] == "2099-06-07T04:30:00+00:00"
    assert post(c, "/settings", **{**SETTINGS, "time_zone": "America/New_York"}).status_code == 302
    # 10:00 in New York in June is 14:00 UTC.
    assert _reminders(inv)["before_due"]["scheduled_for"] == "2099-06-07T14:00:00+00:00"
    assert _reminders(inv)["after_due"]["scheduled_for"] == "2099-06-11T14:00:00+00:00"


# --- Account data: export what is yours, delete what is yours ---

def test_export_my_data_contains_only_that_users_rows():
    import base64 as b64, json
    a = client("exp-a@example.com")
    post(a, "/settings", **{**SETTINGS, "name": "Ada", "before_due": "Ada's text {client_name}"})
    inv_a = _post_invoice(a, "2099-06-10")
    upload(a, f"/invoices/{inv_a}/edit", PDF, "ada.pdf", client_name="Ada Rao", due_date="2099-06-10")
    _make_due(inv_a)
    saved = _with_outbox(_Outbox())
    try:
        payday.send_due_reminders()  # creates a reminder and an attempt row
    finally:
        payday.smtp_send = saved
    b = client("exp-b@example.com")
    inv_b = _post_invoice(b, "2099-06-11")
    post(b, "/settings", **{**SETTINGS, "name": "Bea"})
    r = a.get("/settings/export")
    assert r.status_code == 200 and r.headers["Content-Type"].startswith("application/json")
    assert "payday-my-data" in r.headers["Content-Disposition"] and ".json" in r.headers["Content-Disposition"]
    data = json.loads(r.get_data(as_text=True))
    assert data["profile"]["email"] == "exp-a@example.com" and data["profile"]["name"] == "Ada"
    assert "password_hash" not in data["profile"]  # never in the export
    assert len(data["invoices"]) == 1 and data["invoices"][0]["id"] == inv_a
    assert len(data["reminders"]) == 2  # before_due and after_due
    assert len(data["reminder_attempts"]) >= 1
    assert data["templates"][0]["type"] == "before_due" and "Ada's text" in data["templates"][0]["body"]
    assert str(inv_a) in data["invoice_files"] and b64.b64decode(data["invoice_files"][str(inv_a)]["data"]) == PDF
    assert str(inv_b) not in data["invoice_files"]
    assert all(i["id"] != inv_b for i in data["invoices"])
    assert "exp-b@example.com" not in json.dumps(data)  # no other account anywhere


def test_export_and_delete_need_sign_in():
    v = anon()
    assert v.get("/settings/export").status_code == 302
    assert v.get("/settings/delete").status_code == 302
    assert post(v, "/settings/delete", confirm="DELETE").status_code == 302


def test_delete_my_account_removes_every_row_and_file_for_that_user_only():
    a = client("del-a@example.com")
    post(a, "/settings", **{**SETTINGS, "name": "Delia"})
    inv_a = _post_invoice(a, "2099-06-10")
    upload(a, f"/invoices/{inv_a}/edit", PDF, "del.pdf")
    _make_due(inv_a)
    saved = _with_outbox(_Outbox())
    try:
        payday.send_due_reminders()
    finally:
        payday.smtp_send = saved
    uid_a = rows("SELECT id FROM users WHERE email='del-a@example.com'")[0][0]
    b = client("del-b@example.com")
    inv_b = _post_invoice(b, "2099-06-11")
    post(b, "/settings", **{**SETTINGS, "name": "Ben"})
    # the wrong confirm word refuses and changes nothing
    r = post(a, "/settings/delete", confirm="nope")
    assert r.status_code == 400 and "Type DELETE" in r.get_data(as_text=True)
    assert rows("SELECT 1 FROM users WHERE id=?", uid_a)  # still there
    # the right word deletes everything for a and leaves b untouched
    r = post(a, "/settings/delete", confirm="DELETE")
    assert r.status_code == 302 and r.headers["Location"].endswith("/login")
    assert a.get("/dashboard").status_code == 302  # session cleared: signed out
    assert not rows("SELECT 1 FROM users WHERE id=?", uid_a)
    assert not rows("SELECT 1 FROM invoices WHERE user_id=?", uid_a)
    assert not rows("SELECT 1 FROM reminders WHERE invoice_id=?", inv_a)
    assert not rows("SELECT 1 FROM reminder_attempts WHERE reminder_id IN (SELECT id FROM reminders WHERE invoice_id=?)", inv_a)
    assert not rows("SELECT 1 FROM templates WHERE user_id=?", uid_a)
    assert not rows("SELECT 1 FROM invoice_files WHERE invoice_id=?", inv_a)
    assert rows("SELECT 1 FROM users WHERE email='del-b@example.com'")  # b still exists
    assert rows("SELECT 1 FROM invoices WHERE id=?", inv_b)  # ...and b's invoice


def test_delete_accepts_the_email_instead_of_the_delete_word():
    a = client("del-c@example.com")
    inv = _post_invoice(a, "2099-06-10")
    r = post(a, "/settings/delete", confirm="del-c@example.com")
    assert r.status_code == 302 and r.headers["Location"].endswith("/login")
    assert not rows("SELECT 1 FROM invoices WHERE id=?", inv)


def test_failed_reminder_stays_failed_after_an_edit_or_a_time_zone_change():
    c = client("race2@example.com")
    inv = _post_invoice(c, "2099-06-10")
    _make_due(inv)
    assert _run(_Outbox(fail=True), T0) == (0, 1)
    assert _run(_Outbox(fail=True), _at(1)) == (0, 1)
    assert _run(_Outbox(fail=True), _at(2)) == (0, 1)  # three strikes: failed for good
    assert _reminders(inv)["before_due"]["status"] == "failed"
    # Moving the due date used to put it back in the queue with attempts=0.
    assert post(c, f"/invoices/{inv}/edit", **{**GOOD, "client_name": "Rem", "due_date": "2099-06-20"}).status_code == 302
    r = _reminders(inv)["before_due"]
    assert r["status"] == "failed" and r["attempts"] == 3
    # So did a time-zone change, which moves every reminder without the user editing anything.
    assert post(c, "/settings", **{**SETTINGS, "time_zone": "America/New_York"}).status_code == 302
    r = _reminders(inv)["before_due"]
    assert r["status"] == "failed" and r["attempts"] == 3
    assert _run(_Outbox(), _at(9)) == (0, 0)  # the scheduler never picks it up again either
    assert _reminders(inv)["before_due"]["status"] == "failed"
    # The user's own retry still works: "Send reminder now" sends a fresh manual reminder.
    saved = _with_outbox(_Outbox())
    try:
        assert post(c, f"/invoices/{inv}/remind").status_code == 302
    finally:
        payday.smtp_send = saved
    manual = rows("SELECT * FROM reminders WHERE invoice_id=? AND type='manual'", inv)
    assert len(manual) == 1 and manual[0]["status"] == "sent"
    assert _reminders(inv)["before_due"]["status"] == "failed"  # the old row keeps its history


def test_manual_send_is_logged_and_leaves_scheduled_reminders_alone():
    c = client("man1@example.com")
    inv = _post_invoice(c, "2099-06-10")
    box = _Outbox()
    saved = _with_outbox(box)
    try:
        assert post(c, f"/invoices/{inv}/remind").status_code == 302
        page = c.get(post(c, f"/invoices/{inv}/remind").headers["Location"]).get_data(as_text=True)  # a double-click
    finally:
        payday.smtp_send = saved
    assert "sent or tried in the last hour" in page
    assert len(box.msgs) == 1 and "friendly reminder" in box.msgs[0].get_content()  # due in the future: the "before" text
    manual = rows("SELECT * FROM reminders WHERE invoice_id=? AND type='manual'", inv)
    assert len(manual) == 1 and manual[0]["status"] == "sent" and manual[0]["sent_at"]
    r = _reminders(inv)
    assert r["before_due"]["status"] == "pending" and r["after_due"]["status"] == "pending"
    assert "Manual" in c.get(f"/invoices/{inv}").get_data(as_text=True)


def test_manual_send_uses_after_text_when_overdue_and_reports_failure():
    c = client("man2@example.com")
    inv = _post_invoice(c, "2020-01-10")
    saved = _with_outbox(_Outbox())
    try:
        post(c, f"/invoices/{inv}/remind")
    finally:
        payday.smtp_send = saved
    sent = rows("SELECT * FROM reminders WHERE invoice_id=? AND type='manual'", inv)[0]
    assert sent["status"] == "sent"
    db = payday.connect()  # an hour later, so the next manual send is allowed
    db.execute("UPDATE reminders SET created_at='2000-01-01T00:00:00+00:00', sent_at='2000-01-01T00:00:00+00:00' WHERE id=?", (sent["id"],))
    db.commit()
    db.close()
    saved = _with_outbox(_Outbox(fail=True))
    try:
        page = c.get(post(c, f"/invoices/{inv}/remind").headers["Location"]).get_data(as_text=True)
    finally:
        payday.smtp_send = saved
    assert "did not send: boom" in page
    failed = rows("SELECT * FROM reminders WHERE invoice_id=? AND type='manual' ORDER BY id DESC", inv)[0]
    assert failed["status"] == "pending" and failed["attempts"] == 1  # retried like any other


def test_manual_send_rules():
    c = client("man3@example.com")
    inv = _post_invoice(c, "2099-06-10")
    post(c, f"/invoices/{inv}/paid")
    assert post(c, f"/invoices/{inv}/remind").status_code == 400  # paid invoices get no reminders
    other = client("man4@example.com")
    inv2 = _post_invoice(other, "2099-06-10")
    assert post(c, f"/invoices/{inv2}/remind").status_code == 404  # someone else's invoice
    assert rows("SELECT * FROM reminders WHERE invoice_id=? AND type='manual'", inv2) == []


# --- Polish 1: scheduler, late-reminder guard, reopen ---

def test_scheduler_runs_every_round_and_survives_a_failed_run():
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("database is locked")

    saved = payday.send_due_reminders
    payday.send_due_reminders = flaky
    try:
        payday.scheduler_loop(0, rounds=3)
    finally:
        payday.send_due_reminders = saved
    assert len(calls) == 3  # the first run failed and the loop carried on


def test_scheduler_sends_each_reminder_once():
    c = client("pol1@example.com")
    inv = _post_invoice(c, "2099-06-10")
    _make_due(inv)
    box = _Outbox()
    saved, real = _with_outbox(box), payday.send_due_reminders
    payday.send_due_reminders = lambda: real(at=T0)
    try:
        payday.scheduler_loop(0, rounds=3)
    finally:
        payday.send_due_reminders, payday.smtp_send = real, saved
    assert len(box.msgs) == 1


def test_timer_url_needs_the_secret_and_sends_due_reminders():
    inv = _post_invoice(client("timer@example.com"), "2099-06-10")
    _make_due(inv, "none")  # clears other tests' leftovers
    _make_due(inv)
    box = _Outbox()
    saved = _with_outbox(box)
    c, url = payday.app.test_client(), "/tasks/send-reminders"
    try:
        os.environ.pop("CRON_SECRET", None)
        assert c.get(url, headers={"Authorization": "Bearer "}).status_code == 404  # off until a secret is set
        os.environ["CRON_SECRET"] = "s3cret"
        assert c.get(url).status_code == 401
        assert c.get(url, headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert not box.msgs
        r = c.get(url, headers={"Authorization": "Bearer s3cret"})
        assert r.status_code == 200 and r.get_json() == {"sent": 1, "failed": 0}
    finally:
        os.environ.pop("CRON_SECRET", None)
        payday.smtp_send = saved
    assert len(box.msgs) == 1


def test_before_due_is_not_sent_once_the_due_date_has_passed():
    c = client("pol2@example.com")
    inv = _post_invoice(c, "2099-06-10")
    _make_due(inv)  # the job "was down": the before-due time passed long ago
    box = _Outbox()
    # 11 Jun 05:30 in Kolkata: the due date (10 Jun) is over. The after-due reminder (11 Jun 10:00) is not yet due.
    assert _run(box, "2099-06-11T00:00:00+00:00") == (0, 0)
    r = _reminders(inv)
    assert box.msgs == [] and r["before_due"]["status"] == "cancelled" and "due date" in r["before_due"]["last_error"]
    assert r["after_due"]["status"] == "pending"
    assert "Note: Not sent" in c.get(f"/invoices/{inv}").get_data(as_text=True)


def test_before_due_still_sends_on_the_due_date():
    c = client("pol3@example.com")
    inv = _post_invoice(c, "2099-06-10")
    _make_due(inv)
    assert _run(_Outbox(), "2099-06-10T12:00:00+00:00") == (1, 0)  # 17:30 on the due date in Kolkata
    assert _reminders(inv)["before_due"]["status"] == "sent"


def test_reopen_paid_invoice_restores_reminders():
    c = client("pol4@example.com")
    inv = _post_invoice(c, "2099-06-10")
    post(c, f"/invoices/{inv}/paid")
    assert _reminders(inv)["before_due"]["status"] == "cancelled"
    assert "Reopen invoice" in c.get(f"/invoices/{inv}").get_data(as_text=True)
    assert post(c, f"/invoices/{inv}/reopen").status_code == 302
    row = rows("SELECT * FROM invoices WHERE id=?", inv)[0]
    assert row["status"] == "open" and row["paid_on"] is None
    assert _reminders(inv)["before_due"]["status"] == "pending" and _reminders(inv)["after_due"]["status"] == "pending"
    assert post(c, f"/invoices/{inv}/reopen").status_code == 400  # already open
    assert post(c, f"/invoices/{inv}/edit", **{**GOOD, "client_name": "Edited"}).status_code == 302  # editable again


def test_reopen_archived_keeps_sent_reminders_sent():
    c = client("pol5@example.com")
    inv = _post_invoice(c, "2099-06-10")
    _make_due(inv)
    _run(_Outbox(), T0)
    post(c, f"/invoices/{inv}/archive")
    post(c, f"/invoices/{inv}/reopen")
    assert rows("SELECT status FROM invoices WHERE id=?", inv)[0][0] == "open"
    r = _reminders(inv)
    assert r["before_due"]["status"] == "sent" and r["after_due"]["status"] == "pending"
    assert _run(_Outbox(), T0) == (0, 0)  # the sent one is never sent again


def test_reopen_is_private():
    ann, ben = client("pol6@example.com"), client("pol7@example.com")
    inv = _post_invoice(ann, "2099-06-10")
    post(ann, f"/invoices/{inv}/paid")
    assert post(ben, f"/invoices/{inv}/reopen").status_code == 404
    assert rows("SELECT status FROM invoices WHERE id=?", inv)[0][0] == "paid"


# --- Polish 2: sending to clients is opt-in ---

def test_test_mode_is_the_default_and_message_has_date_and_id():
    c = client("live1@example.com")
    msg = _sent_text(c, _post_invoice(c, "2099-06-10"))
    assert msg["To"] == "live1@example.com" and msg["Subject"].startswith("[PayDay test]")
    assert msg["Date"] and msg["Message-ID"] and msg["Reply-To"] is None
    assert "Test mode" in c.get("/settings").get_data(as_text=True)


def test_live_mode_sends_to_the_client_with_reply_to_and_no_test_marks():
    os.environ["PAYDAY_SEND_TO_CLIENTS"] = "1"
    try:
        c = client("live2@example.com")
        post(c, "/settings", **{**SETTINGS, "name": "Prithvi"})
        inv = _post_invoice(c, "2099-06-10")
        msg = _sent_text(c, inv)
        body = msg.get_content()
        assert msg["To"] == "kavya@example.com"  # the invoice's client, not the owner
        assert msg["Reply-To"] == "live2@example.com"
        assert "[PayDay" not in msg["Subject"] and "PayDay test" not in body and "would be sent" not in body
        assert "Hi Rem," in body and "Thanks,\nPrithvi" in body
        assert "Reminders go to your clients" in c.get("/settings").get_data(as_text=True)
        box = _Outbox()
        saved = _with_outbox(box)
        try:
            page = c.get(post(c, f"/invoices/{inv}/remind").headers["Location"]).get_data(as_text=True)
        finally:
            payday.smtp_send = saved
        assert "Reminder sent to kavya@example.com" in page and box.msgs[0]["To"] == "kavya@example.com"
    finally:
        os.environ.pop("PAYDAY_SEND_TO_CLIENTS", None)


def test_only_the_value_1_turns_live_mode_on():
    for v in ("0", "true", "yes", ""):
        os.environ["PAYDAY_SEND_TO_CLIENTS"] = v
        assert payday.live_mode() is False, v
    os.environ.pop("PAYDAY_SEND_TO_CLIENTS", None)


# --- Polish 3: one log row per send attempt ---

def _attempts(inv):
    return rows("SELECT a.*, r.type FROM reminder_attempts a JOIN reminders r ON r.id=a.reminder_id "
                "WHERE r.invoice_id=? ORDER BY a.id", inv)


def test_every_attempt_is_logged_with_time_address_and_result():
    c = client("log1@example.com")
    inv = _post_invoice(c, "2099-06-10")
    assert _attempts(inv) == []
    _make_due(inv)
    bad = _Outbox(fail=True)
    _run(bad, T0)
    _run(bad, _at(1))
    _run(_Outbox(), _at(2))
    log = _attempts(inv)
    assert [a["result"] for a in log] == ["failed", "failed", "sent"]
    assert [a["attempted_at"] for a in log] == [_at(0), _at(1), _at(2)]
    assert [a["error"] for a in log] == ["boom", "boom", None]
    assert {a["type"] for a in log} == {"before_due"}
    assert log[2]["to_address"] == "log1@example.com"  # test mode: the owner's own address
    page = c.get(f"/invoices/{inv}").get_data(as_text=True)
    assert "Send history" in page and page.count("Before due date: ") == 3 and "sent to log1@example.com" in page
    assert "<small>boom</small>" in page


def test_manual_send_and_a_sent_reminder_are_logged_once_each():
    c = client("log2@example.com")
    inv = _post_invoice(c, "2099-06-10")
    saved = _with_outbox(_Outbox())
    try:
        post(c, f"/invoices/{inv}/remind")
    finally:
        payday.smtp_send = saved
    log = _attempts(inv)
    assert len(log) == 1 and log[0]["type"] == "manual" and log[0]["result"] == "sent"
    _make_due(inv)
    _run(_Outbox(), T0)
    _run(_Outbox(), _at(1))  # the sent reminder is not sent, so not logged, again
    assert len(_attempts(inv)) == 2


def test_nothing_is_logged_for_a_skipped_or_cancelled_reminder():
    c = client("log3@example.com")
    inv = _post_invoice(c, "2099-06-10")
    _make_due(inv)
    _run(_Outbox(), "2099-06-11T00:00:00+00:00")  # late guard cancels the before-due reminder
    assert _attempts(inv) == []
    assert "Send history" not in c.get(f"/invoices/{inv}").get_data(as_text=True)


def test_application_logs_keep_the_facts_and_leave_out_the_people():
    import logging

    class _Lines(logging.Handler):
        def __init__(self):
            super().__init__()
            self.lines = []

        def emit(self, record):
            self.lines.append(record.getMessage())

    c = client("log5@example.com")
    inv = _post_invoice(c, "2099-06-10")
    _make_due(inv)
    cap = _Lines()
    payday.log.addHandler(cap)
    try:
        assert _run(_Outbox(), T0) == (1, 0)
    finally:
        payday.log.removeHandler(cap)
    joined = "\n".join(cap.lines)
    assert f"invoice={inv}" in joined and "outcome=sent" in joined  # the operational fact stays
    assert "kavya@example.com" not in joined and "log5@example.com" not in joined and "@" not in joined
    # An SMTP error may quote the address back; the same masking applies to those lines.
    assert payday.scrub("550 5.1.1 <kavya@example.com> rejected") == "550 5.1.1 <***> rejected"
    assert payday.scrub("boom") == "boom"


def test_history_goes_away_with_the_invoice():
    c = client("log4@example.com")
    inv = _post_invoice(c, "2099-06-10")
    _make_due(inv)
    _run(_Outbox(fail=True), T0)  # a failed attempt only, so the invoice can still be deleted
    assert len(_attempts(inv)) == 1
    post(c, f"/invoices/{inv}/delete")
    assert rows("SELECT * FROM invoices WHERE id=?", inv) == [] and _attempts(inv) == []


# --- Polish 4: design review fixes ---

def test_test_mode_notice_shows_on_every_signed_in_page_and_not_when_live():
    c = client("ds1@example.com")
    inv = _post_invoice(c, "2099-06-10")
    for url in ("/dashboard", "/invoices", f"/invoices/{inv}", "/invoices/new", "/settings"):
        assert "Test mode: emails go to you only" in c.get(url).get_data(as_text=True), url
    assert "Test mode: emails" not in anon().get("/login").get_data(as_text=True)  # signed-out pages have no notice
    os.environ["PAYDAY_SEND_TO_CLIENTS"] = "1"
    try:
        assert "Test mode: emails" not in c.get("/dashboard").get_data(as_text=True)
    finally:
        os.environ.pop("PAYDAY_SEND_TO_CLIENTS", None)


def test_invoice_page_flags_overdue_and_explains_a_failed_reminder():
    c = client("ds2@example.com")
    inv = _post_invoice(c, "2020-01-10")
    page = c.get(f"/invoices/{inv}").get_data(as_text=True)
    assert '<span class="tag coral">Overdue</span>' in page and "Due now, goes out at the next run" in page
    r = _reminders(inv)["after_due"]
    db = payday.connect()
    db.execute("UPDATE reminders SET status='failed', attempts=3, last_error='boom' WHERE id=?", (r["id"],))
    db.commit()
    db.close()
    page = c.get(f"/invoices/{inv}").get_data(as_text=True)
    assert '<span class="tag coral">Failed</span> after 3 attempts. Check your email settings' in page and "Error: boom" in page
    _make_due(inv, "after_due")
    saved = _with_outbox(_Outbox())
    try:
        post(c, f"/invoices/{inv}/remind")
    finally:
        payday.smtp_send = saved
    assert "Sent " in c.get(f"/invoices/{inv}").get_data(as_text=True)


# --- Polish 5: Message-ID uses the sender's domain ---

def test_message_id_uses_the_sending_domain():
    user, inv = {"email": "me@example.com", "name": "Me"}, {"client_name": "K", "client_email": "k@example.com", "amount": 100,
                                                            "currency": "INR", "description": "", "due_date": "2099-01-01"}
    saved = {k: os.environ.pop(k, None) for k in ("SMTP_FROM", "SMTP_USER")}
    try:
        assert payday.build_message(user, inv, "before_due")["Message-ID"].endswith("@payday.local>")  # nothing configured
        os.environ["SMTP_USER"] = "prithviworks27@gmail.com"
        assert payday.build_message(user, inv, "before_due")["Message-ID"].endswith("@gmail.com>")
        os.environ["SMTP_FROM"] = "Prithvi <hello@mydomain.in>"  # SMTP_FROM wins, even with a display name
        assert payday.build_message(user, inv, "before_due")["Message-ID"].endswith("@mydomain.in>")
        os.environ["SMTP_FROM"] = "not-an-address"
        assert payday.build_message(user, inv, "before_due")["Message-ID"].endswith("@payday.local>")
    finally:
        for k in ("SMTP_FROM", "SMTP_USER"):
            os.environ.pop(k, None)
            if saved[k] is not None:
                os.environ[k] = saved[k]


# --- Polish 6: audit fixes ---

def test_crash_mid_send_is_never_resent_and_shows_as_unknown():
    c = client("crash@example.com")
    inv = _post_invoice(c, "2099-06-10")
    _make_due(inv)

    def dies(msg):
        raise SystemExit("killed mid-send")  # gets past `except Exception`, like a real crash

    saved = _with_outbox(dies)
    try:
        payday.send_due_reminders(at=T0)
        assert False, "the crash should propagate"
    except SystemExit:
        pass
    finally:
        payday.smtp_send = saved
    r = _reminders(inv)["before_due"]
    assert r["status"] == "failed" and r["last_error"] == payday.IN_FLIGHT
    box = _Outbox()
    assert _run(box, _at(5)) == (0, 0) and box.msgs == []  # never resent
    assert "May not have gone out" in c.get("/dashboard").get_data(as_text=True)
    page = c.get(f"/invoices/{inv}").get_data(as_text=True)
    assert "may or may not have gone out" in page and "Error: PayDay stopped" not in page
    # Saving the invoice (same values), reopening paths and time-zone changes must not requeue it either.
    post(c, f"/invoices/{inv}/edit", **{**GOOD, "client_name": "Rem", "due_date": "2099-06-10"})
    post(c, "/settings", **{**SETTINGS, "time_zone": "Europe/London"})
    assert _run(box, _at(6)) == (0, 0) and box.msgs == []
    assert _reminders(inv)["before_due"]["last_error"] == payday.IN_FLIGHT


@sqlite_only
def test_secret_key_lives_next_to_the_database():
    path = payday.app.config["DB"] + ".key"
    assert os.path.exists(path) and len(open(path).read()) == 64
    assert oct(os.stat(path).st_mode & 0o777) == "0o600"


@sqlite_only
def test_sqlite_uses_wal_and_waits_for_a_lock_before_saying_it_is_locked():
    db = payday.connect()
    try:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"  # readers keep reading while a writer commits
        assert db.execute("PRAGMA busy_timeout").fetchone()[0] >= 1000  # wait a moment, then fail with a clear error
        assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1  # the pragma we already relied on still runs
    finally:
        db.close()


def test_cli_commands_do_not_start_the_scheduler():
    import subprocess
    import sys
    env = {**os.environ, "PAYDAY_SCHEDULER": "1", "PAYDAY_DB": os.path.join(tempfile.mkdtemp(), "cli.db")}
    run = lambda *args: subprocess.run([sys.executable, "app.py", *args], env=env, capture_output=True, text=True,
                                       stdin=subprocess.DEVNULL, cwd=os.path.dirname(os.path.abspath(__file__)), timeout=60)
    r = run("backup", os.path.join(tempfile.mkdtemp(), "b.db"))
    assert r.returncode == 0 and "scheduler started" not in r.stderr
    r = subprocess.run([sys.executable, "-c", "import app"], env=env, capture_output=True, text=True, timeout=60,
                       cwd=os.path.dirname(os.path.abspath(__file__)))
    assert "scheduler started" in r.stderr  # the control: a web start still runs it


def test_backup_has_everything_and_replaces_the_old_file():
    import sqlite3
    c = client("bk@example.com")
    post(c, "/invoices/new", **GOOD)
    dest = os.path.join(tempfile.mkdtemp(), "backup.db")
    open(dest, "w").write("an older backup, not even a database")
    payday.backup(dest)
    out = sqlite3.connect(dest)
    for table in ("users", "invoices", "reminders"):
        assert out.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == len(rows(f"SELECT 1 FROM {table}")) > 0, table
    assert out.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    out.close()
    assert os.listdir(os.path.dirname(dest)) == ["backup.db"]  # no temp file left behind


def test_backup_during_an_open_write_is_consistent():
    import sqlite3
    before = len(rows("SELECT 1 FROM invoices"))
    writer = payday.connect()
    writer.execute("INSERT INTO invoices (user_id, client_name, client_email, amount, currency, description, due_date, status, created_at, updated_at) "
                   "VALUES (1, 'Uncommitted', 'u@example.com', 100, 'INR', 'x', '2099-01-01', 'open', 'now', 'now')")  # open, uncommitted
    dest = os.path.join(tempfile.mkdtemp(), "mid.db")
    try:
        payday.backup(dest)
    finally:
        writer.rollback()
        writer.close()
    out = sqlite3.connect(dest)
    assert out.execute("SELECT COUNT(*) FROM invoices").fetchone()[0] == before  # only committed data
    assert out.execute("SELECT COUNT(*) FROM invoices WHERE client_name='Uncommitted'").fetchone()[0] == 0
    out.close()


def test_backup_refuses_the_live_database():
    live = payday.app.config["DB"]
    for target in (live, os.path.join(os.path.dirname(live), ".", os.path.basename(live))):
        try:
            payday.backup(target)
            assert False, "should refuse"
        except ValueError:
            pass
    assert len(rows("SELECT 1 FROM users")) > 0  # still intact


def test_backup_command_does_not_start_the_scheduler():
    import subprocess
    import sys
    where = tempfile.mkdtemp()
    env = {**os.environ, "PAYDAY_SCHEDULER": "1", "PAYDAY_DB": os.path.join(where, "cli.db")}
    r = subprocess.run([sys.executable, "app.py", "backup", os.path.join(where, "out.db")], env=env, capture_output=True,
                       text=True, stdin=subprocess.DEVNULL, cwd=os.path.dirname(os.path.abspath(__file__)), timeout=60)
    assert r.returncode == 0 and "Backed up to" in r.stdout and "scheduler started" not in r.stderr
    assert os.path.exists(os.path.join(where, "out.db"))
    r = subprocess.run([sys.executable, "app.py", "backup", os.path.join(where, "cli.db")], env=env, capture_output=True,
                       text=True, stdin=subprocess.DEVNULL, cwd=os.path.dirname(os.path.abspath(__file__)), timeout=60)
    assert r.returncode == 1 and "live database" in r.stderr
    for args in (("backup",), ("backup", "a", "b"), ("reset-password",), ("bakcup", "x")):  # a typo must exit, not start the dev server
        r = subprocess.run([sys.executable, "app.py", *args], env=env, capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, cwd=os.path.dirname(os.path.abspath(__file__)), timeout=60)
        assert r.returncode == 2 and "usage: app.py" in r.stderr, args


# --- before deploying: health check, security headers, opt-out line ---

def test_health_answers_without_sign_in():
    r = anon().get("/health")
    assert r.status_code == 200 and r.get_json() == {"ok": True}


def test_pages_cannot_be_framed_and_hsts_only_over_https():
    for r in (anon().get("/login"), client("hdr@example.com").get("/dashboard")):
        assert r.headers["X-Frame-Options"] == "DENY" and "frame-ancestors 'none'" in r.headers["Content-Security-Policy"]
        assert r.headers["X-Content-Type-Options"] == "nosniff" and "Strict-Transport-Security" not in r.headers
    os.environ["PAYDAY_HTTPS"] = "1"
    try:
        assert anon().get("/login").headers["Strict-Transport-Security"].startswith("max-age=")
    finally:
        os.environ.pop("PAYDAY_HTTPS", None)


def test_every_reminder_tells_the_client_how_to_opt_out():
    c = client("optout@example.com")
    assert payday.OPT_OUT in _sent_text(c, _post_invoice(c, "2099-06-10")).get_content()
    os.environ["PAYDAY_SEND_TO_CLIENTS"] = "1"
    try:
        assert payday.OPT_OUT in _sent_text(c, _post_invoice(c, "2099-06-11")).get_content()
    finally:
        os.environ.pop("PAYDAY_SEND_TO_CLIENTS", None)


# --- Phase 7: sign in with Google, Microsoft, Yahoo or an emailed code; no passwords ---

def ask_code(c, email):
    """Ask for a sign-in code; returns (response, [(email, code) actually emailed])."""
    payday._ip_attempts.clear()  # the per-IP limit gets its own check; these are about one mailbox
    return _ask(c, email)


def _ask(c, email, ip=None):
    """POST /login with send_code stubbed out, so no check can send a real email. ip pretends another connection."""
    sent, saved = [], payday.send_code
    payday.send_code = lambda to, code: sent.append((to, code))
    try:
        env = {"environ_overrides": {"REMOTE_ADDR": ip}} if ip else {}
        return c.post("/login", data={"email": email, "_csrf": "t"}, **env), sent
    finally:
        payday.send_code = saved


def fresh_db(name):
    saved = payday.app.config["DB"]
    payday.app.config["DB"] = os.path.join(tempfile.mkdtemp(), name)
    payday.init_db()
    return saved


def test_emailed_code_signs_in_once_and_only_with_the_right_code():
    client("code1@example.com")  # an existing account
    c = anon()
    r, sent = ask_code(c, " Code1@Example.com ")
    assert r.headers["Location"].endswith("/login/code") and len(sent) == 1
    to, code = sent[0]
    assert to == "code1@example.com" and re.fullmatch(r"\d{6}", code)
    with c.session_transaction() as s:
        s["csrf"] = "t"
    wrong = "000000" if code != "000000" else "111111"
    r = post(c, "/login/code", code=wrong)
    assert r.status_code == 400 and "4 tries left" in r.get_data(as_text=True)
    r = post(c, "/login/code", code=code[:3] + " " + code[3:])  # spaces are fine
    assert r.status_code == 302 and c.get("/dashboard").status_code == 200
    other = anon()
    with other.session_transaction() as s:
        s["code_email"] = "code1@example.com"
    assert post(other, "/login/code", code=code).status_code == 400  # used once, never again


def test_five_wrong_codes_kill_the_code_and_old_codes_stop_working():
    client("code2@example.com")
    c = anon()
    _, (first,) = ask_code(c, "code2@example.com")
    _, (second,) = ask_code(c, "code2@example.com")
    with c.session_transaction() as s:
        s["csrf"] = "t"
    if first[1] != second[1]:
        assert post(c, "/login/code", code=first[1]).status_code == 400  # only the newest code works
    bad = "000000" if second[1] != "000000" else "111111"
    for _ in range(5):
        post(c, "/login/code", code=bad)
    r = post(c, "/login/code", code=second[1])
    assert r.status_code == 400 and "no longer works" in r.get_data(as_text=True)


def test_expired_code_does_not_work():
    client("code3@example.com")
    c = anon()
    _, ((_, code),) = ask_code(c, "code3@example.com")
    db = payday.connect()
    db.execute("UPDATE login_codes SET expires_at='2000-01-01T00:00:00+00:00' WHERE email='code3@example.com'")
    db.commit()
    db.close()
    with c.session_transaction() as s:
        s["csrf"] = "t"
    assert post(c, "/login/code", code=code).status_code == 400


def test_no_code_is_sent_to_strangers_but_the_page_looks_the_same():
    r, sent = ask_code(anon(), "stranger@example.com")  # not invited, and accounts already exist
    assert r.headers["Location"].endswith("/login/code") and sent == []
    assert rows("SELECT code_hash FROM login_codes WHERE email='stranger@example.com'")[0][0] is None
    r, sent = ask_code(anon(), "not-an-email")
    assert r.status_code == 400 and "Enter an email address" in r.get_data(as_text=True) and sent == []


def test_sign_in_codes_are_capped_per_connection_as_well_as_per_email():
    payday._ip_attempts.clear()
    try:
        for i in range(payday.LOGIN_IP_PER_HOUR):  # known address or not, one connection only gets so many
            r, sent = _ask(anon(), f"ip{i}@example.com")
            assert r.status_code == 302 and sent == [], i  # strangers get the same page, and no email
        r, sent = _ask(anon(), "ip-too-many@example.com")
        assert r.status_code == 400 and sent == []
        assert f"{payday.LOGIN_IP_PER_HOUR} an hour" in r.get_data(as_text=True)  # the limit is written in the error
        r, sent = _ask(anon(), "ip-elsewhere@example.com", ip="203.0.113.7")  # another connection has its own
        assert r.status_code == 302 and sent == []
        # The per-email limit still stands next to it: 5 codes for one mailbox, from a connection under its own cap.
        client("ipmail@example.com")
        payday._ip_attempts.clear()
        for _ in range(payday.CODE_REQUESTS_PER_HOUR):
            r, sent = _ask(anon(), "ipmail@example.com")
            assert len(sent) == 1
        r, sent = _ask(anon(), "ipmail@example.com")
        assert r.status_code == 400 and sent == [] and "this email" in r.get_data(as_text=True)
    finally:
        payday._ip_attempts.clear()


def test_five_code_requests_an_hour_per_email_known_or_not():
    client("code4@example.com")
    for email in ("code4@example.com", "nobody4@example.com"):
        c = anon()
        for _ in range(5):
            assert ask_code(c, email)[0].status_code == 302
        r, sent = ask_code(c, email)
        assert r.status_code == 400 and "Too many codes" in r.get_data(as_text=True) and sent == []


@sqlite_only
def test_first_account_then_invite_list_with_codes():
    saved = fresh_db("codes.db")
    try:
        c = anon()
        _, ((_, code),) = ask_code(c, "owner@ex.com")  # empty PayDay: the first person may join
        with c.session_transaction() as s:
            s["csrf"] = "t"
        assert post(c, "/login/code", code=code).status_code == 302
        assert ask_code(anon(), "stranger@ex.com")[1] == []  # closed after the first account
        os.environ["PAYDAY_SIGNUP_EMAILS"] = "Friend@Ex.com"
        c = anon()
        _, ((_, code),) = ask_code(c, "friend@ex.com")
        with c.session_transaction() as s:
            s["csrf"] = "t"
        assert post(c, "/login/code", code=code).status_code == 302
        import sqlite3
        db = sqlite3.connect(payday.app.config["DB"])
        users = dict(db.execute("SELECT email, password_hash FROM users"))
        db.close()
        assert sorted(users) == ["friend@ex.com", "owner@ex.com"]
        assert all(len(h) == 64 and "$" not in h for h in users.values())  # a random token, no password
    finally:
        os.environ.pop("PAYDAY_SIGNUP_EMAILS", None)
        payday.app.config["DB"] = saved


@sqlite_only
def test_open_signup_lets_anyone_in_with_a_code_and_caps_emails_per_hour():
    saved = fresh_db("open.db")
    try:
        c = client("owner@ex.com")  # the first account exists, so a stranger is turned away...
        assert ask_code(anon(), "stranger@ex.com")[1] == []
        os.environ["PAYDAY_SIGNUP_EMAILS"] = "owner@ex.com"  # ...and also by an invite list
        assert ask_code(anon(), "stranger@ex.com")[1] == []
        os.environ["PAYDAY_SIGNUP_OPEN"] = "1"  # ...until sign-up is open
        c = anon()
        _, ((_, code),) = ask_code(c, "stranger@ex.com")
        with c.session_transaction() as s:
            s["csrf"] = "t"
        assert post(c, "/login/code", code=code).status_code == 302
        c2 = anon()
        _, ((_, code2),) = ask_code(c2, "second@ex.com")  # a second newcomer is fine too
        with c2.session_transaction() as s:
            s["csrf"] = "t"
        assert post(c2, "/login/code", code=code2).status_code == 302
        import sqlite3
        db = sqlite3.connect(payday.app.config["DB"])
        assert sorted(r[0] for r in db.execute("SELECT email FROM users")) == ["owner@ex.com", "second@ex.com", "stranger@ex.com"]
        db.close()
        payday.OPEN_SIGNUP_CODES_PER_HOUR, cap = 3, payday.OPEN_SIGNUP_CODES_PER_HOUR
        try:  # two codes already went out this hour; the third is allowed, then everyone must wait
            assert len(ask_code(anon(), "n1@ex.com")[1]) == 1
            r, sent = ask_code(anon(), "n2@ex.com")
            assert r.status_code == 400 and "very busy" in r.get_data(as_text=True) and sent == []
        finally:
            payday.OPEN_SIGNUP_CODES_PER_HOUR = cap
        os.environ.pop("PAYDAY_SIGNUP_OPEN")
        assert ask_code(anon(), "n3@ex.com")[1] == []  # off again: closed again
    finally:
        os.environ.pop("PAYDAY_SIGNUP_OPEN", None)
        os.environ.pop("PAYDAY_SIGNUP_EMAILS", None)
        payday.app.config["DB"] = saved


def test_next_page_is_kept_through_sign_in_and_stays_on_this_site():
    client("next@example.com")
    for target, ends in (("/invoices/new", "/invoices/new"), ("https://evil.example/", "/invoices"), ("//evil.example/", "/invoices")):
        c = anon()
        c.get(f"/login?next={target}")
        _, ((_, code),) = ask_code(c, "next@example.com")
        with c.session_transaction() as s:
            s["csrf"] = "t"
        assert post(c, "/login/code", code=code).headers["Location"].endswith(ends), target


def test_dev_codes_are_opt_in_and_dev_server_only():
    client("dev@example.com")
    assert not ask_code(anon(), "dev@example.com")[1] == []  # default: emailed
    os.environ["PAYDAY_DEV_CODES"] = "1"
    try:
        c = anon()
        assert len(ask_code(c, "dev@example.com")[1]) == 1  # set, but not the dev server: still emailed
        assert "your code is" not in c.get("/login/code").get_data(as_text=True)
        payday.app.debug = True
        c = anon()
        r, sent = ask_code(c, "dev@example.com")
        assert sent == []  # shown instead of emailed
        page = c.get("/login/code").get_data(as_text=True)
        code = re.search(r"your code is <strong>(\d{6})</strong>", page).group(1)
        with c.session_transaction() as s:
            s["csrf"] = "t"
        assert post(c, "/login/code", code=code).status_code == 302
    finally:
        payday.app.debug = False
        os.environ.pop("PAYDAY_DEV_CODES", None)
    payday.app.debug = True
    try:
        c = anon()
        assert len(ask_code(c, "dev@example.com")[1]) == 1  # dev server without the setting: emailed, never shown
        assert "your code is" not in c.get("/login/code").get_data(as_text=True)
    finally:
        payday.app.debug = False


def with_provider(fn):
    def run():
        os.environ.update(GOOGLE_CLIENT_ID="gid", GOOGLE_CLIENT_SECRET="gsecret",
                          MICROSOFT_CLIENT_ID="mid", MICROSOFT_CLIENT_SECRET="msecret",
                          PAYDAY_BASE_URL="https://payday.example.org")
        try:
            fn()
        finally:
            for k in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "MICROSOFT_CLIENT_ID", "MICROSOFT_CLIENT_SECRET", "PAYDAY_BASE_URL"):
                os.environ.pop(k, None)
    run.__name__ = fn.__name__
    return run


def start_oauth(c, name="google"):
    r = c.get(f"/auth/{name}")
    assert r.status_code == 302
    from urllib.parse import parse_qs, urlparse
    return parse_qs(urlparse(r.headers["Location"]).query)


def finish_oauth(c, name, state, info):
    saved = payday.oauth_userinfo
    payday.oauth_userinfo = lambda n, code, verifier: info
    try:
        return c.get(f"/auth/{name}/callback?code=abc&state={state}")
    finally:
        payday.oauth_userinfo = saved


@with_provider
def test_google_sign_in_matches_the_existing_account():
    client("goog@example.com")
    before = rows("SELECT COUNT(*) FROM users")[0][0]
    c = anon()
    assert "Continue with Google" in c.get("/login").get_data(as_text=True)
    q = start_oauth(c)
    assert q["redirect_uri"] == ["https://payday.example.org/auth/google/callback"]  # from the setting, not the request
    assert q["code_challenge_method"] == ["S256"] and q["state"][0]
    r = finish_oauth(c, "google", q["state"][0], {"email": "Goog@Example.com", "email_verified": True, "name": "G"})
    assert r.status_code == 302 and c.get("/dashboard").status_code == 200
    assert rows("SELECT COUNT(*) FROM users")[0][0] == before  # matched, not a second account


@with_provider
def test_oauth_refuses_wrong_state_unverified_email_and_strangers():
    client("goog2@example.com")
    c = anon()
    start_oauth(c)
    r = finish_oauth(c, "google", "forged", {"email": "goog2@example.com", "email_verified": True})
    assert r.headers["Location"].endswith("/login") and c.get("/dashboard").status_code == 302
    c = anon()
    q = start_oauth(c)
    finish_oauth(c, "google", q["state"][0], {"email": "goog2@example.com", "email_verified": False})
    assert c.get("/dashboard").status_code == 302
    c = anon()
    q = start_oauth(c)
    finish_oauth(c, "google", q["state"][0], {"email": "stranger@example.com", "email_verified": "true"})
    assert c.get("/dashboard").status_code == 302 and not rows("SELECT 1 FROM users WHERE email='stranger@example.com'")
    c = anon()
    q = start_oauth(c)
    finish_oauth(c, "google", q["state"][0], {"email": "goog2@example.com", "email_verified": True})
    replay = finish_oauth(c, "google", q["state"][0], {"email": "goog2@example.com", "email_verified": True})
    assert replay.headers["Location"].endswith("/login")  # a state works once


@with_provider
def test_microsoft_personal_accounts_sign_in_without_a_verified_flag():
    client("ms@outlook.com")
    c = anon()
    q = start_oauth(c, "microsoft")
    assert "login.microsoftonline.com/consumers/" in c.get("/auth/microsoft").headers["Location"]
    c = anon()
    q = start_oauth(c, "microsoft")
    finish_oauth(c, "microsoft", q["state"][0], {"email": "ms@outlook.com", "name": "M"})
    assert c.get("/dashboard").status_code == 200


def test_providers_are_hidden_and_closed_until_configured():
    page = anon().get("/login").get_data(as_text=True)
    assert "Continue with" not in page
    assert anon().get("/auth/google").status_code == 404 and anon().get("/auth/nope").status_code == 404
    os.environ.update(YAHOO_CLIENT_ID="y", YAHOO_CLIENT_SECRET="s")  # no PAYDAY_BASE_URL in production
    try:
        assert anon().get("/auth/yahoo").status_code == 404
    finally:
        os.environ.pop("YAHOO_CLIENT_ID", None)
        os.environ.pop("YAHOO_CLIENT_SECRET", None)


def test_sign_out_everywhere_ends_other_sessions_only():
    here, there = client("all@example.com"), client("all@example.com")
    assert there.get("/dashboard").status_code == 200
    r = post(here, "/settings/sign-out-everywhere")
    assert r.headers["Location"].endswith("/settings") and here.get("/dashboard").status_code == 200
    assert there.get("/dashboard").status_code == 302


def test_no_password_anywhere():
    page = client("nopw@example.com").get("/settings").get_data(as_text=True) + anon().get("/login").get_data(as_text=True)
    assert 'type="password"' not in page and "change_password" not in dir(payday) and "reset_password" not in dir(payday)


# --- Phase 8: the invoice file, attached to every reminder ---

PDF = b"%PDF-1.4\n% a tiny test invoice\n%%EOF\n"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


def upload(c, url, data, name, **fields):
    import io
    return c.post(url, data={**GOOD, **fields, "_csrf": "t", "invoice_file": (io.BytesIO(data), name)},
                  content_type="multipart/form-data")


def stored_file(inv):
    got = rows("SELECT filename, mime, size, data FROM invoice_files WHERE invoice_id=?", inv)
    return got[0] if got else None


def test_invoice_file_is_saved_with_a_clean_name_and_served_to_its_owner_only():
    c = client("file1@example.com")
    assert upload(c, "/invoices/new", PDF, "../../etc/My Invoice #12.pdf").status_code == 302
    inv = rows("SELECT MAX(id) FROM invoices")[0][0]
    f = stored_file(inv)
    assert f["filename"] == "My_Invoice_12.pdf" and f["mime"] == "application/pdf" and f["data"] == PDF
    r = c.get(f"/invoices/{inv}/file")
    assert r.status_code == 200 and r.data == PDF and r.mimetype == "application/pdf"
    assert "no-store" in r.headers["Cache-Control"]
    assert "My_Invoice_12.pdf" in c.get(f"/invoices/{inv}").get_data(as_text=True)
    assert client("file2@example.com").get(f"/invoices/{inv}/file").status_code == 404  # someone else's
    assert anon().get(f"/invoices/{inv}/file").status_code == 302  # signed out


def test_only_real_pdf_png_or_jpg_files_are_accepted():
    c = client("file3@example.com")
    for data, name in ((b"just text, not a pdf", "fake.pdf"),
                       (b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>", "x.svg"),
                       (b"<html><script>alert(1)</script></html>", "x.html")):
        r = upload(c, "/invoices/new", data, name, client_name=f"Bad {name}")
        assert r.status_code == 400 and "Attach a PDF, PNG or JPG" in r.get_data(as_text=True), name
        assert not rows("SELECT 1 FROM invoices WHERE client_name=?", f"Bad {name}")
    assert upload(c, "/invoices/new", PNG, "photo.jpeg", client_name="Png named jpeg").status_code == 302
    inv = rows("SELECT id FROM invoices WHERE client_name='Png named jpeg'")[0][0]
    assert stored_file(inv)["mime"] == "image/png" and stored_file(inv)["filename"] == "photo.png"  # type from the bytes


def test_files_over_5_mb_are_refused_kindly():
    c = client("file4@example.com")
    assert payday.MAX_MB == 5  # small enough for Neon and for Brevo after base64 expands it
    r = upload(c, "/invoices/new", b"%PDF-" + b"0" * (6 * 1024 * 1024), "huge.pdf")
    assert r.status_code == 302 and "/invoices/new" in r.headers["Location"]
    assert "bigger than 5 MB" in c.get(r.headers["Location"]).get_data(as_text=True)
    r = upload(c, "/invoices/new", b"%PDF-" + b"0" * (5 * 1024 * 1024), "just-over.pdf")
    assert r.status_code == 400 and "bigger than 5 MB" in r.get_data(as_text=True)
    assert "up to 5 MB" in c.get("/invoices/new").get_data(as_text=True)  # the form says the same thing


def test_a_form_mistake_asks_for_the_file_again():
    c = client("file5@example.com")
    r = upload(c, "/invoices/new", PDF, "inv.pdf", amount="0")
    assert r.status_code == 400 and "Choose the file again" in r.get_data(as_text=True)


def test_editing_replaces_the_file_and_it_can_be_removed():
    c = client("file6@example.com")
    upload(c, "/invoices/new", PDF, "first.pdf", client_name="Replace me")
    inv = rows("SELECT id FROM invoices WHERE client_name='Replace me'")[0][0]
    assert "already has a file" in c.get(f"/invoices/{inv}/edit").get_data(as_text=True)
    upload(c, f"/invoices/{inv}/edit", PNG, "second.png", client_name="Replace me")
    assert stored_file(inv)["filename"] == "second.png"
    post(c, f"/invoices/{inv}/edit", **{**GOOD, "client_name": "Replace me"})  # editing without a file keeps it
    assert stored_file(inv)["filename"] == "second.png"
    post(c, f"/invoices/{inv}/file/delete")
    assert stored_file(inv) is None and c.get(f"/invoices/{inv}/file").status_code == 404


def test_deleting_the_invoice_deletes_its_file():
    c = client("file7@example.com")
    upload(c, "/invoices/new", PDF, "gone.pdf", client_name="Delete me")
    inv = rows("SELECT id FROM invoices WHERE client_name='Delete me'")[0][0]
    post(c, f"/invoices/{inv}/delete")
    assert stored_file(inv) is None


def test_reminders_carry_the_invoice_file():
    c = client("file8@example.com")
    upload(c, "/invoices/new", PDF, "inv-42.pdf", client_name="Attach me", due_date="2099-06-10")
    inv = rows("SELECT id FROM invoices WHERE client_name='Attach me'")[0][0]
    msg = _sent_text(c, inv)  # a scheduled reminder
    parts = [p for p in msg.iter_attachments()]
    assert len(parts) == 1 and parts[0].get_filename() == "inv-42.pdf"
    assert parts[0].get_content_type() == "application/pdf" and parts[0].get_content() == PDF
    assert "friendly reminder" in msg.get_body(("plain",)).get_content()
    box = _Outbox()
    saved = _with_outbox(box)
    try:
        post(c, f"/invoices/{inv}/remind")  # and a manual one
    finally:
        payday.smtp_send = saved
    assert [p.get_filename() for p in box.msgs[0].iter_attachments()] == ["inv-42.pdf"]


def test_reminders_without_a_file_have_no_attachment():
    c = client("file9@example.com")
    assert list(_sent_text(c, _post_invoice(c, "2099-06-10")).iter_attachments()) == []


# --- Phase 9: installable app ---

def test_manifest_is_public_and_points_at_real_icons():
    import json
    r = anon().get("/manifest.webmanifest")
    assert r.status_code == 200 and r.mimetype == "application/manifest+json"
    m = json.loads(r.data)
    assert m["display"] == "standalone" and m["start_url"] == "/dashboard" and m["scope"] == "/"
    sizes = {i["sizes"] for i in m["icons"]}
    assert {"192x192", "512x512"} <= sizes and any(i.get("purpose") == "maskable" for i in m["icons"])
    for icon in m["icons"]:
        assert anon().get(icon["src"]).status_code == 200, icon["src"]


def test_service_worker_is_served_from_the_root_and_never_caches_private_pages():
    r = anon().get("/sw.js")
    assert r.status_code == 200 and r.mimetype == "text/javascript" and r.headers["Cache-Control"] == "no-cache"
    js = r.get_data(as_text=True)
    assert 'mode !== "navigate"' in js and "offline.html" in js and "cache.put" not in js  # only the offline page is stored
    assert 'event.request.method !== "GET"' in js  # form posts are left to the browser
    assert anon().get("/static/offline.html").status_code == 200


def test_every_page_links_the_app_manifest_and_icons():
    for page in (anon().get("/login"), client("pwa@example.com").get("/dashboard")):
        html = page.get_data(as_text=True)
        assert 'rel="manifest" href="/manifest.webmanifest"' in html and "apple-touch-icon" in html
        assert 'serviceWorker.register("/sw.js")' in html
    assert "Install PayDay as an app" in client("pwa@example.com").get("/settings").get_data(as_text=True)


# --- Phase 10: Oracle deploy kit ---

def test_server_settings_template_covers_every_setting_the_app_reads():
    here = os.path.dirname(os.path.abspath(__file__))
    code = open(os.path.join(here, "app.py")).read()
    used = set(re.findall(r'os\.environ(?:\.get)?[(\[]"([A-Z_]+)"', code))
    used |= {f"{p.upper()}_CLIENT_{part}" for p in payday.PROVIDERS for part in ("ID", "SECRET")}
    template = open(os.path.join(here, "deploy", ".env.example")).read()
    listed = set(re.findall(r"^([A-Z_]+)=", template, re.M))
    not_for_servers = {"PAYDAY_DB", "PAYDAY_SCHEDULER", "PAYDAY_HTTPS", "PAYDAY_DEV_CODES", "PORT", "SECRET_KEY",
                       "SMTP_SECURITY", "DATABASE_URL", "VERCEL", "CRON_SECRET"}  # the last two are Vercel only; set by the image or compose, dev-only, rarely changed, or free-cloud only
    assert used - not_for_servers - listed == set(), used - not_for_servers - listed
    gitignore = open(os.path.join(here, ".gitignore")).read()
    assert "deploy/.env" in gitignore.split()  # the filled-in secrets never get committed


# --- Phase 11: free cloud (Postgres on Neon, Render, GitHub Actions, Brevo) ---

def test_row_works_like_sqlite_row():
    r = payday.Row({"id": 0, "count": 1, "name": 2}, (7, 3, "Kavya"))
    assert r[0] == 7 and r["count"] == 3 and r.name == "Kavya" and r.count == 3  # "count" is not shadowed
    assert dict(r) == {"id": 7, "count": 3, "name": "Kavya"} and list(r) == [7, 3, "Kavya"] and len(r) == 3
    a, b, c = r
    assert (a, b, c) == (7, 3, "Kavya")
    try:
        r.missing
        assert False
    except AttributeError:
        pass


def test_queries_are_translated_for_postgres():
    assert payday.pg_sql("SELECT * FROM t WHERE a=? AND b LIKE '50%' AND c IN (?, ?)") == \
        "SELECT * FROM t WHERE a=%s AND b LIKE '50%%' AND c IN (%s, %s)"


def test_both_schemas_have_the_same_tables_and_columns():
    here = os.path.dirname(os.path.abspath(__file__))

    def shape(name):
        sql = re.sub(r"--[^\n]*", "", open(os.path.join(here, name)).read())
        tables = {}
        for table, body in re.findall(r"CREATE TABLE IF NOT EXISTS (\w+) \((.*?)\n\);", sql, re.S):
            tables[table] = [line.split()[0] for line in body.strip().splitlines()
                             if line.strip() and not line.strip().startswith(("UNIQUE", "PRIMARY", "CHECK"))]
        return tables, sorted(re.findall(r"CREATE (?:UNIQUE )?INDEX IF NOT EXISTS (\w+)", sql))

    assert shape("schema.sql") == shape("schema_pg.sql")


def test_brevo_api_gets_text_reply_to_and_the_invoice_file():
    import json
    import urllib.request
    sent = []

    class Ok:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    saved = urllib.request.urlopen
    urllib.request.urlopen = lambda req, timeout=None: (sent.append(req), Ok())[1]
    os.environ.update(BREVO_API_KEY="xkeysib-test", SMTP_FROM="PayDay Bot <bot@payday.example>", PAYDAY_SEND_TO_CLIENTS="1")
    try:
        user = {"email": "me@example.com", "name": "Me"}
        inv = {"client_name": "Kavya", "client_email": "kavya@example.com", "amount": 4800000, "currency": "INR",
               "description": "", "due_date": "2099-01-01"}
        payday.smtp_send(payday.build_message(user, inv, "after_due", None,
                                              {"filename": "inv.pdf", "mime": "application/pdf", "data": b"%PDF-1.4 x"}))
    finally:
        urllib.request.urlopen = saved
        for k in ("BREVO_API_KEY", "SMTP_FROM", "PAYDAY_SEND_TO_CLIENTS"):
            os.environ.pop(k, None)
    req = sent[0]
    assert req.full_url == "https://api.brevo.com/v3/smtp/email" and req.get_header("Api-key") == "xkeysib-test"
    body = json.loads(req.data)
    assert body["sender"] == {"email": "bot@payday.example", "name": "PayDay Bot"}
    assert body["to"] == [{"email": "kavya@example.com"}] and body["replyTo"] == {"email": "me@example.com"}
    assert "INR 48,000.00" in body["subject"] and "Hi Kavya" in body["textContent"] and "Hi Kavya" in body["htmlContent"]
    import base64
    assert body["attachment"] == [{"content": base64.b64encode(b"%PDF-1.4 x").decode(), "name": "inv.pdf"}]


def test_brevo_refusal_becomes_a_send_error():
    import io
    import urllib.error
    import urllib.request
    saved = urllib.request.urlopen

    def refuse(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b'{"code":"unauthorized","message":"Key not found"}'))

    urllib.request.urlopen = refuse
    os.environ.update(BREVO_API_KEY="bad", SMTP_FROM="bot@payday.example")
    try:
        msg = payday.EmailMessage()
        msg["To"], msg["Subject"] = "me@example.com", "x"
        msg.set_content("hello")
        payday.smtp_send(msg)
        assert False, "should raise"
    except payday.SendError as e:
        assert "401" in str(e) and "Key not found" in str(e)
    finally:
        urllib.request.urlopen = saved
        for k in ("BREVO_API_KEY", "SMTP_FROM"):
            os.environ.pop(k, None)


def test_dashboard_warns_when_reminders_are_late():
    c = client("late@example.com")
    inv = _post_invoice(c, "2099-06-10")
    assert "more than an hour late" not in c.get("/dashboard").get_data(as_text=True)
    db = payday.connect()
    db.execute("UPDATE reminders SET scheduled_for='2000-01-01T00:00:00+00:00' WHERE invoice_id=? AND type='before_due'", (inv,))
    db.commit()
    db.close()
    assert "1 reminder is more than an hour late" in c.get("/dashboard").get_data(as_text=True)
    db = payday.connect()
    db.execute("UPDATE reminders SET status='cancelled' WHERE invoice_id=?", (inv,))
    db.commit()
    db.close()


# --- schema versions (migrations) ---

HERE = os.path.dirname(os.path.abspath(__file__))
_legacy_count = [0]


def old_database(users=0, ownerless=0):
    """A database as an older PayDay left it: schema.sql's tables, no schema_version, and `ownerless` invoices from
    Phase 1, written before accounts existed (user_id NULL). The app is pointed at it. Returns a function that puts
    the app back on its own database and removes the copy. On Postgres the copy is a database of its own on the test
    server, so the shared one keeps its data and its schema_version."""
    import sqlite3
    _legacy_count[0] += 1
    if payday.POSTGRES:
        url = payday.DATABASE_URL
        head, _, query = url.partition("?")
        name = f"payday_legacy_{os.getpid()}_{_legacy_count[0]}"
        with payday.psycopg.connect(url, autocommit=True) as admin:
            admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
            admin.execute(f"CREATE DATABASE {name}")
        payday.DATABASE_URL = f"{head.rsplit('/', 1)[0]}/{name}" + (f"?{query}" if query else "")
        db = payday.connect()
        db.execute(open(os.path.join(HERE, "schema_pg.sql")).read())

        def undo():
            db.close()
            payday.DATABASE_URL = url
            with payday.psycopg.connect(url, autocommit=True) as admin:
                admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
    else:
        saved = payday.app.config["DB"]
        path = os.path.join(tempfile.mkdtemp(), "legacy.db")
        payday.app.config["DB"] = path
        db = sqlite3.connect(path)
        db.executescript(open(os.path.join(HERE, "schema.sql")).read())

        def undo():
            db.close()
            payday.app.config["DB"] = saved
    for i in range(users):
        db.execute("INSERT INTO users (email, password_hash, created_at) VALUES (?,?,?)",
                   (f"old{i}@example.com", "not-a-real-hash", "2026-01-01T00:00:00+00:00"))
    for i in range(ownerless):
        db.execute("INSERT INTO invoices (user_id, client_name, client_email, amount, currency, description, due_date,"
                   " status, created_at, updated_at) VALUES (NULL,?,?,?,?,?,?,?,?,?)",
                   (f"Client {i}", f"client{i}@example.com", 1000, "INR", "", "2026-01-01", "open",
                    "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"))
    db.commit()
    try:
        rows("SELECT 1 FROM schema_version")
    except payday.DB_ERRORS:
        pass  # no such table: exactly the shape this upgrade has to handle
    else:
        assert False, "the copy should start without schema_version"
    return undo


def triggers_named(name):
    if payday.POSTGRES:
        return rows("SELECT COUNT(*) FROM pg_trigger WHERE tgname=?", name)[0][0]
    return rows("SELECT COUNT(*) FROM sqlite_master WHERE type='trigger' AND name=?", name)[0][0]


def columns_of(table):
    if payday.POSTGRES:
        return [r[0] for r in rows("SELECT column_name FROM information_schema.columns "
                                   "WHERE table_name=? AND table_schema='public'", table)]
    return [r[1] for r in rows(f"PRAGMA table_info({table})")]


def test_a_fresh_database_records_the_schema_version():
    saved = fresh_db("versions.db")
    try:
        got = [tuple(r) for r in rows("SELECT version, name FROM schema_version ORDER BY version")]
        assert got == [(1, "baseline schema")] + [(v, n) for v, n, _ in payday.MIGRATIONS], got
        assert got[-1][0] == max(v for v, _, _ in payday.MIGRATIONS)  # the newest step is the last one applied
    finally:
        payday.app.config["DB"] = saved


def test_the_migration_step_can_run_twice_without_changing_anything():
    saved = fresh_db("twice.db")
    try:
        before = [tuple(r) for r in rows("SELECT version, name, applied_at FROM schema_version ORDER BY version")]
        for _ in range(2):
            db = payday.connect()
            try:
                payday.migrate(db)  # what a second worker starting, or a second deploy, does
            finally:
                db.close()
        after = [tuple(r) for r in rows("SELECT version, name, applied_at FROM schema_version ORDER BY version")]
        assert after == before  # not applied again, and the record of when is untouched
        assert triggers_named("payday_adopt_ownerless_invoices") == 1  # installed once, not once per start
    finally:
        payday.app.config["DB"] = saved


def test_an_old_database_with_one_account_keeps_its_invoices():
    undo = old_database(users=1, ownerless=2)
    try:
        payday.init_db()  # the upgrade: same database, current code
        assert rows("SELECT COUNT(*) FROM invoices WHERE user_id IS NULL")[0][0] == 0
        assert rows("SELECT COUNT(*) FROM invoices WHERE user_id=(SELECT MIN(id) FROM users)")[0][0] == 2
        assert [r[0] for r in rows("SELECT version FROM schema_version ORDER BY version")] == \
               [1] + [v for v, _, _ in payday.MIGRATIONS]
    finally:
        undo()


def test_invoices_from_before_accounts_go_to_the_first_account():
    undo = old_database(users=0, ownerless=2)  # Phase 1 data, nobody has signed in yet
    try:
        payday.init_db()
        assert rows("SELECT COUNT(*) FROM invoices WHERE user_id IS NULL")[0][0] == 2  # nobody to give them to yet
        db = payday.connect()
        try:
            db.execute("INSERT INTO users (email, password_hash, created_at) VALUES ('first@example.com', ?, ?)",
                       ("not-a-real-hash", payday.now()))
            db.commit()
        finally:
            db.close()
        assert rows("SELECT COUNT(*) FROM invoices WHERE user_id IS NULL")[0][0] == 0  # first sign-in, not a restart
        assert rows("SELECT COUNT(*) FROM invoices WHERE user_id=(SELECT id FROM users)")[0][0] == 2
        db = payday.connect()
        try:  # a second account gets nothing: the rule is "when exactly one"
            db.execute("INSERT INTO users (email, password_hash, created_at) VALUES ('second@example.com', ?, ?)",
                       ("not-a-real-hash", payday.now()))
            db.commit()
        finally:
            db.close()
        assert rows("SELECT COUNT(*) FROM invoices WHERE user_id=(SELECT MIN(id) FROM users)")[0][0] == 2
    finally:
        undo()


def test_ownerless_invoices_wait_when_two_accounts_could_own_them():
    undo = old_database(users=2, ownerless=1)
    try:
        payday.init_db()
        # Guessing here would hand one client's invoice to the wrong person, so they stay unowned and visible only
        # to someone who can look in the database. The migration says so in the log.
        assert rows("SELECT COUNT(*) FROM invoices WHERE user_id IS NULL")[0][0] == 1
    finally:
        undo()


def test_a_failed_migration_changes_nothing():
    saved = fresh_db("rollback.db")
    real = payday.MIGRATIONS

    def half_done(db):
        db.execute("ALTER TABLE invoices ADD COLUMN note TEXT")
        raise RuntimeError("the rest of the step did not happen")

    payday.MIGRATIONS = real + ((99, "half done", half_done),)
    try:
        db = payday.connect()
        try:
            payday.migrate(db)
            assert False, "a failing step must raise, not be recorded as done"
        except RuntimeError:
            pass
        finally:
            db.close()
    finally:
        payday.MIGRATIONS = real
    try:
        assert 99 not in [r[0] for r in rows("SELECT version FROM schema_version")]
        assert "note" not in columns_of("invoices")  # the ALTER went back with the failed step
    finally:
        payday.app.config["DB"] = saved


def test_a_postgres_export_is_a_current_database():
    """export_postgres builds the SQLite file from schema.sql, which is version 1, so it must then apply the
    migrations; otherwise the backup opens with an old shape. Postgres itself is not needed: the source is a stand-in
    that answers the same three calls, which is enough to check the file that comes out."""
    import sqlite3

    class Source:
        class conn:  # export_postgres sets these two on the connection before reading
            isolation_level = None
            read_only = False

        columns = {"users": ["id", "email", "password_hash", "name", "time_zone", "created_at"]}
        values = {"users": [(1, "owner@example.com", "not-a-real-hash", "", "Asia/Kolkata", "2026-01-01T00:00:00+00:00")]}

        def execute(self, sql):
            table = sql.split("FROM ")[1].split()[0]
            index = {c: i for i, c in enumerate(self.columns.get(table, []))}
            found = [payday.Row(index, r) for r in self.values.get(table, [])]
            return type("Result", (), {"fetchall": lambda _self: found})()

        def close(self):
            pass

    real_connect = payday.connect
    payday.connect = Source
    out = sqlite3.connect(os.path.join(tempfile.mkdtemp(), "from-postgres.db"))
    try:
        payday.export_postgres(out)
    finally:
        payday.connect = real_connect
    try:
        assert [r[0] for r in out.execute("SELECT version FROM schema_version ORDER BY version")] == \
               [1] + [v for v, _, _ in payday.MIGRATIONS]
        assert out.execute("SELECT email FROM users").fetchall() == [("owner@example.com",)]  # the rows came across
    finally:
        out.close()


def test_postgres_web_server_refuses_to_start_without_a_secret_key():
    import subprocess
    import sys
    env = {k: v for k, v in os.environ.items() if k not in ("SECRET_KEY", "TEST_DATABASE_URL")}
    env["DATABASE_URL"] = "postgresql://nobody@nowhere.invalid/payday"
    r = subprocess.run([sys.executable, "-c", "import app"], env=env, capture_output=True, text=True, timeout=60,
                       cwd=os.path.dirname(os.path.abspath(__file__)))
    assert r.returncode != 0 and "set SECRET_KEY" in r.stderr


def test_tests_never_use_an_exported_database_url():
    assert payday.DATABASE_URL in ("", os.environ.get("TEST_DATABASE_URL", ""))


def test_signed_in_pages_are_not_cached_and_scripts_need_the_nonce():
    c = client()
    r = c.get("/dashboard")
    assert r.headers["Cache-Control"] == "no-store"
    csp = r.headers["Content-Security-Policy"]
    assert "default-src 'self'" in csp and "script-src 'self' 'nonce-" in csp
    nonce = re.search(r'<script nonce="([^"]+)"', r.get_data(as_text=True)).group(1)
    assert f"'nonce-{nonce}'" in csp  # the one inline script is allowed, nothing else is
    assert "no-store" not in c.get("/static/style.css").headers.get("Cache-Control", "")
    assert c.get("/sw.js").headers["Cache-Control"] == "no-cache"
    # No app endpoint should ever let an authenticated page be reused from the cache.
    assert c.get("/invoices").headers["Cache-Control"] == "no-store"


def test_names_and_descriptions_are_capped_on_the_server():
    _, errors = payday.parse_invoice({**GOOD, "client_name": "N" * 121})
    assert "client_name" in errors
    _, errors = payday.parse_invoice({**GOOD, "description": "D" * 201})
    assert "description" in errors
    _, errors = payday.parse_invoice({**GOOD, "client_email": "a" * 250 + "@example.com"})
    assert "client_email" in errors
    v, errors = payday.parse_invoice({**GOOD, "client_name": "N" * 120, "description": "D" * 200})
    assert not errors  # the limit itself is allowed


def test_a_paid_invoice_keeps_its_file():
    c = client("paidfile@example.com")
    upload(c, "/invoices/new", PDF, "kept.pdf", client_name="Keep me")
    inv = rows("SELECT id FROM invoices WHERE client_name='Keep me'")[0][0]
    assert post(c, f"/invoices/{inv}/paid").status_code == 302
    page = c.get(f"/invoices/{inv}").get_data(as_text=True)
    assert f"/invoices/{inv}/file/delete" not in page  # no Remove button once the invoice is settled
    post(c, f"/invoices/{inv}/file/delete")  # and the route refuses it too
    assert stored_file(inv)["filename"] == "kept.pdf"


def test_the_server_header_does_not_name_the_stack():
    c = client()
    assert c.get("/dashboard").headers["Server"] == "PayDay"


def test_first_visitor_cannot_claim_a_public_instance():
    saved = fresh_db("public.db")
    os.environ["PAYDAY_BASE_URL"] = "https://payday.example.org"
    try:
        db = payday.connect()
        try:
            assert payday.may_sign_in(db, "stranger@ex.com") is False
        finally:
            db.close()
        assert payday.public_deployment() is True
    finally:
        os.environ.pop("PAYDAY_BASE_URL", None)
        payday.app.config["DB"] = saved
    assert payday.public_deployment() is False  # a laptop still lets the first person in


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            if getattr(fn, "skip", False):
                print("skip", name, "(checks the SQLite file; this run uses Postgres)")
                continue
            fn()
            print("ok", name)
