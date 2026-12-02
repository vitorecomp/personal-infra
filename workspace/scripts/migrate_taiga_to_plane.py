#!/usr/bin/env python3
"""Migrates every Taiga project into a Plane workspace (Plane Cloud or self-hosted), idempotently.

Mapping (Taiga -> Plane):
  project       -> project (identifier derived from the name; private -> secret, public -> public;
                   the Taiga tags are appended to the description)
  sprint        -> cycle (same dates; its stories and tasks are added to it)
  user story    -> work item (status -> state, total points -> estimate point, tags -> labels,
                   assigned -> the token's user, finish date -> completed)
  task          -> sub-work item of its story (tasks without a story become top-level work items)
Every work item ends with a provenance line (Taiga project#ref, created/closed dates, points, sprint),
so nothing is lost even where Plane has no field for it.

Idempotency: every object it creates carries external_source=taiga and an external_id (`project-<id>`,
`sprint-<id>`, `us-<id>`, `task-<id>`), so a re-run finds what exists, fills in what an interrupted run
missed (parents, states, estimate points, cycle membership) and creates nothing twice. Projects it did
not create (e.g. ones made by hand in the Plane UI) are never touched.

Plane refuses new work items in a cycle whose end date has passed, so cycles are created without dates,
filled, and only then given the sprint's real dates.

Configuration (root .env; real environment variables win):
  PLANE_TOKEN           Plane API key (Profile settings -> Personal access tokens), sent as X-API-Key
  PLANE_WORKSPACE_SLUG  the slug in https://app.plane.so/<slug>/
  PLANE_API_URL         default https://api.plane.so (self-hosted: the instance URL)
  TAIGA_URL / TAIGA_ADMIN_* as for .agents/skills/taiga/scripts/taiga_cli.py

`--dry-run` reads both systems (GET only) and prints every write it would make.
"""

from __future__ import annotations

import argparse
import html
import importlib.util
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
TAIGA_SKILL_CLI = REPO_ROOT / ".agents" / "skills" / "taiga" / "scripts" / "taiga_cli.py"
DEFAULT_PLANE_URL = "https://api.plane.so"
SOURCE = "taiga"
ESTIMATE_NAME = "Story points"
USER_AGENT = "personal-infra-taiga-to-plane/1.0"


def load_taiga_module() -> Any:
    spec = importlib.util.spec_from_file_location("taiga_skill_cli", TAIGA_SKILL_CLI)
    if spec is None or spec.loader is None:
        raise SystemExit(f"[error] cannot load {TAIGA_SKILL_CLI}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# Plane REST client
# ---------------------------------------------------------------------------


class PlaneError(RuntimeError):
    def __init__(self, status: int, method: str, path: str, body: Any) -> None:
        self.status, self.body = status, body
        detail = json.dumps(body)[:400] if not isinstance(body, str) else body[:400]
        super().__init__(f"{method} {path} -> HTTP {status}: {detail}")


class PlaneClient:
    """Zero-dependency Plane API client: X-API-Key auth, cursor pagination, 429/5xx retries."""

    def __init__(self, base_url: str, token: str, workspace: str, dry_run: bool) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.workspace = workspace
        self.dry_run = dry_run
        self.writes = 0

    def v1(self, suffix: str) -> str:
        return f"/api/v1/workspaces/{self.workspace}/{suffix.lstrip('/')}"

    def v2(self, suffix: str) -> str:
        return f"/api/v2/workspaces/{self.workspace}/{suffix.lstrip('/')}"

    def request(self, method: str, path: str, payload: Any = None, query: dict[str, Any] | None = None) -> Any:
        url = self.base_url + path
        if query:
            url += "?" + urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
        body = json.dumps(payload).encode() if payload is not None else None
        headers = {"X-API-Key": self.token, "Accept": "application/json", "User-Agent": USER_AGENT}
        if body is not None:
            headers["Content-Type"] = "application/json"
        for attempt in range(1, 8):
            req = urllib.request.Request(url, data=body, method=method, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    raw = resp.read().decode("utf-8", "replace")
                    return json.loads(raw) if raw.strip() else {}
            except urllib.error.HTTPError as err:
                raw = err.read().decode("utf-8", "replace")
                try:
                    parsed: Any = json.loads(raw) if raw.strip() else {}
                except ValueError:
                    parsed = raw
                if err.code == 429 or err.code >= 500:
                    wait = self._retry_after(err, attempt)
                    print(f"  [wait] {method} {path} -> HTTP {err.code}; retrying in {wait:.0f}s", file=sys.stderr)
                    time.sleep(wait)
                    continue
                raise PlaneError(err.code, method, path, parsed) from None
            except (urllib.error.URLError, TimeoutError, ConnectionError) as err:
                wait = min(60.0, 2.0 ** attempt)
                print(f"  [wait] {method} {path}: {err}; retrying in {wait:.0f}s", file=sys.stderr)
                time.sleep(wait)
        raise PlaneError(0, method, path, "gave up after repeated 429/5xx/network errors")

    @staticmethod
    def _retry_after(err: urllib.error.HTTPError, attempt: int) -> float:
        retry_after = err.headers.get("Retry-After") if err.headers else None
        if retry_after and retry_after.strip().isdigit():
            return max(1.0, float(retry_after))
        reset = err.headers.get("X-RateLimit-Reset") if err.headers else None
        if reset and reset.strip().isdigit():
            return min(65.0, max(1.0, float(reset) - time.time() + 1))
        return min(60.0, 2.0 ** attempt)

    def get(self, path: str, **query: Any) -> Any:
        return self.request("GET", path, query=query or None)

    def list_all(self, path: str, **query: Any) -> list[dict[str, Any]]:
        """Follows v1 cursor pagination ({results, next_cursor}, per_page max 100) and v2 offset
        pagination ({data, next: <url>}); also accepts plain-list responses."""
        items: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            data = self.get(path, per_page=100, cursor=cursor, **query)
            if isinstance(data, list):
                return items + data
            if "data" in data:  # v2
                items.extend(data.get("data") or [])
                nxt = data.get("next")
                if not nxt:
                    return items
                parsed = urllib.parse.urlparse(nxt)
                path, query = parsed.path, dict(urllib.parse.parse_qsl(parsed.query))
                query.pop("per_page", None)
                continue
            items.extend(data.get("results") or [])
            cursor = data.get("next_cursor")
            if not data.get("next_page_results") or not cursor:
                return items

    def write(self, method: str, path: str, payload: Any, what: str) -> dict[str, Any] | None:
        """POST/PATCH unless --dry-run. A 409 that names an existing object id resolves to that object."""
        if self.dry_run:
            print(f"  [dry-run] {what}")
            return None
        self.writes += 1
        try:
            result = self.request(method, path, payload)
        except PlaneError as err:
            if err.status == 409 and isinstance(err.body, dict) and err.body.get("id"):
                print(f"  [ok] {what}: already exists ({err.body['id']})")
                return {"id": err.body["id"], "_conflict": True}
            raise
        print(f"  [ok] {what}")
        return result if isinstance(result, dict) else {}


# ---------------------------------------------------------------------------
# Taiga snapshot
# ---------------------------------------------------------------------------


@dataclass
class TaigaProject:
    data: dict[str, Any]
    us_statuses: dict[int, dict[str, Any]] = field(default_factory=dict)
    task_statuses: dict[int, dict[str, Any]] = field(default_factory=dict)
    sprints: list[dict[str, Any]] = field(default_factory=list)
    stories: list[dict[str, Any]] = field(default_factory=list)
    tasks: list[dict[str, Any]] = field(default_factory=list)

    @property
    def id(self) -> int:
        return int(self.data["id"])

    @property
    def slug(self) -> str:
        return str(self.data["slug"])


def taiga_get(client: Any, path: str) -> Any:
    status, data = client.request("GET", path)
    if status != 200:
        raise SystemExit(f"[error] Taiga GET {path} -> HTTP {status}")
    return data


def load_taiga(client: Any, only: set[str]) -> list[TaigaProject]:
    projects = [p for p in taiga_get(client, "/api/v1/projects") if isinstance(p, dict)]
    if only:
        projects = [p for p in projects if {str(p["slug"]).lower(), str(p["name"]).lower(), str(p["id"])} & only]
        missing = only - {k for p in projects for k in (str(p["slug"]).lower(), str(p["name"]).lower(), str(p["id"]))}
        if missing:
            raise SystemExit(f"[error] Taiga projects not found: {', '.join(sorted(missing))}")
    snapshot = {int(p["id"]): TaigaProject(p) for p in projects}
    for sprint in taiga_get(client, "/api/v1/milestones"):
        if sprint.get("project") in snapshot:
            snapshot[sprint["project"]].sprints.append(sprint)
    for story in taiga_get(client, "/api/v1/userstories"):
        if story.get("project") in snapshot:
            snapshot[story["project"]].stories.append(taiga_get(client, f"/api/v1/userstories/{story['id']}"))
    for task in taiga_get(client, "/api/v1/tasks"):
        if task.get("project") in snapshot:
            snapshot[task["project"]].tasks.append(taiga_get(client, f"/api/v1/tasks/{task['id']}"))
    for proj in snapshot.values():
        if proj.stories or proj.tasks:  # statuses only matter where there are items
            detail = taiga_get(client, f"/api/v1/projects/{proj.id}")
            proj.us_statuses = {s["id"]: s for s in detail.get("us_statuses", [])}
            proj.task_statuses = {s["id"]: s for s in detail.get("task_statuses", [])}
        proj.sprints.sort(key=lambda s: (s.get("estimated_start") or "", s["id"]))
        proj.stories.sort(key=lambda s: (s.get("ref") or 0))
        proj.tasks.sort(key=lambda t: (t.get("ref") or 0))
    # Taiga's order (most recent GitHub commit first, kept by enroll_taiga_projects.py).
    return sorted(snapshot.values(), key=lambda p: (p.data.get("order") is None, p.data.get("order") or 0, p.slug))


# ---------------------------------------------------------------------------
# Mapping helpers
# ---------------------------------------------------------------------------


def make_identifier(name: str, taken: set[str]) -> str:
    """Short uppercase project key: the whole name when it fits in 8 chars, else e.g. personal-infra -> PERI."""
    words = [w for w in re.split(r"[^A-Za-z0-9]+", name) if w]
    joined = "".join(words).upper()
    if len(joined) <= 8:
        base = joined
    elif len(words) > 1:
        base = (words[0][:3] + "".join(w[0] for w in words[1:])).upper()[:8]
    else:
        base = joined[:6]
    base = base or "PRJ"
    candidate, n = base, 2
    while candidate in taken:
        suffix = str(n)
        candidate = base[: 10 - len(suffix)] + suffix
        n += 1
    taken.add(candidate)
    return candidate


def points_label(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else f"{value:g}"


def tag_names(raw: Any) -> list[str]:
    names: list[str] = []
    for tag in raw or []:
        name = tag[0] if isinstance(tag, (list, tuple)) and tag else tag
        if isinstance(name, str) and name.strip():
            names.append(name.strip())
    return names


def tag_colors(raw: Any) -> dict[str, str]:
    colors: dict[str, str] = {}
    for tag in raw or []:
        if isinstance(tag, (list, tuple)) and len(tag) > 1 and isinstance(tag[1], str) and tag[1].startswith("#"):
            colors[tag[0]] = tag[1]
    return colors


def day(value: str | None) -> str | None:
    return value[:10] if value else None


def description_html(item: dict[str, Any], kind: str, proj: TaigaProject, extra: list[str]) -> str:
    body = (item.get("description_html") or "").strip()
    if not body and (item.get("description") or "").strip():
        body = "<p>" + html.escape(item["description"]).replace("\n", "<br>") + "</p>"
    facts = [f"Migrated from Taiga {proj.slug}#{item.get('ref')} ({kind})", f"created {day(item.get('created_date'))}"]
    closed = item.get("finish_date") or item.get("finished_date")
    if item.get("is_closed") and closed:
        facts.append(f"closed {day(closed)}")
    facts.extend(extra)
    blocked = (item.get("blocked_note") or "").strip()
    if item.get("is_blocked"):
        facts.append("blocked" + (f": {blocked}" if blocked else ""))
    footer = "<p><em>" + html.escape("; ".join(facts)) + "</em></p>"
    return (body + "\n" if body else "") + footer


# ---------------------------------------------------------------------------
# Migration
# ---------------------------------------------------------------------------


@dataclass
class Stats:
    created: dict[str, int] = field(default_factory=dict)
    existing: dict[str, int] = field(default_factory=dict)
    updated: dict[str, int] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    def bump(self, bucket: dict[str, int], kind: str) -> None:
        bucket[kind] = bucket.get(kind, 0) + 1


class ProjectMigration:
    def __init__(self, plane: PlaneClient, me: str, stats: Stats) -> None:
        self.plane = plane
        self.me = me
        self.stats = stats
        self.dry_run = plane.dry_run
        self.pid = ""  # Plane project id ("" while a dry run plans a project that does not exist yet)
        self.states: list[dict[str, Any]] = []
        self.labels: dict[str, str] = {}
        self.items: dict[str, dict[str, Any]] = {}
        self.points: dict[str, str] = {}

    # -- project ----------------------------------------------------------------
    def ensure_project(self, proj: TaigaProject, existing: dict[str, Any] | None, taken: set[str]) -> bool:
        if existing:
            self.pid = existing["id"]
            self.stats.bump(self.stats.existing, "project")
            print(f"[project] {proj.data['name']} -> {existing.get('identifier')} (exists)")
            return True
        desc = (proj.data.get("description") or "").strip()
        tags = tag_names(proj.data.get("tags"))
        if tags:
            desc += ("\n\n" if desc else "") + "Tags: " + ", ".join(tags)
        payload: dict[str, Any] = {
            "name": proj.data["name"][:255],
            "description": desc,
            "network": 0 if proj.data.get("is_private", True) else 2,
            "project_lead": self.me,
            "cycle_view": True,
            "module_view": True,
            "external_source": SOURCE,
            "external_id": f"project-{proj.id}",
        }
        for _ in range(5):
            payload["identifier"] = make_identifier(proj.data["name"], taken)
            print(f"[project] {proj.data['name']} -> {payload['identifier']} (new)")
            try:
                created = self.plane.write("POST", self.plane.v1("projects/"), payload, f"create project {payload['identifier']}")
            except PlaneError as err:
                if err.status in (400, 409) and "identifier" in json.dumps(err.body).lower():
                    print(f"  [warn] identifier {payload['identifier']} is taken in Plane; trying another")
                    continue
                raise
            self.stats.bump(self.stats.created, "project")
            self.pid = (created or {}).get("id", "")
            return True
        self.stats.errors.append(f"{proj.slug}: no free project identifier")
        return False

    def load_plane_state(self) -> None:
        if not self.pid:
            return
        base = f"projects/{self.pid}/"
        self.states = self.plane.list_all(self.plane.v1(base + "states/"))
        self.labels = {l["name"].lower(): l["id"] for l in self.plane.list_all(self.plane.v1(base + "labels/"))}
        for item in self.plane.list_all(self.plane.v1(base + "work-items/"), external_source=SOURCE):
            if item.get("external_source") == SOURCE and item.get("external_id"):
                self.items[item["external_id"]] = item

    # -- states / labels / estimates ---------------------------------------------
    def _state_in_group(self, group: str) -> str | None:
        candidates = sorted((s for s in self.states if s.get("group") == group), key=lambda s: s.get("sequence") or 0)
        default = [s for s in candidates if s.get("default")]
        chosen = (default or candidates or [None])[0]
        return chosen["id"] if chosen else None

    def state_for(self, status: dict[str, Any] | None, item: dict[str, Any], in_sprint: bool) -> str | None:
        name = str((status or {}).get("name") or "").strip()
        lowered = name.lower()
        if item.get("is_closed") or (status or {}).get("is_closed"):
            group = "cancelled" if (status or {}).get("is_archived") or lowered in ("archived", "rejected") else "completed"
            return self._state_in_group(group) or self._ensure_state(name or "Done", group, status)
        for state in self.states:  # a same-named open state wins (e.g. one created by an earlier run)
            if state.get("name", "").lower() == lowered and state.get("group") not in ("completed", "cancelled"):
                return state["id"]
        if "progress" in lowered:
            return self._state_in_group("started")
        if lowered == "new":
            return self._state_in_group("unstarted" if in_sprint else "backlog")
        if lowered == "ready":
            return self._state_in_group("unstarted")
        group = "started" if "test" in lowered else "unstarted"
        return self._ensure_state(name or "Todo", group, status)

    def _ensure_state(self, name: str, group: str, status: dict[str, Any] | None) -> str | None:
        for state in self.states:
            if state.get("name", "").lower() == name.lower():
                return state["id"]
        payload = {"name": name, "group": group, "color": (status or {}).get("color") or "#70728F"}
        created = self.plane.write("POST", self.plane.v1(f"projects/{self.pid}/states/"), payload, f"create state {name!r} ({group})")
        self.stats.bump(self.stats.created, "state")
        state = {"id": (created or {}).get("id"), "name": name, "group": group}
        self.states.append(state)
        return state["id"]

    def label_ids(self, raw_tags: Any) -> list[str]:
        ids: list[str] = []
        colors = tag_colors(raw_tags)
        for name in tag_names(raw_tags):
            if name.lower() not in self.labels:
                payload = {"name": name, "color": colors.get(name) or "#6b7280"}
                created = self.plane.write("POST", self.plane.v1(f"projects/{self.pid}/labels/"), payload, f"create label {name!r}")
                self.stats.bump(self.stats.created, "label")
                self.labels[name.lower()] = (created or {}).get("id") or ""
            if self.labels[name.lower()]:
                ids.append(self.labels[name.lower()])
        return ids

    def ensure_estimate(self, proj: TaigaProject, project: dict[str, Any] | None) -> None:
        """One 'Story points' estimate per project holding the Taiga point values its stories use."""
        values = sorted({float(s["total_points"]) for s in proj.stories if s.get("total_points") is not None})
        if not values:
            return
        if not self.pid:
            print(f"  [dry-run] create estimate {ESTIMATE_NAME!r} with points {', '.join(points_label(v) for v in values)}")
            return
        base = self.plane.v2(f"projects/{self.pid}/estimates/")
        try:
            estimates = self.plane.list_all(base)
            estimate = next((e for e in estimates if e.get("external_id") == f"points-{proj.id}" or e.get("name") == ESTIMATE_NAME), None)
            if not estimate:
                estimate = self.plane.write("POST", base, {"name": ESTIMATE_NAME, "type": "points", "external_source": SOURCE,
                                                            "external_id": f"points-{proj.id}"}, f"create estimate {ESTIMATE_NAME!r}")
                self.stats.bump(self.stats.created, "estimate")
            if not estimate or not estimate.get("id"):
                return
            points_path = f"{base}{estimate['id']}/points/"
            existing = {p["value"]: p for p in self.plane.list_all(points_path)}
            next_key = max([int(p.get("key") or 0) for p in existing.values()] + [0]) + 1
            for value in values:
                label = points_label(value)
                if label not in existing:
                    created = self.plane.write("POST", points_path, {"value": label, "key": next_key}, f"create estimate point {label}")
                    next_key += 1
                    existing[label] = created or {}
                self.points[label] = existing[label].get("id") or ""
            if (project or {}).get("estimate") != estimate["id"]:
                self.plane.write("PATCH", self.plane.v1(f"projects/{self.pid}/"), {"estimate": estimate["id"]}, "use the estimate in the project")
        except PlaneError as err:
            if err.status in (402, 403, 404):
                print(f"  [warn] estimates unavailable ({err.status}); points stay in each work item's provenance line")
                self.points = {}
                return
            raise

    # -- cycles ------------------------------------------------------------------
    def ensure_cycles(self, proj: TaigaProject) -> dict[int, dict[str, Any]]:
        cycles: dict[int, dict[str, Any]] = {}
        if not proj.sprints:
            return cycles
        existing = {}
        if self.pid:
            for c in self.plane.list_all(self.plane.v1(f"projects/{self.pid}/cycles/")):
                if c.get("external_source") == SOURCE:
                    existing[c.get("external_id")] = c
        for sprint in proj.sprints:
            ext = f"sprint-{sprint['id']}"
            if ext in existing:
                cycles[sprint["id"]] = existing[ext]
                self.stats.bump(self.stats.existing, "cycle")
                continue
            payload = {
                "name": sprint["name"],
                "description": f"Taiga sprint {sprint['name']} ({sprint.get('estimated_start')} -> {sprint.get('estimated_finish')}"
                               + (", closed" if sprint.get("closed") else "") + ")",
                "owned_by": self.me,
                "project_id": self.pid,  # the API rejects cycles without it, despite the URL
                "external_source": SOURCE,
                "external_id": ext,
            }  # dates come last (set_cycle_dates): Plane refuses new items in a cycle that already ended
            created = self.plane.write("POST", self.plane.v1(f"projects/{self.pid}/cycles/"), payload, f"create cycle {sprint['name']!r}")
            self.stats.bump(self.stats.created, "cycle")
            cycles[sprint["id"]] = created or {"id": None}
        return cycles

    def fill_cycle(self, cycle: dict[str, Any], sprint: dict[str, Any], plane_ids: list[str]) -> None:
        if not plane_ids:
            return
        cid = cycle.get("id")
        present: set[str] = set()
        if cid and not cycle.get("_conflict") and self.pid:
            for row in self.plane.list_all(self.plane.v1(f"projects/{self.pid}/cycles/{cid}/cycle-issues/")):
                present.add(str(row.get("issue") or row.get("id")))
        missing = [i for i in plane_ids if i and i not in present] if cid else plane_ids
        if not missing:
            return
        ended = cycle.get("end_date") and str(cycle["end_date"])[:10] < time.strftime("%Y-%m-%d")
        if ended:
            self.stats.errors.append(f"cycle {sprint['name']!r} already ended in Plane; add {len(missing)} work item(s) by hand")
            return
        self.plane.write("POST", self.plane.v1(f"projects/{self.pid}/cycles/{cid}/cycle-issues/"), {"issues": missing},
                         f"add {len(missing)} work item(s) to cycle {sprint['name']!r}")

    def set_cycle_dates(self, cycle: dict[str, Any], sprint: dict[str, Any]) -> None:
        start, end = sprint.get("estimated_start"), sprint.get("estimated_finish")
        if not (start and end) or (str(cycle.get("start_date") or "")[:10] == start and str(cycle.get("end_date") or "")[:10] == end):
            return
        self.plane.write("PATCH", self.plane.v1(f"projects/{self.pid}/cycles/{cycle.get('id')}/"),
                         {"start_date": start, "end_date": end}, f"set cycle {sprint['name']!r} dates {start} -> {end}")
        self.stats.bump(self.stats.updated, "cycle")

    # -- work items --------------------------------------------------------------
    def ensure_item(self, ext: str, payload: dict[str, Any], label: str) -> str:
        existing = self.items.get(ext)
        if existing:
            self.stats.bump(self.stats.existing, "work item")
            drift = {k: v for k, v in payload.items()
                     if k in ("state", "parent", "estimate_point") and v and existing.get(k) != v}
            if drift:
                self.plane.write("PATCH", self.plane.v1(f"projects/{self.pid}/work-items/{existing['id']}/"), drift,
                                 f"update {label} ({', '.join(drift)})")
                self.stats.bump(self.stats.updated, "work item")
            return existing["id"]
        created = self.plane.write("POST", self.plane.v1(f"projects/{self.pid}/work-items/"), payload, f"create {label}")
        self.stats.bump(self.stats.created, "work item")
        item_id = (created or {}).get("id") or ""
        if item_id:
            self.items[ext] = {"id": item_id, **payload}
        return item_id

    def item_payload(self, item: dict[str, Any], kind: str, proj: TaigaProject, status: dict[str, Any] | None,
                     sprint_names: dict[int, str]) -> dict[str, Any]:
        in_sprint = bool(item.get("milestone"))
        extra: list[str] = []
        points = item.get("total_points")
        if points is not None:
            extra.append(f"{points_label(float(points))} points")
        if in_sprint:
            extra.append(f"sprint {sprint_names.get(item['milestone'], item['milestone'])}")
        payload: dict[str, Any] = {
            "name": (item.get("subject") or f"Taiga {kind} {item.get('ref')}")[:255],
            "description_html": description_html(item, kind, proj, extra),
            "priority": "none",
            "external_source": SOURCE,
            "external_id": f"{'us' if kind == 'user story' else 'task'}-{item['id']}",
        }
        state = self.state_for(status, item, in_sprint)
        if state:
            payload["state"] = state
        labels = self.label_ids(item.get("tags"))
        if labels:
            payload["labels"] = labels
        if item.get("assigned_to") or item.get("assigned_users"):
            payload["assignees"] = [self.me]
        if item.get("due_date"):
            payload["target_date"] = item["due_date"]
        if points is not None and self.points.get(points_label(float(points))):
            payload["estimate_point"] = self.points[points_label(float(points))]
        closed = item.get("finish_date") or item.get("finished_date")
        if item.get("is_closed") and closed:
            payload["completed_at"] = closed
        return payload

    def migrate(self, proj: TaigaProject, existing: dict[str, Any] | None, taken: set[str]) -> None:
        if not self.ensure_project(proj, existing, taken):
            return
        if not (proj.stories or proj.tasks or proj.sprints):
            return
        self.load_plane_state()
        if not self.pid:  # dry run of a new project: assume Plane's default states
            self.states = [{"id": f"<{g}>", "name": g, "group": g, "sequence": i}
                           for i, g in enumerate(("backlog", "unstarted", "started", "completed", "cancelled"))]
        self.ensure_estimate(proj, existing)
        cycles = self.ensure_cycles(proj)
        sprint_names = {s["id"]: s["name"] for s in proj.sprints}
        members: dict[int, list[str]] = {s["id"]: [] for s in proj.sprints}
        story_ids: dict[int, str] = {}
        for story in proj.stories:
            payload = self.item_payload(story, "user story", proj, proj.us_statuses.get(story.get("status")), sprint_names)
            plane_id = self.ensure_item(payload["external_id"], payload, f"work item {proj.slug}#{story['ref']} {story['subject'][:50]!r}")
            story_ids[story["id"]] = plane_id
            if story.get("milestone") in members:
                members[story["milestone"]].append(plane_id)
        for task in proj.tasks:
            payload = self.item_payload(task, "task", proj, proj.task_statuses.get(task.get("status")), sprint_names)
            parent = story_ids.get(task.get("user_story")) if task.get("user_story") else None
            if parent:
                payload["parent"] = parent
            elif task.get("user_story") and self.dry_run:
                payload["parent"] = f"<us-{task['user_story']}>"
            plane_id = self.ensure_item(payload["external_id"], payload,
                                        f"{'sub-' if task.get('user_story') else ''}work item {proj.slug}#{task['ref']} {task['subject'][:50]!r}")
            if task.get("milestone") in members:
                members[task["milestone"]].append(plane_id)
        for sprint in proj.sprints:
            cycle = cycles.get(sprint["id"]) or {}
            if self.dry_run and not cycle.get("id"):
                if members[sprint["id"]]:
                    print(f"  [dry-run] add {len(members[sprint['id']])} work item(s) to cycle {sprint['name']!r}")
                print(f"  [dry-run] set cycle {sprint['name']!r} dates {sprint.get('estimated_start')} -> {sprint.get('estimated_finish')}")
                continue
            self.fill_cycle(cycle, sprint, members[sprint["id"]])
            self.set_cycle_dates(cycle, sprint)


def main() -> int:
    parser = argparse.ArgumentParser(description="Idempotently migrate every Taiga project into a Plane workspace.")
    parser.add_argument("--dry-run", action="store_true", help="Read both systems and print every write without making it")
    parser.add_argument("--project", action="append", default=[], metavar="SLUG",
                        help="Only migrate this Taiga project (slug, name or id); repeatable")
    parser.add_argument("--workspace", default=None, help="Plane workspace slug (default: PLANE_WORKSPACE_SLUG)")
    parser.add_argument("--plane-url", default=None, help=f"Plane API base URL (default: PLANE_API_URL or {DEFAULT_PLANE_URL})")
    args = parser.parse_args()

    taiga = load_taiga_module()
    taiga.load_env_file(taiga.resolve_env_file([]))
    taiga.load_env_file(REPO_ROOT / ".env")
    token = os.environ.get("PLANE_TOKEN", "").strip()
    workspace = (args.workspace or os.environ.get("PLANE_WORKSPACE_SLUG", "")).strip()
    plane_url = (args.plane_url or os.environ.get("PLANE_API_URL") or DEFAULT_PLANE_URL).strip()
    if not token or not workspace:
        raise SystemExit("[error] Set PLANE_TOKEN and PLANE_WORKSPACE_SLUG in the root .env (see .env.example)")
    taiga_url = os.environ.get("TAIGA_URL") or (f"https://{os.environ['TAIGA_DOMAIN']}" if os.environ.get("TAIGA_DOMAIN") else "")
    tclient = taiga.TaigaClient(
        taiga_url=taiga_url or taiga.DEFAULT_TAIGA_URL,
        username=os.environ.get("TAIGA_ADMIN_USER", taiga.DEFAULT_ADMIN_USER),
        email=os.environ.get("TAIGA_ADMIN_EMAIL", ""),
        password=os.environ.get("TAIGA_ADMIN_PASSWORD", ""),
        auth_token=os.environ.get("TAIGA_AUTH_TOKEN", ""),
    )
    plane = PlaneClient(plane_url, token, workspace, args.dry_run)

    print(f"[taiga] reading {taiga_url} ...")
    projects = load_taiga(tclient, {p.lower() for p in args.project})
    print(f"[taiga] {len(projects)} project(s), {sum(len(p.sprints) for p in projects)} sprint(s), "
          f"{sum(len(p.stories) for p in projects)} user stor(ies), {sum(len(p.tasks) for p in projects)} task(s)")
    me = plane.get("/api/v1/users/me/")["id"]
    plane_projects = plane.list_all(plane.v1("projects/"))
    by_ext = {p.get("external_id"): p for p in plane_projects if p.get("external_source") == SOURCE}
    taken = {str(p.get("identifier") or "").upper() for p in plane_projects}
    print(f"[plane] workspace {workspace}: {len(plane_projects)} project(s) ({len(by_ext)} from Taiga)\n")

    stats = Stats()
    for proj in projects:
        migration = ProjectMigration(plane, me, stats)
        try:
            migration.migrate(proj, by_ext.get(f"project-{proj.id}"), taken)
        except PlaneError as err:
            stats.errors.append(f"{proj.slug}: {err}")
            print(f"  [error] {err}", file=sys.stderr)

    def fmt(bucket: dict[str, int]) -> str:
        return ", ".join(f"{v} {k}" for k, v in sorted(bucket.items())) or "nothing"

    verb = "would create" if args.dry_run else "created"
    print(f"\n[summary] {verb}: {fmt(stats.created)}; already there: {fmt(stats.existing)}; "
          f"{'would update' if args.dry_run else 'updated'}: {fmt(stats.updated)}")
    for err in stats.errors:
        print(f"[error] {err}", file=sys.stderr)
    return 1 if stats.errors else 0


if __name__ == "__main__":
    sys.exit(main())
