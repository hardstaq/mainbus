#!/usr/bin/env bash
# Picks up a rotated upstream credential without a restart (README.md,
# "Rotating the upstream credential").
#
# The Secret mail-relay-upstream is mounted as a volume (not with subPath, so
# kubelet replaces its files when the Secret changes). The image's start-up
# builds /etc/postfix/sasl_passwd once, from RELAYHOST_USERNAME and
# RELAYHOST_PASSWORD_FILE. This script keeps it in step afterwards:
#
#   bash sasl-watch.sh         run by the image's start-up, which runs every
#                              *.sh in /docker-init.d/ after its own set-up:
#                              registers the watcher with supervisord
#   bash sasl-watch.sh watch   the watcher, run and restarted by supervisord
#   bash sasl-watch.sh sync    one comparison, for tests and by hand
#
# When the files differ from the map, it rewrites the map (mode 0600),
# rebuilds it with postmap, reloads Postfix and flushes the queue, so mail
# deferred with the old credential leaves at once. It never prints the
# credential. No new process image: bash, postconf, postmap and postfix of
# the image itself, in the relay's container with its security context.
#
# Flux substitutes dollar-brace variables in everything under platform/,
# this file included (it becomes a ConfigMap): it uses only the $name form.
set -u

SELF=/docker-init.d/sasl-watch.sh
DIR=/run/secrets/mail-relay-upstream
MAP=/etc/postfix/sasl_passwd
INTERVAL="$(printenv SASL_WATCH_INTERVAL || echo 30)"

log() { echo "sasl-watch: $*"; }

register() {
  if grep -q '^\[program:sasl-watch\]' /etc/supervisord.conf; then
    return 0
  fi
  cat >>/etc/supervisord.conf <<EOF

[program:sasl-watch]
command         = bash $SELF watch
autostart       = true
autorestart     = true
startsecs       = 0
stdout_logfile  = /dev/stdout
stderr_logfile  = /dev/stderr
stdout_logfile_maxbytes = 0
stderr_logfile_maxbytes = 0
EOF
  log "registered with supervisord, checking $DIR every $INTERVAL s"
}

# 0: the map matches the files (or was rebuilt), 1: the files are unusable.
sync() {
  local user pass host want
  if [[ ! -s $DIR/RELAYHOST_USERNAME || ! -s $DIR/RELAYHOST_PASSWORD ]]; then
    log "no RELAYHOST_USERNAME or RELAYHOST_PASSWORD in $DIR: map left as it is"
    return 1
  fi
  # As the image reads them (file_env): trailing newlines dropped.
  user="$(<"$DIR/RELAYHOST_USERNAME")"
  pass="$(<"$DIR/RELAYHOST_PASSWORD")"
  # The key the image writes: SASL_RELAYHOST if set, else the relay host.
  host="$(printenv SASL_RELAYHOST || postconf -h relayhost)"
  if [[ -z $host ]]; then
    log "no relayhost configured: nothing to authenticate to"
    return 1
  fi
  want="$host $user:$pass"
  if [[ -f $MAP && "$(<"$MAP")" == "$want" ]]; then
    return 0
  fi
  (
    umask 077
    printf '%s\n' "$want" >"$MAP.new"
  ) && mv -f "$MAP.new" "$MAP" &&
    postmap "lmdb:$MAP" &&
    chown root:root "$MAP" "$MAP.lmdb" &&
    chmod 0600 "$MAP" "$MAP.lmdb" || {
    log "could not rebuild $MAP"
    return 1
  }
  # What the image sets when it has a credential at start (idempotent).
  postconf -e smtp_sasl_auth_enable=yes "smtp_sasl_password_maps=lmdb:$MAP" \
    smtp_sasl_security_options=noanonymous smtp_sasl_tls_security_options=noanonymous
  if postfix status >/dev/null 2>&1; then
    postfix reload >/dev/null 2>&1 && postfix flush
    log "upstream credential changed: SASL map rebuilt, Postfix reloaded, queue flushed"
  else
    log "upstream credential changed: SASL map rebuilt (Postfix not running yet)"
  fi
}

watch() {
  trap 'exit 0' TERM INT
  log "watching $DIR every $INTERVAL s"
  while :; do
    sync || true
    sleep "$INTERVAL" &
    wait $!
  done
}

case "$*" in
"" | register) register ;;
watch) watch ;;
sync) sync ;;
*)
  echo "usage: $0 [register|watch|sync]" >&2
  exit 2
  ;;
esac
