"""Read-only Kubernetes tool: unhealthy pods, recent restarts and warning events."""

import json
import sys
from datetime import datetime, timedelta, timezone

from kubernetes import client

from tools.deploys import _load_kube_config


def describe_k8s(namespace: str = "shop", minutes: int = 30) -> dict:
    """Deployment readiness, pods that need attention, and recent Warning events."""
    _load_kube_config()
    core = client.CoreV1Api()
    apps = client.AppsV1Api()
    since = datetime.now(timezone.utc) - timedelta(minutes=minutes)

    deployments = [
        {
            "name": d.metadata.name,
            "desired": d.spec.replicas,
            "ready": d.status.ready_replicas or 0,
            "images": [c.image for c in d.spec.template.spec.containers],
        }
        for d in apps.list_namespaced_deployment(namespace).items
    ]

    unhealthy, healthy_count = [], 0
    for pod in core.list_namespaced_pod(namespace).items:
        statuses = pod.status.container_statuses or []
        if not statuses:  # not even started (e.g. Pending)
            unhealthy.append(
                {
                    "pod": pod.metadata.name,
                    "phase": pod.status.phase,
                    "problem": "no containers running yet",
                }
            )
            continue
        for cs in statuses:
            waiting = cs.state.waiting if cs.state else None
            last = cs.last_state.terminated if cs.last_state else None
            restarted_recently = bool(
                last and last.finished_at and last.finished_at >= since
            )
            if cs.ready and not waiting and not restarted_recently:
                healthy_count += 1
                continue
            unhealthy.append(
                {
                    "pod": pod.metadata.name,
                    "app": (pod.metadata.labels or {}).get("app"),
                    "phase": pod.status.phase,
                    "ready": cs.ready,
                    "waiting_reason": waiting.reason
                    if waiting
                    else None,  # CrashLoopBackOff, ImagePullBackOff
                    "restarts_total": cs.restart_count,
                    "last_termination": {  # OOMKilled, Error, ...
                        "reason": last.reason,
                        "exit_code": last.exit_code,
                        "finished_at": last.finished_at.isoformat()
                        if last.finished_at
                        else None,
                    }
                    if last
                    else None,
                    "image": cs.image,
                }
            )

    events = []
    for e in core.list_namespaced_event(namespace).items:
        when = e.last_timestamp or e.event_time or e.metadata.creation_timestamp
        if e.type != "Warning" or (when and when < since):
            continue
        events.append(
            {
                "at": when.isoformat() if when else None,
                "object": f"{e.involved_object.kind}/{e.involved_object.name}",
                "reason": e.reason,
                "message": (e.message or "")[:200],
                "count": e.count,
            }
        )
    events.sort(key=lambda ev: ev["at"] or "", reverse=True)

    return {
        "namespace": namespace,
        "window_minutes": minutes,
        "deployments": deployments,
        "healthy_containers": healthy_count,
        "unhealthy_pods": unhealthy,
        "warning_events": events[:20],
    }


if __name__ == "__main__":
    # Try it: python -m tools.k8s [minutes]   (uses your kubeconfig)
    window = int(sys.argv[1]) if len(sys.argv) > 1 else 30
    print(json.dumps(describe_k8s(minutes=window), indent=2))
