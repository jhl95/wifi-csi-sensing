#!/usr/bin/env bash
set -euo pipefail

prefix=${CSI_LAB_NAMESPACE_PREFIX:-csi-lab}
case "$prefix" in
    [-_]*|*[!a-zA-Z0-9_-]*)
        echo "Invalid namespace prefix: $prefix" >&2
        exit 1
        ;;
esac
iot=$prefix-iot
router=$prefix-router
gateway=$prefix-gateway
upstream=$prefix-upstream
names=("$iot" "$router" "$gateway" "$upstream")

in_ns() {
    local ns=$1
    shift
    ip netns exec "$ns" "$@"
}

cleanup() {
    local ns
    for ns in "$@"; do
        ip netns del "$ns" 2>/dev/null || true
    done
}

connect_leg() {
    local leaf=$1 leaf_if=$2 route_if=$3 subnet=$4
    ip -n "$router" link add "$route_if" type veth peer name "$leaf_if" netns "$leaf"
    ip -n "$router" address add "10.203.$subnet.1/24" dev "$route_if"
    ip -n "$leaf" address add "10.203.$subnet.2/24" dev "$leaf_if"
    ip -n "$router" link set "$route_if" up
    ip -n "$leaf" link set "$leaf_if" up
    ip -n "$leaf" route add default via "10.203.$subnet.1"
}

case "${1:-}" in
    setup|setup-ospf)
        for tool in ip nft sysctl; do command -v "$tool" >/dev/null; done
        existing=$(ip netns list)
        for ns in "${names[@]}"; do
            if awk '{print $1}' <<< "$existing" | grep -Fxq "$ns"; then
                echo "Namespace already exists: $ns" >&2
                exit 1
            fi
        done
        created=()
        trap 'cleanup "${created[@]}"' EXIT
        for ns in "${names[@]}"; do
            ip netns add "$ns"
            created+=("$ns")
            ip -n "$ns" link set lo up
        done
        connect_leg "$iot" iot0 r-iot 10
        connect_leg "$gateway" gw0 r-gw 20
        connect_leg "$upstream" up0 r-wan 30
        if [[ $1 == setup-ospf ]]; then
            ip -n "$router" link add r-backup type veth peer name up1 netns "$upstream"
            ip -n "$router" address add 10.203.40.1/24 dev r-backup
            ip -n "$upstream" address add 10.203.40.2/24 dev up1
            ip -n "$router" link set r-backup up
            ip -n "$upstream" link set up1 up
            ip -n "$upstream" address add 10.203.99.2/32 dev lo
        fi
        in_ns "$router" sysctl -qw net.ipv4.ip_forward=1
        in_ns "$router" nft -f - <<'NFT'
table inet csi_lab {
    chain forward {
        type filter hook forward priority 0; policy drop;
        ct state established,related counter accept
        iifname "r-iot" oifname "r-gw" ip saddr 10.203.10.2 ip daddr 10.203.20.2 tcp dport 8080 counter accept
        iifname "r-gw" oifname { "r-wan", "r-backup" } ip saddr 10.203.20.2 ip daddr { 10.203.30.2, 10.203.99.2 } tcp dport 8080 counter accept
        counter drop
    }
}
NFT
        trap - EXIT
        ;;
    check)
        in_ns "$iot" curl -fsS --max-time 3 http://10.203.20.2:8080/health
        echo '  IoT -> gateway allowed'
        in_ns "$gateway" curl -fsS --max-time 3 http://10.203.30.2:8080/health
        echo '  gateway -> upstream allowed'
        if in_ns "$iot" curl -s --max-time 2 -o /dev/null http://10.203.30.2:8080/health; then
            echo 'FAIL: IoT -> upstream succeeded' >&2
            exit 1
        fi
        echo 'PASS: IoT -> upstream unreachable'
        in_ns "$router" nft list chain inet csi_lab forward
        ;;
    wan-down) ip -n "$router" link set r-wan down ;;
    wan-up) ip -n "$router" link set r-wan up ;;
    down) cleanup "${names[@]}" ;;
    *) echo "Usage: $0 setup|setup-ospf|check|wan-down|wan-up|down" >&2; exit 2 ;;
esac
