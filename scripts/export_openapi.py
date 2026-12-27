"""Write the current OpenAPI spec to openapi.json (the API contract checked by the tests)."""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.main import create_app  # noqa: E402

if __name__ == "__main__":
    spec = create_app().openapi()
    (ROOT / "openapi.json").write_text(json.dumps(spec, indent=2, sort_keys=True) + "\n")
    print(f"wrote openapi.json ({len(spec['paths'])} paths)")
