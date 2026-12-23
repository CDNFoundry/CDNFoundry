#!/bin/sh
# Runs as root over SSH after the host bootstrap: installs the WireGuard tools and checks that the kernel can create an interface.
set -eu
. "${CDNF_OS_RELEASE:-/etc/os-release}"
if ! command -v wg >/dev/null 2>&1; then
    family=''
    for candidate in "$ID" ${ID_LIKE:-}; do
        case "$candidate" in
            ubuntu|debian) family=apt-get; break ;;
            fedora|rhel|centos|rocky|almalinux|ol) family=dnf; break ;;
            alpine) family=apk; break ;;
            arch|manjaro) family=pacman; break ;;
            opensuse*|sles|suse) family=zypper; break ;;
        esac
    done
    case "$family" in
        apt-get) export DEBIAN_FRONTEND=noninteractive; apt-get update -qq; apt-get install -y -qq wireguard-tools ;;
        dnf) manager=dnf; command -v dnf >/dev/null || manager=yum; "$manager" install -y wireguard-tools ;;
        apk) apk add --no-cache wireguard-tools ;;
        pacman) pacman -S --needed --noconfirm wireguard-tools ;;
        zypper) zypper --non-interactive install wireguard-tools ;;
        *) echo "Unsupported Linux distribution for automatic installation of WireGuard: $ID. Install wireguard-tools before retrying." >&2; exit 1 ;;
    esac
fi
# A probe interface proves kernel support and is removed at once; nothing else on the host changes.
ip link del cdnfprobe 2>/dev/null || true
if ! ip link add cdnfprobe type wireguard 2>/dev/null; then
    echo "This kernel has no WireGuard support. Use a kernel of 5.6 or later with the wireguard module, or give the nodes a private network." >&2
    exit 1
fi
ip link del cdnfprobe
