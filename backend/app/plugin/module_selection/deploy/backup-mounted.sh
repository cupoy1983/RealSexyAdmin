#!/bin/sh
# Host-side guard: run one backup only on the explicitly configured data disk.
set -eu

: "${SELECTION_BACKUP_MOUNT:?Set the existing backup mount point}"
: "${SELECTION_BACKUP_UUID:?Set the verified filesystem UUID}"
: "${SELECTION_BACKUP_DIR:?Set the existing backup destination}"

mountpoint -q -- "$SELECTION_BACKUP_MOUNT" || {
    echo 'Backup refused: expected disk is not mounted' >&2
    exit 1
}
actual_uuid=$(findmnt --noheadings --output UUID --target "$SELECTION_BACKUP_MOUNT")
[ "$actual_uuid" = "$SELECTION_BACKUP_UUID" ] || {
    echo 'Backup refused: mounted disk identity does not match' >&2
    exit 1
}
mount_root=$(realpath -e -- "$SELECTION_BACKUP_MOUNT")
destination=$(realpath -e -- "$SELECTION_BACKUP_DIR")
case "$destination/" in
    "$mount_root/"*) ;;
    *) echo 'Backup refused: destination is outside the expected disk' >&2; exit 1 ;;
esac
[ "$(stat -c %d -- "$destination")" = "$(stat -c %d -- "$mount_root")" ]
[ "$(stat -c %d -- "$destination")" != "$(stat -c %d /)" ]
[ -d "$destination" ] && [ -w "$destination" ]

cd -- "$(dirname -- "$0")"
docker compose --profile backup run --rm --no-deps backup \
    python -m module_selection.collection.backup_sync \
    --source /data/batches --destination /backup \
    --state-dir /data/private/backup --once

exec docker compose --profile backup run --rm --no-deps backup \
    python -m module_selection.collection.diagnostic_backup \
    --source /data/diagnostics --destination /backup/diagnostics
