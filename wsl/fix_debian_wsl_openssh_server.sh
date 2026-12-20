#!/bin/sh
# WSL1 fix: openssh-server postinst calls systemd-sysusers, which takes an
# flock() on /etc/passwd; WSL1's filesystem returns EINVAL for that lock, so
# dpkg fails with "Failed to take /etc/passwd lock: Invalid argument" and the
# package is left half-configured (iF).
#
# Installs a PERMANENT wrapper at /usr/local/sbin/systemd-sysusers that skips
# only the openssh-server.conf invocation (the sshd user is created below) and
# passes every other call through to the real binary. So future openssh-server
# upgrades will not hit this again.
#
# Idempotent. Run as root:  sudo sh ~/fix-openssh-wsl.sh
set -u

[ "$(id -u)" = 0 ] || {
  echo "run as root: sudo sh $0" >&2
  exit 1
}

REAL=""
for p in /usr/bin/systemd-sysusers /usr/sbin/systemd-sysusers; do
  [ -x "$p" ] && REAL="$p" && break
done
W=/usr/local/sbin/systemd-sysusers

echo "[1/4] wrapper: $W"
mkdir -p /usr/local/sbin
if [ -n "$REAL" ]; then
  {
    printf '#!/bin/sh\n'
    printf '# WSL1: flock() on /etc/passwd returns EINVAL; openssh-server postinst\n'
    printf '# must not fail on it. Skip only that call, pass the rest through.\n'
    printf 'case "$*" in\n'
    printf '    *openssh-server.conf*) exit 0 ;;\n'
    printf 'esac\n'
    printf 'exec %s "$@"\n' "$REAL"
  } >"$W"
  chmod 755 "$W"
  chown root:root "$W"
  echo "      resolves to: $(command -v systemd-sysusers)"
else
  echo "      systemd-sysusers not installed, skipped"
fi

echo "[2/4] sshd privsep user"
if getent passwd sshd >/dev/null; then
  echo "      exists: $(getent passwd sshd)"
else
  useradd --system --home /run/sshd --no-create-home --shell /usr/sbin/nologin --user-group sshd
  echo "      created: $(getent passwd sshd)"
fi

echo "[3/4] dpkg --configure -a"
DEBIAN_FRONTEND=noninteractive dpkg --configure -a || true
mkdir -p /run/sshd && chmod 0755 /run/sshd
if /usr/sbin/sshd -t; then echo "      sshd -t: OK"; else echo "      sshd -t: FAILED"; fi

echo "[4/4] update copy in zhang's home"
H=$(getent passwd zhang | cut -d: -f6)
if [ -n "${H:-}" ] && [ -f "$0" ] && [ "$0" != "$H/fix-openssh-wsl.sh" ]; then
  cp -f "$0" "$H/fix-openssh-wsl.sh"
  chown zhang:zhang "$H/fix-openssh-wsl.sh"
  chmod 750 "$H/fix-openssh-wsl.sh"
  echo "      -> $H/fix-openssh-wsl.sh"
fi

dpkg -l openssh-server 2>/dev/null | awk '/^ii/ {print "state:", $1, $2, $3}'
echo "done."
