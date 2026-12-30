"""What mainbus reserve and mainbus node-image would have left in AWS, made
in the tests' local AWS (tests/aws_stub) with boto3, and the
environment's directory around a copy of examples/environments/aws-sample
renamed asample (or another name): its environment.yml with the
environment's buckets, its SSH key, and the provider.yml that matches what
was seeded. Test code only (the aws-test dependency group): the runtime
never imports boto3.

    env_dir = environment(tmp, "asample")
    objects = Seed(state, "asample").reserve(nodes).image()
    objects.write_provider(env_dir)

The stack mainbus-<env> is a CloudFormation stack in moto whose Outputs
carry the ids of the objects made here (moto does not make them from a
template as mainbus reserve's would); the placement group is a canned
answer of the harness (moto has no placement groups).
"""

import json
import re
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

import boto3
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/aws_stub"))
sys.path.append(str(ROOT / "tests"))
import newest_release  # noqa: E402
import keys  # noqa: E402

SAMPLE = ROOT / "examples/environments/aws-sample/inventory"
NODES = {"mainbus-node-1": "10.0.1.11", "mainbus-node-2": "10.0.1.12", "mainbus-node-3": "10.0.1.13"}
REGION = "eu-central-1"
ZONE_ID = "euc1-az2"


def release():
    return yaml.safe_load(newest_release.PATH.read_text())


def os_tags(rel=None):
    raw = (rel or release())["nodes"]["os"]["raw"]
    return {"mainbus/os": re.sub(r"\.raw\.xz$", "", raw["image"]), "mainbus/arch": raw["arch"],
            "mainbus/sha256": raw["sha256"]}


def logical(node):
    return "".join(p[:1].upper() + p[1:] for p in node.split("-") if p)


def environment(data_dir, env="asample", stage="lab", nodes=None):
    """environments/<env>/inventory in data_dir from the aws sample, named
    env, on stage, with its SSH key: the environment's directory."""
    env_dir = Path(data_dir) / "environments" / env
    inv = env_dir / "inventory"
    shutil.copytree(SAMPLE, inv)
    (inv / "provider.yml").unlink()
    bucket = "mainbus" + env.replace("-", "")
    text = (inv / "environment.yml").read_text()
    text = text.replace("mainbusawssamplelogs", bucket + "logs").replace("mainbusawssample", bucket)
    text = text.replace("aws-sample.mainbus.test", f"{env}.mainbus.test").replace("stage: lab", f"stage: {stage}")
    (inv / "environment.yml").write_text(text)
    secrets = env_dir / ".secrets"
    secrets.mkdir(mode=0o700)
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"mainbus-{env}", "-f",
                    str(secrets / "id_ed25519")], check=True)
    return env_dir


class Seed:
    """Seeds the harness of state (serve.py's state.json) for env."""

    def __init__(self, state, env="asample", account=keys.ACCOUNT):
        self.state = state
        self.env = env
        self.account = account
        self.tags = [{"Key": "mainbus/env", "Value": env}]
        self.ids = {}

    def client(self, service, kind="cluster_write", region=REGION):
        key_id, secret = keys.KEYS[kind]
        return boto3.client(service, endpoint_url=self.state["url"], region_name=region,
                            aws_access_key_id=key_id, aws_secret_access_key=secret)

    def control(self, path, body):
        req = urllib.request.Request(self.state["control"] + path, data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)

    def _spec(self, kind, name, **extra):
        tags = self.tags + [{"Key": "Name", "Value": name}] + [{"Key": k, "Value": v} for k, v in extra.items()]
        return [{"ResourceType": kind, "Tags": tags}]

    def reserve(self, nodes=None, stack=True, stack_tag=True):
        """The stack's objects: VPC, subnets, security groups, each node's
        network interface at its fixed address with its Elastic IP, the
        VPN's and the load balancer's Elastic IPs, the node role's instance
        profile, the placement group (canned), and the stack itself."""
        nodes = dict(nodes or NODES)
        ec2, env = self.client("ec2"), self.env
        p = f"mainbus-{env}"
        vpc = ec2.create_vpc(CidrBlock="10.0.0.0/16", TagSpecifications=self._spec("vpc", p))["Vpc"]["VpcId"]
        sn = ec2.create_subnet(VpcId=vpc, CidrBlock="10.0.1.0/24", AvailabilityZoneId=ZONE_ID,
                               TagSpecifications=self._spec("subnet", p + "-nodes"))["Subnet"]["SubnetId"]
        lb = ec2.create_subnet(VpcId=vpc, CidrBlock="10.0.2.0/24", AvailabilityZoneId=ZONE_ID,
                               TagSpecifications=self._spec("subnet", p + "-loadbalancer"))["Subnet"]["SubnetId"]
        sg = ec2.create_security_group(GroupName=p + "-nodes", Description="nodes", VpcId=vpc,
                                       TagSpecifications=self._spec("security-group", p + "-nodes"))["GroupId"]
        lsg = ec2.create_security_group(GroupName=p + "-ingress", Description="ingress", VpcId=vpc,
                                        TagSpecifications=self._spec("security-group", p + "-ingress"))["GroupId"]
        ids = {"vpc_id": vpc, "nodes_subnet_id": sn, "loadbalancer_subnet_id": lb, "nodes_security_group_id": sg,
               "loadbalancer_security_group_id": lsg, "placement_group": p,
               "loadbalancer_arn": f"arn:aws:elasticloadbalancing:{REGION}:{self.account}:loadbalancer/net/{p}/"
                                   "0a1b2c3d4e5f6001"}
        addresses = {}
        for what in ("vpn", "ingress"):
            a = ec2.allocate_address(Domain="vpc", TagSpecifications=self._spec(
                "elastic-ip", f"{p}-{what}", **{"mainbus/role": what}))
            ids[f"{what}_allocation_id"] = a["AllocationId"]
            addresses[what] = a["PublicIp"]
        hosts = {}
        for node, ip in nodes.items():
            eni = ec2.create_network_interface(
                SubnetId=sn, PrivateIpAddress=ip, Groups=[sg],
                TagSpecifications=self._spec("network-interface", f"{p}-{node}",
                                             **{"mainbus/node": node}))["NetworkInterface"]["NetworkInterfaceId"]
            a = ec2.allocate_address(Domain="vpc", TagSpecifications=self._spec(
                "elastic-ip", f"{p}-{node}", **{"mainbus/node": node}))
            ec2.associate_address(AllocationId=a["AllocationId"], NetworkInterfaceId=eni)
            hosts[node] = {"ansible_host": a["PublicIp"], "mainbus_node_eni": eni,
                           "mainbus_node_allocation_id": a["AllocationId"]}
        iam = self.client("iam", region="us-east-1")
        iam.create_role(RoleName=p + "-node", AssumeRolePolicyDocument=json.dumps({"Version": "2012-10-17",
                                                                                     "Statement": []}))
        iam.create_instance_profile(InstanceProfileName=p + "-node")
        iam.add_role_to_instance_profile(InstanceProfileName=p + "-node", RoleName=p + "-node")
        self.placement_group(p)
        self.ids, self.addresses, self.hosts = ids, addresses, hosts
        if stack:
            self.stack(stack_tag)
        return self

    def placement_group(self, name, present=True):
        """DescribePlacementGroups answers name (moto has none)."""
        item = (f"<item><groupName>{name}</groupName><groupId>pg-0a1b2c3d4e5f60001</groupId><strategy>spread"
                "</strategy><state>available</state><tagSet><item><key>mainbus/env</key><value>"
                f"{self.env}</value></item></tagSet></item>") if present else ""
        body = ("<DescribePlacementGroupsResponse xmlns=\"http://ec2.amazonaws.com/doc/2016-11-15/\"><requestId>"
                f"00000000-0000-4000-8000-000000000001</requestId><placementGroupSet>{item}</placementGroupSet>"
                "</DescribePlacementGroupsResponse>")
        self.control("/override", {"service": "ec2", "action": "DescribePlacementGroups", "status": 200,
                                   "body": body})

    def outputs(self):
        o = {"VpcId": self.ids["vpc_id"], "NodesSubnetId": self.ids["nodes_subnet_id"],
             "LoadBalancerSubnetId": self.ids["loadbalancer_subnet_id"],
             "NodesSecurityGroupId": self.ids["nodes_security_group_id"],
             "LoadBalancerSecurityGroupId": self.ids["loadbalancer_security_group_id"],
             "PlacementGroupName": self.ids["placement_group"], "LoadBalancerArn": self.ids["loadbalancer_arn"],
             "IngressAddress": self.addresses["ingress"], "IngressAllocationId": self.ids["ingress_allocation_id"],
             "VpnAddress": self.addresses["vpn"], "VpnAllocationId": self.ids["vpn_allocation_id"]}
        for node, h in self.hosts.items():
            lid = logical(node)
            o[f"{lid}NetworkInterfaceId"] = h["mainbus_node_eni"]
            o[f"{lid}Address"] = h["ansible_host"]
            o[f"{lid}AllocationId"] = h["mainbus_node_allocation_id"]
        return o

    def stack(self, tagged=True):
        """mainbus-<env> with the Outputs of what was made (one resource
        moto only records: the Outputs are what the tests read)."""
        template = {"Resources": {"Handle": {"Type": "AWS::CloudFormation::WaitConditionHandle"}},
                    "Outputs": {k: {"Value": v} for k, v in self.outputs().items()}}
        cf = self.client("cloudformation")
        out = cf.create_stack(StackName=f"mainbus-{self.env}", TemplateBody=json.dumps(template),
                              Tags=self.tags if tagged else [])
        self.ids["stack_id"] = out["StackId"]
        return self

    def image(self, disk_size=3, tags=None):
        """mainbus node-image's AMI: tagged with the environment and the
        release's raw image (group_vars, mainbus_aws_os_tags)."""
        ec2 = self.client("ec2")
        name = f"mainbus-{self.env}-{os_tags()['mainbus/os']}-202612090000"
        ami = ec2.register_image(Name=name, Architecture="x86_64", RootDeviceName="/dev/xvda",
                                 VirtualizationType="hvm", EnaSupport=True,
                                 BlockDeviceMappings=[{"DeviceName": "/dev/xvda", "Ebs": {"VolumeSize": disk_size}}])
        all_tags = {"mainbus/env": self.env, "mainbus/role": "image", **os_tags(), "mainbus/disk-size": str(disk_size),
                    **(tags or {})}
        ec2.create_tags(Resources=[ami["ImageId"]], Tags=[{"Key": k, "Value": v} for k, v in all_tags.items()])
        self.ami = ami["ImageId"]
        return self

    def provider(self):
        return {"all": {"vars": {"mainbus_provider_addresses": {"loadbalancer": self.addresses["ingress"],
                                                                "vpn": self.addresses["vpn"]},
                                 "mainbus_provider_aws": dict(self.ids)},
                        "children": {"mainbus_nodes": {"hosts": self.hosts}}}}

    def write_provider(self, env_dir, provider=None):
        """provider.yml as mainbus reserve writes it, and vpn.endpoint the
        VPN's Elastic IP in environment.yml."""
        provider = provider or self.provider()
        inv = Path(env_dir) / "inventory"
        (inv / "provider.yml").write_text(yaml.safe_dump(provider, sort_keys=False))
        text = (inv / "environment.yml").read_text()
        vpn = provider["all"]["vars"]["mainbus_provider_addresses"]["vpn"]
        text = re.sub(r"endpoint: [0-9.]+:51821", f"endpoint: {vpn}:51821", text)
        (inv / "environment.yml").write_text(text)
