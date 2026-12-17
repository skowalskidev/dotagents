#!/usr/bin/env bash
# agents-docker-firewall — keep Docker-published ports off a box's public and LAN interfaces
# (references/remote-machine-setup.md § Host platform, Docker firewall). No service of its own: the hourly
# reaper tick (bin/session-reaper.py, docker_firewall) runs `sudo -n ... ensure` from this checkout, so the
# rule returns within 10 minutes of a boot (the timer's OnBootSec) and within an hour of anything that
# removed it. A box without passwordless sudo skips it and the tick warns about public binds instead.
#
# Why: Docker DNATs a published port in the nat table, so the packet takes the FORWARD path and
# never meets ufw's INPUT rules (docs.docker.com/engine/network/packet-filtering-firewalls/).
# Docker's documented hook for host policy is the DOCKER-USER chain, evaluated before Docker's own
# forwarding rules (docs.docker.com/engine/network/firewall-iptables/).
#
# Policy, in chain AGENT-PUBLISHED (jumped to from the top of DOCKER-USER, IPv4 and IPv6):
#   RELATED,ESTABLISHED  -> RETURN   replies to container-initiated connections
#   in lo / tailscale0   -> RETURN   loopback and the tailnet keep working
#   in docker0 / br-+    -> RETURN   container-to-container and container-to-internet
#   out docker0 / br-+   -> DROP     every other NEW connection into a Docker network
# The drop targets Docker bridges only, so other forwarding (a VPN, libvirt) is untouched. ufw, SSH
# and Tailscale live in INPUT and ts-* chains, which this script never touches.
#
#   agents-docker-firewall ensure   no-op when the rule is current, else apply; prints present|applied
#   agents-docker-firewall apply    idempotent (re)build
#   agents-docker-firewall remove   rollback: drop the jump and the chain, both families
#   agents-docker-firewall status   print the live rules
set -euo pipefail
CHAIN=AGENT-PUBLISHED
mode="${1:-ensure}"
[ "$(id -u)" -eq 0 ] || { echo 'agents-docker-firewall: run as root' >&2; exit 1; }

RULES=(
  "-m conntrack --ctstate RELATED,ESTABLISHED -j RETURN"
  "-i lo -j RETURN"
  "-i tailscale0 -j RETURN"
  "-i docker0 -j RETURN"
  "-i br-+ -j RETURN"
  "-o docker0 -j DROP"
  "-o br-+ -j DROP"
)

families() {
  local bin
  for bin in iptables ip6tables; do
    command -v "$bin" >/dev/null 2>&1 && "$bin" -w -S DOCKER-USER >/dev/null 2>&1 && echo "$bin"
  done
  return 0
}

current() {
  local ipt="$1" rule want
  want="$(printf -- "-N $CHAIN\n"; for rule in "${RULES[@]}"; do printf -- "-A $CHAIN %s\n" "$rule"; done)"
  [ "$("$ipt" -w -S "$CHAIN" 2>/dev/null)" = "$want" ] || return 1
  [ "$("$ipt" -w -S DOCKER-USER | sed -n 2p)" = "-A DOCKER-USER -j $CHAIN" ] || return 1
  [ "$("$ipt" -w -S DOCKER-USER | grep -c -- "-j $CHAIN\$")" -eq 1 ]
}

apply_family() {
  local ipt="$1" rule
  "$ipt" -w -N "$CHAIN" 2>/dev/null || true
  "$ipt" -w -F "$CHAIN"
  for rule in "${RULES[@]}"; do
    # shellcheck disable=SC2086 # each rule is a fixed list of iptables words
    "$ipt" -w -A "$CHAIN" $rule
  done
  while "$ipt" -w -D DOCKER-USER -j "$CHAIN" 2>/dev/null; do :; done
  "$ipt" -w -I DOCKER-USER 1 -j "$CHAIN"
}

remove_family() {
  local ipt="$1"
  while "$ipt" -w -D DOCKER-USER -j "$CHAIN" 2>/dev/null; do :; done
  "$ipt" -w -F "$CHAIN" 2>/dev/null || true
  "$ipt" -w -X "$CHAIN" 2>/dev/null || true
}

fams="$(families)"
need_chain() {
  # Docker's nftables backend (firewall-backend) has no DOCKER-USER chain: fail loud, never silently open.
  [ -n "$fams" ] || { echo 'agents-docker-firewall: no DOCKER-USER chain; is docker running with the iptables backend?' >&2; exit 1; }
}
case "$mode" in
  ensure)
    need_chain
    changed=0
    for f in $fams; do current "$f" || { apply_family "$f"; changed=1; }; done
    if [ "$changed" -eq 1 ]; then echo applied; else echo present; fi ;;
  apply)
    need_chain
    for f in $fams; do apply_family "$f"; done
    echo "agents-docker-firewall: applied ($(echo $fams))" ;;
  remove)
    for f in iptables ip6tables; do command -v "$f" >/dev/null 2>&1 && remove_family "$f"; done
    echo 'agents-docker-firewall: removed' ;;
  status)
    for f in $fams; do echo "== $f"; "$f" -w -S DOCKER-USER; "$f" -w -S "$CHAIN" 2>/dev/null || echo "($CHAIN missing)"; done ;;
  *) echo 'usage: agents-docker-firewall [ensure|apply|remove|status]' >&2; exit 2 ;;
esac
