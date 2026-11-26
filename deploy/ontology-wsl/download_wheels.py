import hashlib
import sys
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import unquote, urlsplit
from urllib.request import urlopen

from pip._vendor.packaging.tags import sys_tags
from pip._vendor.packaging.utils import parse_wheel_filename

root = Path(sys.argv[1])
out = root / "wheels"
out.mkdir(exist_ok=True)
rank = {tag: index for index, tag in enumerate(sys_tags())}


def fetch(package):
    choices = []
    for wheel in package.get("wheels", ()):
        filename = unquote(Path(urlsplit(wheel["url"]).path).name)
        tags = parse_wheel_filename(filename)[3]
        score = min((rank[tag] for tag in tags if tag in rank), default=len(rank))
        if score < len(rank):
            choices.append((score, filename, wheel))
    if not choices:
        raise ValueError(f"No compatible locked wheel for {package['name']}")
    _, filename, wheel = min(choices, key=lambda entry: entry[:2])
    path = out / filename
    if not path.exists():
        with urlopen(wheel["url"], timeout=45) as response:
            data = response.read()
        if "sha256:" + hashlib.sha256(data).hexdigest() != wheel["hash"]:
            raise ValueError(f"Locked hash mismatch for {filename}")
        path.write_bytes(data)
    if "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest() != wheel["hash"]:
        raise ValueError(f"Cached wheel hash mismatch for {filename}")
    return filename


packages = tomllib.loads((root / "uv.lock").read_text(encoding="utf-8"))["package"]
with ThreadPoolExecutor(max_workers=8) as workers:
    filenames = list(workers.map(fetch, [package for package in packages if "registry" in package["source"]]))
print(f"Verified {len(filenames)} locked wheels for the target image.")
