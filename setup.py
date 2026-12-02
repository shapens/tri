"""Build the portable SQLite seed and the optional macOS accelerator."""

import base64
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import zlib

from setuptools import Extension, setup
from setuptools.command.build_py import build_py


class BuildPy(build_py):
    def run(self):
        super().run()
        if self.editable_mode:
            return
        built = Path(self.build_lib).resolve()
        seed = built / "tri" / "_sqlite_bootstrap.py"
        seed.unlink(missing_ok=True)
        environment = {key: value for key, value in os.environ.items() if not key.startswith("TRI_")}
        # Generate the empty database with the exact schema shipped in this wheel.
        with tempfile.TemporaryDirectory(prefix="tri-sqlite-seed-") as temporary:
            home = Path(temporary)
            marker = subprocess.check_output(
                [sys.executable, "-I", "-B", "-c", """
import sys

sys.path.insert(0, sys.argv[1])
from tri.cli import Store, store_schema_fingerprint

store = Store(pack_on_close=False)
store.close()
print(store_schema_fingerprint())
""", str(built)],
                text=True,
                env={**environment, "TRI_HOME": str(home)},
            ).strip()
            raw = (home / "tri.sqlite3").read_bytes()
        image = base64.b85encode(zlib.compress(raw, 9)).decode("ascii")
        lines = textwrap.wrap(image, 95, break_on_hyphens=False)
        seed.write_text(
            '"""Empty SQLite store generated from the source schema during packaging."""\n\n'
            f'FINGERPRINT = {marker!r}\n'
            f'SHA256 = {hashlib.sha256(raw).hexdigest()!r}\n'
            f'RAW_SIZE = {len(raw)}\n'
            'IMAGE_B85 = (\n' + ''.join(f'    {line!r}\n' for line in lines) + ')\n',
            encoding="utf-8",
        )

    def get_outputs(self, include_bytecode=True):
        outputs = super().get_outputs(include_bytecode=include_bytecode)
        if not self.editable_mode:
            outputs.append(os.path.join(self.build_lib, "tri", "_sqlite_bootstrap.py"))
        return outputs


extensions = []
if sys.platform == "darwin":
    extensions.append(Extension(
        "tri._apfs_native",
        sources=["tri/_apfs_native.c"],
        libraries=["z"],
        define_macros=[("Py_LIMITED_API", "0x030B0000")],
        py_limited_api=True,
        optional=True,
    ))

setup(
    cmdclass={"build_py": BuildPy},
    ext_modules=extensions,
    options={"bdist_wheel": {"py_limited_api": "cp311"}} if extensions else {},
)
