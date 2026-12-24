#!/bin/sh
# The libvirt network hook of the workstation, installed by
# scripts/prepare-workstation.sh as /etc/libvirt/hooks/network.d/mainbus-dns.
# libvirt runs it as root with the network's name ($1) and the operation
# ($2), and the network's XML on stdin (<hookData><network>...).
#
# When a network MainBus defined starts (its metadata in the MainBus
# namespace, libvirt_network's network.xml.j2), systemd-resolved sends the
# network's domain, and nothing else, to the network's dnsmasq, on that
# network's bridge only: the bridge, the gateway address and the domain are
# read from the XML, so every libvirt environment on the workstation gets
# its own route. Every other network and operation is left alone.
#
# It reads the XML libvirt hands it and never runs virsh: a hook that calls
# back into libvirtd while libvirtd waits for it hangs both (libvirt's
# hooks documentation).
[ "$2" = started ] || exit 0
xml=$(cat)
case $xml in
  *https://hardstaq.com/ns/mainbus/1*) ;;
  # The network `mainbus` defined before MainBus wrote the metadata
  # (local's, until its first `mainbus up` with it): as the hook did before.
  *) [ "$1" = mainbus ] || exit 0 ;;
esac

# The first <element attribute='value'> of the XML, in either quote.
attr() {
  printf '%s\n' "$xml" | sed -n "s/.*<$1 $2=['\"]\([^'\"]*\)['\"].*/\1/p" | head -n 1
}
bridge=$(attr bridge name)
gateway=$(attr ip address)
domain=$(attr domain name)
[ -n "$bridge" ] && [ -n "$gateway" ] && [ -n "$domain" ] || exit 0

resolvectl dns "$bridge" "$gateway"
resolvectl domain "$bridge" "~$domain"
