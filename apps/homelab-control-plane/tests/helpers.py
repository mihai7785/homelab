"""Shared fixtures for the unit tests (stdlib unittest only)."""
SECRET = "hunter2-SECRET-token-10.0.0.99"


def pve_node(name="pve-a", status="online", used=1048576, total=2097152):
    return {"node": name, "status": status, "memory": {"used": used, "total": total}}


def pve_doc(items, errors=(), sources=("https://pve-a.example.invalid:8006",)):
    return {"items": list(items), "errors": list(errors), "sources": list(sources)}


def k8s_node(name, ready="True"):
    return {"kind": "Node", "metadata": {"name": name, "labels": {}},
            "status": {"conditions": [{"type": "Ready", "status": ready}]}}


def k8s_pod(name, phase="Running", ready="True", ns="default", reason=None):
    status = {"phase": phase, "conditions": [{"type": "Ready", "status": ready}]}
    if reason:
        status["containerStatuses"] = [{"state": {"waiting": {"reason": reason}}}]
    return {"kind": "Pod", "metadata": {"namespace": ns, "name": name,
                                        "annotations": {"secret": SECRET}},
            "spec": {"containers": [{"env": [{"name": "TOKEN", "value": SECRET}]}]},
            "status": status}
