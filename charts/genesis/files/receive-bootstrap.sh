# Usage: receive-bootstrap.sh status
#        receive-bootstrap.sh <expected-pod-uid>, with the wrapper on stdin
set -eu
umask 077
cd /var/run/openbao-issuer
if [ "${1:-}" = status ]; then
  if [ -e waiting ] && [ ! -e wrapped ]; then echo waiting; else echo busy; fi
  exit 0
fi
[ "${1:-}" = "$POD_UID" ] || { echo "Refused: this is not the intended pod" >&2; exit 3; }
[ -e waiting ] && [ ! -e wrapped ] || { echo "Refused: not waiting for a wrapper" >&2; exit 4; }
trap 'rm -f "incoming.$$"' EXIT
head -c 4096 > "incoming.$$"
[ -s "incoming.$$" ] || { echo "Refused: empty wrapper" >&2; exit 5; }
mv "incoming.$$" wrapped
