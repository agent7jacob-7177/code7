#!/bin/bash
# Maintenance for host "grafana" (10.131.1.229). Run as root:  sudo bash ~/agent07-maintenance.sh
# It detaches itself into a systemd unit (safe if SSH drops when openssh-server upgrades).
# Log: /var/log/agent07-maintenance.log   Status: systemctl status agent07-maintenance
set -u
if [ "${1:-}" != "--run" ]; then
  [ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
  systemd-run --unit=agent07-maintenance --collect -E DEBIAN_FRONTEND=noninteractive /bin/bash "$(readlink -f "$0")" --run
  echo "Started. Follow with: sudo tail -f /var/log/agent07-maintenance.log"
  exit 0
fi
exec >>/var/log/agent07-maintenance.log 2>&1
step() { echo; echo "=== [$(date +%T)] $*"; }
df -h / | tail -1

step "1. Back up Grafana database and config (before a major-version upgrade)"
B=/var/backups/grafana-$(date +%F)
mkdir -p "$B" && cp -a /var/lib/grafana/grafana.db "$B/" 2>/dev/null; cp -a /etc/grafana "$B/etc-grafana"
ls -la "$B"

step "2. Fix the Grafana apt repo (signing key expired; packages.grafana.com moved to apt.grafana.com)"
mkdir -p /etc/apt/keyrings
curl -fsSL https://apt.grafana.com/gpg.key | gpg --dearmor --yes -o /etc/apt/keyrings/grafana.gpg
echo "deb [signed-by=/etc/apt/keyrings/grafana.gpg] https://apt.grafana.com stable main" > /etc/apt/sources.list.d/grafana.list
apt-key del 963FA27710458545 2>/dev/null || true

step "3. Full upgrade (security catch-up after ~22 months offline)"
apt-get update
apt-get -y -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold full-upgrade
apt-get -y autoremove --purge
apt-get clean
dpkg --audit; echo "dpkg audit rc=$?"

step "4. Disk cleanup: journal (was ~4 GB) capped at 500 MB"
mkdir -p /etc/systemd/journald.conf.d
printf "[Journal]\nSystemMaxUse=500M\n" > /etc/systemd/journald.conf.d/50-size.conf
systemctl restart systemd-journald
journalctl --vacuum-size=500M

step "5. Disk cleanup: old snap revisions (keep 2)"
snap set system refresh.retain=2
snap refresh || true
snap list --all | awk '/disabled/{print $1, $3}' | while read -r n r; do snap remove "$n" --revision="$r"; done

step "6. Status"
systemctl is-active grafana-server && dpkg -l grafana | awk '/^ii/{print "grafana", $3}'
systemctl --failed --no-legend
[ -f /var/run/reboot-required ] && echo "REBOOT REQUIRED: $(tr '\n' ' ' < /var/run/reboot-required.pkgs | cut -c1-200)"
df -h / | tail -1
echo "=== DONE"
