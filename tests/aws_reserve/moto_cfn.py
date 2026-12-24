"""The tests' local AWS (tests/aws_stub/serve.py) with moto's
CloudFormation taught the stack mainbus reserve deploys (ADR-0046, "Stable
objects"), for the suites that run mainbus reserve: tests/aws_reserve,
tests/aws_ops, tests/aws_teardown, and the end to end aws_up.

    STUB_ACCOUNT=123456789012 STUB_ENV=<env> \
      uv run --group aws-test python tests/aws_reserve/moto_cfn.py <state.json>

The same process, state.json and control API as serve.py; only moto is
patched first, in this process, test-side (never the runtime code). moto
5.2.7's CloudFormation lacks what the stack uses, or creates it unlike
AWS, so its resources would not be what the template says:

  AWS::EC2::EIPAssociation, AWS::EC2::PlacementGroup and
  AWS::EC2::SecurityGroupEgress: no support at all (skipped by moto);
  AWS::ElasticLoadBalancingV2::LoadBalancer: always an application load
  balancer, without SubnetMappings, security groups from the template or
  tags; ::TargetGroup: no name, targets, attributes or tags;
  AWS::EC2::EIP and ::NetworkInterface: no tags, no GroupSet;
  AWS::EC2::Subnet: no AvailabilityZoneId; ::SecurityGroup: no GroupName,
  inline egress ignored (the default allow-all kept), descriptions lost;
  no UpdateTerminationProtection, DeleteStack ignores termination
  protection; no drift detection.

Each patch below does what CloudFormation documents for the properties the
template uses, nothing more. DetectStackDrift answers IN_SYNC with no
resource drift: a suite sets drift with the control API (POST /override
of DescribeStackDriftDetectionStatus and DescribeStackResourceDrifts). A
change set's Replacement is never set (moto has none): a suite that needs
one overrides DescribeChangeSet. Placement groups are not an EC2 object
of moto's: the stack's has a name and nothing else.

The template itself is checked offline by cfn-lint, its behaviour only on an
AWS account (https://docs.hardstaq.com/mainbus/aws.html#new-account-checklist).
"""

import sys
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "aws_stub"))

from moto.cloudformation import parsing  # noqa: E402
from moto.cloudformation import models as cfn_models  # noqa: E402
from moto.cloudformation.exceptions import ValidationError  # noqa: E402
from moto.cloudformation.responses import CloudFormationResponse  # noqa: E402
from moto.core.common_models import CloudFormationModel  # noqa: E402
from moto.core.responses import ActionResult, EmptyResult  # noqa: E402
from moto.ec2.models import ec2_backends  # noqa: E402
from moto.ec2.models.elastic_ip_addresses import ElasticAddress  # noqa: E402
from moto.ec2.models.elastic_network_interfaces import NetworkInterface  # noqa: E402
from moto.ec2.models.security_groups import SecurityGroup  # noqa: E402
from moto.ec2.models.internet_gateways import InternetGateway  # noqa: E402
from moto.ec2.models.route_tables import Route, RouteTable  # noqa: E402
from moto.ec2.models.subnets import Subnet, SubnetRouteTableAssociation  # noqa: E402
from moto.ec2.models.vpn_gateway import VPCGatewayAttachment  # noqa: E402
from moto.elbv2.models import FakeListener, FakeLoadBalancer, FakeTargetGroup, elbv2_backends  # noqa: E402


def _tags(props):
    return {t["Key"]: t["Value"] for t in props.get("Tags") or []}


def _ec2(account_id, region):
    return ec2_backends[account_id][region]


def _tag_ec2(resource, props):
    for k, v in _tags(props).items():
        resource.add_tag(k, v)


# >>> EC2 >>>
def _eip_create(cls, resource_name, cfn, account_id, region, **kwargs):
    props = cfn.get("Properties") or {}
    eip = _ec2(account_id, region).allocate_address(domain=props.get("Domain") or "vpc")
    _tag_ec2(eip, props)
    return eip


def _eni_create(cls, resource_name, cfn, account_id, region, **kwargs):
    props = cfn["Properties"]
    ec2 = _ec2(account_id, region)
    subnet = ec2.get_subnet(props["SubnetId"]) if props.get("SubnetId") else None
    eni = ec2.create_network_interface(subnet, props.get("PrivateIpAddress"),
                                       group_ids=props.get("GroupSet") or props.get("SecurityGroups") or [],
                                       description=props.get("Description"), tags=_tags(props))
    return eni


def _subnet_create(cls, resource_name, cfn, account_id, region, **kwargs):
    props = cfn["Properties"]
    ec2 = _ec2(account_id, region)
    zone = props.get("AvailabilityZone")
    if not zone and props.get("AvailabilityZoneId"):
        zones = [z for z in ec2.describe_availability_zones() if z.zone_id == props["AvailabilityZoneId"]]
        zone = zones[0].name if zones else None
    subnet = ec2.create_subnet(vpc_id=props["VpcId"], cidr_block=props["CidrBlock"], availability_zone=zone)
    _tag_ec2(subnet, props)
    return subnet


def _rule_args(rule):
    source = {}
    if rule.get("SourceSecurityGroupId") or rule.get("DestinationSecurityGroupId"):
        source["GroupId"] = rule.get("SourceSecurityGroupId") or rule.get("DestinationSecurityGroupId")
    ranges = [{"CidrIp": rule["CidrIp"], "Description": rule.get("Description", "")}] if rule.get("CidrIp") else []
    return dict(ip_protocol=str(rule["IpProtocol"]), from_port=rule.get("FromPort", -1),
                to_port=rule.get("ToPort", -1), ip_ranges=ranges, source_groups=[source] if source else [])


def _sg_create(cls, resource_name, cfn, account_id, region, **kwargs):
    props = cfn["Properties"]
    ec2 = _ec2(account_id, region)
    vpc_id = props.get("VpcId")
    group = ec2.create_security_group(name=props.get("GroupName") or resource_name,
                                      description=props.get("GroupDescription"), vpc_id=vpc_id, tags=_tags(props))
    for rule in props.get("SecurityGroupIngress") or []:
        ec2.authorize_security_group_ingress(group_name_or_id=group.id, vpc_id=vpc_id, **_rule_args(rule))
    if props.get("SecurityGroupEgress") is not None:
        # Inline egress replaces the default allow-all, as on AWS.
        for rule in list(group.egress_rules):
            ec2.revoke_security_group_egress(group.id, rule.ip_protocol, rule.from_port, rule.to_port,
                                             [rule.ip_range] if rule.ip_range else [], vpc_id=vpc_id)
        for rule in props["SecurityGroupEgress"]:
            ec2.authorize_security_group_egress(group.id, vpc_id=vpc_id, **_rule_args(rule))
    return group


ElasticAddress.create_from_cloudformation_json = classmethod(_eip_create)
NetworkInterface.create_from_cloudformation_json = classmethod(_eni_create)
Subnet.create_from_cloudformation_json = classmethod(_subnet_create)
SecurityGroup.create_from_cloudformation_json = classmethod(_sg_create)


class EipAssociation(CloudFormationModel):
    """AWS::EC2::EIPAssociation of an allocation to a network interface."""

    # moto's model metaclass reads the service from the module's name.
    __module__ = "moto.ec2.models"

    def __init__(self, account_id, region, allocation_id, eni_id):
        self.account_id, self.region = account_id, region
        self.allocation_id, self.eni_id = allocation_id, eni_id
        self.id = "eipassoc-" + uuid.uuid4().hex[:17]

    @staticmethod
    def cloudformation_type():
        return "AWS::EC2::EIPAssociation"

    @staticmethod
    def cloudformation_name_type():
        return ""

    @property
    def physical_resource_id(self):
        return self.id

    @classmethod
    def create_from_cloudformation_json(cls, resource_name, cfn, account_id, region, **kwargs):
        props = cfn["Properties"]
        ec2 = _ec2(account_id, region)
        eni = ec2.get_network_interface(props["NetworkInterfaceId"])
        ec2.associate_address(eni=eni, allocation_id=props["AllocationId"], reassociate=True)
        return cls(account_id, region, props["AllocationId"], props["NetworkInterfaceId"])

    def delete(self, account_id, region):
        ec2 = _ec2(account_id, region)
        eips = [e for e in ec2.addresses if e.allocation_id == self.allocation_id]
        if eips and eips[0].association_id:
            ec2.disassociate_address(association_id=eips[0].association_id)


class PlacementGroup(CloudFormationModel):
    """AWS::EC2::PlacementGroup: a name CloudFormation generates."""

    # moto's model metaclass reads the service from the module's name.
    __module__ = "moto.ec2.models"

    def __init__(self, name):
        self.name = name

    @staticmethod
    def cloudformation_type():
        return "AWS::EC2::PlacementGroup"

    @staticmethod
    def cloudformation_name_type():
        return ""

    @property
    def physical_resource_id(self):
        return self.name

    @classmethod
    def create_from_cloudformation_json(cls, resource_name, cfn, account_id, region, **kwargs):
        return cls(resource_name)

    def delete(self, account_id, region):
        return None


class SecurityGroupEgress(CloudFormationModel):
    """AWS::EC2::SecurityGroupEgress to another group."""

    # moto's model metaclass reads the service from the module's name.
    __module__ = "moto.ec2.models"

    def __init__(self, group_id, rule, vpc_id):
        self.group_id, self.rule, self.vpc_id = group_id, rule, vpc_id
        self.id = "sgr-" + uuid.uuid4().hex[:17]

    @staticmethod
    def cloudformation_type():
        return "AWS::EC2::SecurityGroupEgress"

    @staticmethod
    def cloudformation_name_type():
        return ""

    @property
    def physical_resource_id(self):
        return self.id

    @classmethod
    def create_from_cloudformation_json(cls, resource_name, cfn, account_id, region, **kwargs):
        props = cfn["Properties"]
        ec2 = _ec2(account_id, region)
        group = ec2.get_security_group_by_name_or_id(props["GroupId"])
        ec2.authorize_security_group_egress(props["GroupId"], vpc_id=group.vpc_id, **_rule_args(props))
        return cls(props["GroupId"], props, group.vpc_id)

    def delete(self, account_id, region):
        ec2 = _ec2(account_id, region)
        if ec2.get_security_group_by_name_or_id(self.group_id) is None:
            return  # moto deletes a group with its rules, in any order
        args = _rule_args(self.rule)
        ec2.revoke_security_group_egress(self.group_id, args["ip_protocol"], args["from_port"], args["to_port"],
                                         args["ip_ranges"], source_groups=args["source_groups"], vpc_id=self.vpc_id)
# <<< EC2 <<<


# >>> ELBv2 >>>
def _lb_create(cls, resource_name, cfn, account_id, region, **kwargs):
    props = cfn["Properties"]
    elb = elbv2_backends[account_id][region]
    mappings = props.get("SubnetMappings") or []
    lb = elb.create_load_balancer(
        props.get("Name") or resource_name, props.get("SecurityGroups") or [],
        props.get("Subnets") or [m["SubnetId"] for m in mappings], subnet_mappings=mappings or None,
        scheme=props.get("Scheme", "internet-facing"), loadbalancer_type=props.get("Type", "application"),
        ip_address_type=props.get("IpAddressType", "ipv4"), tags=props.get("Tags") or None)
    return lb


def _tg_attributes(elb, arn, props):
    attrs = {a["Key"]: a["Value"] for a in props.get("TargetGroupAttributes") or []}
    if attrs:
        elb.modify_target_group_attributes(arn, attrs)


def _tg_create(cls, resource_name, cfn, account_id, region, **kwargs):
    props = cfn["Properties"]
    elb = elbv2_backends[account_id][region]
    tg = elb.create_target_group(
        name=props.get("Name") or resource_name, vpc_id=props.get("VpcId"), protocol=props.get("Protocol"),
        port=props.get("Port"), healthcheck_enabled=props.get("HealthCheckEnabled"),
        healthcheck_protocol=props.get("HealthCheckProtocol"), healthcheck_port=props.get("HealthCheckPort"),
        healthcheck_path=props.get("HealthCheckPath"),
        healthcheck_interval_seconds=props.get("HealthCheckIntervalSeconds"),
        healthcheck_timeout_seconds=props.get("HealthCheckTimeoutSeconds"),
        healthy_threshold_count=props.get("HealthyThresholdCount"),
        unhealthy_threshold_count=props.get("UnhealthyThresholdCount"), matcher=props.get("Matcher"),
        target_type=props.get("TargetType"), ip_address_type=props.get("IpAddressType"),
        tags=props.get("Tags") or None)
    _tg_attributes(elb, tg.arn, props)
    if props.get("Targets"):
        elb.register_targets(tg.arn, props["Targets"])
    return tg


def _tg_update(cls, original_resource, new_resource_name, cfn, account_id, region):
    # Name, port, protocol, type and VPC are fixed by the template; what an
    # update changes here: attributes and targets, in place.
    props = cfn["Properties"]
    elb = elbv2_backends[account_id][region]
    _tg_attributes(elb, original_resource.arn, props)
    wanted = {(t["Id"], int(t.get("Port", 0))) for t in props.get("Targets") or []}
    have = {(t["id"], int(t.get("port", 0))) for t in original_resource.targets.values()}
    gone = [{"Id": i, "Port": p} for i, p in have - wanted]
    if gone:
        elb.deregister_targets(original_resource.arn, gone)
    new = [{"Id": i, "Port": p} for i, p in wanted - have]
    if new:
        elb.register_targets(original_resource.arn, new)
    return original_resource


FakeLoadBalancer.create_from_cloudformation_json = classmethod(_lb_create)
FakeTargetGroup.create_from_cloudformation_json = classmethod(_tg_create)
FakeTargetGroup.update_from_cloudformation_json = classmethod(_tg_update)
# <<< ELBv2 <<<


# >>> Deletes moto's CloudFormation lacks (DeleteStack and updates that
# remove): each tolerates what moto already deleted, in any order. >>>
def _quiet(call, *args, **kwargs):
    try:
        call(*args, **kwargs)
    except Exception as e:  # noqa: BLE001
        if "NotFound" not in type(e).__name__ and "does not exist" not in str(e):
            raise


def _eip_delete(self, account_id, region):
    _quiet(_ec2(account_id, region).release_address, allocation_id=self.allocation_id)


def _eni_cfn_delete(cls, resource_name, cfn, account_id, region):
    ec2 = _ec2(account_id, region)
    eni = ec2.enis.get(resource_name)
    if eni is not None:
        eni.delete()


def _attachment_delete(self, account_id, region):
    _quiet(_ec2(account_id, region).detach_internet_gateway, self.gateway_id, self.vpc_id)


def _igw_delete(self, account_id, region):
    _quiet(_ec2(account_id, region).delete_internet_gateway, self.id)


def _route_table_delete(self, account_id, region):
    _quiet(_ec2(account_id, region).delete_route_table, self.id)


def _route_delete(self, account_id, region):
    _quiet(_ec2(account_id, region).delete_route, self.route_table.id, self.destination_cidr_block)


def _association_delete(self, account_id, region):
    ec2 = _ec2(account_id, region)
    table = ec2.route_tables.get(self.route_table_id)
    for association, subnet in list((table.associations if table else {}).items()):
        if subnet == self.subnet_id:
            _quiet(ec2.disassociate_route_table, association)


def _tg_delete(self, account_id, region):
    _quiet(elbv2_backends[account_id][region].delete_target_group, self.arn)


def _listener_delete(self, account_id, region):
    _quiet(elbv2_backends[account_id][region].delete_listener, self.arn)


ElasticAddress.delete = _eip_delete
NetworkInterface.delete_from_cloudformation_json = classmethod(_eni_cfn_delete)
VPCGatewayAttachment.delete = _attachment_delete
InternetGateway.delete = _igw_delete
RouteTable.delete = _route_table_delete
Route.delete = _route_delete
SubnetRouteTableAssociation.delete = _association_delete
FakeTargetGroup.delete = _tg_delete
FakeListener.delete = _listener_delete
# <<< Deletes <<<


# >>> CloudFormation's own actions >>>
def _update_termination_protection(self):
    stack = self.cloudformation_backend.get_stack(self._get_param("StackName"))
    stack.enable_termination_protection = str(self._get_param("EnableTerminationProtection")).lower() == "true"
    return ActionResult({"StackId": stack.stack_id})


def _delete_stack(self):
    name = self._get_param("StackName")
    for stack in self.cloudformation_backend.stacks.values():
        if name in (stack.name, stack.stack_id) and stack.enable_termination_protection:
            raise ValidationError(message=f"Stack [{stack.name}] cannot be deleted while TerminationProtection is"
                                          " enabled")
    self.cloudformation_backend.delete_stack(name)
    return EmptyResult()


DRIFT_IDS = {}


def _detect_stack_drift(self):
    stack = self.cloudformation_backend.get_stack(self._get_param("StackName"))
    detection = str(uuid.uuid4())
    DRIFT_IDS[detection] = stack.stack_id
    return ActionResult({"StackDriftDetectionId": detection})


def _describe_stack_drift_detection_status(self):
    detection = self._get_param("StackDriftDetectionId")
    if detection not in DRIFT_IDS:
        raise ValidationError(message=f"Drift detection {detection} does not exist")
    return ActionResult({"StackId": DRIFT_IDS[detection], "StackDriftDetectionId": detection,
                         "StackDriftStatus": "IN_SYNC", "DetectionStatus": "DETECTION_COMPLETE",
                         "DriftedStackResourceCount": 0, "Timestamp": cfn_models.utcnow()})


def _describe_stack_resource_drifts(self):
    stack = self.cloudformation_backend.get_stack(self._get_param("StackName"))
    return ActionResult({"StackResourceDrifts": [], "StackId": stack.stack_id})


CloudFormationResponse.update_termination_protection = _update_termination_protection
CloudFormationResponse.delete_stack = _delete_stack
CloudFormationResponse.detect_stack_drift = _detect_stack_drift
CloudFormationResponse.describe_stack_drift_detection_status = _describe_stack_drift_detection_status
CloudFormationResponse.describe_stack_resource_drifts = _describe_stack_resource_drifts
# <<< CloudFormation <<<

# >>> EC2 beyond CloudFormation: what the provider plays rely on and moto
# 5.2.7 does unlike EC2 >>>
#
# RegisterImage: moto ignores the block device mapping, the architecture,
# the boot mode and TagSpecification, and makes a snapshot of its own; here
# the AMI takes the snapshot given and its tags, as EC2 documents.
# AssignPrivateIpAddresses with AllowReassignment: EC2 moves the address
# from the interface that had it; moto leaves it on both. AssociateAddress
# with PrivateIpAddress: EC2 associates the Elastic IP to that (secondary)
# address and leaves the primary's own Elastic IP alone; moto has one public
# address per interface and overwrites it. DisassociateAddress the same.
from moto.ec2.responses.amis import AmisResponse  # noqa: E402
from moto.ec2.responses.elastic_ip_addresses import ElasticIPAddresses  # noqa: E402
from moto.ec2.responses.elastic_network_interfaces import ElasticNetworkInterfaces  # noqa: E402
from moto.ec2.models.elastic_ip_addresses import ElasticAddressBackend  # noqa: E402

_register_image = AmisResponse.register_image


def _register_image_as_ec2(self):
    result = _register_image(self)
    ami = self.ec2_backend.amis[result.result["ImageId"]]
    mappings = self._get_param("BlockDeviceMappings", []) or []
    root = self._get_param("RootDeviceName")
    for m in mappings:
        snap_id = (m.get("Ebs") or {}).get("SnapshotId")
        if snap_id and m.get("DeviceName") == root:
            auto = ami.ebs_snapshot
            ami.ebs_snapshot = self.ec2_backend.get_snapshot(snap_id)
            self.ec2_backend.snapshots.pop(auto.id, None)
    ami.root_device_name = root or ami.root_device_name
    ami.architecture = self._get_param("Architecture") or ami.architecture
    ami.boot_mode = self._get_param("BootMode") or ami.boot_mode
    for spec in self._get_param("TagSpecifications", []) or []:
        if spec.get("ResourceType") == "image":
            ami.add_tags({t["Key"]: t["Value"] for t in spec.get("Tags") or []})
    return result


AmisResponse.register_image = _register_image_as_ec2

_assign = ElasticNetworkInterfaces.assign_private_ip_addresses


def _assign_moving(self):
    if str(self._get_param("AllowReassignment", False)).lower() == "true":
        target = self._get_param("NetworkInterfaceId")
        for ip in self._get_param("PrivateIpAddresses", []) or []:
            for eni in self.ec2_backend.enis.values():
                if eni.id != target:
                    eni.private_ip_addresses = [a for a in eni.private_ip_addresses
                                                if a.get("Primary") or a.get("PrivateIpAddress") != ip]
    return _assign(self)


ElasticNetworkInterfaces.assign_private_ip_addresses = _assign_moving

_associate = ElasticIPAddresses.associate_address


def _associate_to_address(self):
    private = self._get_param("PrivateIpAddress")
    eni_id = self._get_param("NetworkInterfaceId")
    eni = self.ec2_backend.get_network_interface(eni_id) if eni_id else None
    before = eni.public_ip if eni else None
    allocation = self._get_param("AllocationId")
    eip = self.ec2_backend.address_by_allocation([allocation])[0] if allocation else None
    old = eip.eni if eip else None
    if old is not None and old.public_ip == eip.public_ip:
        old.public_ip = None
    result = _associate(self)
    if eip is not None:
        eip.assoc_private_ip = private or None
        if eni is not None and private and private != eni.private_ip_address:
            eni.public_ip = before
    return result


ElasticIPAddresses.associate_address = _associate_to_address


def _disassociate(self, address=None, association_id=None):
    eips = self.address_by_ip([address]) if address else self.address_by_association([association_id])
    eip = eips[0]
    if eip.eni is not None and eip.eni.public_ip == eip.public_ip:
        eip.eni.public_ip = None
    eip.eni = None
    eip.instance = None
    eip.association_id = None
    eip.assoc_private_ip = None


ElasticAddressBackend.disassociate_address = _disassociate
ElasticAddress.private_ip_address = property(
    lambda self: getattr(self, "assoc_private_ip", None) or (self.eni.private_ip_address if self.eni else None))
# <<< EC2 beyond CloudFormation <<<

# The model map is cached on first use: built again with the new models.
parsing.get_model_list.cache_clear()
parsing.get_model_map.cache_clear()
parsing.get_name_type_map.cache_clear()


if __name__ == "__main__":
    import serve  # noqa: E402  (tests/aws_stub/serve.py)

    serve.main()
