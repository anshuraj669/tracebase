#!/usr/bin/env bash
# Runs ON THE SERVER, started by .github/workflows/deploy.yml after the code was copied to ~/tracebase.
#
#   printf '%s\n%s\n%s\n%s\n' "$GOOGLE_CLIENT_ID" "$ADMIN_EMAILS" "$GITHUB_CLIENT_ID" "$GITHUB_CLIENT_SECRET" \
#     | sudo bash ~/tracebase/deploy/remote-deploy.sh
#
# The settings come on stdin, one per line, never on the command line (where `ps` would show them); an empty line
# keeps what the server has. It:
#   1. backs up the database volume (keeps the last 7 backups)
#   2. sets GOOGLE_CLIENT_ID / ADMIN_EMAILS / GITHUB_CLIENT_ID / GITHUB_CLIENT_SECRET in deploy/.env, leaving everything else in it alone
#      (ADMIN_TOKEN and DB_KEY live only on the server: without DB_KEY the database can't be opened)
#   3. rebuilds and restarts with setup.sh (same domain, demo instance and Flagsmith as before)
set -euo pipefail

[[ $EUID -eq 0 ]] || { echo "run with sudo" >&2; exit 1; }
HERE="$(cd "$(dirname "$0")" && pwd)"
ENV="$HERE/.env"
BACKUPS="${BACKUPS:-/var/backups/tracebase}"
say() { printf '\n==> %s\n' "$*"; }

[[ -f "$ENV" ]] || { echo "no $ENV: run 'sudo ./deploy/setup.sh --domain <name>' once by hand first" >&2; exit 1; }

IFS= read -r GOOGLE_CLIENT_ID || true
IFS= read -r ADMIN_EMAILS || true
IFS= read -r GITHUB_CLIENT_ID || true
IFS= read -r GITHUB_CLIENT_SECRET || true
if [[ -n "$GITHUB_CLIENT_ID" && ! "$GITHUB_CLIENT_ID" =~ ^[A-Za-z0-9._-]{8,64}$ ]]; then
  echo "GITHUB_CLIENT_ID doesn't look like a GitHub OAuth App client ID" >&2; exit 1
fi
if [[ -n "$GITHUB_CLIENT_SECRET" && ! "$GITHUB_CLIENT_SECRET" =~ ^[A-Za-z0-9_]{20,100}$ ]]; then
  echo "GITHUB_CLIENT_SECRET doesn't look like a GitHub OAuth App client secret" >&2; exit 1
fi
if [[ -n "$GOOGLE_CLIENT_ID" && ! "$GOOGLE_CLIENT_ID" =~ ^[0-9]+-[a-z0-9]+\.apps\.googleusercontent\.com$ ]]; then
  echo "GOOGLE_CLIENT_ID doesn't look like a Google OAuth client ID (…apps.googleusercontent.com)" >&2; exit 1
fi
if [[ -n "$ADMIN_EMAILS" && ! "$ADMIN_EMAILS" =~ ^[A-Za-z0-9._%+@,\ -]+$ ]]; then
  echo "ADMIN_EMAILS should be a comma-separated list of email addresses" >&2; exit 1
fi

say "Backing up the database"
mkdir -p "$BACKUPS" && chmod 700 "$BACKUPS"
VOL="$(docker volume ls -q | grep -E '(^|_)tracebase-data$' | head -1 || true)"
if [[ -n "$VOL" ]]; then
  docker run --rm -v "$VOL":/data:ro -v "$BACKUPS":/b alpine \
    tar czf "/b/tracebase-data-$(date -u +%Y%m%dT%H%M%SZ).tgz" -C /data .
  ls -1t "$BACKUPS"/tracebase-data-*.tgz | tail -n +8 | xargs -r rm --
  echo "saved to $BACKUPS ($(ls -1 "$BACKUPS" | wc -l) kept)"
else
  echo "no tracebase-data volume yet: nothing to back up"
fi

# set KEY=value in .env without touching the other lines (awk with ENVIRON: no escaping problems)
set_env() {
  local key="$1" value="$2"
  [[ -n "$value" ]] || return 0
  KEY="$key" VALUE="$value" awk 'BEGIN { k = ENVIRON["KEY"]; v = ENVIRON["VALUE"] }
    index($0, k "=") == 1 { if (!done) print k "=" v; done = 1; next } { print }
    END { if (!done) print k "=" v }' "$ENV" > "$ENV.new"
  chmod 600 "$ENV.new" && mv "$ENV.new" "$ENV"
}

say "Settings"
set_env GOOGLE_CLIENT_ID "$GOOGLE_CLIENT_ID"
set_env ADMIN_EMAILS "$ADMIN_EMAILS"
set_env GITHUB_CLIENT_ID "$GITHUB_CLIENT_ID"
set_env GITHUB_CLIENT_SECRET "$GITHUB_CLIENT_SECRET"
echo "Continue with Google: $([[ -n "$(grep -E '^GOOGLE_CLIENT_ID=.' "$ENV" || true)" ]] && echo on || echo off)"
echo "Continue with GitHub: $([[ -n "$(grep -E '^GITHUB_CLIENT_SECRET=.' "$ENV" || true)" ]] && echo on || echo off)"

say "Rebuilding and restarting"
"$HERE/setup.sh"
