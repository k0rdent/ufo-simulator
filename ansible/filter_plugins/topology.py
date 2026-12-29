"""Topology helpers for ufo-simulator ansible playbooks."""

import re

import yaml


def _breakout_port_name(port_prefix, phys, lane):
    """Format a Cumulus breakout port name: swp1s0, swp1s1, ...

    ``lane`` is 1-based in topology math; Cumulus subports are 0-based.
    """
    return "%s%ds%d" % (port_prefix, phys, lane - 1)


def _port_is_breakout(port, port_prefix):
    """True when port uses breakout naming (e.g. swp1s0, or a slash form)."""
    if not isinstance(port, str):
        return False
    rest = port[len(port_prefix) :] if port_prefix and port.startswith(port_prefix) else port
    if "/" in rest:
        return True
    # Cumulus breakout: <phys>s<subport> (e.g. 1s0, 27s0)
    return re.search(r"^\d+s\d+$", rest) is not None


def expand_switch_port_nics(
    wired_links,
    port_prefix="swp",
    ports_count=48,
    breakout_lanes=1,
    switch_index=0,
    stub_udp_base=40000,
):
    """Pad leaf/spine data NICs to a full physical port grid.

    Cumulus VX + rename-swp.service rename NICs by MAC after boot. If we only
    create NICs for live topology links, high ports like swp27s0 get packed into
    early slots (e.g. swp6s0). Always creating ``ports_count`` physical ports
    (× lanes) keeps Netris/UFO port names aligned with host OS names.

    ``breakout_lanes=2`` → swp1s0, swp1s1, … swp48s0, swp48s1 (96 NICs).
    ``breakout_lanes=1`` → swp1 … swp48.
    """
    ports_count = int(ports_count or 48)
    breakout_lanes = max(1, int(breakout_lanes or 1))
    switch_index = int(switch_index or 0)
    stub_udp_base = int(stub_udp_base or 40000)

    by_port = {}
    for link in wired_links or []:
        port = link.get("port")
        if port:
            by_port[port] = dict(link)

    nics = []
    slot = 0
    for phys in range(1, ports_count + 1):
        for lane in range(breakout_lanes):
            if breakout_lanes > 1:
                name = "%s%ds%d" % (port_prefix, phys, lane)
            else:
                name = "%s%d" % (port_prefix, phys)
            if name in by_port:
                nic = dict(by_port[name])
                nic["port"] = name
                nic["stub"] = False
            else:
                # Unique unused UDP pair so libvirt still creates the NIC.
                local = stub_udp_base + (
                    switch_index * (ports_count * breakout_lanes + 8) + slot
                ) * 2
                nic = {
                    "port": name,
                    "udp_local": local,
                    "udp_remote": local + 1,
                    "stub": True,
                }
            nics.append(nic)
            slot += 1
    return nics


def ew_breakout_server_links(leafs, nodes, port_prefix="swp", eth_base=5, breakout=2):
    """Build EW leaf→server links with N-way breakout port names.

    Nodes fill the leaf's downlink subports in order, so consecutive nodes share
    a physical port. This is the Spectrum-X assignment, confirmed against
    Verity's expected-connection export::

        leaf-SU00-r0 1s0 → host0    leaf-SU00-r0 2s0 → host2
        leaf-SU00-r0 1s1 → host1    leaf-SU00-r0 2s1 → host3

    i.e. ``node index = (physical_port - 1) * breakout + lane``. Both sides
    derive a /31 per link from their own view of the topology, so this ordering
    has to match the controller's exactly -- an earlier scheme here interleaved
    even and odd node indices across ports, which silently produced different
    addresses at the two ends of the same wire.

    Each leaf is one rail, so a node reaches every leaf once: leaf index L uses
    eth{eth_base+L}. Links are ordered by physical port then lane for stable NIC
    attach order.
    """
    if not leafs:
        return []

    indexed = []
    for node in nodes or []:
        name = node["name"] if isinstance(node, dict) else node
        indexed.append((int(str(name).rsplit("-", 1)[-1]), name))
    indexed.sort()

    assignments = [((j // breakout) + 1, (j % breakout) + 1, name)
                   for j, (_idx, name) in enumerate(indexed)]

    links = []
    for leaf_i, leaf in enumerate(leafs):
        leaf_name = leaf["name"] if isinstance(leaf, dict) else leaf
        eth = "eth%d" % (eth_base + leaf_i)
        role = "ew%d" % (leaf_i + 1)
        # Prefer explicit leaf rail_id; default to position in the leaf list.
        if isinstance(leaf, dict) and leaf.get("rail_id") is not None:
            rail_id = int(leaf["rail_id"])
        else:
            rail_id = leaf_i
        for phys, lane, node_name in assignments:
            links.append(
                {
                    "local": leaf_name,
                    "local_port": _breakout_port_name(port_prefix, phys, lane),
                    "remote": node_name,
                    "remote_port": eth,
                    "role": role,
                    "rail_id": rail_id,
                }
            )
    return links


def ew_fabric_links(spines, leafs, port_prefix="swp", leaf_uplink_base=33, breakout=2,
                    declared_spines=4, uplink_subports=64, rails_per_su=8, su_index=0,
                    links_per_pair=None):
    """Build EW spine↔leaf fabric links to the Spectrum-X blueprint.

    A leaf divides its uplink capacity equally among the spines the fabric
    *declares*, and a spine divides its ports equally among the leaves. So each
    spine↔leaf pair gets a contiguous block of ``n`` subports at both ends::

        n             = uplink_subports // declared_spines
        spine subport = n * leaf_index  + k          leaf_index = su*rails_per_su + rail
        leaf  subport = n * spine_index + k          k = 0 .. n-1

    with subport *s* meaning port ``leaf_uplink_base + s//breakout``, lane
    ``s%breakout`` on the leaf and port ``s//breakout + 1`` on the spine.

    One formula covers every scale, verified against three datasets::

        declared  n    source
        --------  ---  ----------------------------------------------
              64    1  Verity reference CSV, 64-node  (8192 links)
               8    8  Verity export, Max SUs 2         (62 links)
               4   16  Verity export, Max SUs 1        (158 links)

    ``declared_spines`` is what the fabric declares, not how many spine VMs
    exist -- the port numbering is absolute, so a lab that builds fewer spines
    still has to use the numbers the blueprint assigns, or the /31 each side
    derives per link will not agree.

    ``links_per_pair`` wires only the first *k* subports of each block, for labs
    whose switch VMs have fewer NICs than a full fabric needs (16 links x 8
    leaves is 128 NICs on a spine). The links that are wired keep their
    blueprint numbering, so their addresses still match; the rest simply show
    as missing connections.
    """
    if not spines or not leafs:
        return []

    breakout = max(1, int(breakout or 1))
    per_pair = max(1, int(uplink_subports) // max(1, int(declared_spines)))
    wanted = per_pair if links_per_pair is None else min(per_pair, max(1, int(links_per_pair)))

    def port(base, subport):
        return _breakout_port_name(
            port_prefix, base + (subport // breakout), (subport % breakout) + 1
        )

    links = []
    for spine_i, spine in enumerate(spines):
        spine_name = spine["name"] if isinstance(spine, dict) else spine
        for leaf_i, leaf in enumerate(leafs):
            leaf_name = leaf["name"] if isinstance(leaf, dict) else leaf
            if isinstance(leaf, dict) and leaf.get("rail_id") is not None:
                rail = int(leaf["rail_id"])
            else:
                rail = leaf_i
            leaf_index = (int(su_index) * int(rails_per_su)) + rail
            for k in range(wanted):
                links.append(
                    {
                        "local": spine_name,
                        "local_port": port(1, per_pair * leaf_index + k),
                        "remote": leaf_name,
                        "remote_port": port(leaf_uplink_base, per_pair * spine_i + k),
                    }
                )
    return links


def resolve_topology_link_ports(links, switches, port_prefix="swp"):
    """Remap switch-side ports to sequential names matching virtio NIC order.

    Non-breakout ports are renumbered to sequential swpN for older layouts.
    Breakout ports (e.g. swp1s0 / swp27s0) are preserved; leaf/spine VMs pad to
    a full port grid via expand_switch_port_nics so high ports keep those names.

    Server/softgate ports (eth*) are left unchanged.
    """
    if not links:
        return []

    switch_names = set()
    for sw in switches or []:
        if isinstance(sw, dict):
            name = sw.get("name")
            if name:
                switch_names.add(name)
        elif sw:
            switch_names.add(sw)

    # (switch, declared_port) -> actual_port
    port_map = {}
    for sw in switch_names:
        n = 1
        for link in links:
            if link.get("local") == sw:
                declared = link["local_port"]
                key = (sw, declared)
                if key not in port_map:
                    if _port_is_breakout(declared, port_prefix):
                        port_map[key] = declared
                    else:
                        port_map[key] = "%s%s" % (port_prefix, n)
                    n += 1
        for link in links:
            if link.get("remote") == sw:
                declared = link["remote_port"]
                key = (sw, declared)
                if key not in port_map:
                    if _port_is_breakout(declared, port_prefix):
                        port_map[key] = declared
                    else:
                        port_map[key] = "%s%s" % (port_prefix, n)
                    n += 1

    resolved = []
    for link in links:
        new_link = dict(link)
        local_key = (link.get("local"), link.get("local_port"))
        remote_key = (link.get("remote"), link.get("remote_port"))
        if local_key in port_map:
            new_link["local_port"] = port_map[local_key]
        if remote_key in port_map:
            new_link["remote_port"] = port_map[remote_key]
        resolved.append(new_link)
    return resolved


def _mac_from_offset(base_mac, offset):
    """Format ``vm_base_mac`` + 16-bit offset as ``aa:bb:cc:dd:ee:ff``."""
    return "%s:%02x:%02x" % (base_mac, (offset // 256) % 256, offset % 256)


def _switch_mgmt_mac(switch_name, ns_names, ew_names, switch_base_mac, ew_switch_base_mac):
    if switch_name in ew_names:
        return "%s:%02x:00" % (ew_switch_base_mac, ew_names.index(switch_name))
    if switch_name in ns_names:
        return "%s:%02x:00" % (switch_base_mac, ns_names.index(switch_name))
    return "%s:00:00" % switch_base_mac


def _vm_nic_pci(slot_base, nic_index):
    """PCI address and guest interface name of a VM's link NIC ``nic_index``.

    create-vm.yml pins the n-th link NIC's virtio-net-pci device to slot
    ``slot_base + n`` of the root bus, so the guest sees function
    ``0000:00:<slot>.0`` and names it ``enp0s<slot>`` (systemd's predictable
    name for that slot). Listing both here keeps the inventory, and so the
    Machine's NICs and UFO's Links, matching what ufo-host-agent reports.
    """
    slot = int(slot_base) + int(nic_index)
    address = "0000:00:%02x.0" % slot
    name = "enp0s%d" % slot
    return address, name, "/devices/pci0000:00/%s/net/%s" % (address, name)


def _vm_links_for_server(server_name, all_links):
    """Mirror create-vm.yml: walk all_topology_links in order, keep endpoints for this VM."""
    out = []
    for link in all_links or []:
        if link.get("remote") == server_name:
            out.append(
                {
                    "port": link["remote_port"],
                    "switch": link["local"],
                    "switch_port": link["local_port"],
                }
            )
        elif link.get("local") == server_name:
            out.append(
                {
                    "port": link["local_port"],
                    "switch": link["remote"],
                    "switch_port": link["remote_port"],
                }
            )
    return out


def nico_core_mock_machines(
    nodes,
    all_links,
    vm_base_mac="52:54:00:12",
    vm_port_count=12,
    switch_base_mac="00:01:00:00",
    ew_switch_base_mac="00:01:00:01",
    ns_switches=None,
    ew_switches=None,
    segment_id="00000000-0000-4000-9000-000000000000",
    vm_nic_pci_slot_base=4,
    gpus_per_machine=4,
):
    """Build nico-core-mock ``inventory.machines`` from lab topology rules.

    Every machine gets ``gpus_per_machine`` NVLink GPUs: 4 by default, which
    test_vsna_nvlink needs (a VM takes 2 of them).

    Must stay aligned with create-vms.yml / create-vm.yml:

    - UUID ``00000000-0000-4000-8000-`` + zero-padded decimal index (12 digits)
    - MAC ``vm_base_mac`` + ``vm_index * vm_port_count + nic_index`` (link order)
    - PCI address ``0000:00:<vm_nic_pci_slot_base + nic_index>.0`` and name
      ``enp0s<slot>``, where create-vm.yml pins the NIC (see ``_vm_nic_pci``)
    - LLDP peer from the matching topology link (switch name + port)
    - Switch chassis MAC from NS/EW switch list order (same as dnsmasq/build-switch-nics)

    Calculable on gtw01 — does not query libvirt on cmp01.
    """
    ns_names = [s["name"] if isinstance(s, dict) else s for s in (ns_switches or [])]
    ew_names = [s["name"] if isinstance(s, dict) else s for s in (ew_switches or [])]
    port_count = int(vm_port_count or 12)
    gpu_count = int(gpus_per_machine)
    if not 1 <= gpu_count <= 8:
        raise ValueError("gpus_per_machine must be 1 to 8, got %r" % gpus_per_machine)
    machines = []

    for vm_index, node in enumerate(nodes or []):
        name = node["name"] if isinstance(node, dict) else node
        base_offset = vm_index * port_count
        machine_id = "00000000-0000-4000-8000-%012d" % vm_index
        vm_links = _vm_links_for_server(name, all_links)

        nics = []
        for nic_index, link in enumerate(vm_links):
            switch = link["switch"]
            switch_port = link["switch_port"]
            mac = _mac_from_offset(vm_base_mac, base_offset + nic_index)
            slot, _name, path = _vm_nic_pci(vm_nic_pci_slot_base, nic_index)
            chassis = _switch_mgmt_mac(
                switch, ns_names, ew_names, switch_base_mac, ew_switch_base_mac
            )
            nics.append(
                {
                    "macAddress": mac,
                    "lldp": {
                        "portId": "ifname=%s" % switch_port,
                        "switchId": "mac=%s" % chassis,
                        "switchSystemName": switch,
                    },
                    "pciProperties": {
                        "description": "I350 Gigabit Network Connection",
                        "device": "I350 Gigabit Network Connection",
                        "path": path,
                        "slot": slot,
                        "vendor": "Intel Corporation",
                    },
                }
            )

        primary_mac = (
            nics[0]["macAddress"]
            if nics
            else _mac_from_offset(vm_base_mac, base_offset)
        )
        # A30 GPUs (NVLink) as in nico-core-mock's static values.yaml, gpus_per_machine of
        # them at buses C1, C2, ..., + 4x ConnectX-5 Ex IB. The first GPU keeps the bus and
        # serial a lab had when every machine had one.
        gpus = [
            {
                "driverVersion": "580.126.16",
                "frequency": "930 MHz",
                "inforomVersion": "1001.0205.00.02",
                "name": "NVIDIA A30",
                "pciBusId": "00000000:%02X:00.0" % (0xC1 + gpu),
                "serial": str(1651922012475 + 1000 * gpu + vm_index),
                "totalMemory": "24576 MiB",
                "vbiosVersion": "92.00.66.00.04",
            }
            for gpu in range(gpu_count)
        ]
        ib_ports = (
            ("0000:e1:00.0", "ibp225s0f0", "0000:e0:01.4"),
            ("0000:e1:00.1", "ibp225s0f1", "0000:e0:01.4"),
            ("0000:e2:00.0", "ibp226s0f0", "0000:e0:01.5"),
            ("0000:e2:00.1", "ibp226s0f1", "0000:e0:01.5"),
        )
        infiniband_interfaces = []
        for i, (slot, ifname, bridge) in enumerate(ib_ports):
            # Keep a non-digit hex nibble in every guid. Helm chart toYaml
            # (and helm get values) re-emit scalars unquoted; YAML 1.1 then
            # coerces 0000000000000008 → int 8 and nico-core-mock fails
            # proto parse on string field guid. Quoting in our values file
            # alone is not enough. Same class of bug as boardVersion.
            guid = "%016x" % (0xA000000000000000 | (vm_index * 4 + i + 1))
            infiniband_interfaces.append(
                {
                    "guid": guid,
                    "pciProperties": {
                        "description": "MT28800 Family [ConnectX-5 Ex]",
                        "device": "MT28800 Family [ConnectX-5 Ex]",
                        "path": "/devices/pci0000:e0/%s/%s/infiniband/%s"
                        % (bridge, slot, ifname),
                        "slot": slot,
                        "vendor": "Mellanox Technologies",
                    },
                }
            )
        machines.append(
            {
                "id": machine_id,
                "state": "Ready",
                "interfaces": [
                    {
                        "hostname": "%s.lab.local" % name,
                        "mac_address": primary_mac.lower(),
                        "addresses": ["10.10.0.%d" % (10 + vm_index)],
                        "segment_id": segment_id,
                        "primary_interface": True,
                    }
                ],
                "discovery_info": {
                    "cpuInfo": [
                        {
                            "cores": 16,
                            "model": "AMD EPYC 9115 16-Core Processor",
                            "sockets": 1,
                            "threads": 16,
                            "vendor": "AuthenticAMD",
                        }
                    ],
                    "dmiData": {
                        "biosDate": "04/01/2026",
                        "biosVersion": "R23_F20",
                        "boardName": "MZG3-GU0-%03d" % vm_index,
                        "boardSerial": "PK1N6300%04d" % vm_index,
                        # Must include a non-digit so YAML never coerces to int
                        # (03000308 → 3000308 int breaks proto string boardVersion).
                        "boardVersion": "R23-%02d" % vm_index,
                        "chassisSerial": "2451R26302R1.0U1%03d" % vm_index,
                        "productName": "R263-ZG0-AAL2-%03d" % vm_index,
                        "productSerial": "DPG5NS621A%04d" % vm_index,
                        "sysVendor": "Giga Computing",
                    },
                    "gpus": gpus,
                    "infinibandInterfaces": infiniband_interfaces,
                    "machineArch": "X86_64",
                    "machineType": "x86_64",
                    "networkInterfaces": nics,
                },
                "machine_capabilities": [
                    {
                        "type": "CPU",
                        "name": "AMD EPYC 9115 16-Core Processor",
                        "vendor": "AuthenticAMD",
                        "count": 1,
                    },
                    {
                        "type": "Network",
                        "name": "I350 Gigabit Network Connection",
                        "vendor": "Intel Corporation",
                        "count": len(nics),
                    },
                    {
                        "type": "GPU",
                        "name": "NVIDIA A30",
                        "count": len(gpus),
                        "frequency": "930 MHz",
                        "capacity": "24576 MiB",
                        "device_type": "NVLink",
                    },
                    {
                        "type": "InfiniBand",
                        "name": "MT28800 Family [ConnectX-5 Ex]",
                        "vendor": "Mellanox Technologies",
                        "count": len(infiniband_interfaces),
                    },
                    {"type": "Memory", "name": "DDR5", "count": 1, "capacity": "262144 MB"},
                ],
            }
        )
    return machines


def to_yaml_quote_strs(data, indent=2):
    """Dump YAML quoting every ``str`` while leaving bool/int/float native.

    Needed for nico-core-mock inventory: IB ``guid`` values like
    ``0000000000000008`` must stay strings (YAML 1.1 would coerce an unquoted
    form to int ``8``), but ``default_style='"'`` on ``to_nice_yaml`` also
    quotes bools/ints and breaks proto unmarshal into bool/uint32.
    """

    class _Dumper(yaml.SafeDumper):
        pass

    def _represent_str(dumper, value):
        return dumper.represent_scalar("tag:yaml.org,2002:str", value, style='"')

    # multi_representer catches AnsibleUnicode and other str subclasses.
    _Dumper.add_multi_representer(str, _represent_str)

    return yaml.dump(
        data,
        Dumper=_Dumper,
        indent=int(indent),
        default_flow_style=False,
        allow_unicode=True,
        sort_keys=False,
    )


class FilterModule(object):
    def filters(self):
        return {
            "ew_breakout_server_links": ew_breakout_server_links,
            "ew_fabric_links": ew_fabric_links,
            "resolve_topology_link_ports": resolve_topology_link_ports,
            "expand_switch_port_nics": expand_switch_port_nics,
            "nico_core_mock_machines": nico_core_mock_machines,
            "to_yaml_quote_strs": to_yaml_quote_strs,
        }
