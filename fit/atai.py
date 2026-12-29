"""Shared by the platform-path scripts: the upload cache, polling, state files.

Every id these scripts create is recorded in fit/out/, keyed by deployment, so a
rerun resumes rather than uploading, optimizing or evaluating twice.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import sys
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
import red_api  # noqa: E402
from red_api import agents_base, api_base, deployment, request, upload_file  # noqa: E402,F401

ROLES = REPO / "data" / "roles"
OUT = REPO / "fit" / "out"
CACHE = OUT / "uploads.json"
TERMINAL = {"completed", "failed", "canceled", "cancelled"}

# The `red` blueprint defaults to window 1024 and step 256: at 1024, incident #1
# yields no shots and 2 of 7 incidents can't reach a fault majority, so every
# request pins the window and step. Window 64, step 1 is the winner of a wider window search.
SEARCH = {"window_size": "64", "step_size": "1", "metric": "cosine,l1,l2,dot", "trials": 4}
# Trials are ranked by fault F1: with one event class, foreground macro-F1.
PRIMARY = "event.foreground_macro_f1"


PROJECT = "RED pump quickstart"
BASE_KEY = "red-pump"            # promoted trials default to <BASE_KEY>-<trial id>, the key fit/test.py chooses


def base_blueprint() -> dict:
    """The quickstart's project and its copy of the canonical `red` blueprint.

    Everything after it lives in the project: an optimization lands in its
    blueprint's project, and so do the blueprints it promotes, their packages,
    deployments and sessions. A deployment needs one, and the canonical `red` is
    outside any, while POST /optimizations takes no project_id. Copying needs no
    admin role. An existing project of that name, and an existing copy under
    BASE_KEY in it, are reused.

    Writes fit/out/project_state.json; returns {project, id, key}.
    """
    path = state_path("project")
    state = load_state(path)
    if "project" not in state:
        found, after = [], ""
        while True:                                  # every page: the cursor is opaque, passed back as is
            page = request("GET", f"{api_base()}/projects?limit=1000{after}")
            found += [p for p in page.get("data", []) if p["name"] == PROJECT]
            if not page.get("has_more"):
                break
            after = f"&after={page['next_cursor']}"
        state["project"] = found[0]["id"] if found else request(
            "POST", f"{api_base()}/projects", body={
                "name": PROJECT, "description": "Rare Event Detection agent on pump breakdowns"})["id"]
        save_state(path, state)
        log(f"project {state['project']} ({PROJECT})")
    if "base" not in state:
        found = [b for b in request("GET", f"{agents_base()}/blueprints?project_id={state['project']}&key={BASE_KEY}")["data"]
                 if b.get("blueprint_key") == BASE_KEY]   # never a blueprint promoted from it
        if found:
            bp = found[0]
            log(f"reusing {BASE_KEY} in {state['project']} ({bp['id']})")
        else:
            bp = request("POST", f"{agents_base()}/blueprints/red/copy",
                         body={"project_id": state["project"], "blueprint_key": BASE_KEY})
            log(f"copied red into {state['project']} as {BASE_KEY} ({bp['id']})")
        state["base"] = {"id": bp["id"], "key": bp["blueprint_key"]}
        save_state(path, state)
    return {"project": state["project"], **state["base"]}


def load_dotenv() -> None:
    """The repo's .env, wherever the script is run from."""
    red_api.load_dotenv(str(REPO / ".env"))


def log(msg: str) -> None:
    print(f"{datetime.datetime.now():%H:%M:%S} {msg}", flush=True)


FREE_TRIAL_HOST = "try.archetypeai.app"


def free_trial() -> bool:
    """True on the free trial: batch jobs on GPU, serving on CPU, 3 jobs at once, each stopped after 2 hours.

    The free trial is its own deployment, so its endpoint's host says so; a free-trial
    key works nowhere else. Its defaults keep every job under the 2 hours."""
    return urllib.parse.urlparse(api_base()).hostname == FREE_TRIAL_HOST


def manifest() -> dict:
    p = ROLES / "manifest.json"
    if not p.exists():
        sys.exit(f"{p} not found -- run prep/build_roles.py and prep/preflight_roles.py")
    return json.loads(p.read_text())


def base_values(m: dict) -> dict:
    return {"timestamp_column": "timestamp", "data_columns": m["channels"],
            "events": m["classes"], "background": m["background"]}


def derive(source: dict, values: dict, key: str, name: str, description: str) -> dict | None:
    """A blueprint that is `source`'s promoted document with `values` changed, created in the
    project: the same fitted classifier (models.classification_head), nothing refitted. Only for
    values the fit doesn't read (output_embeddings). It takes a developer or admin key. None
    where creating is refused (403, as on the free trial), so the caller refits instead. A
    blueprint already made under `key` is reused."""
    project = load_state(state_path("project"))["project"]
    doc = request("GET", f"{agents_base()}/blueprints/{source['id']}")["document"]
    doc = {k: v for k, v in doc.items() if k != "blueprint_id"}
    doc.update(values={**doc["values"], **values}, name=name, description=description)
    found = [bp for bp in request("GET", f"{agents_base()}/blueprints?project_id={project}&key={key}")["data"]
             if bp["blueprint_key"] == key]
    if found:
        bp = request("GET", f"{agents_base()}/blueprints/{found[0]['id']}")      # a list carries no documents
        if any(bp["document"][k] != doc[k] for k in ("models", "values")):
            sys.exit(f"{key} ({bp['id']}) has other values or runs another classifier than {source['key']}: "
                     f"delete it or pick another")
        log(f"reusing {key} ({bp['id']})")
    else:
        try:
            bp = request("POST", f"{agents_base()}/blueprints",
                         body={"blueprint_key": key, "project_id": project, "document": doc})
        except SystemExit as e:
            if "(403)" not in str(e):
                raise
            log(f"creating a blueprint is refused here, refitting instead: {str(e)[:200]}")
            return None
        log(f"created {key} ({bp['id']}): {source['key']}'s classifier, "
            + ", ".join(f"{k} {v}" for k, v in values.items()))
    return {"id": bp["id"], "key": bp["blueprint_key"], "values": {**source["values"], **values}}


def upload_all(paths: list, jobs: int = 4) -> dict:
    """Platform file ids for `paths`, uploading only what the cache doesn't hold."""
    cache = json.loads(CACHE.read_text()) if CACHE.exists() else {}

    def key(p: Path) -> str:
        # by content, so a rebuilt but identical file reuses its upload; file ids
        # from one deployment don't exist on another
        digest = hashlib.sha256(p.read_bytes()).hexdigest()[:16]
        return f"{api_base()}|{p.relative_to(REPO)}|{digest}"

    todo = [p for p in paths if key(p) not in cache]
    if todo:
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        log(f"uploading {len(todo)} of {len(paths)} files "
            f"({sum(p.stat().st_size for p in todo) / 1e6:,.1f} MB)")

        def one(p: Path):
            rel = str(p.relative_to(ROLES if p.is_relative_to(ROLES) else OUT)).replace("/", "__")   # OUT: test pieces
            return key(p), upload_file(str(p), rename=f"red-pump-{rel.replace('.csv', '')}-{stamp}.csv")["file_id"]

        OUT.mkdir(parents=True, exist_ok=True)
        with ThreadPoolExecutor(jobs) as pool:
            for k, fid in pool.map(one, todo):
                cache[k] = fid
                CACHE.write_text(json.dumps(cache, indent=1))  # an interrupted upload resumes
    return {p: cache[key(p)] for p in paths}


def example(name: str, file_id: str, truth: dict) -> dict:
    return {"name": name, "inputs": [{"type": "file", "id": file_id, "format": "csv"}],
            "ground_truth": {"event": truth}}


def constant(cls: str) -> dict:
    return {"from": {"constant": cls}}


# The platform scores each record once: a window answers only for the rows since
# the previous window ended, collapsed by `downsampling`. At step 1 that is one
# row, so majority_vote equals the default last_record; it matters at a coarser
# step. fit/test.py also scores whole-window majorities, as the design rule does.
COLUMN = {"from": {"column": "label"}, "downsampling": "majority_vote"}


def state_path(kind: str) -> Path:
    return OUT / f"{kind}_state.json"


def load_state(path: Path) -> dict:
    state = json.loads(path.read_text()) if path.exists() else {}
    # Compare deployments, not endpoint strings: the same deployment answers on
    # more than one hostname, and renaming it must not invalidate run state.
    was = state.get("endpoint")
    if was and deployment(was) != deployment(api_base()):
        sys.exit(f"{path} is from {was}, not {api_base()}: move it aside")
    check_run_is_yours()
    state["endpoint"] = api_base()
    return state


_RUN_CHECKED = False


def check_run_is_yours() -> None:
    """Exit when fit/out/ records a run in a project this key can't see.

    A clone carries this repo's own run in fit/out/: its project, uploads,
    optimizations and blueprints belong to the account that made them, and
    answer 404 to anyone else's key. Every stage would then resume or reuse
    those ids, so stop before the first one does."""
    global _RUN_CHECKED
    if _RUN_CHECKED:
        return
    _RUN_CHECKED = True
    recorded = state_path("project")
    if not recorded.exists():
        return
    saved = json.loads(recorded.read_text())
    if not saved.get("project") or deployment(saved.get("endpoint", "")) != deployment(api_base()):
        return
    try:
        request("GET", f"{api_base()}/projects/{saved['project']}")
    except SystemExit as e:
        if "(404)" not in str(e):
            raise
        sys.exit(f"fit/out/ records a run in project {saved['project']}, which this API key can't see "
                 "(it is this repo's run, or another account's). Move fit/out/ and eval_out/ aside, "
                 "then rerun: Stage 4 finds or creates your own project.")


def save_state(path: Path, state: dict) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=1))


def wait(kind: str, obj_id: str, every_s: int = 60) -> dict:
    """Poll /agents/<kind>/<id> until terminal."""
    last = None
    while True:
        obj = request("GET", f"{agents_base()}/{kind}/{obj_id}")
        now = (obj["status"], json.dumps(obj.get("progress"), sort_keys=True))
        if now != last:
            log(f"{obj_id}: {obj['status']} {obj.get('progress') or ''}")
            last = now
        if obj["status"] in TERMINAL:
            return obj
        time.sleep(every_s)


def aggregate(report: dict) -> dict:
    t = report["targets"]["event"]
    return {**t["aggregate"], "confusion_matrix": t["confusion_matrix"],
            "class_names": t["class_names"]}
