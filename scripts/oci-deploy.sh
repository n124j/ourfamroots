#!/usr/bin/env bash
# ============================================================
#  OurFamRoots — Oracle Cloud (OCI) Always Free VM Deployment
#
#  Run ON THE OCI VM after SSH-ing in, from the repo root.
#
#  Prerequisites:
#    1. OCI Always Free VM, Ubuntu 22.04/24.04
#         - VM.Standard.A1.Flex (ARM64, recommended), or
#         - VM.Standard.E2.1.Micro (x86, 1 GB RAM)
#    2. VCN security list allows ingress TCP 80 and 443
#    3. DNS A record for $DOMAIN -> the VM's reserved public IP
#    4. .env.prod filled in (cp .env.prod.example .env.prod)
#
#  Usage:
#    git clone <repo> ~/ourfamroots && cd ~/ourfamroots
#    bash scripts/oci-deploy.sh
#
#  Optional env vars:
#    OCI_BACKUP_BUCKET=<bucket>   upload nightly DB dumps to Object Storage
#                                 (needs the `oci` CLI configured on the VM)
#    SKIP_CERT=1                  skip the Let's Encrypt step (DNS not ready)
# ============================================================
set -euo pipefail

GREEN='\033[0;32m'; YELLOW='\033[1;33m'; RED='\033[0;31m'; NC='\033[0m'
info()  { echo -e "${GREEN}[INFO]${NC} $*"; }
warn()  { echo -e "${YELLOW}[WARN]${NC} $*"; }
error() { echo -e "${RED}[ERROR]${NC} $*" >&2; }

ARCH="$(uname -m)"
MEM_MB="$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)"
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_DIR"

# Use the relaxed-limit override only when the VM has room (A1: up to 24 GB).
COMPOSE=(docker compose -f docker-compose.prod.yml)
if [ "$MEM_MB" -gt 4000 ]; then
  COMPOSE+=(-f docker-compose.oci.yml)
  info "Detected ${MEM_MB} MB RAM ($ARCH) — using docker-compose.oci.yml limits."
else
  info "Detected ${MEM_MB} MB RAM ($ARCH) — using the default 1 GB-tuned limits."
fi
COMPOSE+=(--env-file .env.prod)

# ── 1. Docker ────────────────────────────────────────────────────────────────
install_docker() {
  if command -v docker &>/dev/null; then
    info "Docker already installed: $(docker --version)"
    return
  fi
  info "Installing Docker (official repo, $ARCH)..."
  sudo apt-get update -qq
  sudo apt-get install -y -qq ca-certificates curl gnupg
  sudo install -m 0755 -d /etc/apt/keyrings
  curl -fsSL https://download.docker.com/linux/ubuntu/gpg | sudo gpg --dearmor -o /etc/apt/keyrings/docker.gpg
  sudo chmod a+r /etc/apt/keyrings/docker.gpg
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo "$VERSION_CODENAME") stable" \
    | sudo tee /etc/apt/sources.list.d/docker.list >/dev/null
  sudo apt-get update -qq
  sudo apt-get install -y -qq docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
  sudo usermod -aG docker "$USER"
  warn "Added $USER to the docker group. If the next step fails with a permission error, log out/in and re-run."
}

# ── 2. Host firewall (OCI Ubuntu images block everything but SSH) ────────────
open_firewall() {
  info "Opening ports 80/443 in the host iptables..."
  for port in 80 443; do
    if ! sudo iptables -C INPUT -m state --state NEW -p tcp --dport "$port" -j ACCEPT 2>/dev/null; then
      sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport "$port" -j ACCEPT
    fi
  done
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq iptables-persistent netfilter-persistent >/dev/null 2>&1 || true
  sudo netfilter-persistent save >/dev/null 2>&1 || warn "Could not persist iptables rules; install iptables-persistent manually."
  warn "Also make sure the VCN security list allows ingress TCP 80/443 (OCI Console)."
}

# ── 3. Swap (essential on the 1 GB Micro, harmless on A1) ────────────────────
configure_swap() {
  if swapon --show | grep -q '/swapfile'; then info "Swap already configured."; return; fi
  info "Creating 2 GB swap file..."
  sudo fallocate -l 2G /swapfile
  sudo chmod 600 /swapfile
  sudo mkswap /swapfile >/dev/null
  sudo swapon /swapfile
  grep -q '/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
  echo 'vm.swappiness=10' | sudo tee /etc/sysctl.d/99-swappiness.conf >/dev/null
  sudo sysctl -q vm.swappiness=10
}

# ── 4. Validate .env.prod ────────────────────────────────────────────────────
check_env() {
  if [ ! -f .env.prod ]; then
    error ".env.prod not found. Run: cp .env.prod.example .env.prod && nano .env.prod"
    exit 1
  fi
  chmod 600 .env.prod
  local required=(DOMAIN POSTGRES_PASSWORD REDIS_PASSWORD MINIO_ROOT_USER MINIO_ROOT_PASSWORD JWT_SECRET_KEY SMTP_USER SMTP_PASSWORD EMAIL_FROM CERTBOT_EMAIL FRONTEND_BASE_URL API_BASE_URL CORS_ORIGINS SUPER_ADMIN_EMAIL DEFAULT_TENANT_ID S3_PUBLIC_URL)
  local missing=()
  for v in "${required[@]}"; do
    val=$(grep "^${v}=" .env.prod | head -1 | cut -d= -f2-)
    if [ -z "$val" ] || [[ "$val" == CHANGE_ME* ]] || [[ "$val" == *yourdomain.com* ]] || [[ "$val" == you@example.com ]]; then
      missing+=("$v")
    fi
  done
  if [ ${#missing[@]} -gt 0 ]; then
    error "Missing or placeholder values in .env.prod:"
    printf '  - %s\n' "${missing[@]}"
    exit 1
  fi
  info ".env.prod validated."
}

# ── 5. Placeholder TLS cert so nginx can boot ────────────────────────────────
init_certs() {
  local dir="./certbot/conf/live/cert"
  mkdir -p certbot/webroot certbot/conf
  [ -e "$dir/fullchain.pem" ] && { info "TLS cert path already present."; return; }
  info "Generating self-signed placeholder certificate..."
  mkdir -p "$dir"
  openssl req -x509 -nodes -days 1 -newkey rsa:2048 \
    -keyout "$dir/privkey.pem" -out "$dir/fullchain.pem" -subj "/CN=localhost" 2>/dev/null
}

# ── 6. Build & start ─────────────────────────────────────────────────────────
start_stack() {
  info "Building images (first build is slow on ARM; be patient)..."
  "${COMPOSE[@]}" build
  "${COMPOSE[@]}" up -d
  info "Waiting for services..."
  sleep 20
  "${COMPOSE[@]}" ps
}

# ── 7. Let's Encrypt ─────────────────────────────────────────────────────────
obtain_cert() {
  if [ "${SKIP_CERT:-0}" = "1" ]; then warn "SKIP_CERT=1 — leaving the self-signed cert in place."; return; fi
  local domain; domain=$(grep "^DOMAIN=" .env.prod | cut -d= -f2-)
  info "Requesting Let's Encrypt certificate for $domain (DNS must already point here)..."
  if ! "${COMPOSE[@]}" --profile certbot run --rm certbot; then
    warn "Certbot failed. Check DNS + ports 80/443, then re-run this script."
    return
  fi
  local le="./certbot/conf/live/$domain" cert="./certbot/conf/live/cert"
  if [ -d "$le" ]; then
    rm -rf "$cert"
    ln -sfn "$domain" "$cert"
  fi
  "${COMPOSE[@]}" exec proxy nginx -s reload
  info "TLS certificate installed."
}

# ── 8. Nightly backup (local, optional Object Storage upload) ────────────────
setup_backup() {
  local script="/opt/ourfamroots/backup.sh"
  local pg_user pg_db
  pg_user=$(grep "^POSTGRES_USER=" .env.prod | head -1 | cut -d= -f2-); pg_user="${pg_user:-postgres}"
  pg_db=$(grep "^POSTGRES_DB=" .env.prod | head -1 | cut -d= -f2-);     pg_db="${pg_db:-ourfamroots}"
  sudo mkdir -p /opt/ourfamroots/backups
  sudo chown "$USER":"$USER" /opt/ourfamroots/backups
  sudo tee "$script" >/dev/null <<EOF
#!/bin/bash
# Nightly Postgres dump; keeps 7 days locally, optionally uploads to OCI Object Storage.
set -euo pipefail
cd "$REPO_DIR"
TS=\$(date +%Y%m%d_%H%M%S)
OUT="/opt/ourfamroots/backups/ourfamroots_\${TS}.sql.gz"
${COMPOSE[*]} exec -T db pg_dump -U ${pg_user} ${pg_db} | gzip > "\$OUT"
find /opt/ourfamroots/backups -name '*.sql.gz' -mtime +7 -delete
if [ -n "${OCI_BACKUP_BUCKET:-}" ] && command -v oci >/dev/null; then
  oci os object put --bucket-name "${OCI_BACKUP_BUCKET:-}" --file "\$OUT" --name "db/\$(basename "\$OUT")" --force >/dev/null
fi
echo "[\$(date)] backup ok: \$OUT"
EOF
  sudo chmod +x "$script"
  if ! crontab -l 2>/dev/null | grep -q "/opt/ourfamroots/backup.sh"; then
    (crontab -l 2>/dev/null; echo "0 3 * * * $script >> /var/log/ourfamroots-backup.log 2>&1") | crontab -
    sudo touch /var/log/ourfamroots-backup.log && sudo chown "$USER" /var/log/ourfamroots-backup.log
    info "Nightly backup scheduled (03:00)."
  fi
}

main() {
  echo -e "\n  OurFamRoots — OCI Always Free deploy\n"
  install_docker
  # Re-exec under the docker group if the current shell hasn't picked it up yet.
  if ! docker ps >/dev/null 2>&1; then
    warn "Docker not usable in this shell yet; retrying via sg docker..."
    exec sg docker -c "bash $0"
  fi
  open_firewall
  configure_swap
  check_env
  init_certs
  start_stack
  obtain_cert
  setup_backup

  local domain; domain=$(grep "^DOMAIN=" .env.prod | cut -d= -f2-)
  info "Done. App: https://$domain   Health: https://$domain/health"
  info "Logs:   ${COMPOSE[*]} logs -f"
  info "Update: git pull && ${COMPOSE[*]} up -d --build"
}
main "$@"
