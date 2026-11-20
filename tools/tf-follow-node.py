#!/usr/bin/env python3
"""Repoint Terraform state at the node each platform LXC actually lives on.

Platform containers float between cluster nodes (migrated for host reboots).
The config follows them on its own (main.tf `local.ct_node`), but the bpg
provider READS each container at the node recorded in state — after a migration
it gets a 404 there, drops the container from state and plans to CREATE it
again. This tool rewrites only `node_name` in state to match the cluster.

Run on thebeast, in the terraform directory, as `deploy`:

    python3 ../tools/tf-follow-node.py            # dry run: show what moved
    python3 ../tools/tf-follow-node.py --apply    # back up state, then push

Nothing is created, destroyed or migrated: it is bookkeeping only. The Proxmox
token is read from terraform.tfvars and never printed.
"""
import json
import pathlib
import re
import ssl
import subprocess
import sys
import time
import urllib.request

CT_TYPE = "proxmox_virtual_environment_container"


def moved(state, actual):
    """[(address, vmid, state_node, actual_node, attrs)] for containers whose
    state node differs from the cluster. `actual` maps vmid(int) -> node."""
    out = []
    for res in state.get("resources", []):
        if res.get("type") != CT_TYPE or res.get("mode") != "managed":
            continue
        addr = ".".join(x for x in (res.get("module"), res["type"], res["name"]) if x)
        for inst in res.get("instances", []):
            attrs = inst.get("attributes") or {}
            vmid = attrs.get("vm_id")
            node = actual.get(vmid)
            if node and node != attrs.get("node_name"):
                out.append((addr, vmid, attrs.get("node_name"), node, attrs))
    return out


def tfvars(path):
    text = pathlib.Path(path).read_text()
    return dict(re.findall(r'(?m)^\s*([a-z_]+)\s*=\s*"([^"]*)"', text))


def cluster_nodes(tv):
    url = tv["pm_api_url"].rstrip("/") + "/cluster/resources?type=vm"
    req = urllib.request.Request(url, headers={
        "Authorization": f"PVEAPIToken={tv['pm_api_token_id']}={tv['pm_api_token_secret']}"})
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE          # same as the provider's pm_tls_insecure
    with urllib.request.urlopen(req, context=ctx, timeout=15) as r:
        rows = json.load(r)["data"]
    return {int(x["vmid"]): x["node"] for x in rows if x.get("type") == "lxc"}


def main(argv):
    apply = "--apply" in argv
    if not pathlib.Path("terraform.tfvars").exists():
        print("run this in the terraform directory on thebeast (no terraform.tfvars here)")
        return 2
    actual = cluster_nodes(tfvars("terraform.tfvars"))
    state = json.loads(subprocess.run(["terraform", "state", "pull"], check=True,
                                      capture_output=True, text=True).stdout)
    changes = moved(state, actual)
    if not changes:
        print("tf-follow-node: state already matches the cluster — nothing to do")
        return 0
    for addr, vmid, was, now, _ in changes:
        print(f"  {vmid}  {was} -> {now}   {addr}")
    if not apply:
        print(f"tf-follow-node: {len(changes)} container(s) moved; re-run with --apply")
        return 0
    stamp = time.strftime("%Y%m%dT%H%M%S")
    backup = f"terraform.tfstate.pre-follow-{stamp}"
    pathlib.Path(backup).write_text(json.dumps(state, indent=2))
    pathlib.Path(backup).chmod(0o600)
    for *_, now, attrs in changes:
        attrs["node_name"] = now
    state["serial"] = int(state.get("serial", 0)) + 1
    new = f"terraform.tfstate.follow-{stamp}"
    pathlib.Path(new).write_text(json.dumps(state, indent=2))
    pathlib.Path(new).chmod(0o600)
    try:
        subprocess.run(["terraform", "state", "push", new], check=True)
    finally:
        pathlib.Path(new).unlink(missing_ok=True)
    print(f"tf-follow-node: state updated ({len(changes)} container(s)); "
          f"previous state saved as {backup}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
