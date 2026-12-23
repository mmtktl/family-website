"""Upload ONLY application sources, not the checkout's secrets or deployment files."""

from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


def copy_sources(destination):
    root = Path(__file__).resolve().parents[1]
    paths = [root / name for name in ("Dockerfile", "requirements.txt", "app.py", "storage.py", "portfolio.py", "prices.py", "football.py", "library.py", "shopping.py")]
    for folder in ("templates", "static"):
        paths.extend(path for path in (root / folder).rglob("*") if path.is_file())
    for source in paths:
        if source.is_symlink():
            raise ValueError("Symlinks are not allowed in the build context.")
        target = Path(destination) / source.relative_to(root)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="family-build-") as temporary:
        copy_sources(temporary)
        subprocess.run(
            [*sys.argv[1:], "start-build", "family-web", f"--from-dir={temporary}", "--follow", "--wait"],
            check=True,
        )
