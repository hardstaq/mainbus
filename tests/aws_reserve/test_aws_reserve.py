"""mainbus reserve on aws (roles/aws_reserve, playbooks/05-aws-reserve.yml)
against the local AWS (tests/aws_stub with moto_cfn.py, moto's
CloudFormation taught the stack's resource types), on a copy of
examples/environments/aws-sample named asample.

The template first, offline: cfn-lint finds nothing in it (AWS's resource
schemas) with open and with /32 operator sources; SSH only from
firewall.operator_sources, the API (6443) at the load balancer's security
group only from them, PROXY protocol v2 on 80 and 443 only, the client's
address never preserved, the stack policy guarding what holds an address,
every taggable resource tagged for the environment, the Outputs and logical
ids of the contract, and the body under CloudFormation's 51,200 bytes. The
judgements on fixtures. Then the runs, in order on one local AWS: a plan
(the Read key) on an empty account reads only; the first apply creates the
stack (termination protection, policy, tag) and writes provider.yml from
its Outputs; a second apply writes nothing; the stack updated by hand is
reported by a plan (a change set it deletes, never executes) and put back
by an apply; a change set that replaces a network interface is refused and
executed only with -e aws_reserve_allow_replace=true, the policy put back
after; protection and policy lifted by hand are put back; a stack in
ROLLBACK_COMPLETE is refused with its fix; absent refuses while an instance
exists, then disassociates the VPN's Elastic IP, deletes the stack and
provider.yml and leaves nothing tagged; a second absent reads only; a
stack of the same name without the environment's tag is refused by apply,
plan and absent, untouched. Every call is one its kind's policy allows; no
key is in any output (one run with -vvv).

Where moto falls short (moto_cfn.py's docstring): its CloudFormation is
patched test side for the stack's resource types; drift detection, change
sets' Replacement and a stack's failed states are answered by the harness's
overrides; the template itself is proven by cfn-lint.

    uv run --group aws-test python tests/aws_reserve/test_aws_reserve.py
"""

import copy
import json
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1] / "ansible/roles/aws_reserve/filter_plugins"))
from driver import ENV, NODE_IPS, NODES, SAMPLE, Lab, check, finish, seed_instances  # noqa: E402
import aws_reserve as ar  # noqa: E402

OUTPUTS = {"VpcId", "NodesSubnetId", "LoadBalancerSubnetId", "NodesSecurityGroupId", "LoadBalancerSecurityGroupId",
           "PlacementGroupName", "LoadBalancerArn", "IngressAddress", "IngressAllocationId", "VpnAddress",
           "VpnAllocationId"}
TAGGABLE = {"AWS::EC2::VPC", "AWS::EC2::InternetGateway", "AWS::EC2::RouteTable", "AWS::EC2::Subnet",
            "AWS::EC2::SecurityGroup", "AWS::EC2::PlacementGroup", "AWS::EC2::NetworkInterface", "AWS::EC2::EIP",
            "AWS::ElasticLoadBalancingV2::LoadBalancer", "AWS::ElasticLoadBalancingV2::TargetGroup",
            "AWS::ElasticLoadBalancingV2::Listener"}


def sample_env(sources=None):
    env = yaml.safe_load((SAMPLE / "environment.yml").read_text())["all"]["vars"]["mainbus_env"]
    if sources is not None:
        env["firewall"]["operator_sources"] = sources
    return env


def rules(template):
    """Every ingress rule of the template: (group logical id, rule)."""
    out = []
    for lid, r in template["Resources"].items():
        if r["Type"] == "AWS::EC2::SecurityGroup":
            out += [(lid, rule) for rule in r["Properties"].get("SecurityGroupIngress", [])]
        if r["Type"] == "AWS::EC2::SecurityGroupIngress":
            out.append((r["Properties"]["GroupId"]["Fn::GetAtt"][0], r["Properties"]))
    return out


def covers(rule, port):
    if str(rule["IpProtocol"]) == "-1":
        return True
    return rule["IpProtocol"] == "tcp" and rule["FromPort"] <= port <= rule["ToPort"]


def template_checks():
    for sources in (["0.0.0.0/0"], ["198.51.100.5/32", "198.51.100.6/32"]):
        t = ar.aws_reserve_template(sample_env(sources), ENV, NODE_IPS)
        body = ar.aws_reserve_template_body(t)
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            f.write(body)
        lint = subprocess.run([str(Path(sys.executable).parent / "cfn-lint"), "--regions", "eu-central-1", "--",
                               f.name], capture_output=True, text=True)
        Path(f.name).unlink()
        check(lint.returncode == 0, f"cfn-lint finds nothing, sources {sources}: {lint.stdout}{lint.stderr}")
        check(len(body) < 51200 and body == json.dumps(json.loads(body), separators=(",", ":")),
              f"minified, {len(body)} bytes")
        ssh = [(g, r) for g, r in rules(t) if covers(r, 22)]
        check(all(r.get("CidrIp") in sources for g, r in ssh if "CidrIp" in r)
              and len([r for g, r in ssh if "CidrIp" in r]) == len(sources)
              and all(r["SourceSecurityGroupId"]["Fn::GetAtt"][0] == "NodesSecurityGroup"
                      for g, r in ssh if "SourceSecurityGroupId" in r),
              f"22 only from operator_sources (and the nodes themselves): {sources}")
        api = [r for g, r in rules(t) if g == "LoadBalancerSecurityGroup" and covers(r, 6443)]
        check(sorted(r["CidrIp"] for r in api if isinstance(r["CidrIp"], str)) == sorted(sources)
              and sorted(json.dumps(r["CidrIp"]) for r in api if not isinstance(r["CidrIp"], str))
              == sorted(json.dumps({"Fn::Sub": f"${{{ar._logical_id(n)}Address}}/32"}) for n in NODES),
              "6443 at the load balancer only from them, and from each node's own Elastic IP (kubectl on a node)")
        node_api = [r for g, r in rules(t) if g == "NodesSecurityGroup" and covers(r, 6443) and "CidrIp" in r]
        check(node_api == [], "6443 on the nodes from no address, only from the load balancer's group")
        lb = t["Resources"]["LoadBalancer"]["Properties"]
        check(lb["Type"] == "network" and lb["SecurityGroups"] == [{"Fn::GetAtt": ["LoadBalancerSecurityGroup",
                                                                                   "GroupId"]}]
              and lb["SubnetMappings"][0]["AllocationId"] == {"Fn::GetAtt": ["IngressAddress", "AllocationId"]},
              "the load balancer: network, created with its security group, on the ingress Elastic IP")
    groups = {r["Properties"]["Port"]: {a["Key"]: a["Value"] for a in r["Properties"]["TargetGroupAttributes"]}
              | {"targets": r["Properties"]["Targets"], "type": r["Properties"]["TargetType"],
                 "check": r["Properties"]["HealthCheckProtocol"], "path": r["Properties"].get("HealthCheckPath"),
                 "matcher": r["Properties"].get("Matcher"), "check_port": r["Properties"].get("HealthCheckPort")}
              for r in t["Resources"].values() if r["Type"] == "AWS::ElasticLoadBalancingV2::TargetGroup"}
    check({p: g["proxy_protocol_v2.enabled"] for p, g in groups.items()} == {80: "true", 443: "true", 6443: "false"},
          "PROXY protocol v2 on 80 and 443 only")
    check(all(g["preserve_client_ip.enabled"] == "false" and g["type"] == "ip" for g in groups.values()),
          "ip targets, the client's address never preserved (no hairpin)")
    check(all(sorted(x["Id"] for x in g["targets"]) == sorted(NODE_IPS.values()) for g in groups.values())
          and groups[6443]["check"] == "HTTPS", "the nodes registered statically; the API checked over HTTPS")
    check(groups[6443]["path"] == "/readyz" and groups[6443]["matcher"] == {"HttpCode": "200"}
          and groups[6443]["check_port"] == "traffic-port"
          and all(groups[p]["check"] == "TCP" and groups[p]["path"] is None for p in (80, 443)),
          "the API checked on /readyz, 200 only, on 6443; 80 and 443 by TCP")
    # The one path cluster_access lets the anonymous health check read, on
    # aws as on hcloud (ADR-0038, "The API's health check").
    access = HERE.parents[1] / "ansible/roles/cluster_access"
    check("cluster_access_anonymous_readyz: \"{{ mainbus_api_on_loadbalancer | bool }}\""
          in (access / "vars/main.yml").read_text()
          and "mainbus_api_on_loadbalancer: \"{{ mainbus_provider in ['hcloud', 'aws'] }}\""
          in (HERE.parents[1] / "ansible/inventory/group_vars/all.yml").read_text()
          and all("path: /readyz" in (access / "templates" / f).read_text()
                  for f in ("authentication-config.yaml.j2", "authentication-config-empty.yaml.j2")),
          "cluster_access lets anonymous requests read /readyz on aws, the path the load balancer checks")
    check(set(t["Outputs"]) == OUTPUTS | {f"{ar._logical_id(n)}{s}" for n in NODES
                                          for s in ("NetworkInterfaceId", "Address", "AllocationId")},
          "the Outputs are the contract's")
    check({"MainbusNode1Eni", "MainbusNode1Address", "MainbusNode1AddressAssociation"} <= set(t["Resources"]),
          "logical ids from the node names")
    untagged = [lid for lid, r in t["Resources"].items() if r["Type"] in TAGGABLE
                and {"Key": "mainbus/env", "Value": ENV} not in r["Properties"].get("Tags", [])]
    check(untagged == [], f"every taggable resource is tagged mainbus/env: {untagged}")
    eni = {x["Key"]: x["Value"] for x in t["Resources"]["MainbusNode2Eni"]["Properties"]["Tags"]}
    check(eni.get("Name") == f"mainbus-{ENV}-mainbus-node-2" and eni.get("mainbus/node") == "mainbus-node-2"
          and t["Resources"]["MainbusNode2Eni"]["Properties"]["PrivateIpAddress"] == "10.0.1.12",
          "a node's interface: its name, its node, its fixed address")
    names = {x["Key"]: x["Value"] for x in t["Resources"]["VpnAddress"]["Properties"]["Tags"]}
    check(names.get("Name") == f"mainbus-{ENV}-vpn"
          and not [r for r in t["Resources"].values() if r["Type"] == "AWS::EC2::EIPAssociation"
                   and r["Properties"]["AllocationId"]["Fn::GetAtt"][0] == "VpnAddress"],
          "the VPN's Elastic IP is the stack's, never associated by it")
    policy = ar.aws_reserve_stack_policy(NODES)
    deny = [s for s in policy["Statement"] if s["Effect"] == "Deny"][0]
    check(set(deny["Action"]) == {"Update:Replace", "Update:Delete"}
          and {"LogicalResourceId/VpnAddress", "LogicalResourceId/IngressAddress", "LogicalResourceId/LoadBalancer",
               "LogicalResourceId/Vpc", "LogicalResourceId/MainbusNode3Eni", "LogicalResourceId/MainbusNode3Address"}
          <= set(deny["Resource"]), "the stack policy guards the addresses, the interfaces, the network")
    check(all(s["Effect"] == "Allow" for s in ar.aws_reserve_stack_policy(NODES, True)["Statement"]),
          "lifted for one execution: no deny")
    big = sample_env(["198.51.100.%d/32" % i for i in range(1, 41)])
    many = {f"mainbus-node-{i}": f"10.0.1.{10 + i}" for i in range(1, 10)}
    size = len(ar.aws_reserve_template_body(ar.aws_reserve_template(big, ENV, many)))
    check(size < 51200, f"40 operator sources and 9 nodes still fit: {size} bytes")


def stack(status="CREATE_COMPLETE", env=ENV, protection="true"):
    return {"result": {"Stacks": [{"StackName": f"mainbus-{ENV}", "StackId": "arn:x", "StackStatus": status,
                                   "EnableTerminationProtection": protection,
                                   "Tags": [{"Key": "mainbus/env", "Value": env}]}]}, "error": None}


def judgements():
    t = ar.aws_reserve_template_body(ar.aws_reserve_template(sample_env(), ENV, NODE_IPS))
    none = {"result": {}, "error": {"code": "ValidationError", "message": "Stack with id x does not exist"}}
    j = ar.aws_reserve_judge
    check(j(none, ENV, "apply")["action"] == "create" and j(none, ENV, "absent")["action"] == "absent",
          "no stack: create, or nothing to delete")
    check(j(stack(), ENV, "apply", t, t, {"mainbus/env": ENV})["action"] == "none", "as rendered: nothing")
    check(j(stack(protection="false"), ENV, "apply", t, t)["action"] == "settle", "protection off: settle")
    other = json.loads(t)
    other["Resources"]["Vpc"]["Properties"]["CidrBlock"] = "10.9.0.0/16"
    r = j(stack(), ENV, "apply", t, json.dumps(other))
    check(r["action"] == "update" and r["reasons"] == ["modify Vpc (AWS::EC2::VPC)"], f"another template: {r}")
    r = j(stack(env="other"), ENV, "apply", t, t)
    check(r["action"] == "refuse" and "without the tag mainbus/env=asample" in r["refusal"], "a foreign stack")
    check(j(stack(env="other"), ENV, "absent")["action"] == "refuse", "a foreign stack is never deleted")
    r = j(stack("ROLLBACK_COMPLETE"), ENV, "apply", t, t)
    check(r["action"] == "refuse" and "mainbus purge -e asample" in r["refusal"], "a rolled back create: purge")
    check(j(stack("UPDATE_IN_PROGRESS"), ENV, "apply", t, t)["action"] == "refuse", "a stack being changed")
    check(j(stack("UPDATE_ROLLBACK_COMPLETE"), ENV, "apply", t, t)["action"] == "none",
          "a rolled back update is the stack as it was")
    guarded = ar.aws_reserve_guarded(NODES)
    cs = {"Status": "CREATE_COMPLETE", "Changes": [
        {"ResourceChange": {"Action": "Modify", "LogicalResourceId": "MainbusNode1Eni",
                            "ResourceType": "AWS::EC2::NetworkInterface", "Replacement": "True"}},
        {"ResourceChange": {"Action": "Modify", "LogicalResourceId": "NodesSecurityGroup",
                            "ResourceType": "AWS::EC2::SecurityGroup", "Replacement": "False"}}]}
    c = ar.aws_reserve_changes(cs, guarded)
    check(len(c["lines"]) == 2 and len(c["refused"]) == 1 and "MainbusNode1Eni" in c["refused"][0],
          "a replaced interface is refused, a modified group is not")
    check(ar.aws_reserve_changes(cs, guarded, True)["refused"] == [], "allow_replace refuses nothing")
    empty = {"Status": "FAILED", "StatusReason": "The submitted information didn't contain changes."}
    check(ar.aws_reserve_changes(empty, guarded)["empty"], "an empty change set")
    events = [{"LogicalResourceId": "mainbus-asample", "ResourceStatus": "ROLLBACK_COMPLETE", "Timestamp": "3"},
              {"LogicalResourceId": "LoadBalancer", "ResourceStatus": "CREATE_FAILED", "Timestamp": "2",
               "ResourceStatusReason": "Resource creation cancelled"},
              {"LogicalResourceId": "VpnAddress", "ResourceStatus": "CREATE_FAILED", "Timestamp": "1",
               "ResourceStatusReason": "The maximum number of addresses has been reached."}]
    check(ar.aws_reserve_first_failure(events) == "VpnAddress CREATE_FAILED: The maximum number of addresses has"
                                                  " been reached.", "the first failure, by time")
    check(ar.aws_reserve_problems(["node-a", "node-A"]) != [] and ar.aws_reserve_problems(NODES) == [],
          "two nodes with one logical id are refused")


ROLLED_BACK = (
    "<DescribeStacksResponse xmlns=\"http://cloudformation.amazonaws.com/doc/2010-05-15/\"><DescribeStacksResult>"
    f"<Stacks><member><StackName>mainbus-{ENV}</StackName><StackId>arn:aws:cloudformation:eu-central-1:123456789012:"
    f"stack/mainbus-{ENV}/x</StackId><StackStatus>ROLLBACK_COMPLETE</StackStatus>"
    "<CreationTime>2026-12-09T00:00:00Z</CreationTime><Tags><member><Key>mainbus/env</Key>"
    f"<Value>{ENV}</Value></member></Tags></member></Stacks></DescribeStacksResult>"
    "<ResponseMetadata><RequestId>r</RequestId></ResponseMetadata></DescribeStacksResponse>")


def replacing_change_set(stack_id):
    return ("<DescribeChangeSetResponse xmlns=\"http://cloudformation.amazonaws.com/doc/2010-05-15/\">"
            "<DescribeChangeSetResult><ChangeSetName>c</ChangeSetName><StackId>" + stack_id + "</StackId>"
            f"<StackName>mainbus-{ENV}</StackName><Status>CREATE_COMPLETE</Status>"
            "<ExecutionStatus>AVAILABLE</ExecutionStatus><Changes><member><Type>Resource</Type><ResourceChange>"
            "<Action>Modify</Action><LogicalResourceId>MainbusNode1Eni</LogicalResourceId>"
            "<ResourceType>AWS::EC2::NetworkInterface</ResourceType><Replacement>True</Replacement>"
            "</ResourceChange></member></Changes></DescribeChangeSetResult>"
            "<ResponseMetadata><RequestId>r</RequestId></ResponseMetadata></DescribeChangeSetResponse>")


def hand_update(lab, cidr="192.0.2.7/32"):
    """Someone updates the stack in the console: SSH from another address."""
    cf = lab.boto("cloudformation")
    t = json.loads(cf.get_template(StackName=f"mainbus-{ENV}")["TemplateBody"]
                   if isinstance(cf.get_template(StackName=f"mainbus-{ENV}")["TemplateBody"], str)
                   else json.dumps(cf.get_template(StackName=f"mainbus-{ENV}")["TemplateBody"]))
    t = copy.deepcopy(t)
    t["Resources"]["NodesSecurityGroup"]["Properties"]["SecurityGroupIngress"][0]["CidrIp"] = cidr
    cf.update_stack(StackName=f"mainbus-{ENV}", TemplateBody=json.dumps(t))


def runs():
    lab = Lab(prefix="mainbus-aws-reserve-test-")
    cf = lab.boto("cloudformation")
    ec2 = lab.boto("ec2")
    plan = {"aws_reserve_mode": "plan"}
    absent = {"aws_reserve_mode": "absent"}
    try:
        r = lab.play("05-aws-reserve.yml", ["cluster_read"], plan)
        check(r.rc == 0 and r.writes == [] and "add Vpc (AWS::EC2::VPC)" in r.out,
              f"a plan on an empty account reads only and lists what apply creates: {r.writes} {r if r.rc else ''}")

        r = lab.play("05-aws-reserve.yml", ["cluster_write"], verbose=3)
        check(r.rc == 0 and r.writes == ["CreateStack"], f"the first apply creates the stack: {r.writes}"
              f" {r if r.rc else ''}")
        s = cf.describe_stacks(StackName=f"mainbus-{ENV}")["Stacks"][0]
        check(s["StackStatus"] == "CREATE_COMPLETE" and s["EnableTerminationProtection"]
              and {"Key": "mainbus/env", "Value": ENV} in s["Tags"], "protected and tagged")
        check("Update:Replace" in cf.get_stack_policy(StackName=f"mainbus-{ENV}")["StackPolicyBody"],
              "with its stack policy")
        out = lab.outputs()
        doc = yaml.safe_load(lab.provider_file.read_text())
        v = doc["all"]["vars"]
        check(v["mainbus_provider_addresses"] == {"loadbalancer": out["IngressAddress"], "vpn": out["VpnAddress"]}
              and v["mainbus_provider_aws"]["vpn_allocation_id"] == out["VpnAllocationId"]
              and v["mainbus_provider_aws"]["stack_id"] == s["StackId"]
              and doc["all"]["children"]["mainbus_nodes"]["hosts"]["mainbus-node-2"] == {
                  "ansible_host": out["MainbusNode2Address"], "mainbus_node_eni": out["MainbusNode2NetworkInterfaceId"],
                  "mainbus_node_allocation_id": out["MainbusNode2AllocationId"]},
              "provider.yml holds the stack's addresses and ids")
        eips = ec2.describe_addresses(Filters=[{"Name": "tag:mainbus/env", "Values": [ENV]}])["Addresses"]
        node1 = [a for a in eips if a["AllocationId"] == out["MainbusNode1AllocationId"]][0]
        check(len(eips) == 5 and node1.get("NetworkInterfaceId") == out["MainbusNode1NetworkInterfaceId"]
              and node1.get("PrivateIpAddress") == "10.0.1.11"
              and not [a for a in eips if a["AllocationId"] == out["VpnAllocationId"]][0].get("AssociationId"),
              "five Elastic IPs: each node's on its interface, the VPN's unassociated")
        written = lab.provider_file.stat().st_mtime_ns

        r = lab.play("05-aws-reserve.yml", ["cluster_write"])
        check(r.rc == 0 and r.writes == [] and "Unchanged:" in r.out
              and lab.provider_file.stat().st_mtime_ns == written,
              f"a second apply writes nothing, to AWS or provider.yml: {r.writes}")

        hand_update(lab)
        r = lab.play("05-aws-reserve.yml", ["cluster_read"], plan)
        check(r.rc == 0 and "Modify NodesSecurityGroup (AWS::EC2::SecurityGroup)" in r.out
              and r.writes == ["CreateChangeSet", "DeleteChangeSet"],
              f"a plan reports the stack changed by hand, its change set deleted, never executed: {r.writes}")
        r = lab.play("05-aws-reserve.yml", ["cluster_write"])
        check(r.rc == 0 and r.writes == ["CreateChangeSet", "ExecuteChangeSet"],
              f"apply puts it back through a change set: {r.writes} {r if r.rc else ''}")
        r = lab.play("05-aws-reserve.yml", ["cluster_write"])
        check(r.rc == 0 and r.writes == [], f"and then is as rendered: {r.writes}")

        hand_update(lab)
        lab.override("cloudformation", "DescribeChangeSet", replacing_change_set(s["StackId"]))
        r = lab.play("05-aws-reserve.yml", ["cluster_write"])
        check(r.rc != 0 and "would replace or remove: Modify MainbusNode1Eni" in r.out
              and "aws_reserve_allow_replace=true" in r.out and r.writes == ["CreateChangeSet", "DeleteChangeSet"],
              f"a change set replacing an interface is refused, not executed: {r.writes}")
        r = lab.play("05-aws-reserve.yml", ["cluster_write"], {"aws_reserve_allow_replace": True})
        check(r.rc == 0 and r.writes == ["CreateChangeSet", "SetStackPolicy", "ExecuteChangeSet", "SetStackPolicy"],
              f"with aws_reserve_allow_replace the policy is lifted for the execution and put back: {r.writes}")
        check("Update:Replace" in cf.get_stack_policy(StackName=f"mainbus-{ENV}")["StackPolicyBody"],
              "the guarding policy is back")
        hand_update(lab)
        lab.fail("cloudformation", "ExecuteChangeSet", "ValidationError", 400, 1)
        r = lab.play("05-aws-reserve.yml", ["cluster_write"], {"aws_reserve_allow_replace": True})
        check(r.rc != 0 and r.writes[:2] == ["CreateChangeSet", "SetStackPolicy"] and r.writes[-1:] == ["SetStackPolicy"]
              and "Update:Replace" in cf.get_stack_policy(StackName=f"mainbus-{ENV}")["StackPolicyBody"],
              f"an execution that fails with the policy lifted puts it back all the same: {r.writes}")
        r = lab.play("05-aws-reserve.yml", ["cluster_write"], {"aws_reserve_allow_replace": True})
        check(r.rc == 0 and r.writes == ["CreateChangeSet", "SetStackPolicy", "ExecuteChangeSet", "SetStackPolicy"],
              f"and the next run executes it: {r.writes} {r if r.rc else ''}")
        lab.override("cloudformation", "DescribeChangeSet", None)

        cf.update_termination_protection(StackName=f"mainbus-{ENV}", EnableTerminationProtection=False)
        cf.set_stack_policy(StackName=f"mainbus-{ENV}", StackPolicyBody=json.dumps(
            {"Statement": [{"Effect": "Allow", "Action": "Update:*", "Principal": "*", "Resource": "*"}]}))
        r = lab.play("05-aws-reserve.yml", ["cluster_write"])
        check(r.rc == 0 and r.writes == ["SetStackPolicy", "UpdateTerminationProtection"]
              and cf.describe_stacks(StackName=f"mainbus-{ENV}")["Stacks"][0]["EnableTerminationProtection"],
              f"protection and policy lifted by hand are put back: {r.writes}")
        check(lab.refused() == [], f"every call is one its kind's policy allows: {lab.refused()}")

        lab.override("cloudformation", "DescribeStacks", ROLLED_BACK)
        r = lab.play("05-aws-reserve.yml", ["cluster_write"])
        check(r.rc != 0 and r.writes == [] and "is ROLLBACK_COMPLETE" in r.out
              and "mainbus purge -e asample deletes it" in r.out, "a rolled back stack is refused with its fix")
        lab.override("cloudformation", "DescribeStacks", None)

        ids = seed_instances(lab, nodes=["mainbus-node-1"])
        r = lab.play("05-aws-reserve.yml", ["cluster_write"], absent)
        check(r.rc != 0 and r.writes == [] and ids["mainbus-node-1"] in r.out and "mainbus down -e asample" in r.out,
              f"absent refuses while an instance exists: {r.writes}")
        ec2.modify_instance_attribute(InstanceId=ids["mainbus-node-1"], DisableApiTermination={"Value": False})
        ec2.terminate_instances(InstanceIds=list(ids.values()))
        ec2.assign_private_ip_addresses(NetworkInterfaceId=out["MainbusNode1NetworkInterfaceId"],
                                        PrivateIpAddresses=["10.0.1.10"], AllowReassignment=True)
        ec2.associate_address(AllocationId=out["VpnAllocationId"], NetworkInterfaceId=out[
            "MainbusNode1NetworkInterfaceId"], PrivateIpAddress="10.0.1.10", AllowReassociation=True)
        r = lab.play("05-aws-reserve.yml", ["cluster_write"], absent)
        check(r.rc == 0 and r.writes == ["DisassociateAddress", "UpdateTerminationProtection", "DeleteStack"],
              f"absent: the VPN address disassociated, protection lifted, the stack deleted: {r.writes}"
              f" {r if r.rc else ''}")
        tagged = [{"Name": "tag:mainbus/env", "Values": [ENV]}]
        left = (ec2.describe_addresses(Filters=tagged)["Addresses"]
                + ec2.describe_network_interfaces(Filters=tagged)["NetworkInterfaces"]
                + ec2.describe_vpcs(Filters=tagged)["Vpcs"] + ec2.describe_subnets(Filters=tagged)["Subnets"]
                + [g for g in ec2.describe_security_groups()["SecurityGroups"] if g["GroupName"].startswith("mainbus-")]
                + lab.boto("elbv2").describe_load_balancers()["LoadBalancers"])
        check(left == [] and not lab.provider_file.exists(), f"nothing tagged is left, nor provider.yml: {left}")
        r = lab.play("05-aws-reserve.yml", ["cluster_write"], absent)
        check(r.rc == 0 and r.writes == [], f"a second absent reads only: {r.writes}")
        check(lab.refused() == [], f"every call is one its kind's policy allows: {lab.refused()}")

        cf.create_stack(StackName=f"mainbus-{ENV}", TemplateBody=json.dumps(
            {"Resources": {"Vpc": {"Type": "AWS::EC2::VPC", "Properties": {"CidrBlock": "10.9.0.0/16"}}}}),
            Tags=[{"Key": "mainbus/env", "Value": "other"}])
        for kinds, extra, what in ((["cluster_write"], {}, "apply"), (["cluster_read"], plan, "plan"),
                                   (["cluster_write"], absent, "absent")):
            r = lab.play("05-aws-reserve.yml", kinds, extra)
            check(r.rc != 0 and r.writes == [] and "without the tag mainbus/env=asample" in r.out,
                  f"{what} refuses a stack of the name without the environment's tag, untouched")
        check(cf.describe_stacks(StackName=f"mainbus-{ENV}")["Stacks"][0]["StackStatus"] == "CREATE_COMPLETE",
              "the foreign stack is left as it was")
    finally:
        lab.close()


if __name__ == "__main__":
    template_checks()
    judgements()
    runs()
    finish("aws_reserve")
