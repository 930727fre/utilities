FROM alpine:3.19

# rclone   — restic's `rclone:` backend uses rclone as a WebDAV bridge
#            (restic has no native WebDAV support). Also carries the
#            existing rclone.conf shared with homelab/rclone.
# restic   — content-addressable dedup backup. Replaces the previous
#            tarball approach: repeated chunks across snapshots share
#            storage, so 90d retention costs ~1-2x base repo size
#            instead of 90x tarball size. Encryption + integrity check
#            built in (state-of-the-art AES-256-CTR + Poly1305-ChaCha20),
#            so we back up via plain `nas:` remote — no rclone-crypt
#            wrapper needed, would just double-encrypt.
# sqlite   — hot .db snapshot via `sqlite3 .backup`. Restic reads
#            filesystem, can't hand it a live wal-mode db.
# jq       — parse `restic snapshots --json` in restore.sh (shell text
#            parsing on restic output is fragile).
# postgresql-client — pg_dump binary for the immich case in backup.sh.
# alpine's default package pulls a matching-major client; forward-
# compatible with Immich's postgres 14 server.
# par2cmdline — Reed-Solomon parity for files in /secrets/. Backup
# generates a .par2 sidecar (10% redundancy) for each blob the user
# drops in, ships it alongside the blob to both tiers, weekly verify
# runs par2 verify. Catches within-tier bit-rot even when all tiers
# agree byte-wise (par2 witnesses the original state at seal-time).
RUN apk add --no-cache rclone restic sqlite tzdata jq postgresql-client par2cmdline

# Alpine has no timezone set by default (crond runs on UTC) — the
# cron line below is written in Taipei local time, so without this
# it fires 8h later than intended (0700 local became 1500 local once,
# i.e. UTC 0700).
ENV TZ=Asia/Taipei
RUN ln -snf /usr/share/zoneinfo/$TZ /etc/localtime

COPY backup.sh init-repos.sh /
RUN chmod +x /backup.sh /init-repos.sh

RUN mkdir -p /var/spool/cron/crontabs && \
    echo "0 7 * * * /backup.sh >> /var/log/backup.log 2>&1" > /var/spool/cron/crontabs/root

CMD ["crond", "-f", "-d", "8"]
