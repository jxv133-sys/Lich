#!/usr/bin/env bash
# One-time setup of Lich's WSL sandbox (backend = "wsl"). Run it with
#
#   lich setup-wsl
#
# from PowerShell, which creates the distro, copies this script in and runs it
# as root, then checks the result. Never run it in your everyday distro.
#
# What it does:
#   - installs the Rust and Python toolchains;
#   - creates an unprivileged user (default: agent; no sudo) that commands run as;
#   - cuts the distro off from Windows: no C: drive (or any drive) except the
#     projects folder, which /etc/fstab mounts at /lich/projects, and no
#     running Windows programs.
set -euo pipefail

PROJECTS_WIN="${1:?usage: wsl_setup.sh 'C:\\path\\to\\projects' [user] [mount]}"
AGENT="${2:-agent}"
MOUNT="${3:-/lich/projects}"

if [ "$(id -u)" != 0 ]; then echo "run as root (lich setup-wsl does)" >&2; exit 1; fi

echo "== packages"
apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
  build-essential pkg-config libssl-dev git ca-certificates curl \
  python3 python3-pip python3-venv python3-dev gcc-mingw-w64-x86-64
apt-get purge -y sudo 2>/dev/null || true
printf '[global]\nbreak-system-packages = true\n' > /etc/pip.conf  # a throwaway sandbox: let pip install
python3 -m pip install --no-cache-dir pytest

echo "== user $AGENT"
id -u "$AGENT" >/dev/null 2>&1 || useradd -m -s /bin/bash "$AGENT"
su - "$AGENT" -c 'curl -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal -c clippy,rustfmt -t x86_64-pc-windows-gnu'
# ~/.profile sources ~/.cargo/env, and every command runs in a login shell.

echo "== projects folder at $MOUNT (the only Windows folder the sandbox can see)"
mkdir -p "$MOUNT"
# fstab wants forward slashes, and spaces written as \040.
WIN=$(printf '%s' "$PROJECTS_WIN" | sed -e 's#\\#/#g' -e 's/ /\\040/g')
sed -i "\# $MOUNT #d" /etc/fstab 2>/dev/null || true
echo "$WIN $MOUNT drvfs metadata,uid=$(id -u "$AGENT"),gid=$(id -g "$AGENT") 0 0" >> /etc/fstab

echo "== cut off from Windows"
cat > /etc/wsl.conf <<EOF
[automount]
enabled = false
mountFsTab = true

[interop]
enabled = false
appendWindowsPath = false

[user]
default = $AGENT
EOF

echo "== done"
