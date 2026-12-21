import json
import unittest

from homelab_control_plane import parse
from homelab_control_plane.transport import SourceError

from .helpers import SECRET, k8s_node, k8s_pod, pve_doc, pve_node


class ProxmoxParseTest(unittest.TestCase):
    def test_nodes_are_sorted_and_converted_to_mib(self):
        nodes, incomplete, sources = parse.proxmox_nodes(pve_doc([pve_node("b"), pve_node("a")]))
        self.assertEqual([n["name"] for n in nodes], ["a", "b"])
        self.assertEqual(nodes[0]["memory_used_mib"], 1)
        self.assertFalse(incomplete)
        self.assertEqual(sources, 1)

    def test_helper_errors_mark_incomplete(self):
        _, incomplete, _ = parse.proxmox_nodes(pve_doc([pve_node()], errors=[{"e": SECRET}]))
        self.assertTrue(incomplete)

    def test_malformed_items_are_skipped_and_flagged(self):
        doc = pve_doc([pve_node(), {"status": "online"}, "garbage", pve_node("b", used="x")])
        nodes, incomplete, _ = parse.proxmox_nodes(doc)
        self.assertTrue(incomplete)
        self.assertEqual([n["name"] for n in nodes], ["b", "pve-a"])
        self.assertIsNone(nodes[0]["memory_used_mib"])

    def test_wrong_shape_raises(self):
        for doc in (None, [], {"items": "x"}, {"error": SECRET}):
            with self.assertRaises(SourceError) as ctx:
                parse.proxmox_nodes(doc)
            self.assertEqual(ctx.exception.code, "unexpected_shape")

    def test_guests_default_name_and_sorting(self):
        doc = pve_doc([{"node": "b", "vmid": 5, "kind": "lxc", "status": "stopped"},
                       {"node": "a", "vmid": 9, "name": "x", "kind": "qemu", "status": "running"},
                       {"node": "a", "vmid": True}])
        guests, incomplete, _ = parse.proxmox_guests(doc)
        self.assertEqual([(g["node"], g["vmid"]) for g in guests], [("a", 9), ("b", 5)])
        self.assertEqual(guests[1]["name"], "VM 5")
        self.assertTrue(incomplete)


class KubernetesParseTest(unittest.TestCase):
    def test_running_but_not_ready_is_exception(self):
        doc = {"items": [k8s_node("n1"), k8s_pod("ok"),
                         k8s_pod("bad", ready="False", reason="CrashLoopBackOff")]}
        result = parse.kubernetes(doc)
        self.assertEqual(result["pod_count"], 2)
        self.assertEqual([p["name"] for p in result["not_ready_pods"]], ["bad"])
        self.assertEqual(result["not_ready_pods"][0]["phase"], "Running")
        self.assertEqual(result["not_ready_pods"][0]["reason"], "CrashLoopBackOff")

    def test_succeeded_pods_are_not_exceptions_but_failed_are(self):
        doc = {"items": [k8s_node("n1"), k8s_pod("job", phase="Succeeded", ready="False"),
                         k8s_pod("boom", phase="Failed", ready="False")]}
        result = parse.kubernetes(doc)
        self.assertEqual(result["completed_pod_count"], 1)
        self.assertEqual([p["name"] for p in result["not_ready_pods"]], ["boom"])

    def test_missing_ready_condition_is_unknown_not_ready(self):
        node = {"kind": "Node", "metadata": {"name": "n1"}, "status": {"conditions": []}}
        pod = {"kind": "Pod", "metadata": {"namespace": "a", "name": "p"}, "status": {"phase": "Running"}}
        result = parse.kubernetes({"items": [node, pod]})
        self.assertEqual(result["nodes"][0]["ready"], "Unknown")
        self.assertEqual(result["not_ready_pods"][0]["ready"], "Unknown")

    def test_node_roles_from_labels(self):
        node = k8s_node("n1")
        node["metadata"]["labels"] = {"node-role.kubernetes.io/control-plane": "true", "other": "x"}
        self.assertEqual(parse.kubernetes({"items": [node]})["nodes"][0]["roles"], ["control-plane"])

    def test_no_nodes_raises(self):
        with self.assertRaises(SourceError) as ctx:
            parse.kubernetes({"items": [k8s_pod("p")]})
        self.assertEqual(ctx.exception.code, "no_nodes")

    def test_malformed_items_flag_incomplete(self):
        bad_pod = {"kind": "Pod", "metadata": {"name": "no-namespace"}, "status": {}}
        result = parse.kubernetes({"items": [k8s_node("n1"), {"kind": "Pod"}, bad_pod, 7]})
        self.assertTrue(result["incomplete"])
        self.assertEqual(result["pod_count"], 0)  # skipped pods are not counted

    def test_pod_specs_and_annotations_never_copied(self):
        result = parse.kubernetes({"items": [k8s_node("n1"), k8s_pod("p", ready="False")]})
        self.assertNotIn(SECRET, json.dumps(result))


if __name__ == "__main__":
    unittest.main()
