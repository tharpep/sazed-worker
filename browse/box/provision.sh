#!/usr/bin/env bash
# Provision CT 114 (browse-research) from inside, as root. create-ct.sh pushes this directory to
# /root/browse-box and runs: provision.sh <CT 110 IP> <CT 110 public key file>. Safe to run again.
set -euo pipefail
cd "$(dirname "$0")"

WORKER_IP="${1:?usage: provision.sh <CT 110 IP> <CT 110 public key file>}"
WORKER_PUBKEY="${2:?usage: provision.sh <CT 110 IP> <CT 110 public key file>}"
MOZILLA_KEY_FPR=35BAA0B33E9EB396F59CA838C0BA5CE6DC6315A3
GECKODRIVER_VERSION=0.37.1
GECKODRIVER_SHA256=e815130ea95983e162ae91843b48d3a3ce991735635fce83a647afde21e09f7e
# nftables.conf matches on this uid by number.
BROWSE_UID=2001
export DEBIAN_FRONTEND=noninteractive LC_ALL=C.UTF-8
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

if ! [[ "$WORKER_IP" =~ ^(25[0-5]|2[0-4][0-9]|1?[0-9]?[0-9])(\.(25[0-5]|2[0-4][0-9]|1?[0-9]?[0-9])){3}$ ]]; then
	echo "not an IPv4 address: $WORKER_IP" >&2
	exit 1
fi
if ! grep -qE '^ssh-ed25519 [A-Za-z0-9+/=]+( [^"]*)?$' "$WORKER_PUBKEY"; then
	echo "not a single ssh-ed25519 public key: $WORKER_PUBKEY" >&2
	exit 1
fi

echo "== IPv6 off, DNS only from the public resolvers"
cat >/etc/sysctl.d/90-browse-no-ipv6.conf <<'EOF'
net.ipv6.conf.all.disable_ipv6 = 1
net.ipv6.conf.default.disable_ipv6 = 1
net.ipv6.conf.lo.disable_ipv6 = 1
net.ipv6.conf.eth0.disable_ipv6 = 1
EOF
# Proxmox rewrites eth0.network on every start, but leaves its drop-in directory alone.
mkdir -p /etc/systemd/network/eth0.network.d
cat >/etc/systemd/network/eth0.network.d/90-browse.conf <<'EOF'
[Network]
LinkLocalAddressing=no
IPv6AcceptRA=no

[DHCPv4]
UseDNS=no
EOF
sysctl -q -p /etc/sysctl.d/90-browse-no-ipv6.conf
mkdir -p /etc/systemd/resolved.conf.d
cat >/etc/systemd/resolved.conf.d/90-browse.conf <<'EOF'
[Resolve]
DNS=1.1.1.1 1.0.0.1 9.9.9.9 149.112.112.112
FallbackDNS=
LLMNR=no
MulticastDNS=no
EOF
# Without this marker Proxmox rewrites resolv.conf on every start.
touch /etc/.pve-ignore.resolv.conf
ln -sfn ../run/systemd/resolve/stub-resolv.conf /etc/resolv.conf
systemctl restart systemd-networkd systemd-resolved

echo "== base packages"
apt-get update -qq
apt-get install -y -qq --no-install-recommends \
	ca-certificates curl gnupg nftables openssh-server unattended-upgrades nodejs npm >/dev/null

echo "== Firefox from packages.mozilla.org"
install -d -m 0755 /etc/apt/keyrings
curl -fsSL https://packages.mozilla.org/apt/repo-signing-key.gpg -o /tmp/mozilla.asc
fpr=$(GNUPGHOME=$(mktemp -d) gpg -n -q --import --import-options import-show /tmp/mozilla.asc |
	awk '/^pub/{getline; gsub(/^ +| +$/, ""); print}')
if [ "$fpr" != "$MOZILLA_KEY_FPR" ]; then
	echo "Mozilla key fingerprint $fpr != $MOZILLA_KEY_FPR" >&2
	exit 1
fi
install -m 0644 /tmp/mozilla.asc /etc/apt/keyrings/packages.mozilla.org.asc
cat >/etc/apt/sources.list.d/mozilla.sources <<'EOF'
Types: deb
URIs: https://packages.mozilla.org/apt
Suites: mozilla
Components: main
Signed-By: /etc/apt/keyrings/packages.mozilla.org.asc
EOF
cat >/etc/apt/preferences.d/mozilla <<'EOF'
Package: *
Pin: origin packages.mozilla.org
Pin-Priority: 1000
EOF
apt-get update -qq
apt-get install -y -qq firefox >/dev/null
firefox --version

echo "== unattended-upgrades covers the Mozilla origin, daily"
cat >/etc/apt/apt.conf.d/51browse-unattended-upgrades <<'EOF'
Unattended-Upgrade::Origins-Pattern {
	"site=packages.mozilla.org";
};
EOF
cat >/etc/apt/apt.conf.d/20auto-upgrades <<'EOF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
EOF

echo "== Node and firefox-mcp from the lockfile, no install scripts"
node -e 'const [a,b]=process.versions.node.split(".").map(Number); if (a<20||(a===20&&b<19)) {console.error("node "+process.versions.node+" < 20.19"); process.exit(1)}'
node --version
install -d -m 0755 /opt/firefox-mcp
install -m 0644 firefox-mcp/package.json firefox-mcp/package-lock.json /opt/firefox-mcp/
npm ci --prefix /opt/firefox-mcp --ignore-scripts --omit=dev --no-fund --no-audit --loglevel=error
ln -sfn /opt/firefox-mcp/node_modules/.bin/firefox-mcp /usr/local/bin/firefox-mcp
firefox-mcp --version

echo "== geckodriver $GECKODRIVER_VERSION"
tarball=/tmp/geckodriver-v$GECKODRIVER_VERSION-linux64.tar.gz
curl -fsSL -o "$tarball" \
	"https://github.com/mozilla/geckodriver/releases/download/v$GECKODRIVER_VERSION/geckodriver-v$GECKODRIVER_VERSION-linux64.tar.gz"
echo "$GECKODRIVER_SHA256  $tarball" | sha256sum -c -
tar -xzf "$tarball" -C /usr/local/bin geckodriver
chown root:root /usr/local/bin/geckodriver
chmod 0755 /usr/local/bin/geckodriver
rm -f "$tarball"
geckodriver --version | head -1

echo "== browse user: read-only home, no cron or at, no systemd --user, killed at logout"
id browse >/dev/null 2>&1 || useradd --uid "$BROWSE_UID" --user-group --no-create-home --home-dir /home/browse --shell /bin/bash browse
# bash sources ~/.bashrc under sshd before the forced command runs; nothing browse writes may persist.
rm -rf /home/browse
install -d -m 0555 -o root -g root /home/browse
echo root >/etc/cron.allow
echo root >/etc/at.allow
chmod 0644 /etc/cron.allow /etc/at.allow
systemctl mask "user@$BROWSE_UID.service" >/dev/null
mkdir -p /etc/systemd/logind.conf.d
cat >/etc/systemd/logind.conf.d/90-browse.conf <<'EOF'
[Login]
KillUserProcesses=yes
KillOnlyUsers=browse
EOF
systemctl restart systemd-logind
install -d -m 0700 -o browse -g browse /var/lib/browse
grep -q ' /var/lib/browse ' /etc/fstab ||
	echo "tmpfs /var/lib/browse tmpfs size=768m,mode=0700,uid=$BROWSE_UID,gid=$BROWSE_UID,nosuid,nodev 0 0" >>/etc/fstab
systemctl daemon-reload
mountpoint -q /var/lib/browse || mount /var/lib/browse

echo "== forced command and sweeper"
install -m 0755 browse-mcp /usr/local/bin/browse-mcp
install -m 0755 browse-sweep /usr/local/sbin/browse-sweep
install -m 0644 browse-sweep.service browse-sweep.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now browse-sweep.timer

echo "== firewall, loaded before sshd restarts"
sed "s/@WORKER_IP@/$WORKER_IP/" nftables.conf >/etc/nftables.conf
nft -c -f /etc/nftables.conf
systemctl enable nftables.service
systemctl restart nftables.service
nft list ruleset | head -5

echo "== sshd: keys only, browse only, keys owned by root"
install -d -m 0755 /etc/ssh/authorized_keys
printf 'restrict,from="%s",command="/usr/local/bin/browse-mcp" %s\n' \
	"$WORKER_IP" "$(cat "$WORKER_PUBKEY")" >/etc/ssh/authorized_keys/browse
chmod 0644 /etc/ssh/authorized_keys/browse
cat >/etc/ssh/sshd_config.d/10-browse.conf <<'EOF'
AuthorizedKeysFile /etc/ssh/authorized_keys/%u
PubkeyAuthentication yes
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
AllowUsers browse
DisableForwarding yes
AllowTcpForwarding no
AllowAgentForwarding no
X11Forwarding no
PermitTunnel no
PermitTTY no
PermitUserRC no
ClientAliveInterval 15
ClientAliveCountMax 3

Match User browse
	ForceCommand /usr/local/bin/browse-mcp
Match all
EOF
# AcceptEnv lines add up across files, so the main config's has to go for the list to be empty.
sed -i 's/^AcceptEnv/#AcceptEnv/' /etc/ssh/sshd_config
install -d -m 0755 /run/sshd
sshd -t
systemctl enable ssh.service >/dev/null 2>&1 || true
systemctl restart ssh.service

echo "provisioned: CT 110 = $WORKER_IP"
