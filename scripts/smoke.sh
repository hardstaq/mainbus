#!/usr/bin/env bash
# Read-only smoke test of a running environment: does anything explode
# after a mainbus up? It changes nothing: kubectl get/auth, and on each node
# nft, journalctl and curl. Prints ok, WARN or FAIL per check and exits 1
# when any check failed.
#
#   scripts/smoke.sh [env]          (mainbus smoke -e <env>)
#
# A read verb: without env, MAINBUS_ENV (eval "$(bin/mainbus use <env>)").
#
# The deep health review is a separate one; this is the quick list of what
# the latest changes must have left working (firewall, NodePorts, the CA's
# root and intermediate, the customer layer, the MainBus UI and its image,
# the VPN leavers job, no local user in wg-portal but its admin, the
# monitoring stack's trimmed RBAC).
set -uo pipefail

ROOT=$(cd "$(dirname "$0")/.." && pwd)
# The environment through the resolver (bin/mainbus locate,
# scripts/mainbus_locate.py): its files may be in an environment repository
# outside this checkout.
located=$("$ROOT/bin/mainbus" locate ${1:+"$1"} --sh --live) || exit 2
eval "$located"
ENV_NAME=$locate_name
SECRETS=$locate_secrets_dir
export KUBECONFIG=$SECRETS/kubeconfig
# The pinned kubectl of the environment's release first (the resolver's bin_dir).
if [[ -n $locate_bin_dir ]]; then export PATH=$locate_bin_dir:$PATH; fi

fails=0 warns=0
ok()   { printf 'ok   %s\n' "$*"; }
warn() { printf 'WARN %s\n' "$*"; warns=$((warns + 1)); }
fail() { printf 'FAIL %s\n' "$*"; fails=$((fails + 1)); }
check() { local msg=$1; shift; if "$@" >/dev/null 2>&1; then ok "$msg"; else fail "$msg"; fi; }
k() { kubectl --request-timeout=15s "$@"; }
node_ssh() {
  ssh -F /dev/null -i "$SECRETS/id_ed25519" -o IdentitiesOnly=yes -o BatchMode=yes \
    -o ConnectTimeout=5 -o UserKnownHostsFile="$SECRETS/known_hosts" "root@$1" "$2"
}

# A run changing this environment holds bin/mainbus's lock: its results would
# be half-way. Not `pgrep ansible-playbook`: mainbus test's stub playbooks, in
# any checkout or worktree, matched it and touch no environment.
# A drill (mainbus drill) and test-full run this themselves under their own
# lock: bin/mainbus exports MAINBUS_LOCK_PID, and the lock file names that
# pid. The lock is host-wide, in /tmp (the run frame, cli/src/run/lock.rs), and
# opened read-only: `flock <file>` would open it with O_CREAT, which
# fs.protected_regular refuses for another user's file there.
LOCK="${MAINBUS_LOCK_DIR:-/tmp}/mainbus-$ENV_NAME.lock"
if [[ -n ${MAINBUS_LOCK_PID:-} && -e $LOCK ]] && grep -q "^pid $MAINBUS_LOCK_PID, " "$LOCK"; then
  :
elif [[ -e $LOCK ]] && ! flock --nonblock 8 8<"$LOCK"; then
  echo "A mainbus run is changing $ENV_NAME ($(cat "$LOCK" 2>/dev/null)); run this after it." >&2
  exit 2
fi
echo "smoke: environment $ENV_NAME"
k get --raw /readyz >/dev/null 2>&1 || { echo "FAIL the API does not answer ($KUBECONFIG)"; exit 1; }
# The platform's web hosts, from the same ConfigMap Flux substitutes from
# (mainbus_hostnames as <key>_host); not the upstream mail host. Not
# forgejo_ssh_host either, which a ConfigMap written by an older
# version still holds until mainbus up refreshes it.
mapfile -t WEB_HOSTS < <(k -n flux-system get cm mainbus-environment -o json | jq -r '.data | to_entries[]
  | select(.key | endswith("_host")) | select(.key != "forgejo_ssh_host" and .key != "mail_upstream_host") | .value')
FORGEJO_HOST=$(k -n flux-system get cm mainbus-environment -o jsonpath='{.data.forgejo_host}')

echo "== Nodes"
k get nodes --no-headers | while read -r n s _; do
  [[ $s == Ready ]] && ok "node $n Ready" || fail "node $n is $s"
done
# The address SSH reaches each node at: its ExternalIP where RKE2 has one
# (node-external-ip, the public address on Hetzner Cloud, whose private
# InternalIP the workstation cannot reach), else its InternalIP (libvirt).
mapfile -t NODE_IPS < <(k get nodes -o jsonpath='{range .items[*]}{.status.addresses[?(@.type=="ExternalIP")].address}{" "}{.status.addresses[?(@.type=="InternalIP")].address}{"\n"}{end}' | awk 'NF {print $1}')

echo "== Flux"
bad=$(k get kustomizations.kustomize.toolkit.fluxcd.io,helmreleases.helm.toolkit.fluxcd.io -A -o json | jq -r '
  .items[] | select(.spec.suspend != true)
  | select(([.status.conditions[]? | select(.type=="Ready" and .status=="True")] | length) == 0)
  | "\(.kind)/\(.metadata.namespace)/\(.metadata.name): \([.status.conditions[]? | select(.type=="Ready") | .message][0] // "no status" | .[0:160])"')
[[ -z $bad ]] && ok "every Kustomization and HelmRelease is Ready" || while read -r l; do fail "$l"; done <<<"$bad"
susp=$(k get kustomizations.kustomize.toolkit.fluxcd.io -A -o json | jq -r '.items[] | select(.spec.suspend == true) | .metadata.name')
[[ -z $susp ]] && ok "no Kustomization is suspended" || warn "suspended: $(echo $susp)"
# What each Git source applies (ADR-0040): flux-system, the FluxInstance's
# sync, is the environment repository at flux_sync.ref; mainbus is the code
# at code.ref, a branch or a tag.
flux_branch=${locate_flux_ref#refs/heads/}
rev=$(k -n flux-system get gitrepository flux-system -o jsonpath='{.status.artifact.revision}')
head=$(git -C "$locate_data_root" rev-parse "origin/$flux_branch" 2>/dev/null)
[[ -n $head && $rev == *"$head"* ]] && ok "Flux applies origin/$flux_branch (${head:0:7})" \
  || warn "Flux is at ${rev##*:} , origin/$flux_branch is ${head:0:7}"
if [[ -n $locate_code_url ]]; then
  case $locate_code_ref in
    refs/tags/*) want=$(git -C "$ROOT" rev-parse "${locate_code_ref}^{commit}" 2>/dev/null) ;;
    *) want=$(git -C "$ROOT" rev-parse "origin/${locate_code_ref#refs/heads/}" 2>/dev/null) ;;
  esac
  code_rev=$(k -n flux-system get gitrepository mainbus -o jsonpath='{.status.artifact.revision}')
  [[ -n $want && $code_rev == *"$want"* ]] && ok "Flux applies the code at $locate_code_ref (${want:0:7})" \
    || warn "Flux applies the code at ${code_rev:-nothing} , $locate_code_ref is ${want:0:7} in this checkout"
fi

echo "== Pods"
# A Job's failed pods are judged by their Job instead (a CronJob's next run
# may already have succeeded); the Jobs' own result is read below.
bad=$(k get pods -A -o json | jq -r '.items[]
  | select(.status.phase != "Succeeded")
  | select(.status.phase != "Failed" or ([.metadata.ownerReferences[]? | select(.kind == "Job")] | length) == 0)
  | select(.status.phase != "Running" or any(.status.containerStatuses[]?; .ready != true and (.state.waiting.reason // "") != ""))
  | "\(.metadata.namespace)/\(.metadata.name) \(.status.phase) \([.status.containerStatuses[]?.state.waiting.reason // empty] | join(","))"')
[[ -z $bad ]] && ok "no pod is pending, failing or waiting" || while read -r l; do fail "pod $l"; done <<<"$bad"
# Running but not Ready for more than five minutes: a container whose
# readiness probe keeps failing is neither waiting nor restarting (calico-node
# with a broken Felix stayed like this for hours).
bad=$(k get pods -A -o json | jq -r '.items[]
  | select(.status.phase == "Running")
  | select(any(.status.conditions[]?; .type == "Ready" and .status != "True"
      and .lastTransitionTime < (now - 300 | todate)))
  | "\(.metadata.namespace)/\(.metadata.name) not ready: \([.status.containerStatuses[]? | select(.ready != true) | .name] | join(","))"')
[[ -z $bad ]] && ok "no running pod has been not ready for more than 5 minutes" || while read -r l; do fail "pod $l"; done <<<"$bad"
bad=$(k get daemonsets,deployments,statefulsets -A -o json | jq -r '.items[]
  | (if .kind == "DaemonSet" then [.status.desiredNumberScheduled // 0, .status.numberReady // 0]
     else [.spec.replicas // 1, .status.readyReplicas // 0] end) as [$want, $ready]
  | select($ready < $want)
  | "\(.kind)/\(.metadata.namespace)/\(.metadata.name) ready \($ready)/\($want)"')
[[ -z $bad ]] && ok "every DaemonSet, Deployment and StatefulSet has all its pods ready" || while read -r l; do fail "$l"; done <<<"$bad"
rst=$(k get pods -A -o json | jq -r '.items[] | . as $p | .status.containerStatuses[]?
  | select(.restartCount > 0 and (.lastState.terminated.finishedAt // "") > (now - 3600 | todate))
  | "\($p.metadata.namespace)/\($p.metadata.name) \(.name) restarts=\(.restartCount) last=\(.lastState.terminated.reason)"')
[[ -z $rst ]] && ok "no container restarted in the last hour" || while read -r l; do warn "restart $l"; done <<<"$rst"
# An OOM kill of the last hour fails, as a restart of the last hour warns;
# an older one only warns. The pod's lastState keeps the reason for as long
# as the pod lives, so without the hour one OOM kill would keep the smoke
# red until the pod is replaced.
oom=$(k get pods -A -o json | jq -r '(now - 3600 | todate) as $hour | .items[] | . as $p | .status.containerStatuses[]?
  | select(.lastState.terminated.reason == "OOMKilled")
  | "\(if (.lastState.terminated.finishedAt // "") > $hour then "recent" else "old" end) \($p.metadata.namespace)/\($p.metadata.name) \(.name) \(.lastState.terminated.finishedAt // "")"')
[[ -z $oom ]] && ok "no OOMKilled container"
while read -r age pod container at; do
  case $age in
    recent) fail "OOMKilled $pod $container" ;;
    old) warn "OOMKilled $pod $container, over an hour ago ($at)" ;;
  esac
done <<<"$oom"

# Per CronJob, only its latest Job counts.
jobs=$(k get jobs -A -o json | jq -r '
  [.items[] | {ns: .metadata.namespace, owner: ([.metadata.ownerReferences[]? | select(.kind == "CronJob") | .name][0] // .metadata.name),
               t: .metadata.creationTimestamp, failed: ((.status.failed // 0) > 0 and (.status.succeeded // 0) == 0
               and any(.status.conditions[]?; .type == "Failed" and .status == "True"))}]
  | group_by(.ns + "/" + .owner) | map(max_by(.t)) | .[] | select(.failed) | "\(.ns)/\(.owner)"')
[[ -z $jobs ]] && ok "no Job, or CronJob's latest run, has failed" || while read -r l; do fail "Job $l failed (latest run)"; done <<<"$jobs"

# Longhorn's own objects, which no pod or alert check sees: an
# InstanceManager whose pod the kubelet refused (OutOfcpu during the live
# engine upgrade) is no pod at all, and its volumes stay
# healthy on the old engine (platform/longhorn/README.md, "Upgrading Longhorn").
echo "== Longhorn"
bad=$(k -n longhorn-system get instancemanagers.longhorn.io -o json | jq -r '.items[]
  | select(.status.currentState != "running")
  | "InstanceManager \(.metadata.name) on \(.spec.nodeID): \(.status.currentState // "no state")"')
[[ -z $bad ]] && ok "every Longhorn instance-manager is running" || while read -r l; do fail "$l"; done <<<"$bad"
default_engine=$(k -n longhorn-system get settings.longhorn.io default-engine-image -o jsonpath='{.value}')
old=$(k -n longhorn-system get volumes.longhorn.io -o json | jq -r --arg want "$default_engine" '
  [.items[] | select(.status.currentImage != $want)] | length')
[[ ${old:-0} == 0 ]] && ok "every Longhorn volume runs the default engine image" \
  || warn "$old Longhorn volume(s) not on the default engine $default_engine (an engine upgrade not finished)"

echo "== Node firewall (ADR-0028)"
for ip in "${NODE_IPS[@]}"; do
  out=$(node_ssh "$ip" 'nft list table inet mainbus >/dev/null 2>&1 && echo table; systemctl is-active mainbus-firewall; journalctl -b -u rke2-server --no-pager | grep -c "mainbus-firewall: table inet mainbus missing"' 2>/dev/null)
  if [[ $out == table$'\n'active$'\n'* ]]; then ok "$ip: table inet mainbus loaded, mainbus-firewall active"; else fail "$ip: firewall ($out)"; fi
  [[ ${out##*$'\n'} == 0 ]] && ok "$ip: RKE2 did not have to load a missing table this boot" \
    || warn "$ip: the RKE2 backstop loaded a missing table this boot (soft-reboot-cleanup ordering)"
done

echo "== Container images disk"
for ip in "${NODE_IPS[@]}"; do
  d=/var/lib/rancher/rke2/agent/containerd
  out=$(node_ssh "$ip" "findmnt -n -o FSTYPE $d; stat -c %C $d; matchpathcon -n $d" 2>/dev/null)
  mapfile -t f <<<"$out"
  [[ ${f[0]:-} == xfs ]] && ok "$ip: $d is its own XFS disk" || warn "$ip: $d is not on the images disk (${f[0]:-not mounted})"
  [[ -n ${f[1]:-} && ${f[1]} == "${f[2]:-}" ]] && ok "$ip: $d labelled ${f[1]}" \
    || fail "$ip: $d labelled ${f[1]:-?}, RKE2's policy says ${f[2]:-?}"
done

echo "== LoadBalancer Services without NodePorts (ADR-0028)"
while read -r svc alloc ports; do
  [[ $alloc == false ]] || fail "$svc allocates NodePorts"
  [[ $ports == "[]" ]] && ok "$svc: no NodePorts" || warn "$svc still holds NodePorts $ports (patch in https://docs.hardstaq.com/mainbus/node-firewall.html)"
done < <(k get svc -A -o json | jq -r '.items[] | select(.spec.type=="LoadBalancer")
  | "\(.metadata.namespace)/\(.metadata.name) \(.spec.allocateLoadBalancerNodePorts) \([.spec.ports[].nodePort // empty] | tojson)"')

echo "== Platform CA (ADR-0030)"
ROOT_CRT=$SECRETS/mainbus-ca.crt
check "the root's files are on the workstation" test -s "$ROOT_CRT" -a -s "$SECRETS/mainbus-ca.key.age"
check "ClusterIssuer mainbus-ca is Ready" bash -c "kubectl get clusterissuer mainbus-ca -o jsonpath='{.status.conditions[?(@.type==\"Ready\")].status}' | grep -qx True"
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
k -n cert-manager get secret mainbus-ca -o jsonpath='{.data.ca\.crt}' | base64 -d >"$tmp/ca.crt"
k -n cert-manager get secret mainbus-ca -o jsonpath='{.data.tls\.crt}' | base64 -d >"$tmp/chain.crt"
check "the cluster's ca.crt is the workstation's root" cmp -s "$tmp/ca.crt" "$ROOT_CRT"
check "the intermediate chains to the root" openssl verify -CAfile "$ROOT_CRT" "$tmp/chain.crt"
end=$(openssl x509 -in "$tmp/chain.crt" -noout -enddate | cut -d= -f2)
days=$(( ($(date -d "$end" +%s) - $(date +%s)) / 86400 ))
(( days > 90 )) && ok "the intermediate is valid $days more days" || fail "the intermediate expires in $days days"
bad=$(k get certificates -A -o json | jq -r '.items[] | select(.spec.issuerRef.name=="mainbus-ca")
  | select(([.status.conditions[]? | select(.type=="Ready" and .status=="True")] | length) == 0) | "\(.metadata.namespace)/\(.metadata.name)"')
[[ -z $bad ]] && ok "every Certificate of mainbus-ca is Ready" || while read -r l; do fail "Certificate $l not Ready"; done <<<"$bad"
stale=0
while read -r ns sec; do
  k -n "$ns" get secret "$sec" -o jsonpath='{.data.tls\.crt}' 2>/dev/null | base64 -d >"$tmp/leaf.crt" || continue
  openssl verify -CAfile "$ROOT_CRT" -untrusted "$tmp/chain.crt" "$tmp/leaf.crt" >/dev/null 2>&1 || { fail "$ns/$sec is not signed by the current intermediate"; stale=1; }
done < <(k get certificates -A -o json | jq -r '.items[] | select(.spec.issuerRef.name=="mainbus-ca") | "\(.metadata.namespace) \(.spec.secretName)"')
(( stale == 0 )) && ok "every issued certificate chains to the current intermediate and root"
ip=${NODE_IPS[0]}
for h in "${WEB_HOSTS[@]}"; do
  code=$(node_ssh "$ip" "curl -s -o /dev/null -w '%{http_code}' --max-time 10 --cacert /etc/rancher/rke2/mainbus-ca.crt https://$h/" 2>/dev/null)
  [[ $code =~ ^[23] || $code == 401 ]] && ok "https://$h answers $code with the root trusted (from $ip)" || fail "https://$h answers '$code' from $ip"
done

echo "== Who can reach the CA's key"
if (cd "$ROOT" && uv run --quiet python scripts/ca-key-readers.py "$ENV_NAME" >"$tmp/readers.txt" 2>&1); then
  ok "mainbus ca-key-readers: only allowed subjects"
else
  fail "mainbus ca-key-readers: $(grep -iE 'not allowed|error' "$tmp/readers.txt" | head -5 | tr '\n' ' ')"
fi
for sa in grafana kube-state-metrics monitoring-operator; do
  [[ $(k auth can-i list secrets -n cert-manager --as=system:serviceaccount:mainbus-monitoring:$sa 2>/dev/null) == no ]] \
    && ok "mainbus-monitoring/$sa cannot list Secrets in cert-manager" || fail "mainbus-monitoring/$sa can list Secrets in cert-manager"
done
n=$(k -n mainbus-monitoring get cm -l grafana_dashboard -o name 2>/dev/null | wc -l)
(( n > 0 )) && ok "Grafana's dashboards are ConfigMaps in mainbus-monitoring ($n)" || warn "no grafana_dashboard ConfigMaps found"
# The chart's operator is <fullnameOverride>-operator (platform/monitoring-metrics,
# fullnameOverride monitoring). Logs that cannot be read fail: no logs is no proof.
if ! logs=$(k -n mainbus-monitoring logs deploy/monitoring-operator --since=1h 2>&1); then
  fail "monitoring-operator's logs cannot be read: $(head -c 200 <<<"$logs")"
elif grep -qi forbidden <<<"$logs"; then
  fail "monitoring-operator logs 'forbidden' in the last hour"
else ok "monitoring-operator logs no 'forbidden' in the last hour"; fi

echo "== Customer layer (ADR-0024)"
n=$(k get validatingadmissionpolicies -o name | grep -c mainbus-customer)
(( n >= 10 )) && ok "$n customer ValidatingAdmissionPolicies" || fail "only $n customer ValidatingAdmissionPolicies"
check "namespace c-example exists with its quota and limits" bash -c "kubectl -n c-example get resourcequota customer-quota && kubectl -n c-example get limitrange customer-limits"
for j in mainbus-authentik/authentik-tenant-settings mainbus-forgejo/forgejo-customer-objects; do
  s=$(k -n "${j%/*}" get job "${j#*/}" -o jsonpath='{.status.succeeded}' 2>/dev/null)
  [[ $s == 1 ]] && ok "Job $j succeeded" || fail "Job $j has not succeeded"
done
out=$(k create --dry-run=server -f - 2>&1 <<EOF
apiVersion: v1
kind: Namespace
metadata: {name: c-auth, labels: {mainbus.hardstaq.com/layer: customer}}
EOF
)
[[ $out == *"platform name"* || $out == *denied* ]] && ok "a customer namespace named after a platform host is refused (server dry run)" || fail "c-auth was not refused: ${out:0:160}"
# The certificate policies judge writes only: objects stored before them (or
# before a stricter version) are not judged again. Each Certificate of a
# customer namespace is re-judged by a server dry run of its own unchanged
# object (an UPDATE, so mainbus-customer-certificates runs; nothing is
# stored). A CertificateRequest for a ClusterIssuer that cert-manager did
# not create (spec.username) is what mainbus-customer-certificate-requests
# now refuses.
bad=0
while read -r ns name; do
  out=$(k -n "$ns" get certificate "$name" -o json | k replace --dry-run=server -f - 2>&1) \
    || { fail "Certificate $ns/$name would be refused today: ${out:0:200}"; bad=1; }
done < <(k get certificates.cert-manager.io -A -o json | jq -r '.items[]
  | select(.metadata.namespace | startswith("c-")) | "\(.metadata.namespace) \(.metadata.name)"')
(( bad == 0 )) && ok "every Certificate in customer namespaces passes today's policy (server dry run)"
creq=$(k get certificaterequests.cert-manager.io -A -o json | jq -r '.items[]
  | select(.metadata.namespace | startswith("c-"))
  | select(((.spec.issuerRef.kind // "") | IN("", "Issuer") | not)
           or ((.spec.issuerRef.group // "") | IN("", "cert-manager.io") | not))
  | select(.spec.username != "system:serviceaccount:cert-manager:cert-manager")
  | "\(.metadata.namespace)/\(.metadata.name) by \(.spec.username)"')
[[ -z $creq ]] && ok "no CertificateRequest in customer namespaces asks a ClusterIssuer but cert-manager's" \
  || while read -r l; do fail "CertificateRequest $l asks a ClusterIssuer; check the certificate it got"; done <<<"$creq"
# The Flux policies (policy/flux.yaml) judge writes only: a customer
# Kustomization, HelmRelease or ResourceSet stored before them without
# serviceAccountName still applies as cluster-admin. Each Flux object of a
# customer namespace is re-judged by a server dry run of itself (an UPDATE;
# nothing is stored).
bad=0
for kind in kustomizations.kustomize.toolkit.fluxcd.io helmreleases.helm.toolkit.fluxcd.io \
    resourcesets.fluxcd.controlplane.io resourcesetinputproviders.fluxcd.controlplane.io \
    alerts.notification.toolkit.fluxcd.io receivers.notification.toolkit.fluxcd.io; do
  if ! objs=$(k get "$kind" -A -o json); then
    fail "could not list $kind in customer namespaces"; bad=1; continue
  fi
  while read -r ns name; do
    [[ -n $ns ]] || continue
    out=$(k -n "$ns" get "$kind" "$name" -o json | k replace --dry-run=server -f - 2>&1) \
      || { fail "${kind%%.*} $ns/$name would be refused today: ${out:0:200}"; bad=1; }
  done < <(jq -r '.items[] | select(.metadata.namespace | startswith("c-"))
    | "\(.metadata.namespace) \(.metadata.name)"' <<<"$objs")
done
(( bad == 0 )) && ok "every Flux object in customer namespaces passes today's policy (server dry run)"
# mainbus-customer-services judges writes only: a customer Service stored
# with externalIPs before it still has kube-proxy DNAT those addresses
# (CVE-2020-8554).
# A failed list is a FAIL, not an empty one.
if ! svcs=$(k get services -A -o json); then
  fail "could not list Services to look for externalIPs"
else
  ext=$(jq -r '.items[] | select(.metadata.namespace | startswith("c-"))
    | select((.spec.externalIPs // []) | length > 0) | "\(.metadata.namespace)/\(.metadata.name) \(.spec.externalIPs | join(","))"' <<<"$svcs")
  [[ -z $ext ]] && ok "no Service in customer namespaces sets externalIPs" \
    || while read -r l; do fail "Service $l sets externalIPs; remove them and ask the customer"; done <<<"$ext"
fi
# The CVE's other half, status.loadBalancer.ingress, is written through
# services/status. mainbus test-customer-policy checks kind's built-in admin;
# here it is the installation's, with the roles its charts aggregate into
# admin. c-example's customer-admins are admin there (read only: SSARs).
for verb in update patch; do
  [[ $(k auth can-i "$verb" services --subresource=status -n c-example \
        --as oidc:probe --as-group oidc:customer-admins 2>/dev/null) == no* ]] \
    && ok "a customer admin cannot $verb services/status in c-example" \
    || fail "a customer admin can $verb services/status in c-example (CVE-2020-8554)"
done

# Team access: every customer namespace carries the two
# RoleBindings of its team-access.yaml, the developers' (customer-developers-edit,
# or -view where the namespace was made "developers: read only") and the
# viewers' (customer-viewers-view). A namespace the operator keeps developers
# out of (decision 10) has only the viewers' binding, which then carries the
# annotation mainbus.hardstaq.com/developers=excluded: said, not failed. A
# namespace without them is one the repository Job's backfill has not reached,
# or one an old UI image made after it: FAIL. A failed list is a FAIL.
TEAM_NS=() DEV_EDIT_NS= VIEW_NS=
if ! cns=$(k get namespaces -l mainbus.hardstaq.com/layer=customer -o json) || ! rbs=$(k get rolebindings -A -o json); then
  fail "could not list the customer namespaces and their RoleBindings"
else
  while IFS=$'\t' read -r ns dev viewers excluded; do
    [[ -n $ns ]] || continue
    if [[ $viewers != yes ]]; then
      fail "namespace $ns has no customer-viewers-view binding (team-access.yaml): the repository Job adds the file where it is missing and never reads one that exists, so put the binding back there"
    elif [[ $dev == none && $excluded == yes ]]; then
      ok "namespace $ns keeps developers out on purpose (its viewers' binding says so)"
    elif [[ $dev == none ]]; then
      fail "namespace $ns has no developers' binding (customer-developers-edit or -view): team-access.yaml is missing"
    else
      ok "namespace $ns has the developers' ($dev) and the viewers' binding"
      [[ $dev == edit && -z $DEV_EDIT_NS ]] && DEV_EDIT_NS=$ns
    fi
    # The viewers are probed where they are bound (one that is not has failed above).
    [[ $viewers == yes && -z $VIEW_NS ]] && VIEW_NS=$ns
    TEAM_NS+=("$ns")
  done < <(jq -r --argjson rbs "$rbs" '
    def of($ns; $group): [$rbs.items[] | select(.metadata.namespace == $ns)
      | select(any(.subjects[]?; .kind == "Group" and .name == $group))];
    .items[].metadata.name as $ns
    | (of($ns; "oidc:customer-viewers") | map(select(.roleRef.kind == "ClusterRole" and .roleRef.name == "view"))) as $v
    | (of($ns; "oidc:customer-developers")
       | map(select(.roleRef.kind == "ClusterRole" and (.roleRef.name == "edit" or .roleRef.name == "view")))) as $d
    | [$ns, (if ($d | length) > 0 then $d[0].roleRef.name else "none" end),
       (if ($v | length) > 0 then "yes" else "no" end),
       (if ($v | any(.metadata.annotations["mainbus.hardstaq.com/developers"]? == "excluded")) then "yes" else "no" end)]
    | @tsv' <<<"$cns")
  (( ${#TEAM_NS[@]} > 0 )) || warn "no customer namespace to check for team access"
  # mainbus-customer-binding-subjects judges writes only: a binding stored before it
  # (or by an operator who deleted the policy) that names every signed-in person,
  # every ServiceAccount or the operator's groups still applies.
  broad=$(jq -r '.items[] | select(.metadata.namespace | startswith("c-"))
    | . as $b | .subjects[]? | select(.kind == "Group" or .kind == "User")
    | select((.name | startswith("system:") and (test("^system:serviceaccounts:c-[a-z0-9-]+$") | not))
             or (.name | startswith("oidc:mainbus-")))
    | "\($b.metadata.namespace)/\($b.metadata.name) names \(.name)"' <<<"$rbs")
  [[ -z $broad ]] && ok "no RoleBinding in a customer namespace names a system: group or user or an oidc:mainbus-* group" \
    || while read -r l; do fail "RoleBinding $l; delete it (the policy refuses it from now on)"; done <<<"$broad"
fi
# What the groups may do, by SubjectAccessReviews as the groups the API server
# sees (the oidc: prefix); nothing is created.
dev_can() { k auth can-i "$@" --as oidc:probe-developer --as-group oidc:customer-developers 2>/dev/null; }
viewer_can() { k auth can-i "$@" --as oidc:probe-viewer --as-group oidc:customer-viewers 2>/dev/null; }
yes_no() { local want=$1 msg=$2 got; shift 2; got=$("$@"); [[ ${got%% *} == "$want" ]] && ok "$msg" || fail "$msg (answer: ${got:-none})"; }
if [[ -n $DEV_EDIT_NS ]]; then
  yes_no yes "a developer creates Deployments in $DEV_EDIT_NS" dev_can create deployments.apps -n "$DEV_EDIT_NS"
  yes_no yes "a developer reads Secrets in $DEV_EDIT_NS" dev_can get secrets -n "$DEV_EDIT_NS"
  yes_no no "a developer creates no RoleBinding in $DEV_EDIT_NS" dev_can create rolebindings.rbac.authorization.k8s.io -n "$DEV_EDIT_NS"
  yes_no no "a developer changes no quota in $DEV_EDIT_NS" dev_can update resourcequotas -n "$DEV_EDIT_NS"
else
  warn "no customer namespace open to developers (edit) to probe"
fi
for pns in mainbus-forgejo kube-system; do
  yes_no no "a developer creates no Deployment in $pns" dev_can create deployments.apps -n "$pns"
  yes_no no "a developer reads no Secret in $pns" dev_can get secrets -n "$pns"
done
yes_no no "a developer creates no namespace" dev_can create namespaces
yes_no no "a developer reads no Secret cluster-wide" dev_can get secrets --all-namespaces
yes_no yes "a developer lists namespaces" dev_can list namespaces
yes_no yes "a viewer lists namespaces" viewer_can list namespaces
if [[ -n $VIEW_NS ]]; then
  vns=$VIEW_NS
  yes_no yes "a viewer reads Pods in $vns" viewer_can get pods -n "$vns"
  yes_no no "a viewer reads no Secret in $vns" viewer_can get secrets -n "$vns"
  yes_no no "a viewer opens no shell (pods/exec) in $vns" viewer_can create pods --subresource=exec -n "$vns"
  yes_no no "a viewer creates no Deployment in $vns" viewer_can create deployments.apps -n "$vns"
else
  warn "no customer namespace with the viewers' binding to probe"
fi
yes_no no "a viewer reads no Pod in mainbus-forgejo" viewer_can get pods -n mainbus-forgejo

echo "== MainBus UI and VPN leavers (ADR-0029)"
check "Deployment mainbus-ui is available" bash -c "kubectl -n mainbus-ui get deploy mainbus-ui -o jsonpath='{.status.availableReplicas}' | grep -qx '[1-9][0-9]*'"
img=$(k -n mainbus-ui get deploy mainbus-ui -o jsonpath='{.spec.template.spec.containers[0].image}' 2>/dev/null)
[[ $img == "$FORGEJO_HOST"/*@sha256:* ]] && ok "the UI runs the installation's own image by digest" || fail "the UI's image is '$img'"
check "CronJob vpn-leavers exists" kubectl -n mainbus-vpn get cronjob vpn-leavers
last=$(k -n mainbus-vpn get jobs -o json | jq -r '[.items[] | select(.metadata.ownerReferences[]?.name=="vpn-leavers")] | sort_by(.metadata.creationTimestamp) | last | if . == null then "none" elif .status.succeeded == 1 then "succeeded" else "failed" end')
case $last in
  succeeded) ok "the last vpn-leavers run succeeded" ;;
  none) warn "vpn-leavers has not run yet (hourly)" ;;
  *) fail "the last vpn-leavers run failed" ;;
esac

# No wg-portal user but the local admin has a local ("db") authentication
# (ADR-0026): users are born from a
# sign-in through authentik (source oauth, no local password), and an
# administrator gives them their peers. A user an administrator made in the
# form or through the API is "db", with a local password the password form
# accepts without authentik; one who later signs in through authentik keeps
# "db" and gets "oauth" added. GET /user/all (wg-portal v2.4.0, API v1, admin
# only) lists each user's AuthSources. The call is the one the role
# vpn_operator_peer makes (files/api.sh, run in the pod by kubectl exec): the
# admin's API token is read from the pod's own environment there, never here,
# never on a command line. The users' answer carries no password or token.
echo "== VPN portal users (ADR-0026)"
admin=$(k -n mainbus-vpn exec deploy/wg-portal -c wg-portal -- printenv WG_PORTAL_CORE_ADMIN_USER 2>/dev/null)
resp=$(k -n mainbus-vpn exec deploy/wg-portal -c wg-portal -- bash -c "$(<"$ROOT/ansible/roles/vpn_operator_peer/files/api.sh")" api GET /user/all 2>/dev/null </dev/null)
status=${resp##*$'\n'}
body=${resp%$'\n'*}
if [[ -z $admin || $status != 200 ]] || ! jq -e 'type == "array"' <<<"$body" >/dev/null 2>&1; then
  fail "wg-portal's users could not be read through its API (admin '${admin:-?}', HTTP '${status:-none}')"
else
  local_users=$(jq -r --arg admin "$admin" '.[] | select(.Identifier != $admin)
    | select(any(.AuthSources[]?; . == "db")) | .Identifier' <<<"$body")
  if [[ -z $local_users ]]; then
    ok "no wg-portal user but the local admin ($admin) has a local password"
  else
    while read -r l; do
      fail "wg-portal user $l has a local (db) authentication: a password that signs in without authentik (platform/wg-portal/README.md, \"Identity: who signs in\")"
    done <<<"$local_users"
  fi
fi

# What the role customer-admin may do to groups, read from the live role and the
# live groups: a customer admin creates
# no group, because a group made with mainbus-vpn-users, mainbus-admins or
# customer-admins as its parent hides its members in them. A blueprint only adds
# permissions, so an installation from an older version still holds add_group
# until the operator runs scripts/authentik_customer_rights.py in revoke mode
# (platform/authentik/README.md, "Customer admins create no groups"):
# this fails until then. Also fails on change_group or delete_group on any
# group, any global permission outside blueprints/customer-admins.yaml's list,
# initial permissions beyond the three user ones, and a group that is not
# declared in Git with a privileged ancestor, and a person who is not the operator
# who holds a role other than customer-admin or counts as a member of mainbus-admins,
# mainbus-viewers, authentik Read-only or authentik Agent-Users (a customer admin
# puts a user it made there through the user endpoint: detected, an operator
# intervenes). The code runs inside authentik's
# worker (ak shell reads it on stdin) and only reads. A role that cannot be read
# is a FAIL: no answer is no proof.
echo "== authentik: the customer-admin role and groups"
# >>> authentik customer rights >>>
if ! rights=$({ echo "MODE = 'check'"; cat "$ROOT/scripts/authentik_customer_rights.py"; } \
    | k -n mainbus-authentik exec -i deploy/authentik-worker -- ak shell 2>&1 | grep '^RIGHTS ') \
    || [[ $rights != *"RIGHTS done check"* ]]; then
  fail "the customer-admin role and the groups could not be read in authentik's worker (scripts/authentik_customer_rights.py)"
else
  while IFS= read -r l; do
    case $l in
      "RIGHTS FAIL "*) fail "${l#RIGHTS FAIL }" ;;
      "RIGHTS WARN "*) warn "${l#RIGHTS WARN }" ;;
    esac
  done <<<"$rights"
  [[ $rights == *"RIGHTS done check ok"* ]] \
    && ok "role customer-admin holds no group-creating or group-changing right, no group hides its members in a privileged group, and no one but the operator holds another role or a group of the operator layer"
fi
# <<< authentik customer rights <<<

echo "== Alerts"
am=$(k -n mainbus-monitoring get pods -l app.kubernetes.io/name=alertmanager -o name 2>/dev/null | head -1)
if [[ -n $am ]]; then
  # amtool, not wget: Alertmanager's image is distroless, with alertmanager and
  # amtool only. -a -s -i -u: active, silenced, inhibited and unprocessed
  # alerts, what the API answers by default (amtool alone leaves three out).
  # An answer that is not a list is a warning, never "no alert".
  if firing=$(k -n mainbus-monitoring exec "${am#pod/}" -c alertmanager -- \
        amtool --alertmanager.url=http://localhost:9093 alert query -a -s -i -u -o json 2>/dev/null \
      | jq -rse 'if length == 1 and (.[0] | type) == "array" then .[0] else error("no list of alerts") end
          | [.[] | select(.labels.alertname != "Watchdog" and .labels.alertname != "InfoInhibitor")
            | "\(.labels.alertname) \(.labels.namespace // "") \(.labels.severity // "")"] | join("\n")' 2>/dev/null); then
    firing=$([[ -z $firing ]] || sort <<<"$firing" | uniq -c)
    [[ -z $firing ]] && ok "no alert firing besides Watchdog" || while read -r l; do warn "firing: $l"; done <<<"$firing"
  else warn "Alertmanager's alerts not read (amtool in pod ${am#pod/})"; fi
else warn "Alertmanager pod not found"; fi

echo
echo "smoke: $fails failed, $warns warnings"
(( fails == 0 ))
