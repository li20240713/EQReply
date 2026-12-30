"""Run all EQReply offline regression suites using their package names."""
import os
from pathlib import Path
import unittest


if __name__ == "__main__":
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    root = Path(__file__).resolve().parents[1]
    names = [folder + "." + path.stem for folder in ("tools","benchmark")
             for path in sorted((root / folder).glob("test_*.py"))]
    unittest.main(module=None, argv=["regression", *names])
