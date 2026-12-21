"""The checked-in stubs must match proto/ (regenerated with the pinned grpcio-tools)."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

APP = Path(__file__).resolve().parents[1]
REL = Path("homelab_control_plane/rpc")

try:
    import grpc_tools  # noqa: F401
except ImportError:  # runtime-only install
    grpc_tools = None


@unittest.skipIf(grpc_tools is None, "grpcio-tools not installed (requirements-dev.txt)")
class GeneratedStubsTest(unittest.TestCase):
    def test_stubs_are_up_to_date(self):
        with tempfile.TemporaryDirectory() as tmp:
            shutil.copytree(APP / "proto", Path(tmp) / "proto")
            subprocess.run(
                [sys.executable, "-m", "grpc_tools.protoc", "-Iproto", "--python_out=.",
                 "--grpc_python_out=.", str(REL / "lab_agent.proto")],
                cwd=tmp, check=True, timeout=60, stdin=subprocess.DEVNULL)
            for name in ("lab_agent_pb2.py", "lab_agent_pb2_grpc.py"):
                self.assertEqual((Path(tmp) / REL / name).read_text(),
                                 (APP / REL / name).read_text(),
                                 f"{name} is stale: run scripts/generate-proto.sh")


if __name__ == "__main__":
    unittest.main()
