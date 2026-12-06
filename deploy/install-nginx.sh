#!/usr/bin/env bash
# Publish the Home Energy web app through nginx at /energy/.
# Usage: sudo ./deploy/install-nginx.sh [--domain example.com]
#   - installs and starts greenbutton-web.service (`gb serve` on 127.0.0.1:8740)
#   - installs the download timers (daily for everyone, every 10 min for "Download now")
#   - installs the nginx snippet that proxies /energy/ to it, and includes it in the
#     LAN default server and, with --domain, that domain's Certbot-managed HTTPS server
#   - removes the old basic-auth password file (the app has its own logins now)
# Safe to re-run.
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SITE=/etc/nginx/sites-available/default
SNIPPET=/etc/nginx/snippets/greenbutton.conf
LIMITS=/etc/nginx/conf.d/greenbutton-limits.conf
OLD_HTPASSWD=/etc/nginx/greenbutton.htpasswd
UNIT=/etc/systemd/system/greenbutton-web.service
INCLUDE_LINE="    include snippets/greenbutton.conf;   # Home Energy dashboard"
APP_USER="$(stat -c %U "$APP_DIR")"

[[ $EUID -eq 0 ]] || { echo "Run with sudo: sudo $0 $*"; exit 1; }
DOMAIN=""
while [[ $# -gt 0 ]]; do
    case "$1" in
        --domain) DOMAIN="${2:-}"; shift 2 ;;
        --domain=*) DOMAIN="${1#*=}"; shift ;;
        *) echo "Unknown option: $1"; exit 1 ;;
    esac
done
[[ -z "$DOMAIN" || "$DOMAIN" =~ ^[A-Za-z0-9.-]+$ ]] || { echo "Invalid domain: $DOMAIN"; exit 1; }

# 1. Database tables (as the app user, who owns config.toml). Run `gb setup` first on a new install.
sudo -u "$APP_USER" "$APP_DIR/gb" db init

# 2. The web app service.
# With SQLite the service must be able to write to the database folder (it is read-only otherwise).
DB_DIR="$(sudo -u "$APP_USER" "$APP_DIR/gb" db where)"
RW_LINE=""
[[ -n "$DB_DIR" ]] && RW_LINE="ReadWritePaths=$DB_DIR"
sed -e "s/__USER__/$APP_USER/" -e "s|__RW_PATHS__|$RW_LINE|" "$APP_DIR/deploy/greenbutton-web.service" > "$UNIT"
chmod 644 "$UNIT"
systemctl daemon-reload
systemctl enable greenbutton-web.service >/dev/null
systemctl restart greenbutton-web.service
for i in $(seq 1 20); do
    curl -fsS -o /dev/null http://127.0.0.1:8740/ && break
    sleep 0.5
done
curl -fsS -o /dev/null http://127.0.0.1:8740/ || {
    echo "The web app didn't start. See: journalctl -u greenbutton-web -n 50"; exit 1; }
echo "greenbutton-web.service is running on 127.0.0.1:8740"

# 2b. Download timers: daily for everyone with automatic download on, and every 10 minutes
#     for "Download now" requests. They run as the app user (its browser and data folder).
for f in greenbutton.service greenbutton.timer greenbutton-queue.service greenbutton-queue.timer; do
    sed "s/__USER__/$APP_USER/" "$APP_DIR/deploy/$f" > "/etc/systemd/system/$f"
    chmod 644 "/etc/systemd/system/$f"
done
systemctl daemon-reload
systemctl enable --now greenbutton.timer greenbutton-queue.timer >/dev/null
echo "Download timers enabled: daily ~7:30 (greenbutton.timer) and every 10 min for 'Download now' (greenbutton-queue.timer)"

# 3. Snippet + include it in the LAN default server and (with --domain) the HTTPS server.
BACKUP="$SITE.bak-greenbutton-$(date +%Y%m%d-%H%M%S)"
cp -p "$SITE" "$BACKUP"
OLD_SNIPPET=""
[[ -f "$SNIPPET" ]] && { OLD_SNIPPET="$SNIPPET.bak-$(date +%Y%m%d-%H%M%S)"; cp -p "$SNIPPET" "$OLD_SNIPPET"; }
grep -qE "include[[:space:]]+/etc/nginx/conf.d/\*\.conf" /etc/nginx/nginx.conf || {
    echo "/etc/nginx/nginx.conf doesn't include conf.d/*.conf (needed for the rate-limit zones)."; exit 1; }
OLD_LIMITS=""
[[ -f "$LIMITS" ]] && { OLD_LIMITS="$LIMITS.bak"; cp -p "$LIMITS" "$OLD_LIMITS"; }
install -m 644 "$APP_DIR/deploy/nginx-greenbutton-limits.conf" "$LIMITS"
install -m 644 "$APP_DIR/deploy/nginx-greenbutton.conf" "$SNIPPET"
if ! grep -q "snippets/greenbutton.conf" "$SITE"; then
    # After "server_name _;" (port 80 default server, LAN/IP access) and after the
    # Certbot-managed HTTPS "server_name DOMAIN; # managed by Certbot" line.
    awk -v inc="$INCLUDE_LINE" -v dom="$DOMAIN" '
        { print }
        /^[[:space:]]*server_name[[:space:]]+_;/ { print inc; n++ }
        dom != "" && $1 == "server_name" && $2 == dom ";" && /managed by Certbot/ { print inc; n++ }
        END { if (n == 0) exit 3 }' "$BACKUP" > "$SITE" || {
            cp -p "$BACKUP" "$SITE"; echo "Couldn't find the server blocks to edit; $SITE unchanged."; exit 1; }
    echo "Added include to $SITE (backup: $BACKUP)"
else
    echo "$SITE already includes the snippet."
fi

# 4. Test and reload; roll back on failure.
if nginx -t; then
    systemctl reload nginx
    rm -f "$LIMITS.bak"
    [[ -f "$OLD_HTPASSWD" ]] && rm -f "$OLD_HTPASSWD" && echo "Removed the old basic-auth file $OLD_HTPASSWD"
    echo
    echo "Done. Open:"
    [[ -n "$DOMAIN" ]] && echo "  https://$DOMAIN/energy/"
    echo "  http://$(hostname -I | awk '{print $1}')/energy/   (LAN; plain HTTP)"
else
    cp -p "$BACKUP" "$SITE"
    [[ -n "$OLD_SNIPPET" ]] && cp -p "$OLD_SNIPPET" "$SNIPPET"
    if [[ -n "$OLD_LIMITS" ]]; then cp -p "$OLD_LIMITS" "$LIMITS"; else rm -f "$LIMITS"; fi
    echo "nginx config test failed; restored the previous configuration."
    exit 1
fi
