"""Build the explicit Fresh Feedback v1 source overlay; never package runtime data."""
from pathlib import Path
import hashlib
import json
import subprocess
import zipfile

ROOT = Path(__file__).resolve().parents[1]
FILES = (
    "ema/fresh_feedback.py",
    "ema/ops.py",
    "ema/operational_manifest.py",
    "templates/login.html",
    "static/fresh-form-v1.js",
    "static/fresh-form-v1.css",
    "ema/web.py",
    "templates/base.html",
    "templates/app.html",
    "static/ema-menu-ux-v11.css",
    "templates/fresh_feedback.html",
    "static/fresh-feedback.js",
    "static/fresh-feedback.css",
    "static/fresh-feedback-page.css",
)
BASE = "e3b9071d39616477bb3183abf7b04af461d5cf6e"
def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT)
def sha(data):
    return hashlib.sha256(data).hexdigest()

def main():
    out = ROOT / "download"
    out.mkdir(exist_ok=True)
    archive = out / "ema-fresh-standards-v1.1.1.zip"
    source_commit = git("rev-parse", "HEAD").decode().strip()
    files = {}
    for name in FILES:
        data = (ROOT / name).read_bytes()
        assert data == git("show", f"HEAD:{name}"), f"Uncommitted source: {name}"
        if name.endswith(".py"):
            compile(data, name, "exec")
        base_sha = sha(git("show", f"{BASE}:{name}")) if name not in ("ema/operational_manifest.py","static/fresh-form-v1.js","static/fresh-form-v1.css") else None
        files[name] = {"sha256": sha(data), "previous_sha256": base_sha}
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
        for name in FILES:
            z.write(ROOT / name, name)
    manifest = {"version": "1.1.1", "kind": "fresh-standards-source-overlay", "archive": archive.name,
                "source_commit": source_commit, "previous_source_commit": BASE,
                "sha256": sha(archive.read_bytes()), "database_migration": False, "files": files}
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    with zipfile.ZipFile(archive) as z:
        assert z.testzip() is None and set(z.namelist()) == set(FILES)
        for name in FILES:
            assert sha(z.read(name)) == files[name]["sha256"]
    print(f"Verified {archive}: {len(FILES)} source files")
if __name__ == "__main__":
    main()
