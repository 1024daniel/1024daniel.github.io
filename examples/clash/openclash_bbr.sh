#!/bin/sh
# OpenWrt with TurboACC. Run on the TCP sender, never as an OpenClash override.
set -eu

fail() { echo "$*" >&2; exit 1; }
key=net.ipv4.tcp_congestion_control
option=turboacc.config.tcpcca
action=${1:-check}

# Only handle the known TurboACC startup policy. Do not edit package defaults.
enabled=no
for script in /etc/rc.d/S*turboacc; do
    if [ -x "$script" ] && grep -q 'tcpcca' "$script"; then enabled=yes; fi
done
[ "$enabled" = yes ] || fail 'No enabled TurboACC startup script with tcpcca'
pending=$(uci -q changes turboacc) || fail 'Cannot read TurboACC changes'
[ -z "$pending" ] || fail 'Resolve pending TurboACC edits first'
saved=$(uci -q get "$option") || fail "Missing $option"
current=$(sysctl -n "$key")
available=$(sysctl -n net.ipv4.tcp_available_congestion_control)
printf 'runtime=%s turboacc=%s available=%s\n' "$current" "$saved" "$available"

require_algorithm() {
    case "$1" in ''|*[!a-zA-Z0-9_-]*) fail 'Invalid TCP algorithm' ;; esac
    case " $available " in *" $1 "*) ;; *) fail "Unavailable TCP algorithm: $1" ;; esac
}
case "$action" in
    check)
        [ "$current" = bbr ] && [ "$saved" = bbr ] || exit 1
        exit 0
        ;;
    trial|apply)
        [ "$#" -eq 1 ] || fail 'Expected trial or apply without extra arguments'
        want=bbr
        persist=bbr
        if [ "$action" = trial ]; then persist=$saved; fi
        ;;
    restore)
        [ "$#" -eq 3 ] || fail 'Usage: restore PREVIOUS_RUNTIME PREVIOUS_TURBOACC'
        want=$2
        persist=$3
        [ "$current" = bbr ] || [ "$current" = "$want" ] || fail 'Runtime changed since apply'
        [ "$saved" = bbr ] || [ "$saved" = "$persist" ] || fail 'TurboACC changed since apply'
        ;;
    *) fail 'Usage: check | trial | apply | restore PREVIOUS_RUNTIME PREVIOUS_TURBOACC' ;;
esac
require_algorithm "$current"
require_algorithm "$saved"
require_algorithm "$want"
require_algorithm "$persist"
printf 'Before this run: restore %s %s\n' "$current" "$saved"

# Avoid restarting TurboACC (also manages offloading) or killing existing sessions.
runtime_changed=no
uci_changed=no
rollback() {
    code=$?
    trap - EXIT HUP INT TERM
    set +e
    if [ "$uci_changed" = yes ] && [ "$(uci -q get "$option")" = "$persist" ]; then
        uci -q revert "$option"
        if [ "$(uci -q get "$option")" = "$persist" ]; then
            uci set "$option=$saved" && uci commit turboacc || echo 'Check TurboACC rollback' >&2
        fi
        [ "$(uci -q get "$option")" = "$saved" ] || echo 'Verify previous TurboACC settings' >&2
    fi
    if [ "$runtime_changed" = yes ] && [ "$(sysctl -n "$key")" = "$want" ]; then
        sysctl -q -w "$key=$current" || echo 'Check runtime rollback' >&2
    fi
    exit "$code"
}
trap rollback EXIT
trap 'exit 1' HUP INT TERM
if [ "$current" != "$want" ]; then
    runtime_changed=yes
    sysctl -q -w "$key=$want"
fi
[ "$(sysctl -n "$key")" = "$want" ] || fail 'Runtime verification failed'
if [ "$saved" != "$persist" ]; then
    uci_changed=yes
    uci set "$option=$persist"
    uci commit turboacc
fi
pending=$(uci -q changes turboacc) || fail 'Cannot verify TurboACC changes'
[ "$(uci -q get "$option")" = "$persist" ] && [ -z "$pending" ] ||
    fail 'TurboACC verification failed'
trap - EXIT HUP INT TERM
printf 'Verified settings: runtime=%s turboacc=%s. Check new connections separately.\n' "$want" "$persist"
