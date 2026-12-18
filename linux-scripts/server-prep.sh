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
# Panel installers such as CloudPanel wipe /etc/update-motd.d down to their own
# banner, so the login loses the statistics block. Two entries are (re)created
# here idempotently:
#   50-landscape-sysinfo  system statistics (load, disk, memory, swap, ...)
#   60-public-ip          public IPv4, provider-agnostic
# The stock 50-landscape-sysinfo is a symlink to landscape-sysinfo.wrapper,
# created only by the landscape-common postinst, and that wrapper hides the
# whole block while the 1-minute load average exceeds the core count. The entry
# written below calls landscape-sysinfo directly so the numbers always show.
# Run this script after the panel install (or re-run it); a reinstall of
# landscape-common puts its symlink back and a re-run replaces it again.
MOTD_DIR=/etc/update-motd.d
MOTD_STATS="${MOTD_DIR}/50-landscape-sysinfo"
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
MOTD_TMP=$(mktemp)
trap 'rm -f "${MOTD_TMP}"' EXIT

cat > "${MOTD_TMP}" <<'EOF'
#!/bin/sh
# System statistics for the login MOTD.
# landscape-common ships this entry as a symlink to landscape-sysinfo.wrapper,
# which suppresses the whole block while the 1-minute load average is above the
# number of cores ("System information disabled due to load higher than N").
# This entry calls landscape-sysinfo directly so the numbers always show.
[ -x /usr/bin/landscape-sysinfo ] || exit 0
printf '\n System information as of %s\n\n%s\n' \
    "$(date)" "$(/usr/bin/landscape-sysinfo 2>/dev/null)"
EOF

# The stock entry is a symlink to the package wrapper: remove it first, so
# install writes a regular file instead of following the link into /usr/share.
if [ -L "${MOTD_STATS}" ]; then
    sudo rm -f "${MOTD_STATS}"
fi
if ! sudo cmp -s "${MOTD_TMP}" "${MOTD_STATS}" 2>/dev/null; then
    sudo install -m 0755 "${MOTD_TMP}" "${MOTD_STATS}"
    echo "Login MOTD: installed ${MOTD_STATS##*/}"
fi

########## Show the public IPv4 in the login MOTD ##########
# Provider-agnostic, it sorts after 50-landscape-sysinfo (60 > 50), and works on
# any host: bare metal, VPS, AWS, Oracle Cloud, Google Cloud, Azure,
# DigitalOcean, Hetzner (see the lookup order inside the entry).
cat > "${MOTD_TMP}" <<'EOF'
#!/bin/sh
# Public IPv4 for the login MOTD, provider-agnostic:
#   1. the source address of the default route, when it is already public
#   2. the instance metadata service of the provider, detected from DMI
#   3. https://checkip.amazonaws.com, the egress address (on a host behind NAT
#      it is the public IPv4 that actually reaches the internet)
DMI_DIR="${DMI_DIR:-/sys/class/dmi/id}"

is_ipv4() {
    printf '%s\n' "$1" | grep -Eq '^([0-9]{1,3}\.){3}[0-9]{1,3}$'
}

is_private() {
    case "$1" in
        10.*|127.*|0.*|169.254.*|192.168.*|172.1[6-9].*|172.2[0-9].*|172.3[01].*) return 0 ;;
        100.6[4-9].*|100.[7-9][0-9].*|100.1[01][0-9].*|100.12[0-7].*) return 0 ;;
        *) return 1 ;;
    esac
}

dmi() { cat "${DMI_DIR}/$1" 2>/dev/null; }

metadata_ip() {
    case "$1" in
        aws)
            token=$(curl -fs --max-time 2 -X PUT \
                "http://169.254.169.254/latest/api/token" \
                -H "X-aws-ec2-metadata-token-ttl-seconds: 60" 2>/dev/null) || token=""
            if [ -n "$token" ]; then
                curl -fs --max-time 2 -H "X-aws-ec2-metadata-token: $token" \
                    http://169.254.169.254/latest/meta-data/public-ipv4 2>/dev/null
            else
                curl -fs --max-time 2 \
                    http://169.254.169.254/latest/meta-data/public-ipv4 2>/dev/null
            fi
            ;;
        oci)
            # Oracle Cloud: /opc/v2/vnics/ carries "publicIp" only when the VNIC
            # has one; behind a NAT gateway it is absent and checkip answers.
            curl -fs --max-time 2 -H "Authorization: Bearer ***" \
                http://169.254.169.254/opc/v2/vnics/ 2>/dev/null |
                grep -o '"publicIp"[[:space:]]*:[[:space:]]*"[^"]*"' | head -n 1 |
                sed 's/^[^:]*:[[:space:]]*"//; s/"$//'
            ;;
        gcp)
            curl -fs --max-time 2 -H "Metadata-Flavor: Google" \
                http://metadata.google.internal/computeMetadata/v1/instance/network-interfaces/0/access-configs/0/external-ip 2>/dev/null
            ;;
        azure)
            curl -fs --max-time 2 -H "Metadata:true" --noproxy '*' \
                "http://169.254.169.254/metadata/instance/network/interface/0/ipv4/ipAddress/0/publicIpAddress?api-version=2021-02-01&format=text" 2>/dev/null
            ;;
        do)
            curl -fs --max-time 2 \
                http://169.254.169.254/metadata/v1/interfaces/public/0/ipv4/address 2>/dev/null
            ;;
        hetzner)
            curl -fs --max-time 2 \
                http://169.254.169.254/hetzner/v1/metadata/public-ipv4 2>/dev/null
            ;;
    esac
}

IP=""

# 1) public address already on the default route (bare metal, VPS without NAT)
SRC=$(ip -4 route get 1.1.1.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -n 1)
if is_ipv4 "$SRC" && ! is_private "$SRC"; then
    IP="$SRC"
fi

# 2) cloud instance metadata, one provider picked from DMI so the lookup never
#    waits on the wrong endpoint
if [ -z "$IP" ]; then
    dmi_info="$(dmi sys_vendor) $(dmi product_name) $(dmi board_vendor) $(dmi bios_vendor) $(dmi chassis_asset_tag)"
    case "$dmi_info" in
        *"Amazon EC2"*) provider=aws ;;
        *Oracle*) provider=oci ;;
        *Google*) provider=gcp ;;
        *Microsoft*) provider=azure ;;
        *DigitalOcean*) provider=do ;;
        *Hetzner*) provider=hetzner ;;
        *) provider="" ;;
    esac
    if [ -n "$provider" ]; then
        IP=$(metadata_ip "$provider")
    fi
fi

# 3) egress address, valid on any provider
IP=$(printf '%s' "$IP" | tr -d '\r\n[:space:]')
if ! is_ipv4 "$IP"; then
    IP=$(curl -fs --max-time 3 https://checkip.amazonaws.com 2>/dev/null | tr -d '\r\n[:space:]')
fi

# -f makes HTTP errors print nothing, but never trust an answer that is not IPv4
is_ipv4 "$IP" || exit 0
printf '\n Public IPv4:      %s\n' "$IP"
EOF

if ! sudo cmp -s "${MOTD_TMP}" "${MOTD_PUBLIC_IP}" 2>/dev/null; then
    sudo install -m 0755 "${MOTD_TMP}" "${MOTD_PUBLIC_IP}"
    echo "Login MOTD: installed ${MOTD_PUBLIC_IP##*/}"
fi
rm -f "${MOTD_TMP}"

echo "Server preparation complete: ${PACKAGES[*]}"
