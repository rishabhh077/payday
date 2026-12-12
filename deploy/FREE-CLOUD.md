# Putting PayDay online for free, with no card

This runs PayDay on three free services, none of which asks for a card:

- **Neon** keeps the data (a Postgres database).
- **Render** runs the website. On the free plan it sleeps after 15 minutes without visitors, and the next visit takes up to a minute to wake it.
- **GitHub Actions** sends the reminders every 15 minutes, even while the website sleeps.

Email goes through **Brevo**, also free.

Free plans change. If any of these asks for a card when you sign up, stop there and look for another option before going on.

**Secrets go only into Neon, Render, Brevo and GitHub.** Never paste a connection address, key or password into a chat, an issue or a commit.

## 1. The database: Neon

1. Sign up at [neon.com](https://neon.com) with your GitHub account.
2. Create a project named `payday`. For the region, choose **Asia Pacific (Singapore)**, the same region Render will use.
3. Open **Connect** and copy the connection string. It looks like `postgresql://user:password@ep-....neon.tech/neondb?sslmode=require`. Keep it somewhere private for steps 3 and 4.

PayDay creates its tables by itself the first time it starts.

## 2. Email: Brevo

1. Sign up at [brevo.com](https://www.brevo.com).
2. Add and verify the address your reminders will come from (Senders, Domains & Dedicated IPs, then Senders). This becomes `SMTP_FROM`.
3. Create an **API key** (SMTP & API, then API Keys). It starts with `xkeysib-`. This becomes `BREVO_API_KEY`. Use an API key, not an SMTP key: PayDay talks to Brevo over https, which works even where email ports are blocked.

## 3. The reminder job: GitHub secrets

This needs **admin** access to the repository. Only the owner (or an admin) can add secrets.

1. In the repository, open Settings, then Secrets and variables, then Actions.
2. Under **Secrets**, add:
   - `DATABASE_URL`: the Neon connection string
   - `BREVO_API_KEY`: the Brevo API key
   - `SMTP_FROM`: the verified sender address
3. Under **Variables**, add `PAYDAY_SEND_TO_CLIENTS` with the value `0` (test mode: every reminder goes to the account owner's own address).
4. Open the Actions tab, choose **reminders**, and click **Run workflow** once to check it. It should finish green.

Secrets stay hidden even in a public repository: they are not shown in logs, and other people's copies of the repository don't get them.

From now on the job runs at 7, 22, 37 and 52 minutes past every hour. GitHub can run it a few minutes late.

## 4. The website: Render

1. Sign up at [render.com](https://render.com) with your GitHub account.
2. Create the website one of two ways:
   - **If you are an admin of the repository:** New, then Blueprint, pick the PayDay repository, and Render reads `render.yaml`. It asks for the values marked "sync: false" and generates `SECRET_KEY` itself. New commits to `main` deploy automatically.
   - **Otherwise:** New, then Web Service, then "Public Git Repository", and paste `https://github.com/rishabhh077/payday`. Choose language **Docker**, region **Singapore**, instance type **Free**, and add the settings below yourself. With this way, you deploy new versions by hand ("Manual Deploy").
3. The settings (Environment):

   | Key | Value |
   |---|---|
   | `DATABASE_URL` | the Neon connection string |
   | `SECRET_KEY` | click "Generate" (Blueprint does this for you). Never change it later, or everyone is signed out |
   | `PAYDAY_HTTPS` | `1` |
   | `PAYDAY_SCHEDULER` | `1` |
   | `PAYDAY_SIGNUP_EMAILS` | your own email, then anyone else allowed to join, separated by commas |
   | `BREVO_API_KEY` | the Brevo API key |
   | `SMTP_FROM` | the verified sender address |
   | `PAYDAY_SEND_TO_CLIENTS` | `0` |
   | `PAYDAY_BASE_URL` | leave empty for now |

4. Create it and wait for the first deploy. Render shows your address, such as `https://payday-abcd.onrender.com`.
5. Set `PAYDAY_BASE_URL` to that address (with `https://`, nothing after it) and save. Render deploys again.
6. Open `https://payday-abcd.onrender.com/health`. It should show `{"ok": true}`. The first visit after a quiet spell can take up to a minute.

## 5. Sign in

Open your address, type your email, and use the code that arrives. The first account is yours. Then open Settings and follow "Install PayDay as an app" on your phone.

## 6. The sign-in buttons (optional)

These are the same steps as in [DEPLOY.md](DEPLOY.md), step 7, with your Render address as `PAYDAY_BASE_URL`. For example, the Google callback is `https://payday-abcd.onrender.com/auth/google/callback`. Put each client ID and secret into Render's Environment settings.

## 7. Backups

- **Recent mistakes:** Neon keeps a short history (6 hours on the free plan when this was written). In Neon, Branches, then Restore, you can wind the database back to a moment in that window.
- **Your own copy:** on your Mac, in the PayDay folder, run these to save the whole database as one SQLite file. The first line asks for the connection string without showing it or saving it in your history:

  ```bash
  read -s DATABASE_URL; export DATABASE_URL
  ```

  ```bash
  .venv/bin/python app.py backup payday-backup-$(date +%F).db
  ```

  Do it weekly, and keep the files somewhere private: they hold people's emails and invoices. Never commit them or upload them to GitHub. The file opens with any SQLite tool, and PayDay itself can run on it locally.

## 8. Keeping the reminder job alive

GitHub turns off scheduled jobs in a repository that has had no commits or other activity for 60 days. When that happens, PayDay's dashboard shows "reminders are more than an hour late". Turn the job back on in the Actions tab ("reminders", then "Enable workflow").

If a reminder fails to send, that run shows red in the Actions tab, and GitHub may email the repository's owner. The dashboard also shows the failure and its reason.

### Keeping the website awake (optional)

The "keep-awake" job opens your site's stylesheet every 10 minutes, so it never falls asleep and nobody waits a minute for it to start. It skips `/health` on purpose: that page reads the database, and Neon's free plan has a monthly compute allowance that is used only while the database is awake. To turn it on:

1. Add a repository **variable** (Settings, then Secrets and variables, then Actions, then Variables) named `PAYDAY_BASE_URL` with your Render address, the same value as in Render. Without that variable the job does nothing.
2. In Render's Environment settings, change `PAYDAY_SCHEDULER` to `0`. A site that never sleeps would otherwise check the database for due reminders every 10 minutes, keeping Neon awake all day. The GitHub "reminders" job already sends them every 15 minutes. Put it back to `1` if you turn keep-awake off.

- Render's free plan gives 750 hours a month. One site awake all month uses about 744, so this works for **one** free Render service on your account, not two.
- GitHub sometimes starts scheduled jobs late, so the site may still nap now and then.
- A red "keep-awake" run means the site did not answer for several minutes: check Render's Logs.
- To let the site sleep again, delete `.github/workflows/keep-awake.yml` or press "Disable workflow" on the Actions page. The same 60-day rule above applies to this job.

## Opening sign-up to everyone (optional)

By default only the emails in `PAYDAY_SIGNUP_EMAILS` can create an account. Set `PAYDAY_SIGNUP_OPEN` to `1` in Render's Environment settings to let anyone join with an emailed code (or Google, Microsoft or Yahoo, if you set those up). Each person sees only their own invoices. Set it back to `0` (or delete it) to close sign-up again: people who already have an account stay in.

Before you turn it on:

- **Every email goes out from your sender address and shares one email quota.** Brevo's free plan sends about 300 a day for everyone together. Each new person's codes and every client reminder count. Get a custom sender domain first (the GitHub Student Pack includes one), or Gmail's spam filters will hold back mail from a Gmail sender.
- **Limits built in:** one email address can ask for 5 codes an hour, one connection can ask for 10 an hour whatever the addresses, each code allows 5 tries, and while sign-up is open, all emails together can ask for 60 codes an hour. Past that, people see "very busy" and try again later. This stops one person from using up the daily quota, but it also means a busy hour can lock out genuine newcomers.
- **You are holding other people's clients' emails and invoices.** There is no way yet for someone to delete their own account, and only the database owner (you) can remove one.
- **Free-tier room:** invoice files are stored in the Neon database (0.5 GB free), so many users with big PDFs will fill it.

## 9. Going live with clients

When test emails to your own address look right, set `PAYDAY_SEND_TO_CLIENTS` to `1` in **both** places: Render's Environment settings and the GitHub variable. Start with one invoice whose client email is an address you own.

## Hosting on Vercel instead of Render

Import the repository at vercel.com (Hobby plan, free). `vercel.json` places it in Singapore, next to the database.

1. In Settings, then Environment Variables, add `DATABASE_URL`, `SECRET_KEY`, `BREVO_API_KEY`, `SMTP_FROM`, `PAYDAY_HTTPS=1`, `PAYDAY_SEND_TO_CLIENTS`, `PAYDAY_SIGNUP_EMAILS`, `PAYDAY_BASE_URL` (your `https://...vercel.app` address) and `CRON_SECRET` (a long random text). Redeploy. Leave `PAYDAY_SCHEDULER` unset: nothing keeps running between requests.
2. Reminders: at [cron-job.org](https://cron-job.org) (free), call `https://your-address.vercel.app/tasks/send-reminders` every 10 minutes with the request header `Authorization: Bearer <CRON_SECRET>`. It answers `{"sent": 0, "failed": 0}`. Vercel's own daily timer in `vercel.json` is only a backup.
3. On Vercel an attached invoice file can be at most 3 MB.

## What is different from the Oracle setup

- There is no always-on server, so there is nothing to keep updated or patch.
- The site sleeps when idle: the first visit after a quiet spell is slow, unless the keep-awake job is on (step 8).
- Reminders come from GitHub, every 15 minutes, sometimes a few minutes late.
- The backup is a command you run on your Mac, not a nightly job.
