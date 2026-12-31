#!/bin/sh
# Keeps the router's public address in the deny_file of agentvm/manager.py (launchd, every 2 min).
# The router answers on it from inside the home, and it changes. dcb-firewall on the machine finds it
# for the containers; this script copies what it found. While no address is known the file stays as
# it is, and without the file the virtual machines reach nothing.
#   agentvm-deny.sh <machine> <deny_file>
set -u
umask 077
export PATH="$PATH:$HOME/.orbstack/bin:/opt/homebrew/bin:/usr/local/bin"

found=$(perl -e 'alarm 60; exec @ARGV' orb -m "$1" cat /run/dcb/wan-status) || exit 1
ip=${found#* }   # "ok <address>", "stale <address>" or "none"
printf '%s\n' "$ip" | grep -Eqx '([0-9]{1,3}\.){3}[0-9]{1,3}' || { echo "no address known" >&2; exit 1; }
[ "$ip" = "$(cat "$2" 2>/dev/null)" ] && exit 0
printf '%s\n' "$ip" > "$2.new" && mv -f "$2.new" "$2"
