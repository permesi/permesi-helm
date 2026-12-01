#!/bin/sh
# Mailpit loads its TLS keypair only at startup. Keep the capture database and
# restart just the listener after Agent atomically publishes a replacement.
set -eu
pid=
stop() {
    if [ -n "$pid" ]; then
        kill -TERM "$pid" 2>/dev/null || :
        wait "$pid" || :
    fi
}
trap 'stop; exit 0' TERM INT
while :; do
    generation=$(sha256sum /tls/bundle.pem)
    /mailpit "$@" &
    pid=$!
    while kill -0 "$pid" 2>/dev/null; do
        sleep 2
        if [ "$(sha256sum /tls/bundle.pem)" != "$generation" ]; then
            break
        fi
    done
    if ! kill -0 "$pid" 2>/dev/null; then
        wait "$pid"
        exit $?
    fi
    stop
    pid=
done
