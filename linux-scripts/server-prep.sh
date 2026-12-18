#!/bin/bash
# Base server preparation
# Refreshes the package index, upgrades installed packages and installs a small
# baseline toolset (curl, wget, sudo, cron, nano, fail2ban, landscape-common)
# used by the other scripts in this repository, then restores the login MOTD
# statistics block and adds the public IPv4 line to it.
set -euo pipefail

########## Packages installed on every prepared host ##########
PACKAGES=(
    curl
    wget
    sudo
    cron
    nano
    fail2ban
    putty-tools
    landscape-common
)

########## Login MOTD ##########
# landscape-common ships the sysinfo wrapper. The symlink that enables it in
# update-motd.d is created only by the package postinst (debconf answer
# "Cache sysinfo in /etc/motd") and is wiped by panel installers such as
# CloudPanel, which leave only their own banner - the login then loses the
# statistics block. Both entries below are (re)created idempotently, so run
# this script after the panel is installed.
LANDSCAPE_WRAPPER=/usr/share/landscape/landscape-sysinfo.wrapper
MOTD_DIR=/etc/update-motd.d
MOTD_LANDSCAPE="${MOTD_DIR}/50-landscape-sysinfo"
MOTD_PUBLIC_IP="${MOTD_DIR}/60-public-ip"

########## Avoid interactive prompts (e.g. fail2ban, needrestart) ##########
# apt-get is used instead of apt because it has a stable, script-friendly CLI.
export DEBIAN_FRONTEND=noninteractive

########## Refresh the package index ##########
sudo apt-get update

########## Upgrade all installed packages ##########
sudo apt-get -y upgrade

########## Install the baseline packages ##########
sudo apt-get -y install "${PACKAGES[@]}"

########## Restore the login MOTD statistics block ##########
# Prints load, disk, memory, swap, processes and the address of each interface.
if [ -x "${LANDSCAPE_WRAPPER}" ] && [ ! -e "${MOTD_LANDSCAPE}" ]; then
    sudo ln -sf "${LANDSCAPE_WRAPPER}" "${MOTD_LANDSCAPE}"
    echo "Login MOTD: enabled ${MOTD_LANDSCAPE##*/}"
fi

########## Show the public IPv4 in the login MOTD ##########
# landscape-sysinfo only reports the address bound to the interface, which is
# private on AWS. This entry asks the instance metadata service (IMDSv2, with
# IMDSv1 fallback) for the public IPv4 and falls back to checkip.amazonaws.com
# on hosts without metadata. It runs after 50-landscape-sysinfo (60 > 50).
MOTD_PUBLIC_IP_TMP=$(mktemp)
trap 'rm -f "${MOTD_PUBLIC_IP_TMP}"' EXIT
cat > "${MOTD_PUBLIC_IP_TMP}" <<'EOF'
#!/bin/sh
# Public IPv4 in the login MOTD (instance metadata first, checkip fallback)
TOKEN=$(curl -fs --max-time 2 -X PUT \
    "http://169.254.169.254/latest/api/token" \
    -H "X-aws-ec2-metadata-token-ttl-seconds: 60" 2>/dev/null) || TOKEN=""
if [ -n "$TOKEN" ]; then
    IP=$(curl -fs --max-time 2 -H "X-aws-ec2-metadata-token: $TOKEN" \
        http://169.254.169.254/latest/meta-data/public-ipv4 2>/dev/null) || IP=""
else
    IP=$(curl -fs --max-time 2 \
        http://169.254.169.254/latest/meta-data/public-ipv4 2>/dev/null) || IP=""
fi
if [ -z "$IP" ]; then
    IP=$(curl -fs --max-time 3 https://checkip.amazonaws.com 2>/dev/null) || IP=""
fi
IP=$(printf '%s' "$IP" | tr -d '\r\n[:space:]')
# -f makes HTTP errors print nothing, but never trust an answer that is not IPv4
printf '%s\n' "$IP" | grep -Eq '^([0-9]{1,3}\.){3}[0-9]{1,3}$' || exit 0
printf '\n Public IPv4:      %s\n' "$IP"
EOF

if ! sudo cmp -s "${MOTD_PUBLIC_IP_TMP}" "${MOTD_PUBLIC_IP}" 2>/dev/null; then
    sudo install -m 0755 "${MOTD_PUBLIC_IP_TMP}" "${MOTD_PUBLIC_IP}"
    echo "Login MOTD: installed ${MOTD_PUBLIC_IP##*/}"
fi
rm -f "${MOTD_PUBLIC_IP_TMP}"

########## Drop the cached sysinfo so the next login renders fresh values ##########
# The wrapper caches its output in /var/lib/landscape/landscape-sysinfo.cache
# for one minute; removing it only costs the next login the rendering time.
sudo rm -f /var/lib/landscape/landscape-sysinfo.cache

echo "Server preparation complete: ${PACKAGES[*]}"
