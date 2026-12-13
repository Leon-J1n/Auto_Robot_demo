"""The default demo must be able to start OLS without a custom PYTHONPATH."""
from pathlib import Path
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parents[2]


class LocalLibraryTests(unittest.TestCase):
    @unittest.skipUnless((ROOT / 'services/object_library_server/server.py').is_file(),
                         'Local OLS distribution not installed')
    def test_server_import_in_clean_interpreter(self):
        subprocess.run([sys.executable, '-I', '-B', '-c', """
import sys
sys.path.insert(0, sys.argv[1])
from services.object_library import load_local_server
server = load_local_server()
assert callable(server.make_server)
assert server is load_local_server()
""", str(ROOT)], check=True)
