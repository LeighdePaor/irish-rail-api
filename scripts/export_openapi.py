"""Export the FastAPI OpenAPI schema to openapi.json."""

import json
from pathlib import Path

from irish_rail_api.app import create_app


def main() -> None:
    app = create_app()
    out_path = Path(__file__).resolve().parent.parent / "openapi.json"
    out_path.write_text(json.dumps(app.openapi(), indent=2) + "\n", encoding="utf-8")
    print(f"Wrote OpenAPI schema to {out_path} ({out_path.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
