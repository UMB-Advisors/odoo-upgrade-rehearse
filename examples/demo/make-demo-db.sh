#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Build an Odoo demo database to rehearse on: a pg_dump -Fc file and a filestore tarball, no real data.
#
#   examples/demo/make-demo-db.sh OUTDIR [IMAGE] [MODULES]
#
# IMAGE defaults to odoo:19.0-20260723, MODULES to contacts,mail,account,sale_management,stock,website.
# Installs MODULES with Odoo's demo data, then seed_demo.py adds a few records that no module owns (a
# partner with an attachment, a product with a cost, a posted invoice), so the cannot-pass proof has
# targets that are not module data. Everything runs on an --internal docker network with no host address on
# the bridge (inhibit_ipv4: no egress, and host services on the gateway stay out of reach). Demo data only;
# no egress guard runs here (the rehearsal runs its own before any boot).
# DEMO=0 installs without Odoo's demo data (the seed still runs): closer to a production database, which
# loads no demo data, so the upgrade does not reconcile 19.0 demo records against 20.0 demo files.
# Writes OUTDIR/demo.dump and OUTDIR/demo-filestore.tar.gz. Containers are named ${PREFIX:-rehearse}-demo-*.
set -uo pipefail
outdir=${1:?usage: make-demo-db.sh OUTDIR [IMAGE] [MODULES]}
image=${2:-odoo:19.0-20260723}
modules=${3:-contacts,mail,account,sale_management,stock,website}
here=$(cd "$(dirname "$0")" && pwd)
p=${PREFIX:-rehearse}-demo memory=${MEMORY:-6g}
mkdir -p "$outdir" && outdir=$(cd "$outdir" && pwd) || exit 1
data=$(mktemp -d) || exit 1
cleanup() { docker rm -fv "$p-db" "$p-odoo" >/dev/null 2>&1; docker network rm "$p-net" >/dev/null 2>&1; rm -rf "$data"; }
docker network create --internal -o com.docker.network.bridge.inhibit_ipv4=true "$p-net" >/dev/null || { echo "network $p-net exists (another build running?)"; exit 1; }
trap cleanup EXIT
docker run -d --name "$p-db" --network "$p-net" --memory "$memory" -e POSTGRES_USER=odoo -e POSTGRES_PASSWORD=odoo \
  -e POSTGRES_DB=postgres postgres:16 >/dev/null || exit 1
for _ in $(seq 60); do docker exec "$p-db" pg_isready -U odoo -q && break; sleep 1; done
sleep 2
odoo() {
  docker run -i --rm --name "$p-odoo" --network "$p-net" --memory "$memory" --user "$(id -u):$(id -g)" -e HOME=/tmp \
    -v "$data:/var/lib/odoo" -v "$here:/demo:ro" --entrypoint odoo "$image" "$@" \
    --db_host "$p-db" --db_user odoo --db_password odoo -D /var/lib/odoo -d demo --max-cron-threads=0
}
demo=(--with-demo); [ "${DEMO:-1}" = 1 ] || demo=()
odoo -i "$modules" "${demo[@]}" --stop-after-init --no-http > "$outdir/install.log" 2>&1 ||
  { echo "install failed, see $outdir/install.log"; exit 1; }
odoo shell --no-http < "$here/seed_demo.py" > "$outdir/seed.log" 2>&1 && grep -q "SEED DONE" "$outdir/seed.log" ||
  { echo "seed failed, see $outdir/seed.log"; exit 1; }
docker exec "$p-db" pg_dump -U odoo -Fc demo > "$outdir/demo.dump" || exit 1
tar -czf "$outdir/demo-filestore.tar.gz" -C "$data/filestore" demo || exit 1
echo "demo database: $outdir/demo.dump ($(du -h "$outdir/demo.dump" | cut -f1)), filestore $outdir/demo-filestore.tar.gz"
grep "SEED" "$outdir/seed.log"
