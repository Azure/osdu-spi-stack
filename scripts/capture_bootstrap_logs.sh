#!/usr/bin/env bash
# Copyright 2026, Microsoft
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.


# Save the bootstrap Job logs, and the entitlements and partition log lines
# about partition lookups, to bootstrap-logs/<label>/. The smoke workflow
# uploads them from a public repository, so each log is cut to the text matched
# here, and tokens, GUIDs, emails, and caller fields are redacted. Every command
# is best-effort, so a missing tool or pod never fails the calling job.
#
# Usage: capture_bootstrap_logs.sh <label>

set -u

LABEL="${1:-unlabeled-$(date +%s)}"
OUT="bootstrap-logs/$LABEL"
NAMESPACE=osdu
MAX_LINES=2000
mkdir -p "$OUT"

JOBS="partition-init entitlements-init legal-init entitlements-members"
# Anchored, because the scripts also print response bodies after a status.
JOB_LINES='^.*( -> [0-9]+( \(after [0-9]+ attempt\(s\)\)| \(attempt [0-9/]+\))?$'
JOB_LINES+='|[0-9]+ attempts$|within [0-9]+s \(last: [0-9]+\)$|outcome: [a-z_]+'
JOB_LINES+="|(Partition|Entitlements|Legal) bootstrap for '[a-z0-9-]+'"
JOB_LINES+='|not visible to [a-z ]+|Token acquisition failed: [0-9]+)'
JOB_LINES+='|^[^ ]+ [A-Za-z_.]+(Error|Exception)'
# Flux names each release <targetNamespace>-<name>; the chart uses it for the
# pod label and the container.
SERVICES="osdu-partition osdu-entitlements"
SERVICE_LINES='^.*(/partitions/|via partition service|Invalid data partition id|tenant-provisioning).*'

KUBECTL_TIMEOUT=--request-timeout=60s

redact() {
    sed -E \
        -e 's/eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+/<redacted-jwt>/g' \
        -e 's/(user-id|app-id|oid|user|appid)=[^ ,}]*/\1=<redacted>/g' \
        -e 's/[0-9A-Fa-f]{8}-([0-9A-Fa-f]{4}-){3}[0-9A-Fa-f]{12}/<redacted-guid>/g' \
        -e 's/[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+/<redacted-email>/g'
}

save_logs() {
    local label="$1" selector="$2" container="$3" lines="$4" name pod pods
    pods=$(kubectl get pods "$KUBECTL_TIMEOUT" -n "$NAMESPACE" -l "$selector" -o name 2>/dev/null)
    if [ -z "$pods" ]; then
        echo "(no pods; their logs are gone)" > "$OUT/$label-no-pods.txt"
        return 0
    fi
    for pod in $pods; do
        name="${pod#pod/}"
        kubectl logs "$KUBECTL_TIMEOUT" -n "$NAMESPACE" "$name" -c "$container" --timestamps 2>&1 \
            | grep -oE "$lines" | head -n "$MAX_LINES" | redact > "$OUT/$name.log"
    done
}

if ! command -v kubectl >/dev/null 2>&1; then
    echo "(kubectl not available)" > "$OUT/no-kubectl"
    exit 0
fi

kubectl get jobs "$KUBECTL_TIMEOUT" -n "$NAMESPACE" \
    -o custom-columns=NAME:.metadata.name,STARTED:.status.startTime,COMPLETED:.status.completionTime,FAILED:.status.failed \
    > "$OUT/jobs.txt" 2>&1 || true
kubectl get pods "$KUBECTL_TIMEOUT" -n "$NAMESPACE" \
    -o custom-columns=NAME:.metadata.name,STARTED:.status.startTime,PHASE:.status.phase \
    > "$OUT/pods.txt" 2>&1 || true

for component in $JOBS; do
    save_logs "$component" "app.kubernetes.io/component=$component" init "$JOB_LINES"
done
for service in $SERVICES; do
    save_logs "$service" "app.kubernetes.io/name=$service" "$service" "$SERVICE_LINES"
done

echo "Bootstrap logs written:"
ls -la "$OUT"
exit 0
