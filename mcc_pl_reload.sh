#!/bin/bash
# Hot-reload the PL of the MCC V1 (ZynqMP) without rebooting.
#
# All mPMT ethernet ports AND the management port are AXI Ethernet in the PL,
# so ssh drops during the reload: run this detached on the MCC:
#   setsid nohup /root/mcc_pl_reload.sh <file.bit.bin in /lib/firmware> > /dev/null 2>&1 &
# Log: /root/plreload_<date>.log
#
# The management interface, its address and the gateway are taken from the
# default route before the reload (no site-specific addresses in this script).
# Safety net: if the management interface cannot reach the gateway within
# $TIMEOUT s after the reload, the board reboots (BOOT.BIN is untouched -> the
# old firmware comes back).

BIT="$1"
TIMEOUT=120
LOG=/root/plreload_$(date +%Y%m%d_%H%M%S).log
exec >>"$LOG" 2>&1
set -x

[ -f "/lib/firmware/$BIT" ] || { echo "missing /lib/firmware/$BIT"; exit 1; }

AXIENET="a0000000.ethernet a0140000.ethernet a01c0000.ethernet a0200000.ethernet \
a0240000.ethernet a0280000.ethernet a0340000.ethernet a0300000.ethernet a00c0000.ethernet"  # eth1..eth9 order
GPIOS="a0050000.gpio a0060000.gpio a0070000.gpio a0080000.gpio a0090000.gpio a00a0000.gpio"
INTCS="0xa00b0000 0xa02f0000"

mem() {  # mem rd ADDR | mem wr ADDR VAL
python3 - "$@" <<'EOF'
import mmap, os, struct, sys
op, a = sys.argv[1], int(sys.argv[2], 0)
f = os.open("/dev/mem", os.O_RDWR | os.O_SYNC)
m = mmap.mmap(f, 0x1000, offset=a & ~0xfff)
o = a & 0xfff
if op == "wr":
    m[o:o+4] = struct.pack("<I", int(sys.argv[3], 0))
print("0x%08x" % struct.unpack("<I", m[o:o+4])[0])
EOF
}

reboot_fallback() { echo "FALLBACK: $1 -> reboot"; sync; sleep 2; reboot; exit 1; }

date
cat /sys/class/fpga_manager/fpga0/state
read -r GW MGMT_IF < <(ip route show default | awk '{print $3, $5; exit}')
MGMT_CIDR=$(ip -o -4 addr show dev "$MGMT_IF" | awk '{print $4; exit}')
[ -n "$GW" ] && [ -n "$MGMT_IF" ] && [ -n "$MGMT_CIDR" ] || { echo "cannot determine management interface"; exit 1; }
echo "management: $MGMT_IF $MGMT_CIDR via $GW"
ip -o -4 addr show > /root/plreload_addrs.txt
cat /root/plreload_addrs.txt

# --- save INTC state
declare -A IER
for b in $INTCS; do IER[$b]=$(mem rd $((b + 0x08))); echo "INTC $b IER=${IER[$b]} MER=$(mem rd $((b + 0x1c)))"; done
echo "UIO version regs: $(mem rd 0xa0110000) $(mem rd 0xa0110004) $(mem rd 0xa0110008) $(mem rd 0xa011000c)"

# --- quiesce everything touching the PL
supervisorctl stop mcc-ws
systemctl stop dnsmasq
for d in $AXIENET; do echo $d > /sys/bus/platform/drivers/xilinx_axienet/unbind; done
for d in $GPIOS;   do echo $d > /sys/bus/platform/drivers/gpio-xilinx/unbind; done
sleep 1

# --- program
echo 0 > /sys/class/fpga_manager/fpga0/flags
echo "$BIT" > /sys/class/fpga_manager/fpga0/firmware || reboot_fallback "fpga_manager write failed"
cat /sys/class/fpga_manager/fpga0/state
sleep 1
echo "UIO version regs: $(mem rd 0xa0110000) $(mem rd 0xa0110004) $(mem rd 0xa0110008) $(mem rd 0xa011000c)"

# --- restore INTC (reset by the reload; its driver cannot be rebound)
for b in $INTCS; do
  mem wr $((b + 0x0c)) 0xffffffff        # IAR: ack anything stale
  mem wr $((b + 0x08)) ${IER[$b]}        # IER
  mem wr $((b + 0x1c)) 0x3               # MER: ME | HIE
done

# --- rebind in original order (keeps the ethN names)
for d in $GPIOS;   do echo $d > /sys/bus/platform/drivers/gpio-xilinx/bind; done
for d in $AXIENET; do echo $d > /sys/bus/platform/drivers/xilinx_axienet/bind; sleep 0.3; done
ip -br link

# --- restore addresses (static ones; management via dhcpcd, static fallback)
while read -r _ ifc _ cidr _; do
  ip link set "$ifc" up
  [ "$ifc" = lo ] && continue
  [ "$ifc" = "$MGMT_IF" ] && continue
  ip addr add "$cidr" dev "$ifc" 2>/dev/null
done < /root/plreload_addrs.txt
ip link set "$MGMT_IF" up

ok=0
for i in $(seq 1 $TIMEOUT); do
  if [ $i -eq 30 ] && ! ip -4 addr show "$MGMT_IF" | grep -q "${MGMT_CIDR%/*}"; then
    echo "no DHCP lease yet, static fallback"
    ip addr add "$MGMT_CIDR" dev "$MGMT_IF"; ip route add default via "$GW" dev "$MGMT_IF"
  fi
  if ping -c1 -W1 -I "$MGMT_IF" "$GW" >/dev/null 2>&1; then ok=1; break; fi
  sleep 1
done
[ $ok = 1 ] || reboot_fallback "$MGMT_IF cannot reach $GW"
echo "$MGMT_IF OK after ${i}s"

systemctl start dnsmasq
supervisorctl start mcc-ws
ip -br addr
for b in $INTCS; do echo "INTC $b IER=$(mem rd $((b + 0x08))) MER=$(mem rd $((b + 0x1c)))"; done
echo DONE; date
