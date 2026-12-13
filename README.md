# PayDay

A late-invoice reminder tool for freelancers. It stores each invoice, will send a polite reminder before and after the due date, and shows what is still unpaid.

## Status

Built in six phases. **All six phases are done.** Phase 1 added the database and the invoice pages. Phase 2 added accounts: sign up, sign in, and sign out, with each user seeing only their own invoices. Phase 3 added reminders: records are created and logged automatically. Phase 4 sends them as real email over SMTP, to your own address only. Phase 5 added safety: failed sends retry, and failures show on a dashboard. Phase 6 added polish: a settings page, editable reminder text, a manual "Send reminder now", and a Docker setup. Phase 7 replaced passwords with sign-in through Google, Microsoft, Yahoo or an emailed code. Phase 8 lets you attach the invoice file to every reminder. Phase 9 makes PayDay installable as an app. Phase 10 adds a kit and a guide for putting it online on Oracle Cloud's free tier. Phase 11 adds a no-card free setup: Postgres on Neon, the website on Render, reminders from GitHub Actions and email through Brevo.

Notes on reminders:

- Saving an open invoice creates two reminder records: 3 days before the due date and 1 day after, both at 10:00 in the user's time zone.
- Changing the due date moves the pending reminders. Marking an invoice paid or archiving it cancels them. Deleting it removes them.
- A "before due" reminder whose time has already passed is not created. An "after due" reminder is always created, so an invoice entered already overdue gets one as soon as sending exists.
- Every create, reschedule and cancel is written to the log, and each invoice page lists its reminders. 

Notes on sending:

- **Test mode is the default.** Every message goes to the account owner's own address, never the client's. It is marked "[PayDay test]" and names the client it would have gone to.
- Every reminder ends with a line telling the client they can reply to stop getting reminders. Stopping is done by hand: mark the invoice paid or archive it.
- **The invoice itself can go with every reminder.** On the invoice form, attach a PDF, PNG or JPG of up to 5 MB. PayDay checks it really is one of those (by its contents, not its name), keeps it with the invoice, shows it on the invoice page, and attaches it to every reminder, scheduled or sent by hand. Choosing a new file replaces the old one; deleting the invoice deletes the file. Files are stored inside the database, so backups include them.
- **Sending to clients is opt-in.** Set `PAYDAY_SEND_TO_CLIENTS=1` (only that exact value) and reminders go to each invoice's client email, with the freelancer's address as the reply-to and no test marks. The Settings page shows which mode is on. Before turning it on: check the wording on the Settings page, send yourself a few tests first, and for more than a handful of clients use a domain you own with SPF and DKIM set up at your email provider, so messages do not land in spam. Gmail sends from your Gmail address and has daily sending limits.
- Set these environment variables: `SMTP_HOST`, `SMTP_PORT` (default 587), `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM` (defaults to `SMTP_USER`), `SMTP_SECURITY` (`starttls` by default, or `ssl`, or `none`). For Gmail use `smtp.gmail.com` and an app password.
- Due reminders are sent by a background job inside the app when `PAYDAY_SCHEDULER=1` is set (the Docker image sets it). It runs every 10 minutes, or every `PAYDAY_SEND_EVERY_MINUTES`. Without it, run `.venv/bin/python app.py send-reminders` from cron or launchd.
- If the job was down and a "before due" reminder is found after the due date, it is cancelled with a note instead of sent, since "due in 3 days" would be wrong. The "after due" reminder still goes.
- A reminder is sent only if it is pending, its time has come and the invoice is still open. Each one is claimed before sending, so overlapping runs cannot send it twice.
- Every send attempt, successful or not, is logged with its time, the address it went to, and any error. The invoice page lists them under "Send history", newest first. History starts from the moment this was added; earlier sends have no entries.
- A failed send is tried again an hour later, up to 3 attempts in all. After the third failure the reminder is marked `failed`, with the error shown on the invoice page and on the dashboard. Marking the invoice paid or archiving it stops any retries.
- "Send reminder now" works once per invoice per hour. It is also refused within an hour of any reminder going out for that invoice, so a double-click never sends twice.
- If PayDay stops in the middle of sending (a crash or a restart), that reminder is never resent automatically. It shows on the dashboard as "may not have gone out", so you can check your Sent folder and resend by hand.
- The run prints how many attempts failed. It exits with an error code when any did, so cron can alert you.
- The dashboard (the page you land on after signing in) lists reminders that failed for good, the overdue invoices, and your unpaid and overdue totals.
- With no SMTP settings, every due reminder fails with "SMTP is not configured" and ends up `failed` after 3 attempts. Set the variables before the first run.

Notes on accounts:

- A paid or archived invoice can be reopened from its page. Cancelled reminders come back; reminders already sent stay sent.
- **No passwords.** People sign in with Google, Microsoft (personal Outlook, Hotmail and Live accounts) or Yahoo, or with a 6-digit code emailed to them, which works with any email address. The first sign-in creates the account, if the invite rules allow it.
- Every page needs sign-in except the sign-in pages and `/health`.
- Emailed codes work once, for 10 minutes. Five wrong tries end a code, and the newest code replaces older ones. Each email can ask for at most 5 codes an hour, and one connection can ask for at most 10 codes an hour, whatever the addresses used. Codes are only sent to existing accounts and invited emails; the next page looks the same either way, so it does not reveal who has an account.
- Working locally without email: start the development server with `PAYDAY_DEV_CODES=1 .venv/bin/python app.py` and the code is shown on the page instead of emailed. It is off unless you set it, and it never works on a real server (Docker or gunicorn).
- Work and school Microsoft accounts can claim any email address without proving it, so only personal Microsoft accounts get the button; work accounts use an emailed code.
- **Signed in somewhere you shouldn't be?** Settings has "Sign out everywhere else".
- **Turning on Google, Microsoft or Yahoo:** set `PAYDAY_BASE_URL` to the public address (for example `https://payday.example.org`), then `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` (likewise `MICROSOFT_...` and `YAHOO_...`). Register `PAYDAY_BASE_URL/auth/google/callback` (and `/auth/microsoft/callback`, `/auth/yahoo/callback`) as the callback address with each provider. A button only appears once its provider is set up.
- Dates use the signed-in user's time zone (default Asia/Kolkata).

Notes on settings and reminder text:

- **Settings** holds your name (it signs each reminder), your time zone (reminders go out at 10:00 there), and the two reminder texts. Changing the time zone moves the pending reminders to 10:00 in the new zone.
- Each text can use `{client_name}`, `{amount}`, `{currency}` and `{due_date}`. Any other `{word}` is refused when you save. Below each box you see how it reads for an example invoice. Clear a box to go back to the default wording.
- **Send reminder now** (on an open invoice) sends one straight away, logged like the others, and shown in the invoice's reminder list as "Manual". It uses the "before" wording until the due date has passed, and the "after" wording from then on. A failed manual send is retried like any other.
- While PayDay is in test mode, every email, manual ones included, goes to your own address and not the client's.

## Put it online

**For free with no card:** [deploy/FREE-CLOUD.md](deploy/FREE-CLOUD.md) runs PayDay on Neon (a free Postgres database), Render (the website, which sleeps when idle) and GitHub Actions (sends reminders every 15 minutes), with email through Brevo. PayDay uses Postgres whenever `DATABASE_URL` is set, and SQLite otherwise, so your Mac and the tests need nothing new. With `DATABASE_URL` set, `SECRET_KEY` must be set too. `BREVO_API_KEY` sends through Brevo's web API instead of SMTP.

**On a server of your own:** [deploy/DEPLOY.md](deploy/DEPLOY.md) walks through running PayDay for free on an Oracle Cloud server: the server, opening its ports, a free web address, email, the Google, Microsoft and Yahoo sign-in apps, https, daily backups and uptime checks. The files it uses are in `deploy/`: `compose.yaml` (PayDay plus Caddy for https), `Caddyfile`, `.env.example` (every setting, to copy to `deploy/.env`, which is never committed), `backup.sh` and `duckdns.sh`.

## Install it as an app

PayDay is an installable web app: once it is online over https, people can add it to their phone or computer and it opens in its own window with its own icon. Settings explains how for each device: Share, then "Add to Home Screen" on iPhone; "Install app" in Chrome's menu on Android; the install icon in the address bar on a computer.

- The app needs the internet. Without it, it shows a "No connection" page. Reminders keep going out, because the server sends them, not the device.
- The service worker (`/sw.js`) only stores that offline page. It never stores invoices or any signed-in page, so nothing private stays on a shared device.
- The icons are in `static/icons/`. `icon-source.html` is what they were drawn from; render it at 512 x 512 in a browser to change them.

## Run it

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python app.py
```

Then open http://localhost:5055. The database is one file, `payday.db`, created on first run.

## Test it

```bash
.venv/bin/python tests.py
```

## Desktop app (Mac)

PayDay can run as a menu bar app on one Mac, with no server and no sign-in. It serves the site on `127.0.0.1:5057`, so only this computer can reach it, and opens it in your browser.

- **Build it:** run `deploy/build-mac.sh` on a Mac with Python 3 (3.13 if you have it). It makes `dist/PayDay.app`; drag that to Applications.
- **First open:** the app is unsigned. If macOS blocks it, open System Settings, then Privacy & Security, and choose "Open Anyway" (on older macOS, right-click the app and choose Open).
- **Use it:** click "PayDay" in the menu bar, then "Open PayDay". Each click signs your browser in with a link that works once, for 60 seconds. "Quit" stops it. Opening the app a second time just opens the browser again.
- **Your data** is in `~/Library/Application Support/PayDay/`. To back it up, quit PayDay and copy that whole folder. The log is `~/Library/Logs/PayDay/payday.log`.
- **This version sends no reminders.** It keeps your invoices and their reminder dates, and they stay pending until email setup arrives in a later version. "Send reminder now" fails with "SMTP is not configured" until then. Once sending arrives, reminders will only go out while PayDay is running, and a "3 days before" reminder found after the due date is cancelled.

## Deploy it

PayDay needs one process for the website and one job that sends reminders. The database is a single SQLite file, so run one copy of the app.

```bash
docker build -t payday .
docker run -d --name payday -p 8000:8000 -v payday-data:/data \
  -e PAYDAY_SIGNUP_EMAILS=you@example.com -e PAYDAY_HTTPS=1 \
  -e SMTP_HOST=smtp.gmail.com -e SMTP_USER=you@gmail.com -e SMTP_PASSWORD=your-app-password \
  payday
```

- The key that signs sign-in cookies is created on first start, next to the database (`/data/payday.db.key` in Docker), and kept across restarts. You can set `SECRET_KEY` instead; keep it the same between runs, or everyone is signed out on each restart. `PAYDAY_HTTPS=1` marks the session cookie secure; only set it when the site is served over https (put a reverse proxy such as Caddy or nginx in front for that).
- The database lives in the `payday-data` volume.
- `/health` answers `{"ok": true}` without sign-in when the app and its database are working. Point a free uptime checker at it so you hear when the site is down.
- Every page tells browsers not to let other sites frame it, and with `PAYDAY_HTTPS=1` to use https only.
- Reminders are sent by the app itself every 10 minutes, so no cron is needed. Run one copy of the container.

Without Docker: `pip install -r requirements.txt`, then `PAYDAY_SCHEDULER=1 gunicorn --bind 0.0.0.0:8000 --workers 2 app:app`.

### Back up and restore

Everything is in one SQLite file, so a backup is one file. `python app.py backup <file>` takes a consistent copy while the app is running, writes it to a temporary file first and then moves it into place, so a crash never damages the previous backup. It will not overwrite the live database.

- Docker, nightly from the host's cron: `docker exec payday python app.py backup /data/backup.db && docker cp payday:/data/backup.db /somewhere/off/the/volume/payday-$(date +\%F).db`. (Cron treats a bare `%` as a newline, so in a crontab it needs the backslash, as here; in a script write plain `%`.) A copy left inside the volume does not protect you if the volume is lost; keep one somewhere else.
- Without Docker: `.venv/bin/python app.py backup ~/payday-backup.db`.
- Restore: stop the app, put the backup in place as `payday.db`, delete any `payday.db-journal` next to it (a leftover one from a crash could be replayed onto the restored file), and start it again. In Docker:

  ```bash
  docker stop payday && docker run --rm --user root -v payday-data:/data -v "$PWD":/restore payday \
    sh -c 'cp /restore/payday-YYYY-MM-DD.db /data/payday.db && chown payday /data/payday.db && chmod 600 /data/payday.db && rm -f /data/payday.db-journal' \
    && docker start payday
  ```

  This copies as root and hands the file to the `payday` user, so the app can write to it. (`docker cp` would also work but can leave the file owned by root.) The Docker restore is untested; try it once on a spare volume before you need it.
- The key that signs sign-in cookies sits next to the database as `payday.db.key`. Back it up too (`docker cp payday:/data/payday.db.key /somewhere/off/the/volume/`), or everyone is signed out after a restore. The key is created once, so a one-off copy is enough. Restore it the same way as the database: next to it as `payday.db.key`, owned by `payday` (and `chmod 600`).
