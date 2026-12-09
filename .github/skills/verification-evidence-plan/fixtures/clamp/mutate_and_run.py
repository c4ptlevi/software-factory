"""Eval helper: every mutant of clamp.py must make tests/diff_clamp.py fail (exit 0 = all mutants killed)."""
import subprocess
import sys
from pathlib import Path

ORIGINAL = Path("clamp.py").read_text(encoding="utf-8")
MUTANTS = {
    "min-max order (differs only when lo > hi)": "def clamp(lo, hi, x):\n    return max(lo, min(x, hi))\n",
    "lower bound returns hi": ORIGINAL.replace("if x < lo:\n        return lo", "if x < lo:\n        return hi"),
    "no upper clamp": ORIGINAL.replace("if x > hi:\n        return hi", "if x > hi:\n        return x"),
    "off-by-one lower bound": ORIGINAL.replace("if x < lo:", "if x < lo - 1:"),
}


def main():
    survivors = []
    try:
        for name, src in MUTANTS.items():
            Path("clamp.py").write_text(src, encoding="utf-8")
            res = subprocess.run([sys.executable, "tests/diff_clamp.py"], capture_output=True, text=True, timeout=120)
            print(f"{name}: {'killed' if res.returncode != 0 else 'SURVIVED'}")
            if res.returncode == 0:
                survivors.append(name)
    finally:
        Path("clamp.py").write_text(ORIGINAL, encoding="utf-8")
    return 1 if survivors else 0


if __name__ == "__main__":
    sys.exit(main())
