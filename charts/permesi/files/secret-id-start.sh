# Run the application's delivery helper in a directory it owns; setgid gives the
# pod group read access. The helper stops when the issuer token is refused. Retry
# here, because a stopped sidecar would make the whole pod NotReady.
set -u
child=
trap 'kill "$child" 2>/dev/null; exit 0' TERM
directory=/var/run/openbao-secret-id/agent
mkdir -p "$directory" && chmod 2750 "$directory" || exit 1
while :; do
  python3 -I /openbao/config/openbao-agent-secret-id-issuer.py --directory "$directory" "$@" &
  child=$!
  wait "$child"
  sleep 10
done
