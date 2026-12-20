"""Install a separate local provider instance, preserving existing user settings."""

import json
import os
import sys
import tempfile
from pathlib import Path

os.umask(0o077)
root = Path(__file__).resolve().parent
sys.path.insert(0, str(root))
import config as cfg

path = Path.home() / ".t3/userdata/settings.json"
old = path.read_bytes()
data = json.loads(old)
id = cfg.provider_id()
item = dict(
    driver="pi",
    displayName=cfg.display_name(),
    enabled=True,
    usageAccess="denied",
    config={"binaryPath": str(root / "provider")},
)
instances = data["providerInstances"]
if (
    id in instances
    and instances[id]["config"]["binaryPath"] != item["config"]["binaryPath"]
):
    raise SystemExit("Provider conflict")
if "--remove" in sys.argv:
    instances.pop(id, None)
else:
    instances[id] = item
if json.loads(old) == data:
    print("unchanged")
    sys.exit()
backup = root / "state/provider-before.json"
backup.parent.mkdir(exist_ok=True)
if not backup.exists():
    backup.write_text(json.dumps(json.loads(old)["providerInstances"].get(id)))
with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as f:
    json.dump(data, f, ensure_ascii=False, indent=2)
    f.write("\n")
    f.flush()
    os.fsync(f.fileno())
if path.read_bytes() != old:
    raise SystemExit("Settings changed while preparing; not installed")
os.replace(f.name, path)
now = json.loads(path.read_bytes())
prev = json.loads(old)
for d in (now, prev):
    d["providerInstances"].pop(id, None)
assert now == prev
print("Only changed desktop DS provider", id)
