#!/bin/sh
# Egress-proxy entrypoint.
#
# 1. Render tinyproxy.conf from the template, expanding ALLOWED_HOSTS
#    into per-host ``ConnectPort``/``Allow`` directives.
# 2. Apply iptables rules so OUTPUT default policy is DROP for
#    everything except DNS, the listen port, and connections initiated
#    by the tinyproxy uid (so tinyproxy itself can dial out).
# 3. exec tinyproxy in the foreground.
#
# Failure mode is always "deny": missing ALLOWED_HOSTS → empty
# allowlist → tinyproxy refuses every request. The iptables block is
# best-effort: containers without CAP_NET_ADMIN log a warning rather
# than crashing, because docker-compose-driven dev hosts have it but
# a future Kubernetes deployment may not.

set -eu

LISTEN_PORT="${LISTEN_PORT:-8118}"
ALLOWED_HOSTS="${ALLOWED_HOSTS:-}"
ALLOWED_PORTS="${ALLOWED_PORTS:-80,443}"

CONF=/etc/tinyproxy/tinyproxy.conf
TMPL=/etc/tinyproxy/tinyproxy.conf.tmpl

# ── Render tinyproxy.conf ────────────────────────────────────────────
{
    sed "s|@@LISTEN_PORT@@|${LISTEN_PORT}|g" "${TMPL}"
    echo
    echo "# Allowed CONNECT ports (rendered from ALLOWED_PORTS env)"
    OLDIFS=$IFS
    IFS=,
    for port in ${ALLOWED_PORTS}; do
        echo "ConnectPort ${port}"
    done
    IFS=$OLDIFS
    echo
    echo "# Allowed upstream hosts (rendered from ALLOWED_HOSTS env)"
    if [ -n "${ALLOWED_HOSTS}" ]; then
        OLDIFS=$IFS
        IFS=,
        for host in ${ALLOWED_HOSTS}; do
            host_trimmed="$(echo "${host}" | sed 's/[[:space:]]//g')"
            [ -z "${host_trimmed}" ] && continue
            echo "Filter \"/etc/tinyproxy/filter\""
            echo "${host_trimmed}" >> /etc/tinyproxy/filter
        done
        IFS=$OLDIFS
    else
        # Empty allowlist: filter that matches nothing -> tinyproxy
        # rejects every CONNECT.
        echo "Filter \"/etc/tinyproxy/filter\""
        echo "^DENY-ALL-NO-MATCH$" > /etc/tinyproxy/filter
    fi
    echo
    echo "FilterDefaultDeny Yes"
    echo "FilterURLs Off"
    echo "FilterExtended On"
} > "${CONF}"

# ── iptables: default-DROP egress except dns + tinyproxy ────────────
if iptables -L -n >/dev/null 2>&1; then
    # Allow loopback and established/related (so responses to outbound
    # requests can come back).
    iptables -P OUTPUT DROP || true
    iptables -A OUTPUT -o lo -j ACCEPT
    iptables -A OUTPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
    # DNS — tinyproxy needs to resolve allowed hosts.
    iptables -A OUTPUT -p udp --dport 53 -j ACCEPT
    iptables -A OUTPUT -p tcp --dport 53 -j ACCEPT
    # Allow outbound from the tinyproxy user so it can forward CONNECTs.
    if id tinyproxy >/dev/null 2>&1; then
        TINYPROXY_UID="$(id -u tinyproxy)"
        iptables -A OUTPUT -m owner --uid-owner "${TINYPROXY_UID}" -j ACCEPT
    fi
else
    echo "[egress-proxy] iptables not usable (missing CAP_NET_ADMIN?); proxy still applies host filtering" >&2
fi

echo "[egress-proxy] listen=:${LISTEN_PORT} allowed_hosts='${ALLOWED_HOSTS}' allowed_ports='${ALLOWED_PORTS}'"
exec tinyproxy -d -c "${CONF}"
