# Deploying OurFamRoots on Oracle Cloud (OCI) Always Free

Same single-VM Docker Compose stack as GCP (`docker-compose.prod.yml`), run on an OCI Always Free VM.

## 1. Pick a shape
| Shape | Free allowance | Notes |
|---|---|---|
| **VM.Standard.A1.Flex** (ARM64) | up to 4 OCPU / 24 GB total | Recommended. Use 2 OCPU / 12 GB or more. |
| VM.Standard.E2.1.Micro (x86) | 2 VMs, 1 GB each | Works with the default limits, tight. |

All images in the compose file are multi-arch, so ARM works.

## 2. Create the VM
1. Choose your **home region** carefully (it cannot be changed).
2. Compute > Instances > Create: Ubuntu 22.04/24.04, shape above, new VCN + public subnet, public IPv4, your SSH key, boot volume 100 GB.
3. "Out of host capacity"? Retry later / another AD, or upgrade to Pay-As-You-Go (still free within Always Free limits).
4. Networking > IP management > **Reserved public IP**, attach it to the VM (free while attached).

## 3. Network
- VCN > Security List > ingress rules: TCP **80** and **443** from `0.0.0.0/0`. Restrict 22 to your IP.
- The host iptables rule is done by the script. Don't expose 5432, 6379, 9000/9001, or the monitoring ports.

## 4. DNS
One A record is enough (nginx uses `server_name _` and serves the API at `/api/v1` on the same host):

`ourfamroots.example.com  A  <reserved-ip>`

## 5. Configure
```bash
ssh ubuntu@<reserved-ip>
sudo apt-get install -y git
git clone <repo-url> ~/ourfamroots && cd ~/ourfamroots
cp .env.prod.example .env.prod && nano .env.prod
```
Set (single-domain layout):
```
DOMAIN=ourfamroots.example.com
FRONTEND_BASE_URL=https://ourfamroots.example.com
API_BASE_URL=https://ourfamroots.example.com
CORS_ORIGINS=["https://ourfamroots.example.com"]
S3_PUBLIC_URL=https://ourfamroots.example.com/s3
```
Generate secrets: `openssl rand -hex 64` (JWT), `openssl rand -base64 24` (DB/Redis/MinIO), `uuidgen` (DEFAULT_TENANT_ID).

Google OAuth redirect URI: `https://<domain>/api/v1/auth/oauth/google/callback`.
Outbound SMTP 587 is allowed on OCI (only port 25 is blocked).

## 6. Deploy
```bash
bash scripts/oci-deploy.sh
```
It installs Docker, opens ports 80/443 on the host, adds swap, validates `.env.prod`, builds and starts the stack, obtains a Let's Encrypt cert, and schedules nightly DB backups. On VMs with more than 4 GB RAM it automatically layers `docker-compose.oci.yml` for higher memory limits.

DNS not ready yet? `SKIP_CERT=1 bash scripts/oci-deploy.sh`, then re-run without it later.

## 7. Verify
```bash
docker compose -f docker-compose.prod.yml --env-file .env.prod ps
docker compose -f docker-compose.prod.yml --env-file .env.prod logs migrate
curl -s https://<domain>/health
```
(Add `-f docker-compose.oci.yml` to the commands on A1.) Log in as `SUPER_ADMIN_EMAIL`, upload a photo (MinIO), and trigger an email.

## 8. Update
```bash
cd ~/ourfamroots && git pull
docker compose -f docker-compose.prod.yml -f docker-compose.oci.yml --env-file .env.prod up -d --build
```
Always pass `--env-file .env.prod`, or secrets default to blank and Redis crashes.

## 9. Backups
`/opt/ourfamroots/backup.sh` runs nightly at 03:00 and keeps 7 days of dumps in `/opt/ourfamroots/backups`.
For off-VM copies, create an Object Storage bucket (20 GB free), install and configure the `oci` CLI on the VM, then re-run the deploy script with `OCI_BACKUP_BUCKET=<bucket>`.
MinIO media lives in the `minio_data` Docker volume and is **not** in the DB dump. Snapshot the boot volume or mirror it separately.

## 10. Caveats
- Oracle may reclaim Always Free instances idle (CPU/network/memory under about 20%) for 7 days. Pay-As-You-Go accounts are exempt.
- No managed backups on a single VM. Take boot-volume backups before big changes.
- Skip `docker-compose.monitoring.yml` on the Micro shape.
- `.github/workflows/deploy.yml` targets Kubernetes and does not apply here. Deploy by SSH and `git pull`.
