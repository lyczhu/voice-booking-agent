#!/bin/sh
# Gives the container user (uid/gid 10001) group read on the service-account key:
# file 640, directory 750. Linux only; chmod has no effect on Windows/DrvFs mounts.
set -eu

GID=10001
KEY="${1:-secrets/google-service-account.json}"

if [ ! -f "$KEY" ]; then
    echo "missing key file: $KEY" >&2
    exit 1
fi
if [ "$(id -u)" -ne 0 ]; then
    echo "run as root: sudo deploy/prepare-secrets.sh $KEY" >&2
    exit 1
fi

DIR=$(dirname "$KEY")

chown "root:$GID" "$KEY"
chmod 640 "$KEY"
chown "root:$GID" "$DIR"
chmod 750 "$DIR"

printf 'ok  %s  %s %s\n' "$KEY" "$(stat -c '%u:%g' "$KEY")" "$(stat -c '%a' "$KEY")"
printf 'ok  %s  %s %s\n' "$DIR" "$(stat -c '%u:%g' "$DIR")" "$(stat -c '%a' "$DIR")"