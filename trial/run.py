"""Install the TestPyPI trial as a user would, in each way a user might, and read one file of each format."""
import os, subprocess, sys, tempfile, venv
from pathlib import Path
V = sys.argv[1]
NAMES = ["archivey", "archivey-cli", *sys.argv[2:]]
root = Path(__file__).resolve().parents[1]
tmp = Path(tempfile.mkdtemp())
def run(*a, **k): print("+", *a, flush=True); subprocess.run([str(x) for x in a], check=True, cwd=tmp, **k)
pip = [sys.executable, "-m", "pip"]
# Ours from TestPyPI, everything else from PyPI: anyone can upload a namesake to TestPyPI.
run(*pip, "download", "-q", "--no-deps", "--pre", "-d", tmp / "ours", "--index-url", "https://test.pypi.org/simple/", *[f"{n}=={V}" for n in NAMES])
failed = []
for what in ["archivey", *sys.argv[2:], "archivey[recommended]", "archivey[all]", "archivey[bzip3]", "archivey-cli", "archivey-compressors lz4"]:
    print(f"\n==== pip install {what}", flush=True)
    env = tmp / ("env-" + what.replace("[", "-").replace(" ", "-").strip("]"))
    venv.create(env, with_pip=True)
    bin = env / ("Scripts" if os.name == "nt" else "bin")
    py = bin / ("python.exe" if os.name == "nt" else "python")
    try:
        run(py, "-m", "pip", "install", "-q", "--pre", "--find-links", tmp / "ours", f"{what.split()[0]}=={V}", *what.split()[1:])
        run(py, "-I", root / "trial" / "check.py", root)
        run(bin / "archivey", "--version", "-v")
    except subprocess.CalledProcessError as e:
        failed.append(what); print("FAILED", e)
print("\nfailed:", failed); sys.exit(bool(failed))
