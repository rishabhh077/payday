#!/bin/sh
# Keeps your DuckDNS name pointing at this server. Only needed if the server's public address can change
# (Oracle: unless you made it a "reserved" public IP). Cron, every 10 minutes:
#   */10 * * * * /home/ubuntu/payday/deploy/duckdns.sh >/dev/null 2>&1
set -eu
cd "$(dirname "$0")"
domain=$(grep -E '^DUCKDNS_DOMAIN=' .env | cut -d= -f2-)
token=$(grep -E '^DUCKDNS_TOKEN=' .env | cut -d= -f2-)
curl -fsS "https://www.duckdns.org/update?domains=$domain&token=$token&ip="
