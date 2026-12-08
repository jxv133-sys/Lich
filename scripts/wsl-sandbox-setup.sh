#!/usr/bin/env bash
# One-time setup of Lich's WSL sandbox (engine = "lite", backend = "wsl").
# Run it as root inside a NEW, empty Debian distro, never your everyday one:
#
#   wsl --install Debian --name lich-sandbox --no-launch
#   wsl -d lich-sandbox -u root -- bash "/mnt/c/path/to/lich/scripts/wsl-sandbox-setup.sh" "C:\path\to\lich\projects"
#   wsl --terminate lich-sandbox
#
# What it does:
#   - installs the Rust and Python toolchains;
#   - creates an unprivileged user (default: agent; no sudo) that commands run as;
#   - cuts the distro off from Windows: no C: drive (or any drive) except the
#     projects folder, which /etc/fstab mounts at /lich/projects, and no
#     running Windows programs;
# Optional, so every run starts from a clean copy (set wsl_base in lich.toml):
#   wsl --export lich-sandbox C:\path\to\lich\lich-sandbox.tar
set -euo pipefail

PROJECTS_WIN="${1:?usage: wsl-sandbox-setup.sh 'C:\\path\\to\\projects' [user]}"
AGENT="${2:-agent}"
MOUNT=/lich/projects

if [ "$(id -u)" != 0 ]; then echo "run as root: wsl -d <distro> -u root -- bash $0 ..." >&2; exit 1; fi

echo "== packages"
apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
  build-essential pkg-config libssl-dev git ca-certificates curl \
  python3 python3-pip python3-venv python3-dev gcc-mingw-w64-x86-64
apt-get purge -y sudo 2>/dev/null || true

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

echo
echo "Done. Now, in PowerShell:"
echo "  wsl --terminate lich-sandbox"
echo "  wsl -d lich-sandbox -- ls $MOUNT          # should list your projects, and nothing else of Windows"
echo "Optional clean copy per run:  wsl --export lich-sandbox C:\\path\\to\\lich\\lich-sandbox.tar"
echo "then set wsl_base to that file in lich.toml (or on the settings page)."
