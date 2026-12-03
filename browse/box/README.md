# CT 114: the research browser box

CT 114 (`browse-research`) runs a logged-out, headless Firefox for the worker (plan 11, amendment A).
The worker on CT 110 reaches it by SSH as `browse`.
The SSH key's forced command, `browse-mcp`, starts one `@mozilla/firefox-mcp` 0.11.1 server on stdio per session.
All sessions share one 768 MB tmpfs at `/var/lib/browse`.
Each session gets its own folder there, which holds HOME, an empty profile and any download.
The folder is deleted when the session ends.
Firefox's disk cache is off, so one session cannot fill the tmpfs with cache.
Each Firefox takes up to about 1 GB of the CT's 3 GB, so two sessions at once is the practical limit.

- Inbound: TCP 22 from CT 110 only.
- Outbound: TCP 80/443 to public addresses. Only system daemons may send DNS (to 1.1.1.1, 1.0.0.1, 9.9.9.9 and 149.112.112.112) and DHCP.
  `browse` resolves names through systemd-resolved on lo.
- Dropped: RFC 1918, 100.64/10, 169.254/16, 127/8 off lo, and all IPv6.
- The rules live in the CT's own nftables (`/etc/nftables.conf`). The Proxmox host firewall stays off.
- No Tailscale. Firefox comes from packages.mozilla.org, and unattended-upgrades pulls its updates daily.
- firefox-mcp installs from the committed lockfile with `npm ci --ignore-scripts` into `/opt/firefox-mcp`.
- SSH: `restrict` on the key, plus `ForceCommand` for `browse` in sshd, no TTY, no forwarding, no accepted env.
  A client that vanishes without closing is dropped after about 45 s (`ClientAliveInterval 15`, `ClientAliveCountMax 3`).
- Nothing `browse` writes survives a session. Its home is root-owned and read-only, and cron and at allow only root.
  `user@2001.service` is masked, so `systemd --user` never runs.
- logind kills every `browse` process when its SSH session ends (`KillUserProcesses=yes`, `KillOnlyUsers=browse`).
- `browse-mcp` also kills the server's process group when the server exits or sshd's session process dies.
- `browse-sweep.timer` runs every 20 s as a backstop.
  It kills any process with a `browse` uid (real, effective, saved or fs) that is not in the cgroup of a live logind session.
  It ignores cmdline, comm and the `/proc` dir owner, because a process can change all three.
  It also deletes the tmpfs folders of sessions that are gone.
  Before acting on a session it did not see at the start of the sweep, it asks logind again, so a session that opens mid-sweep survives.
  When no session is live, it deletes everything `browse` owns in `/tmp`, `/var/tmp` and `/dev/shm`.
- firefox-mcp has no idle timeout in this mode. In 0.11.1, `--idleTimeout` only arms when `getOptions().connectExisting === true` (`dist/index.js`, in the CallTool handler), so the flag is left off.

## Files

| File | Where it goes |
|---|---|
| `create-ct.sh` | Runs on the Proxmox host: creates CT 114, pushes these files, runs `provision.sh` |
| `provision.sh` | Runs in CT 114 as root; safe to run again |
| `nftables.conf` | `/etc/nftables.conf`, with CT 110's IP filled in |
| `browse-mcp` | `/usr/local/bin/browse-mcp`, the forced command |
| `browse-sweep`, `browse-sweep.{service,timer}` | `/usr/local/sbin`, `/etc/systemd/system` |
| `firefox-mcp/package.json`, `package-lock.json` | `/opt/firefox-mcp`, installed with `npm ci --ignore-scripts` |

## Rebuild

1. On CT 110, as `agent`, make the key if it is missing: `ssh-keygen -t ed25519 -N "" -f ~/.ssh/browse_ed25519`.
2. Copy this folder and `browse_ed25519.pub` to the Proxmox host. As root, run `./create-ct.sh browse_ed25519.pub`.
   The script refuses if CT 114 exists or `local-lvm` has under 15 GiB free.
3. Add CT 114's host key to `~agent/.ssh/known_hosts` on CT 110:
   `pct exec 114 -- cat /etc/ssh/ssh_host_ed25519_key.pub`.

Every CT here takes its address from DHCP, CT 110 included.
If CT 110's address changes, rerun `provision.sh <new IP> <pubkey>` in CT 114.
The `from=` option and the firewall both pin that address.

## Verify

Egress, inside CT 114 as `browse` (all but the last should print `000 rc=7`):

```sh
su browse -s /bin/bash -c 'for u in http://192.168.50.1/ https://192.168.50.111:8006/ \
  http://192.168.50.155:8000/ http://192.168.50.202:22/ http://100.64.0.1/ \
  http://169.254.169.254/ "http://[::1]/" https://example.com/; do
  printf "%-32s " "$u"; curl -s -o /dev/null -m 5 -w "%{http_code} " "$u"; echo rc=$?; done'
```

End to end, from CT 110 as `agent` (CT 110's own egress must allow TCP 22 to CT 114):

```sh
{ echo '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"t","version":"0"}}}'
  echo '{"jsonrpc":"2.0","method":"notifications/initialized"}'
  echo '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"navigate_page","arguments":{"url":"https://example.com"}}}'
  sleep 12
  echo '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"screenshot_page","arguments":{}}}'
  sleep 4; } | ssh -i ~/.ssh/browse_ed25519 -T browse@<CT 114 IP>
```

Orphans: kill the SSH client with `kill -9` mid-session.
Within 60 s, `pgrep -u browse -f 'firefox|geckodriver'` in CT 114 should print nothing.

Persistence, inside CT 114: `su browse -s /bin/bash -c 'touch ~/.bashrc; crontab -l; systemctl --user status'` should fail three times.

After `pct reboot 114`, check `nft list ruleset`, `sshd -T | grep -E 'password|root|allowusers'`, and `ip -6 addr` (empty).
