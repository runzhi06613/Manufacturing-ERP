#!/bin/sh
set -eu
umask 077

if [ "$#" -gt 1 ]; then
    echo 'Provide a single backup folder name or omit it to verify the latest backup.' >&2
    exit 2
fi
if [ "$#" -eq 1 ]; then
    bundle=${1#/backups/}
else
    read -r verified_at bundle < /backups/.last-success
fi
case "$bundle" in
    */*) echo 'Provide a backup folder directly inside /backups.' >&2; exit 2 ;;
    erp-????????T??????Z.????????|.pending-????????T??????Z.????????) ;;
    *) echo 'Unrecognized ERP backup folder name.' >&2; exit 2 ;;
esac
archive="/backups/$bundle"
started=$(date +%s)
if ! (cd "$archive" && test "$(sha256sum database.dump media.tgz)" = "$(cat SHA256SUMS)"); then
    echo 'The database or media archive failed checksum verification.' >&2
    exit 1
fi

scratch=$(mktemp -d /tmp/erp-restore.XXXXXXXX)
cleanup() {
    if [ -s "$scratch/db/postmaster.pid" ]; then
        gosu postgres pg_ctl -D "$scratch/db" -m fast -w stop >/dev/null || true
    fi
    rm -rf -- "$scratch"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
chown postgres:postgres "$scratch"
install -d -o postgres -g postgres -m 0700 "$scratch/socket"
mkdir "$scratch/media"
tar -xzf "$archive/media.tgz" -C "$scratch/media"

gosu postgres initdb -D "$scratch/db" --no-sync --locale=C --encoding=UTF8 \
    --auth-local=trust --auth-host=reject >/dev/null
gosu postgres pg_ctl -D "$scratch/db" \
    -o "-c listen_addresses='' -c unix_socket_directories=$scratch/socket -c fsync=off" -w start >/dev/null
export PGHOST="$scratch/socket" PGPORT=5432 PGUSER=postgres PGDATABASE=erp_restore_check
unset PGPASSWORD PGSERVICE PGHOSTADDR
createdb "$PGDATABASE"
pg_restore --exit-on-error --single-transaction --no-owner --no-privileges \
    --dbname="$PGDATABASE" "$archive/database.dump"
psql -X --set ON_ERROR_STOP=1 --file=/backup-scripts/restore-check.sql
psql -XAt --set ON_ERROR_STOP=1 > "$scratch/image-paths" <<'SQL'
SELECT image FROM store_product WHERE image <> ''
UNION SELECT image FROM store_productgroup WHERE image <> ''
UNION SELECT image FROM store_incomingstock WHERE image <> ''
UNION SELECT image FROM store_feedbackimage WHERE image <> '';
SELECT EXISTS (
    SELECT 1 FROM information_schema.columns
    WHERE table_schema = 'public' AND table_name = 'store_receiptdraft' AND column_name = 'source_photo'
) AS has_receipt_photo \gset
\if :has_receipt_photo
SELECT source_photo FROM store_receiptdraft WHERE source_photo <> '';
\endif
SQL
image_count=0
while IFS= read -r path; do
    case "$path" in
        /*|../*|*/../*|*/..) echo 'Invalid image path in the restored database.' >&2; exit 1 ;;
    esac
    if [ ! -s "$scratch/media/$path" ]; then
        printf 'Restored media is missing a referenced file: %s\n' "$path" >&2
        exit 1
    fi
    image_count=$((image_count + 1))
done < "$scratch/image-paths"
printf 'Referenced media files verified: %s\n' "$image_count"
printf 'Restore verified at %s. Elapsed seconds: %s\n' "$(date -u '+%FT%TZ')" "$(( $(date +%s) - started ))"
