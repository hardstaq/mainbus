"""The harness's fixed fake keys (tests/aws_stub/README.md): one IAM user
access key per MainBus kind, and the temporary credentials the IMDS stub
hands the node role. Constants, never a real key: AWS's own documentation
style (EXAMPLE in each), valid only against the harness on 127.0.0.1,
which verifies every signature with them.

KEYS[kind] = (access key id, secret access key). env(kind) gives the two
variables bin/mainbus sets for that kind (MAINBUS_AWS_<KIND>_...).
"""

import re

ACCOUNT = "123456789012"

# The four operator kinds (aws.sops.yaml), the two typed Secrets the
# cluster holds (backup-store, logs-store), each an IAM user of its own.
KEYS = {
    "cluster_read": ("AKIAMBCLUSTREADEXA1", "mainbus/test/cluster/read/EXAMPLEKEY+0000000"),
    "cluster_write": ("AKIAMBCLUSTWRITEEXA", "mainbus/test/cluster/write/EXAMPLEKEY+000000"),
    "cluster_failover": ("AKIAMBCLUSTFAILOVER", "mainbus/test/cluster/failover/EXAMPLEKEY+000"),
    "backup_write": ("AKIAMBBACKUPWRITEEX", "mainbus/test/backup/write/EXAMPLEKEY+0000000"),
    "backup_store": ("AKIAMBBACKUPSTOREEX", "mainbus/test/backup/store/EXAMPLEKEY+0000000"),
    "logs_store": ("AKIAMBLOGSSTOREEXAM", "mainbus/test/logs/store/EXAMPLEKEY+000000000"),
}
# Pad each id to AKIA + 16 (the shape the module and the CLI accept).
KEYS = {k: ((i + "0" * 20)[:20], (s + "0" * 40)[:40]) for k, (i, s) in KEYS.items()}

# The node role's temporary credentials (IMDSv2,
# iam/security-credentials/<role>): kind "node" in the harness's log.
NODE_ROLE_KEY = ("ASIAMBNODEROLEEXAMPL", "mainbus/test/node/role/EXAMPLEKEY+00000000"[:40])  # gitleaks:allow
NODE_ROLE_TOKEN = "IQoJb3JpZ2luX2VjEXAMPLEmainbusTestSessionToken"

OPERATOR_KINDS = ("cluster_read", "cluster_write", "cluster_failover", "backup_write")

for _kind, (_id, _secret) in KEYS.items():
    assert re.fullmatch(r"AKIA[A-Z0-9]{16}", _id), _kind
    assert re.fullmatch(r"[A-Za-z0-9/+]{40}", _secret), _kind
assert re.fullmatch(r"ASIA[A-Z0-9]{16}", NODE_ROLE_KEY[0])
assert re.fullmatch(r"[A-Za-z0-9/+]{40}", NODE_ROLE_KEY[1])


def env(kind):
    """The two variables of kind, as bin/mainbus exports them."""
    key_id, secret = KEYS[kind]
    prefix = f"MAINBUS_AWS_{kind.upper()}_"
    return {prefix + "ACCESS_KEY_ID": key_id, prefix + "SECRET_ACCESS_KEY": secret}


def every_env(kinds=OPERATOR_KINDS):
    out = {}
    for kind in kinds:
        out.update(env(kind))
    return out


def kind_of(key_id):
    """The kind a key id belongs to, 'node' for the role's, else None."""
    if key_id == NODE_ROLE_KEY[0]:
        return "node"
    return next((k for k, (i, _) in KEYS.items() if i == key_id), None)


def secret_of(kind):
    return NODE_ROLE_KEY[1] if kind == "node" else KEYS[kind][1]


def user_name(env_name, kind):
    """The IAM user (or role) a kind's key belongs to (ADR-0046, names)."""
    if kind == "node":
        return f"mainbus-{env_name}-node"
    return f"mainbus-{env_name}-{kind.replace('_', '-')}"
