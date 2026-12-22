# Run the issuer's OpenBao Agent, one login per bootstrap wrapper.
# The Agent exits at its token cap or on any login failure. This container keeps
# running and waits for the next wrapper, because a stopped sidecar would make the
# whole pod NotReady while the workload Agent still has a valid token.
set -u
umask 077
child=
trap 'kill "$child" 2>/dev/null; exit 0' TERM
cd /var/run/openbao-issuer || exit 1
while :; do
  rm -f wrapped
  : > waiting
  echo "Waiting for a bootstrap wrapper from the operator's automation"
  while [ ! -s wrapped ]; do sleep 1; done
  rm -f waiting
  /usr/bin/bao agent -config=/openbao/config/issuer-agent.hcl &
  child=$!
  wait "$child"
  echo "The issuer's OpenBao Agent stopped"
done
