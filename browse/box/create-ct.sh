#!/usr/bin/env bash
# Create and provision CT 114 (browse-research). Run on the Proxmox host as root, from a copy of
# browse/box/, with CT 110's public key: ./create-ct.sh browse_ed25519.pub
# Touches only CT 114, plus read-only lookups of CT 110's address and the storage pool.
set -euo pipefail
cd "$(dirname "$0")"

VMID=114
WORKER_VMID=110
TEMPLATE=local:vztmpl/ubuntu-26.04-standard_26.04-1_amd64.tar.zst
STORAGE=local-lvm
MIN_FREE_GIB=15
PUBKEY="${1:?usage: create-ct.sh <CT 110 browse_ed25519.pub>}"
FILES="provision.sh nftables.conf browse-mcp browse-sweep browse-sweep.service browse-sweep.timer"

if pct config "$VMID" >/dev/null 2>&1; then
	echo "CT $VMID already exists" >&2
	exit 1
fi

free_kib=$(pvesm status --storage "$STORAGE" | awk 'NR==2{print $6}')
if [ "$free_kib" -lt $((MIN_FREE_GIB * 1024 * 1024)) ]; then
	echo "$STORAGE has $((free_kib / 1024 / 1024)) GiB free, under $MIN_FREE_GIB" >&2
	exit 1
fi

# CT 110 is on DHCP like every CT here; its lease decides the SSH from= and firewall address.
worker_ip=$(lxc-info -n "$WORKER_VMID" -iH | grep -E '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$' | head -1)
[ -n "$worker_ip" ] || { echo "no IPv4 for CT $WORKER_VMID" >&2; exit 1; }

pct create "$VMID" "$TEMPLATE" \
	--hostname browse-research \
	--description "browse-research (plan 11, amendment A): logged-out headless Firefox for the worker. Card 04a9d1ee-3421-4e08-8fd9-11cbabc215fc. Inbound SSH from CT 110 only; egress public DNS + TCP 80/443 only; no tailnet." \
	--unprivileged 1 \
	--features nesting=1 \
	--cores 2 \
	--memory 3072 \
	--swap 512 \
	--rootfs "$STORAGE:8" \
	--net0 name=eth0,bridge=vmbr0,firewall=1,ip=dhcp,type=veth \
	--nameserver "1.1.1.1 9.9.9.9" \
	--onboot 1 \
	--ostype ubuntu

pct start "$VMID"
for _ in $(seq 1 30); do
	ip=$(lxc-info -n "$VMID" -iH | grep -E '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$' | head -1 || true)
	[ -n "$ip" ] && break
	sleep 2
done
[ -n "$ip" ] || { echo "CT $VMID got no IPv4" >&2; exit 1; }

pct exec "$VMID" -- install -d -m 0700 /root/browse-box
for f in $FILES; do
	pct push "$VMID" "$f" "/root/browse-box/$f"
done
pct push "$VMID" "$PUBKEY" /root/browse-box/worker.pub
pct exec "$VMID" -- bash /root/browse-box/provision.sh "$worker_ip" /root/browse-box/worker.pub

echo "CT $VMID is up at $ip; CT $WORKER_VMID is $worker_ip"
