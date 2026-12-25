#!/bin/sh
set -eu
umask 077

backup_dir=/backups
success_file="$backup_dir/.last-success"
failure_file="$backup_dir/.last-failure"

read_last_success() {
    last_success=0
    last_bundle=
    if [ -r "$success_file" ]; then
        read -r last_success last_bundle < "$success_file" || return 1
        case "$last_success" in ""|*[!0-9]*) return 1 ;; esac
    fi
}

backup_health() {
    if [ -s "$failure_file" ]; then
        cat "$failure_file" >&2
        return 1
    fi
    read_last_success
    now=$(date +%s)
    if [ "$last_success" -gt "$now" ] || [ "$((now - last_success))" -gt "$((26 * 3600))" ] ||
        [ ! -f "$backup_dir/$last_bundle/database.dump" ] || [ ! -f "$backup_dir/$last_bundle/media.tgz" ] ||
        [ ! -s "$backup_dir/$last_bundle/verification.txt" ]; then
        echo 'No complete, verified ERP backup from the last 26 hours.' >&2
        return 1
    fi
    printf 'Last verified backup: %s\n' "$last_bundle"
}

backup_once() {
    chmod 700 "$backup_dir"
    exec 9>"$backup_dir/.backup.lock"
    flock -x 9
    pending=
    marker=
    cleanup() {
        result=$?
        if [ -n "$pending" ]; then rm -rf -- "$pending"; fi
        if [ -n "$marker" ]; then rm -f -- "$marker"; fi
        if [ "$result" -ne 0 ]; then
            printf 'ERP backup failed at %s. See backup service logs.\n' "$(date '+%F %T %Z')" > "$failure_file"
            cat "$failure_file" >&2
        fi
    }
    trap cleanup EXIT
    trap 'exit 1' HUP INT TERM

    stamp=$(date -u +%Y%m%dT%H%M%SZ)
    pending=$(mktemp -d "$backup_dir/.pending-$stamp.XXXXXXXX")
    bundle="erp-${pending##*/.pending-}"
    printf 'Creating ERP backup %s\n' "$bundle"
    PGPASSWORD="$POSTGRES_PASSWORD" PGCONNECT_TIMEOUT=10 pg_dump \
        --host="$POSTGRES_HOST" --port="$POSTGRES_PORT" --username="$POSTGRES_USER" \
        --format=custom --no-owner --no-privileges --lock-wait-timeout=15000 \
        --file="$pending/database.dump" "$POSTGRES_DB"
    tar -czf "$pending/media.tgz" -C /media .
    (cd "$pending" && sha256sum database.dump media.tgz > SHA256SUMS)
    sh /backup-scripts/restore-check.sh "$pending" > "$pending/verification.txt"
    cat "$pending/verification.txt"

    mv -- "$pending" "$backup_dir/$bundle"
    pending=
    marker=$(mktemp "$backup_dir/.last-success.XXXXXXXX")
    printf '%s %s\n' "$(date +%s)" "$bundle" > "$marker"
    mv -f -- "$marker" "$success_file"
    marker=
    rm -f -- "$failure_file"
    find "$backup_dir" -maxdepth 1 -type d -name 'erp-????????T??????Z.????????' -mtime +13 \
        -exec sh -c 'for item do
            if [ -s "$item/verification.txt" ]; then rm -rf -- "$item"; fi
        done' sh {} +
    printf 'Verified backup published: %s\n' "$bundle"
}

backup_daily() {
    trap 'exit 0' HUP INT TERM
    while :; do
        now=$(date +%s)
        due=$(date -d "$(date +%F) 02:00:00" +%s)
        if [ "$now" -lt "$due" ]; then due=$((due - 86400)); fi
        if ! read_last_success || [ "$last_success" -lt "$due" ] || ! backup_health >/dev/null 2>&1; then
            if ! sh /backup-scripts/backup.sh once; then
                echo 'ERP backup will retry in five minutes.' >&2
                sleep 300 &
                wait "$!"
                continue
            fi
        fi
        sleep 60 &
        wait "$!"
    done
}

case "${1:-once}" in
    once) backup_once ;;
    daily) backup_daily ;;
    health) backup_health ;;
    *) echo 'Expected once, daily, or health.' >&2; exit 2 ;;
esac
