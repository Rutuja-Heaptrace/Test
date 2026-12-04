"""Publish changed Power BI items (PBIP/TMDL) to a workspace via the Fabric REST API.

Usage:
  python deploy/deploy.py --root src/sessions --base <sha> --head <sha>   # changed items only
  python deploy/deploy.py --root src/sessions --all                       # everything
  python deploy/deploy.py --check                                         # connection/permission check only
  --dry-run       print what would be published (no credentials needed)
  --allow-create  create items that are not in the workspace yet (otherwise the run fails)

Env vars (not needed for --dry-run):
  AZURE_TENANT_ID, AZURE_CLIENT_ID, AZURE_CLIENT_SECRET, PBI_WORKSPACE_ID

deploy/items.json:
  "items":   { "<item folder path>": "<workspace item id>" }  -> update this exact item
  "exclude": [ "<item folder path>" ]                          -> never published
  Items not listed in "items" are matched by display name.
"""
import argparse, base64, json, os, subprocess, sys, time
from pathlib import Path

FABRIC = "https://api.fabric.microsoft.com/v1"
PBI = "https://api.powerbi.com/v1.0/myorg"
ITEM_SUFFIX = {".SemanticModel": "SemanticModel", ".Report": "Report"}
# Local-only content that is not part of an item definition
SKIP_DIRS = {".pbi", "TMDLScripts"}
SKIP_FILES = {".platform"}
CONFIG = Path("deploy/items.json")
REFRESH_TIMEOUT_S = 30 * 60


def load_config():
    if not CONFIG.exists():
        return {"items": {}, "exclude": []}
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    return {"items": cfg.get("items", {}), "exclude": cfg.get("exclude", [])}


# ------------------------------------------------------------------ discovery
def item_dir_of(path: Path):
    """Return the enclosing *.SemanticModel / *.Report folder of a file, or None."""
    for parent in [path, *path.parents]:
        if parent.suffix in ITEM_SUFFIX:
            return parent
    return None


def all_items(root: Path):
    return sorted({p.parent for p in root.rglob(".platform") if p.parent.suffix in ITEM_SUFFIX})


def changed_items(root: Path, base: str, head: str):
    if not base or set(base) == {"0"} or subprocess.run(
            ["git", "cat-file", "-e", f"{base}^{{commit}}"], capture_output=True).returncode != 0:
        print(f"Base commit '{base}' unavailable -> publishing all items")
        return all_items(root)
    out = subprocess.run(["git", "diff", "--name-only", base, head, "--", str(root)],
                         capture_output=True, text=True, check=True).stdout.splitlines()
    items = set()
    for f in out:
        p = Path(f)
        if any(part in SKIP_DIRS for part in p.parts):
            continue
        d = item_dir_of(p)
        if d is not None and (d / ".platform").exists():  # deleted items are skipped, never unpublished
            items.add(d)
    return sorted(items)


def key(d: Path):
    return d.as_posix()


def item_type(d: Path):
    return ITEM_SUFFIX[d.suffix]


def display_name(d: Path):
    return json.loads((d / ".platform").read_text(encoding="utf-8"))["metadata"]["displayName"]


# ------------------------------------------------------------------ auth/http
HINTS = {
    "token": "Check AZURE_TENANT_ID / AZURE_CLIENT_ID / AZURE_CLIENT_SECRET (secret expired or copied wrong?).",
    401: "Service principal is not allowed to call the APIs: the tenant setting "
         "'Service principals can call Fabric public APIs' is off or the app's group is not in it.",
    403: "Service principal has no access: add the app as Member of the workspace.",
    404: "Not found: check PBI_WORKSPACE_ID and the item IDs in deploy/items.json.",
}


def token(scope):
    import requests
    r = requests.post(
        f"https://login.microsoftonline.com/{os.environ['AZURE_TENANT_ID']}/oauth2/v2.0/token",
        data={"grant_type": "client_credentials", "client_id": os.environ["AZURE_CLIENT_ID"],
              "client_secret": os.environ["AZURE_CLIENT_SECRET"], "scope": scope}, timeout=60)
    if r.status_code >= 400:
        raise RuntimeError(f"Sign-in failed ({r.status_code}): {r.text}\nHint: {HINTS['token']}")
    return r.json()["access_token"]


class Api:
    def __init__(self):
        import requests
        self.s = requests.Session()
        self.fabric_h = {"Authorization": f"Bearer {token('https://api.fabric.microsoft.com/.default')}"}
        self.pbi_h = {"Authorization": f"Bearer {token('https://analysis.windows.net/powerbi/api/.default')}"}

    def call(self, method, url, pbi=False, **kw):
        h = self.pbi_h if pbi else self.fabric_h
        for _ in range(5):
            r = self.s.request(method, url, headers=h, timeout=120, **kw)
            if r.status_code == 429:
                time.sleep(int(r.headers.get("Retry-After", 30)))
                continue
            if r.status_code >= 400:
                hint = HINTS.get(r.status_code, "")
                raise RuntimeError(f"{method} {url} -> {r.status_code}: {r.text}" + (f"\nHint: {hint}" if hint else ""))
            return r
        raise RuntimeError(f"{method} {url} throttled too many times")

    def wait_lro(self, r):
        """Fabric long-running operation: 202 + x-ms-operation-id."""
        if r.status_code != 202:
            return
        op = r.headers["x-ms-operation-id"]
        while True:
            time.sleep(int(r.headers.get("Retry-After", 5)))
            r = self.call("GET", f"{FABRIC}/operations/{op}")
            status = r.json().get("status")
            if status == "Succeeded":
                return
            if status in ("Failed", "Undefined"):
                raise RuntimeError(f"Operation {op} failed: {r.text}")


# ------------------------------------------------------------------ definition
def definition_parts(d: Path, pbir_override=None):
    parts = []
    for f in sorted(d.rglob("*")):
        rel = f.relative_to(d)
        if not f.is_file() or rel.name in SKIP_FILES or any(p in SKIP_DIRS for p in rel.parts):
            continue
        if d.suffix == ".Report" and rel.parent == Path(".") and rel.suffix == ".pbir" and rel.name != "definition.pbir":
            continue  # environment variants such as definition.dev.pbir
        data = f.read_bytes()
        if rel.as_posix() == "definition.pbir" and pbir_override is not None:
            data = pbir_override
        parts.append({"path": rel.as_posix(), "payload": base64.b64encode(data).decode(), "payloadType": "InlineBase64"})
    return {"parts": parts}


def report_pbir(d: Path, ws_name: str, model_ids: dict):
    """byPath references are local-only; rewrite them to a byConnection to the published model."""
    pbir = json.loads((d / "definition.pbir").read_text(encoding="utf-8"))
    ref = pbir.get("datasetReference", {})
    if "byPath" not in ref:
        return None  # already byConnection: publish unchanged
    model_name = display_name((d / ref["byPath"]["path"]).resolve())
    if model_name not in model_ids:
        raise RuntimeError(f"Report '{display_name(d)}' needs model '{model_name}', which is not in the workspace yet")
    pbir["datasetReference"] = {"byConnection": {"connectionString": (
        f'Data Source="powerbi://api.powerbi.com/v1.0/myorg/{ws_name}";initial catalog="{model_name}";'
        f"access mode=readonly;integrated security=ClaimsToken;semanticmodelid={model_ids[model_name]}")}}
    return json.dumps(pbir, indent=2).encode()


# ------------------------------------------------------------------ publish
def workspace_items(api, ws, typ):
    r = api.call("GET", f"{FABRIC}/workspaces/{ws}/items", params={"type": typ})
    return {i["displayName"]: i["id"] for i in r.json().get("value", [])}


def resolve_targets(api, ws, items, cfg, allow_create):
    """Decide update-by-ID or create for every item before anything is published."""
    names = {t: workspace_items(api, ws, t) for t in ITEM_SUFFIX.values()}
    ids = {t: set(v.values()) for t, v in names.items()}
    targets, problems = {}, []
    for d in items:
        typ, name = item_type(d), display_name(d)
        mapped = cfg["items"].get(key(d))
        if mapped:
            if mapped not in ids[typ]:
                problems.append(f"{key(d)}: mapped ID {mapped} is not a {typ} in the workspace")
            targets[d] = mapped
        elif name in names[typ]:
            targets[d] = names[typ][name]
        elif allow_create:
            targets[d] = None
        else:
            problems.append(f"{key(d)}: no {typ} named '{name}' in the workspace; "
                            "add its ID to deploy/items.json or run with allow_create")
    if problems:
        raise RuntimeError("Cannot publish:\n  " + "\n  ".join(problems))
    return targets


def publish(api, ws, d: Path, item_id, definition):
    typ, name = item_type(d), display_name(d)
    coll = "semanticModels" if typ == "SemanticModel" else "reports"
    if item_id:
        print(f"  updating {typ} '{name}' ({item_id})")
        r = api.call("POST", f"{FABRIC}/workspaces/{ws}/{coll}/{item_id}/updateDefinition",
                     json={"definition": definition})
    else:
        print(f"  creating {typ} '{name}'")
        r = api.call("POST", f"{FABRIC}/workspaces/{ws}/{coll}", json={"displayName": name, "definition": definition})
    api.wait_lro(r)
    return item_id or workspace_items(api, ws, typ)[name]


def refresh(api, ws, model_id, name):
    print(f"  refreshing '{name}'")
    api.call("POST", f"{PBI}/groups/{ws}/datasets/{model_id}/refreshes", pbi=True, json={"notifyOption": "NoNotification"})
    start = time.time()
    while time.time() - start < REFRESH_TIMEOUT_S:
        time.sleep(20)
        last = api.call("GET", f"{PBI}/groups/{ws}/datasets/{model_id}/refreshes", pbi=True,
                        params={"$top": 1}).json()["value"][0]
        status = last.get("status")
        if status == "Completed":
            print("  refresh completed")
            return
        if status in ("Failed", "Disabled", "Cancelled"):
            raise RuntimeError(f"Refresh of '{name}' {status}: {last.get('serviceExceptionJson')}\n"
                               "Hint: if this is a credentials/gateway error, add the app as User on the gateway "
                               "connection and check the model's gateway binding.")
    raise RuntimeError(f"Refresh of '{name}' timed out after {REFRESH_TIMEOUT_S // 60} min")


def summary(lines):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")


def check():
    """Walk through each permission in order and report the first one that is missing."""
    lines = ["## Power BI connection check", ""]
    missing = [v for v in ("AZURE_TENANT_ID", "AZURE_CLIENT_ID", "AZURE_CLIENT_SECRET", "PBI_WORKSPACE_ID")
               if not os.environ.get(v)]
    if missing:
        raise RuntimeError(f"Missing GitHub secrets: {', '.join(missing)}")
    lines.append("- [x] GitHub secrets present")
    api = Api()
    lines.append("- [x] Service principal sign-in (app ID + secret valid)")
    ws = os.environ["PBI_WORKSPACE_ID"]
    try:
        api.call("GET", f"{FABRIC}/workspaces")
        lines.append("- [x] Tenant setting allows the service principal to call Fabric APIs")
        ws_name = api.call("GET", f"{FABRIC}/workspaces/{ws}").json()["displayName"]
        lines.append(f"- [x] Service principal can open workspace **{ws_name}**")
        models = workspace_items(api, ws, "SemanticModel")
        reports = workspace_items(api, ws, "Report")
        lines.append(f"- [x] Can list items: {len(models)} models, {len(reports)} reports")
        for name, mid in models.items():
            ds = api.call("GET", f"{PBI}/groups/{ws}/datasets/{mid}/datasources", pbi=True).json().get("value", [])
            gw = {s.get("gatewayId") for s in ds if s.get("gatewayId")}
            lines.append(f"  - {name}: {len(ds)} data source(s), gateway: {', '.join(gw) if gw else 'none'}")
    finally:
        print("\n".join(lines))
        summary(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default="src/sessions")
    ap.add_argument("--base", default="")
    ap.add_argument("--head", default="HEAD")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--allow-create", action="store_true")
    ap.add_argument("--no-refresh", action="store_true")
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args()

    if a.check:
        return check()

    cfg = load_config()
    root = Path(a.root)
    items = all_items(root) if a.all else changed_items(root, a.base, a.head)
    skipped = [d for d in items if key(d) in cfg["exclude"]]
    items = [d for d in items if key(d) not in cfg["exclude"]]
    models = [d for d in items if item_type(d) == "SemanticModel"]
    reports = [d for d in items if item_type(d) == "Report"]

    lines = ["## Power BI publish", ""]
    lines += [f"- Model: **{display_name(d)}**" for d in models] or ["- Model: _unchanged_"]
    lines += [f"- Report: **{display_name(d)}**" for d in reports] or ["- Reports: _none changed_"]
    lines += [f"- Excluded: {display_name(d)}" for d in skipped]
    print("\n".join(lines))
    if a.dry_run or not items:
        summary(lines + (["", "_Dry run: nothing published_"] if a.dry_run else []))
        return

    api, ws = Api(), os.environ["PBI_WORKSPACE_ID"]
    ws_name = api.call("GET", f"{FABRIC}/workspaces/{ws}").json()["displayName"]
    targets = resolve_targets(api, ws, items, cfg, a.allow_create)

    # Models first: reports bind to them, and a failed model stops the run before any report changes
    for d in models:
        model_id = publish(api, ws, d, targets[d], definition_parts(d))
        if not a.no_refresh:
            refresh(api, ws, model_id, display_name(d))

    model_ids = workspace_items(api, ws, "SemanticModel")
    for d in reports:
        publish(api, ws, d, targets[d], definition_parts(d, report_pbir(d, ws_name, model_ids)))

    summary(lines + ["", f"Published to workspace **{ws_name}**"])


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # surface a clean error in the Actions log
        print(f"::error::{e}")
        sys.exit(1)
