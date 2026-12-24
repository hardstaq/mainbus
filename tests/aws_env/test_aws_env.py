"""The aws environment's judgement and group_vars (ADR-0046), offline. Part
of mainbus test (suite aws_env).

1. mainbus_aws_problems (ansible/filter_plugins/mainbus_aws.py) on the aws
   sample's environment.yml: the sample passes as it is and in every
   variation of cases.yml's sample_passes; each refused case of cases.yml
   gives exactly the problems it names.
2. The helpers: ADR-0046's names, logical ids, tags, an EBS volume's NVMe
   path, the instance families (x86_64, Nitro in-transit encryption), the
   policies' placeholders and their split into managed policies.
3. What every provider shares (ansible/filter_plugins/mainbus_env.py): aws
   is a key of the configuration file, stage prod takes 1 replica on aws
   (and still 2 on hcloud, 3 on libvirt, their messages unchanged), the VPC
   counts among the nodes' networks.
4. group_vars on the sample's real inventory (sample.yml, ansible-playbook
   with -i ansible/inventory -i examples/environments/aws-sample/inventory).

Calls nothing on any network.
"""

import copy
import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
SAMPLE = ROOT / "examples/environments/aws-sample/inventory"
failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg)


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / f"ansible/filter_plugins/{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


aws = load("mainbus_aws")
envmod = load("mainbus_env")

DOC = yaml.safe_load((SAMPLE / "environment.yml").read_text())
PROVIDER = yaml.safe_load((SAMPLE / "provider.yml").read_text())
ENV = DOC["all"]["vars"]["mainbus_env"]
NODE_IPS = {n: h["mainbus_node_ip"] for n, h in DOC["all"]["children"]["mainbus_nodes"]["hosts"].items()}
ADDRESSES = PROVIDER["all"]["vars"]["mainbus_provider_addresses"]
HOSTS = {n: h["ansible_host"] for n, h in PROVIDER["all"]["children"]["mainbus_nodes"]["hosts"].items()}
ENV_FILE = "environments/aws-sample/inventory/environment.yml"


def merge(base, extra):
    out = copy.deepcopy(base)
    for k, v in (extra or {}).items():
        out[k] = merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else copy.deepcopy(v)
    return out


def drop(env, paths):
    env = copy.deepcopy(env)
    for path in paths or []:
        *parents, last = path.split(".")
        node = env
        for p in parents:
            node = node[p]
        node.pop(last, None)
    return env


def judge(case):
    env = drop(merge(ENV, case.get("env")), case.get("drop"))
    if case.get("many_sources"):
        env["firewall"]["operator_sources"] = [f"198.51.100.{i}/32" for i in range(1, case["many_sources"] + 1)]
    return aws.mainbus_aws_problems(env, ENV_FILE, {**NODE_IPS, **(case.get("nodes") or {})},
                                    case.get("provider", ADDRESSES), {**HOSTS, **(case.get("hosts") or {})},
                                    case.get("env_name", "aws-sample"))


def judgements():
    cases = yaml.safe_load((HERE / "cases.yml").read_text())
    for case in cases["sample_passes"]:
        problems = judge(case)
        check(problems == [], f"passes: {case['name']}" + (f": {problems}" if problems else ""))
    for case in cases["refused"]:
        problems = judge(case)
        wanted = case["search"]
        matched = all(any(re.search(w, p) for p in problems) for w in wanted)
        check(len(problems) == len(wanted) and matched,
              f"refused: {case['name']}" + ("" if len(problems) == len(wanted) and matched else f": {problems}"))
    # A message never carries a key or the account's secrets: only what the
    # file says. And none says hcloud or Hetzner.
    every = [p for c in cases["refused"] for p in judge(c)]
    check(not any(re.search(r"hcloud|Hetzner", p) for p in every), "no aws message names hcloud or Hetzner")


def helpers():
    names = aws.mainbus_aws_names("alab", ["mainbus-node-1", "mainbus-node-2"])
    check(names["stack"] == "mainbus-alab" and names["iam_stack"] == "mainbus-alab-iam", "stack names")
    check(names["users"] == {"cluster_read": "mainbus-alab-cluster-read", "cluster_write": "mainbus-alab-cluster-write",
                             "cluster_failover": "mainbus-alab-cluster-failover",
                             "backup_write": "mainbus-alab-backup-write", "backup_store": "mainbus-alab-backup-store",
                             "logs_store": "mainbus-alab-logs-store"}, "IAM user names")
    check(names["node_role"] == names["instance_profile"] == "mainbus-alab-node", "node role and instance profile")
    check(names["security_groups"] == {"nodes": "mainbus-alab-nodes", "ingress": "mainbus-alab-ingress"},
          "security group names")
    check(names["target_groups"] == {"http": "mainbus-alab-http", "https": "mainbus-alab-https",
                                     "api": "mainbus-alab-api"}, "target group names")
    check(names["addresses"] == {"vpn": "mainbus-alab-vpn", "ingress": "mainbus-alab-ingress",
                                 "mainbus-node-1": "mainbus-alab-mainbus-node-1",
                                 "mainbus-node-2": "mainbus-alab-mainbus-node-2"}, "Elastic IP Name tags")
    check(names["instances"]["mainbus-node-1"] == "alab-mainbus-node-1", "instance Name tag")
    check(names["backup_bucket"] == "mainbusalab" and names["logs_bucket"] == "mainbusalablogs", "bucket names")
    longest = aws.mainbus_aws_names("x" * aws.AWS_ENV_NAME_MAX)
    check(max(len(v) for v in longest["target_groups"].values()) <= 32, "target group names fit 32 at 18 characters")
    check(aws.mainbus_aws_logical_id("mainbus-node-1") == "MainbusNode1"
          and aws.mainbus_aws_logical_id("db-a-2") == "DbA2", "logical ids")
    check(aws.mainbus_aws_tag_list({"mainbus/env": "alab"}) == [{"Key": "mainbus/env", "Value": "alab"}], "tag list")
    check(aws.mainbus_aws_tag_dict([{"key": "a", "value": "1"}, {"Key": "b", "Value": "2"}]) == {"a": "1", "b": "2"},
          "tag dict from EC2's and the other services' shapes")
    check(aws.mainbus_aws_volume_path("vol-0123456789abcdef0")
          == "/dev/disk/by-id/nvme-Amazon_Elastic_Block_Store_vol0123456789abcdef0", "volume path")
    check(aws.mainbus_aws_family("c7i-flex.2xlarge") == "c7i-flex", "family with a dash")
    check([t for t in ("c6a.2xlarge", "m6i.large", "c7i-flex.xlarge", "r8i.4xlarge") if not aws.mainbus_aws_in_transit(t)]
          == [], "in-transit families")
    check([t for t in ("m5.large", "t3.2xlarge", "c5.4xlarge") if aws.mainbus_aws_in_transit(t)] == [],
          "families without in-transit encryption")
    arm = ["m6g", "m7gd", "c6gn", "c7gn", "r8g", "t4g", "x2gd", "im4gn", "is4gen", "g5g", "a1", "hpc7g", "mac2"]
    x86 = ["c6a", "m6i", "g4dn", "g6", "inf2", "trn1", "c7i-flex", "u7i-12tb", "hpc6a", "i4i", "x2idn", "z1d"]
    check([f for f in arm if not aws._graviton(f)] == [], "Arm families are Arm")
    check([f for f in x86 if aws._graviton(f)] == [], "x86 families are not Arm")
    st = [{"Effect": "Allow", "Action": "s3:ListBucket", "Resource": "arn:aws:s3:::{backup_bucket}",
           "Condition": {"StringEquals": {"aws:RequestedRegion": "{backup_region}"}}}]
    filled = aws.mainbus_aws_policy(st, {"backup_bucket": "mainbusalab", "backup_region": "eu-west-1"})
    check(filled[0]["Resource"] == "arn:aws:s3:::mainbusalab"
          and filled[0]["Condition"]["StringEquals"]["aws:RequestedRegion"] == "eu-west-1"
          and st[0]["Resource"] == "arn:aws:s3:::{backup_bucket}", "policy placeholders filled, the data untouched")
    many = [{"Sid": f"S{i}", "Effect": "Allow", "Action": [f"ec2:Action{i}{j}" for j in range(40)], "Resource": "*"}
            for i in range(12)]
    docs = aws.mainbus_aws_policy_documents(many)
    sizes = [aws._policy_size(d["Statement"]) for d in docs]
    check(len(docs) > 1 and max(sizes) <= aws.AWS_POLICY_MAX
          and [s for d in docs for s in d["Statement"]] == many, f"statements split into managed policies {sizes}")


def shared():
    check(envmod.mainbus_env_key_problems({"aws": {}}, ENV_FILE) == [], "aws is a key of the configuration file")
    prod = merge(ENV, {"stage": "prod", "firewall": {"open_accepted": True}})
    check(envmod.mainbus_stage_problems(prod, ENV_FILE, "prod", "aws", False) == [],
          "stage prod on aws takes 1 replica")
    zero = envmod.mainbus_stage_problems(merge(prod, {"storage": {"replicas": 0}}), ENV_FILE, "prod", "aws", False)
    check(len(zero) == 1 and "at least 1 copies of every volume (1 on aws, whose EBS volumes AWS keeps replicated"
          in zero[0] and "-e mainbus_prod_accept_storage_replicas=true" in zero[0], f"0 replicas refused: {zero}")
    one_hcloud = envmod.mainbus_stage_problems(prod, ENV_FILE, "prod", "hcloud", False)
    check(one_hcloud and one_hcloud[0].startswith(
        f"storage.replicas is 1 on stage prod in {ENV_FILE}: a production installation keeps at least 2 copies of"
        " every volume (2 on hcloud, whose Volumes Hetzner keeps in 3 copies (ADR-0038)), so a lost node loses no"
        " data. Raise it."), "hcloud's prod message unchanged")
    one_libvirt = envmod.mainbus_stage_problems(prod, ENV_FILE, "prod", "libvirt", False)
    check(one_libvirt and one_libvirt[0].startswith(
        f"storage.replicas is 1 on stage prod in {ENV_FILE}: a production installation keeps at least 3 copies of"
        " every volume (ADR-0015's 3; 2 only on hcloud, whose Volumes Hetzner keeps in 3 copies), so a lost node"
        " loses no data. Raise it."), "libvirt's prod message unchanged")
    clash = envmod.mainbus_network_problems(merge(ENV, {"network": {"service_cidr": "10.0.0.0/16"}}), ENV_FILE,
                                            {"service_cidr": "10.43.0.0/16", "pod_cidr": "10.42.0.0/16",
                                             "vpn_peer_cidr": "10.44.0.0/24"}, 3)
    check(any("aws.network.cidr 10.0.0.0/16" in p for p in clash), f"the VPC counts among the nodes' networks: {clash}")


def playbook():
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ANSIBLE_", "MAINBUS_AWS_", "AWS_"))}
    env.update(ANSIBLE_NO_TARGET_SYSLOG="True", ANSIBLE_LOCALHOST_WARNING="False", MAINBUS_REPOS="")
    p = subprocess.run([str(Path(sys.executable).parent / "ansible-playbook"), "-i", "ansible/inventory",
                        "-i", str(SAMPLE), "tests/aws_env/sample.yml"], cwd=ROOT, env=env, capture_output=True,
                       text=True, check=False, timeout=600)
    if p.returncode != 0:
        print(p.stdout[-6000:], p.stderr[-3000:])
    check(p.returncode == 0, "group_vars on the aws sample's inventory (sample.yml)")


def main():
    judgements()
    helpers()
    shared()
    playbook()
    if failures:
        print(f"\n{len(failures)} failed")
        sys.exit(1)
    print("\nall passed")


if __name__ == "__main__":
    main()
