# Jinzo egress-proxy sidecar.
#
# Combines tinyproxy (HTTP CONNECT proxy with host allowlist) with
# iptables rules that enforce default-deny on outbound traffic so a
# misconfigured sandbox cannot bypass the proxy. Built on alpine for
# fast image pulls in CI; the entrypoint applies iptables rules at
# container start.
#
# This is part of the M1.1 deliverable for Layer A (tech-stack.md
# §11). The intent is "the only path off the jinzo-egress bridge is
# tinyproxy on :8118, and tinyproxy only forwards to ALLOWED_HOSTS."

FROM alpine:3.20

RUN apk add --no-cache \
        tinyproxy \
        iptables \
        bind-tools \
        netcat-openbsd \
    && adduser -D -H -s /sbin/nologin tinyproxy 2>/dev/null || true

COPY entrypoint.sh /usr/local/bin/entrypoint.sh
COPY tinyproxy.conf.tmpl /etc/tinyproxy/tinyproxy.conf.tmpl
RUN chmod +x /usr/local/bin/entrypoint.sh

EXPOSE 8118

# tinyproxy itself runs as the unprivileged ``tinyproxy`` user
# internally (set by ``User`` in the conf); the entrypoint's iptables
# step needs CAP_NET_ADMIN, granted in docker-compose.yml.
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
