"""Runs ON THE BOX: print TITLE_ID/TITLE from PS3_GAME/PARAM.SFO inside an ISO."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import iso9660
import parsers


def main(path: str) -> int:
    try:
        with open(path, "rb") as f:
            data = iso9660.read_file(f, ["PS3_GAME", "PARAM.SFO"])
    except Exception as exc:
        print(f"ERR {exc}")
        return 1
    if not data:
        print("NONE")
        return 2
    try:
        sfo = parsers.parse_sfo(data)
    except Exception as exc:
        print(f"ERR {exc}")
        return 1
    print("TITLE_ID=" + (sfo.get("TITLE_ID") or ""))
    print("TITLE=" + (sfo.get("TITLE") or ""))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
