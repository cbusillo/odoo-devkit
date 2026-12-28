"""Name the release in Odoo's version, so Odoo asks open pages to refresh after a release."""

import json
import sys
from pathlib import Path


def name_release(inputs: Path, release: Path) -> None:
    sources = json.loads(inputs.read_text())["sources"]
    commit = next(source["commit"] for source in sources if source["input_name"] == "tenant")
    with release.open("a") as output:
        output.write(f'\nversion += "-{commit[:12]}"\n')


if __name__ == "__main__":
    name_release(Path(sys.argv[1]), Path(sys.argv[2]))
