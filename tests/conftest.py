import os
from pathlib import Path

# The project the harness serves comes from outside the code; the tests use their own fixture.
os.environ.setdefault("SRE_PROJECT_DIR", str(Path(__file__).parent / "project"))
