"""Existing fake factory agent with observed-shape usage; synthetic resume values are not exporter evidence."""
from __future__ import annotations

import json
import sys
from pathlib import Path

from fake_copilot import Fake, parse_args


if __name__ == "__main__":
    fake = Fake(parse_args(sys.argv[1:]))
    code = fake.main()
    path = Path(fake.args["usage-output-file"])
    mode = fake.scenario.get("metrics_usage", "observed")
    if mode == "missing":
        path.unlink(missing_ok=True)
    elif mode == "malformed":
        path.write_text("{bad json", encoding="utf-8")
    else:
        raw = json.loads((Path(__file__).parent / "fixtures" / "copilot_usage.json").read_text(encoding="utf-8"))
        path.write_text(json.dumps(raw if mode == "observed" else mode), encoding="utf-8")
    sys.exit(code)
