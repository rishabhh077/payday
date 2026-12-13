# Putting PayDay online with Oracle Cloud (free)

This puts PayDay on a free Oracle Cloud server with its own https address, real email and the Google, Microsoft and Yahoo sign-in buttons. It takes an afternoon the first time. Everything here is free.

You do the account and console steps; nobody can do those for you. Oracle's screens change from time to time, so a button may have a slightly different name than written here.

What you end up with:

- One small server that is always on. It runs PayDay and Caddy, which gives it https.
- A web address such as `https://payday-yourname.duckdns.org`.
- Daily backups, with a copy off the server.

## 1. Make the Oracle Cloud account

1. Sign up at [oracle.com/cloud/free](https://www.oracle.com/cloud/free/). Oracle asks for a card to check you are a real person; the Always Free resources do not charge it. Some debit and prepaid cards are refused.
2. **Choose your home region carefully.** It cannot be changed, and the free servers are only in your home region. Pick one near you (for India: Mumbai or Hyderabad).
3. **Recommended: upgrade to "Pay As You Go"** (Billing, then Upgrade). It still costs nothing while you stay inside the Always Free limits, and Oracle does not reclaim idle servers on these accounts. Free-only accounts can have a server taken back if it sits nearly idle for a week, and PayDay is idle most of the time. Daily backups (step 9) protect your data either way.

## 2. Create the server

In the Oracle console: Compute, then Instances, then Create instance.

1. **Image:** Canonical Ubuntu 24.04.
2. **Shape:** Ampere, `VM.Standard.A1.Flex`, 1 OCPU and 6 GB memory. This is well inside the free 4 OCPU / 24 GB.
3. **Networking:** keep the default new network, and assign a public IPv4 address. If you can, make it a **reserved** public IP (Networking, then IP Management) so the address never changes.
4. **SSH keys:** let Oracle generate a key pair and download the private key, or paste your own public key. You need this to log in.
5. **Boot volume:** the default (about 50 GB) is plenty.
6. Create it, and note its public IP address.

If Oracle says it is "out of capacity", try again later or pick a different availability domain. Free Ampere servers are popular.

## 3. Open ports 80 and 443

Two separate firewalls block web traffic. Open both.

1. **Oracle's firewall:** Networking, Virtual cloud networks, your network, Security Lists, Default Security List, Add Ingress Rules. Add two rules with source `0.0.0.0/0`, IP protocol TCP, destination ports `80` and `443`.
2. **The server's own firewall** (Oracle's Ubuntu images block these ports too). Log in first:

   ```bash
   ssh -i path/to/your-private-key ubuntu@YOUR_SERVER_IP
   ```

   Then on the server:

   ```bash
   sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 80 -j ACCEPT
   sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 443 -j ACCEPT
   sudo netfilter-persistent save
   ```

## 4. Get a web address

Free with [DuckDNS](https://www.duckdns.org): sign in, add a subdomain such as `payday-yourname`, and set its IP to your server's public IP. Your address is then `payday-yourname.duckdns.org`.

If you have a domain of your own (for example from the GitHub Student Pack), add an `A` record pointing at the server's IP instead.

Wait until `ping payday-yourname.duckdns.org` shows your server's IP before going on. Caddy needs the address to work to get the https certificate.

## 5. Install Docker and get PayDay

On the server:

```bash
sudo apt update && sudo apt install -y docker.io docker-compose-v2 git
```

```bash
sudo usermod -aG docker ubuntu
```

Log out and back in (so the group change applies), then:

```bash
git clone https://github.com/rishabhh077/payday.git ~/payday
```

```bash
cp ~/payday/deploy/.env.example ~/payday/deploy/.env && chmod 600 ~/payday/deploy/.env
```

Open `~/payday/deploy/.env` (`nano ~/payday/deploy/.env`) and fill it in as you go through steps 6 and 7. Start with `PAYDAY_DOMAIN`, `PAYDAY_BASE_URL` and `PAYDAY_SIGNUP_EMAILS` (your own email first).

## 6. Set up email

The server sends reminders and sign-in codes by email. Pick one:

- **Brevo (recommended, free plan of about 300 emails a day):** create an account at [brevo.com](https://www.brevo.com), verify a sender address (Senders & IP), then open SMTP & API and create an SMTP key. Put `smtp-relay.brevo.com`, your SMTP login, the key and your verified sender into `SMTP_HOST`, `SMTP_USER`, `SMTP_PASSWORD` and `SMTP_FROM`.
- **Gmail (about 500 a day, fine for testing):** `SMTP_HOST=smtp.gmail.com`, your Gmail address as `SMTP_USER`, and a Google app password as `SMTP_PASSWORD`.

Keep `PAYDAY_SEND_TO_CLIENTS=0` for now. Reminders then go only to your own address, marked "[PayDay test]".

For more than a handful of clients, send from a domain you own and set up SPF, DKIM and DMARC in your email provider's settings, so reminders don't land in spam.

## 7. Turn on the sign-in buttons

Each is optional. Without them, everyone can still sign in with an emailed code. For each one you set up, copy its client ID and secret into `deploy/.env`.

Your callback addresses are your `PAYDAY_BASE_URL` followed by:

| Provider | Callback address |
|---|---|
| Google | `/auth/google/callback` |
| Microsoft | `/auth/microsoft/callback` |
| Yahoo | `/auth/yahoo/callback` |

For example: `https://payday-yourname.duckdns.org/auth/google/callback`.

**Google** ([console.cloud.google.com](https://console.cloud.google.com)):

1. Create a project.
2. Google Auth Platform (or "OAuth consent screen"): External audience, app name PayDay, your email as support contact. Leave it in **Testing**, and add every person who will use PayDay under Test users. Google only lets listed test users in until an app is verified, and verification isn't needed for a small group. While in Testing, Google shows people a "Google hasn't verified this app" screen the first time; they click Continue. That is expected, not broken.
3. Clients (or Credentials), Create client, "Web application". Under Authorized redirect URIs add your Google callback address.
4. Copy the client ID and secret into `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET`.

**Microsoft** ([portal.azure.com](https://portal.azure.com), the free account is enough):

1. Microsoft Entra ID, App registrations, New registration.
2. Supported account types: **Personal Microsoft accounts only**. PayDay only accepts personal accounts (Outlook, Hotmail, Live); work and school accounts use the emailed code.
3. Redirect URI: platform "Web", your Microsoft callback address.
4. Certificates & secrets, New client secret. Copy its **Value** (not its ID) into `MICROSOFT_CLIENT_SECRET`, and the Application (client) ID into `MICROSOFT_CLIENT_ID`. Secrets expire: note the date and make a new one before it does.

**Yahoo** ([developer.yahoo.com](https://developer.yahoo.com), My Apps):

1. Create an app. Redirect URI: your Yahoo callback address.
2. Under API permissions, choose OpenID Connect Permissions with **Email** and **Profile**.
3. Copy the client ID and secret into `YAHOO_CLIENT_ID` and `YAHOO_CLIENT_SECRET`.

## 8. Start PayDay

```bash
cd ~/payday/deploy && docker compose up -d --build
```

The first start takes a few minutes. Then check:

```bash
curl https://payday-yourname.duckdns.org/health
```

It should answer `{"ok": true}`. Open the address in your browser, sign in with your own email, and you are the first account.

If it doesn't work, `docker compose logs caddy` shows certificate problems (usually step 3 or 4), and `docker compose logs payday` shows app problems.

`PAYDAY_PROXIES` (already `1` in `compose.yaml`, for Caddy) is how many proxies add to `X-Forwarded-For`, so the sign-in code limit counts each visitor. Leave it unset if PayDay is reachable without a proxy, or anyone could forge their address.

## 9. Back up every day

```bash
crontab -e
```

Add this line (3:15 every morning):

```
15 3 * * * /home/ubuntu/payday/deploy/backup.sh >> /home/ubuntu/payday-backup.log 2>&1
```

Backups land in `~/payday-backups` and are kept there for 14 days. That folder is on the same server, so also copy it somewhere else:

- **Oracle Object Storage (20 GB free):** create a bucket, create a Customer Secret Key under your profile, install rclone (`sudo apt install -y rclone`), run `rclone config` to add an "S3, Oracle" remote with that key, then set `BACKUP_REMOTE=yourremote:yourbucket` in `deploy/.env`. Each night's backup is then also copied there and kept 30 days. The copy only ever adds files, so a new or broken server can't wipe the backups stored there. (rclone's menu names may differ slightly between versions; look for the S3-compatible option for Oracle Object Storage.)
- **Or your laptop, now and then:** `scp -r -i path/to/your-private-key ubuntu@YOUR_SERVER_IP:payday-backups ./`

Never put backups in a GitHub repository, even a private one: they contain people's emails and invoices.

Try a restore once, so you know it works. PayDay is stopped while the file is replaced, so nothing writes to it halfway:

```bash
cd ~/payday/deploy && docker compose stop payday
```

```bash
docker compose run --rm --no-deps -u root -v ~/payday-backups:/restore:ro payday sh -c 'cp /restore/payday-2026-12-07.db /data/payday.db && chown payday:payday /data/payday.db && rm -f /data/payday.db-journal'
```

```bash
docker compose start payday
```

Use the date of the backup you want. If the key file was lost too, add `cp /restore/payday.db.key /data/payday.db.key && chown payday:payday /data/payday.db.key && ` to the start of the quoted command; without it everyone just has to sign in again.

## 10. Watch that it stays up

Make a free account at [uptimerobot.com](https://uptimerobot.com) and add an HTTP(s) monitor for `https://payday-yourname.duckdns.org/health`. It emails you if PayDay goes down.

If your server's address isn't reserved (step 2), also add the DuckDNS updater to cron:

```
*/10 * * * * /home/ubuntu/payday/deploy/duckdns.sh >/dev/null 2>&1
```

## 11. Install it on your phone

Open the address in your phone's browser and follow Settings, "Install PayDay as an app".

## Going live with clients

When test emails to yourself look right, set `PAYDAY_SEND_TO_CLIENTS=1` in `deploy/.env` and run `docker compose up -d` again. Start with an address you own on one invoice.

## Updating PayDay

```bash
cd ~/payday && git pull && cd deploy && docker compose up -d --build
```

Your data lives in the `payday-data` volume and survives updates.
