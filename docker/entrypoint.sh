#!/bin/sh
set -e

python3 /buildctrl/container_setup.py check
PYTHONPATH="/${PYTHONPATH:+:$PYTHONPATH}" python3 -c 'from buildctrl.projects import restore_projects; restore_projects()'
case "${BUILDCRATE_SSH:-0}" in
    0) ;;
    1)
        keys=/run/buildcrate-authorized-keys
        if [ ! -r "$keys" ] || grep -q 'PRIVATE KEY' "$keys" || ! ssh-keygen -l -f "$keys" >/dev/null; then
            echo "Buildcrate SSH: supply a readable public authorized-keys file" >&2
            exit 1
        fi
        mkdir -p "$HOME/.buildcrate-ssh" /crates/.buildcrate-ssh
        chmod 700 "$HOME/.buildcrate-ssh" /crates/.buildcrate-ssh
        install -m 600 "$keys" "$HOME/.buildcrate-ssh/authorized_keys"
        hostkey=/crates/.buildcrate-ssh/ssh_host_ed25519_key
        if [ ! -f "$hostkey" ]; then
            ssh-keygen -q -t ed25519 -N "" -f "$hostkey"
        fi
        /usr/sbin/sshd -e -f /etc/ssh/buildcrate_sshd_config \
            -o "AllowUsers=${BUILD_USER}" -o "SetEnv=PATH=${PATH}"
        ;;
    *) echo "Buildcrate SSH: BUILDCRATE_SSH must be 0 or 1" >&2; exit 1 ;;
esac
exec "$@"
