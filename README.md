# Ansible Virtual Switch Lab

Creates a virtual Cumulus Linux switch lab using libvirt/KVM with UDP tunnels for inter-switch links.

## Quick Start

```bash
# 1. Create the lab (VMs + links)
ansible-playbook -i inventory.yml create-vms.yml

# 2. Create lab Switches
ansible-playbook -i inventory.yml create-switches.yml

# 3. Configure switches
ansible-playbook -i inventory.yml configure-switches.yml 

# Default credentials: cumulus / NewNet0ps!

# 4. Destroy the lab
ansible-playbook -i inventory.yml destroy-vms.yml
ansible-playbook -i inventory.yml destroy-switches.yml

# 5. Create netris resources
kubectl apply -f artifacts/k8s/
```

## Customizing the Topology

![Network topology diagram](images/netris-topology.png)

Edit `group_vars/all.yml` to modify:

## How It Works

### UDP Tunnels for Switch Links

Each link between switches uses a pair of UDP ports:

```
spine-0:swp1 <--UDP--> leaf-0:swp31

  spine-0 VM                    leaf-0 VM
  ┌─────────────┐              ┌─────────────┐
  │  swp1 NIC   │──────────────│  swp31 NIC  │
  │ local:10000 │   UDP/IP     │ local:10001 │
  │remote:10001 │<────────────>│remote:10000 │
  └─────────────┘              └─────────────┘
```

This is handled by QEMU's `-netdev socket,udp=...` option.

### Management Access

Each VM gets a management NIC using QEMU user-mode networking with SSH port forwarding:

- spine-0: localhost:2200 → VM:22
- leaf-0:  localhost:2201 → VM:22
- etc.

### cloud-init phone_home

NICo adds a `phone_home` block to every instance's user-data, POSTing to
`http://169.254.169.254:7777/latest/meta-data/phone_home`. With no answer cloud-init retries it
10 times, about 2 minutes each, so `cloud-final.service` and everything ordered after it
(`ufo-host-agent.service` among them) wait ~22 minutes. `ansible/phone-home.yml`, run by
`deploy/install.sh` on the CMP when NICo is enabled, answers it: nftables DNATs
169.254.169.254:7777 arriving on the server bridges (`nico_phone_home.interfaces`, `br-pxe` by
default) to `nico-phone-home.service` on the bridge address, which replies 200 and logs each host
(`journalctl -u nico-phone-home`). Set `nico_phone_home.enabled: false` to remove it.

### Tenant BGP (standalone control-plane VIPs)

A standalone k0s control plane deployed by k0rdent-apis runs FRR on the node and peers with its
default gateway, `remote-as external`, to announce the cluster's API VIP as a /32. On real NICo
that peer is the host's DPU. On a bridge north-south fabric the default gateway that `br-pxe`
DHCP hands out is the CMP (`br_pxe_ip`), so `ansible/tenant-bgp.yml`, run by `deploy/install.sh`
on the CMP after `dhcp-server.yml`, installs FRR there as that peer (`tenant_bgp` in
`group_vars/all.yml`). It listens for sessions from the `br-pxe` range in its own AS
(`tenant_bgp.asn`, 64600, which must differ from the nodes' own, 64513 on these labs), accepts only
/32s inside `tenant_bgp.accept_prefixes` (the `global-default` pool, 10.20.0.0/16), advertises
nothing back, and installs what it accepts, so the management cluster on the CMP reaches the VIP.
Without it the management cluster never connects to such a cluster, which stays `creating`.

It owns `/etc/frr/frr.conf`, as `frr.yml` does on a gateway node, so run it on a cmp node that is
not also a gtw node. The CMP also runs MetalLB's speaker in FRR mode on the host network: this FRR
installs its routes without kernel nexthop groups (`no zebra nexthop kernel enable`), since two
zebras allocating nexthop-group ids from the same space overwrite each other without end.

```bash
vtysh -c "show bgp summary"        # one dynamic neighbor per control-plane node
vtysh -c "show ip route bgp"       # B>* <vip>/32 via <node> on br-pxe
```

## Useful Commands

```bash
# List running VMs
virsh list

# Console access (escape: Ctrl+])
virsh console leaf-0

# Check switch interfaces
ssh -p 2201 cumulus@127.0.0.1 "nv show interface"

# Check LLDP neighbors
ssh -p 2201 cumulus@127.0.0.1 "nv show service lldp neighbor"

# Check BGP status
ssh -p 2201 cumulus@127.0.0.1 "nv show router bgp neighbor"
```

## Deploy All in one appliance


### Create heat stack AIO
```
cd deploy/heat
openstack stack create -t top.yaml -e env/k0s-aio.yaml ufo-aio-01
openstack stack output show ufo-aio-01 --all
```

### Install simulation

```
cd /opt/ufo_lab/netris-simulator
bash deploy/install.sh
```

### Run playbooks
Check install.sh and run playbooks sequentially

### k0rdent-apis
For installing k0rdent-apis on top of a provisioned CMP, see
[ansible/README-k0rdent-apis.md](ansible/README-k0rdent-apis.md).
