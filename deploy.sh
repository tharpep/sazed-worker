#!/usr/bin/env bash
# Deploy worker.py, the sazed_worker package and the systemd unit to CT 110 and restart the
# service. If the new version doesn't stay up for 15 s, the version it replaced is put back and
# restarted, and the script fails.
#
#   ./deploy.sh
#
# Copies over SSH through the Proxmox host instead of using a GitHub runner, so CT 110 holds no
# runner credentials. Needs ~/.ssh/proxmox_media (root on the Proxmox host) and PROXMOX_SSH
# (user@host of the Proxmox host), from the environment or an untracked .deploy.env beside this
# script. Run from Git Bash.
set -euo pipefail
cd "$(dirname "$0")"

[ -f .deploy.env ] && . ./.deploy.env
PROXMOX="${PROXMOX_SSH:?set PROXMOX_SSH to user@host of the Proxmox host}"
SSH_KEY="$HOME/.ssh/proxmox_media"
VMID=110
ENV_FILE=/etc/sazed-eco/sazed-worker.env

# The unit no longer carries SAZED_URL, so a worker restarted without it in the env file would
# exit at startup. Refuse before copying anything.
ssh -i "$SSH_KEY" -o BatchMode=yes "$PROXMOX" "pct exec $VMID -- grep -q '^SAZED_URL=' $ENV_FILE" \
  || { echo "refused: SAZED_URL is not set in $ENV_FILE on CT $VMID" >&2; exit 1; }

# No single quotes in here: it travels inside sh -c quotes.
REMOTE=$(cat <<"EOS"
set -e
app=/opt/sazed-worker
next=$app.next
previous=$app.previous
units=/etc/systemd/system
unit=sazed-worker.service

stays_up() {
  for _ in 1 2 3 4 5; do
    sleep 3
    systemctl is-active --quiet sazed-worker || return 1
  done
}

put_back() {
  status=$?
  trap - EXIT
  [ "$status" -ne 0 ] || exit 0
  set +e
  exec >&2
  echo "the deploy failed; the worker log:"
  journalctl -u sazed-worker -n 20 --no-pager
  if [ ! -e "$previous/worker.py" ]; then
    echo "there is no previous version to put back"
    exit 1
  fi
  for part in worker.py sazed_worker; do
    if [ -e "$previous/$part" ]; then
      rm -rf "$app/$part"
      cp -a "$previous/$part" "$app/$part"
    fi
  done
  if [ -e "$previous/$unit" ]; then cp -a "$previous/$unit" "$units/$unit"; fi
  systemctl daemon-reload
  systemctl restart sazed-worker
  if stays_up; then
    echo "the previous version is back and running"
  else
    echo "the previous version is back but does not stay up"
  fi
  exit 1
}

# Root only, or a job running as agent could hold the lock and block every deploy.
umask 077
exec 9> "$app.lock"
umask 022
flock -n 9 || { echo "refused: another deploy is running" >&2; exit 1; }

rm -rf "$next"
mkdir -p "$app" "$next"
tar --no-same-owner -xf - -C "$next"
chmod 755 "$app"
chmod 644 "$next/worker.py"
find "$next/sazed_worker" -type d -exec chmod 755 {} +
find "$next/sazed_worker" -type f -exec chmod 644 {} +

# A version that is down must not replace the last one that ran.
if systemctl is-active --quiet sazed-worker || [ ! -e "$previous/worker.py" ]; then
  rm -rf "$previous"
  mkdir "$previous"
  for part in "$app/worker.py" "$app/sazed_worker" "$units/$unit"; do
    if [ -e "$part" ]; then cp -a "$part" "$previous/"; fi
  done
fi

# Without this, a dropped connection kills put_back at its first echo.
trap "" PIPE
trap put_back EXIT
rm -rf "$app/sazed_worker"
mv "$next/sazed_worker" "$app/sazed_worker"
mv "$next/worker.py" "$app/worker.py"
mv "$next/$unit" "$units/$unit"
rmdir "$next"
systemctl daemon-reload
systemctl enable --quiet sazed-worker
systemctl restart sazed-worker
stays_up
trap - EXIT
echo "sazed-worker is running"
journalctl -u sazed-worker -n 5 --no-pager || true
EOS
)

python -m compileall -q worker.py sazed_worker
find sazed_worker -name '*.py' -not -path '*/__pycache__/*' \
  -not -path sazed_worker/dispatch/fake_agent.py -not -path sazed_worker/dispatch/probe.py -print0 \
  | tar -cf - --null -T - worker.py sazed-worker.service \
  | ssh -i "$SSH_KEY" -o BatchMode=yes "$PROXMOX" "pct exec $VMID -- sh -c '$REMOTE'"
