"""Produce a deterministic standard-library zipapp and a sha256sum file."""

import hashlib
from pathlib import Path

from manage import bundle


def main():
    path = Path(__file__).with_name("dist") / "agent-logbook.pyz"
    path.parent.mkdir(exist_ok=True)
    data = bundle()
    path.write_bytes(data)
    checksum = hashlib.sha256(data).hexdigest() + "  " + path.name + "\n"
    path.with_suffix(".pyz.sha256").write_text(checksum, encoding="ascii")
    print(checksum, end="")


if __name__ == "__main__":
    main()
