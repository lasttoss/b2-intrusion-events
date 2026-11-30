#!/usr/bin/env bash
# Create the bind-mount sources before compose does, owned by the user who will write into them.
#
# `out/` is git-ignored and api, worker and maintenance run as ${HOST_UID}:${HOST_GID}. Docker creates a
# missing bind-mount source as root:root, so on a clean clone the first `up` gave the containers a /out they
# could not write: b2.db could not be created and the api crash-looped on "attempt to write a readonly
# database". Running this first (make up does) makes the directory with the invoking user's ownership.
#
# Idempotent: it only mkdir -p's, so a warm checkout is unchanged by a second run.
set -euo pipefail
cd "$(dirname "$0")/.."

mkdir -p out/live out/clips out/snap out/backups "${DEMO_DATA_DIR:-./data}"

# The best we can do without root: say it here, rather than at 3 a.m. in the api log.
# A fresh clone has no .env at all (it is git-ignored), so the read has to survive its absence: under
# `set -e` an awk on a missing file aborts the script before the first `make up` of a clean checkout.
read_env() {
  [ -f .env ] || return 0
  awk -F= -v key="$1" '$1==key{print $2}' .env | tail -1
}
want_uid="$(read_env HOST_UID)"
want_gid="$(read_env HOST_GID)"
want="${want_uid:-$(id -u)}:${want_gid:-$(id -g)}"
have="$(id -u):$(id -g)"
if [ "$want" != "$have" ]; then
  printf 'preflight: %s sets HOST_UID:HOST_GID=%s but this shell is %s\n' ".env" "$want" "$have"
  printf 'preflight: the containers will not be able to write ./out; fix with: chown -R %s out (as root)\n' "$want"
fi
printf 'preflight: %s/out ready (owner %s)\n' "$PWD" "$have"
