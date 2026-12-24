"""Read-only thinking and placement trail for the desktop.

The browser receives host names, a short thought, and the broker result.
It does not receive prompts, paths, commands, or editor session text.
"""
import json
import os
import re
import time

from . import store

HOST = re.compile(r"^[a-z][a-z0-9-]{0,40}$")
RESULTS = {"admitted", "refused", "unused"}
SOURCES = {"model", "rules"}
BLOCKED = {"wait", "return_to_planner"}
OPEN = {"queued", "reserved", "running", "staging", "collecting", "cancelling"}
PRIVATE = ("/users", "/volumes", "/tmp", "`", "$(", "python -c", "sudo ", "ssh ", "&&")


def clean_thought(value):
    """One short sentence the model wrote. Drop anything that looks like a command or a path."""
    if not isinstance(value, str):
        return ""
    text = " ".join(value.replace("\x00", " ").split())
    if len(text) > 400:
        text = text[:400].rsplit(" ", 1)[0]
    if not text or any(mark in text.lower() for mark in PRIVATE):
        return ""
    return text


def _host(value):
    return value if isinstance(value, str) and HOST.fullmatch(value) else None


def project_direction(spec):
    """Allowlist a directed placement. A missing model record stays None."""
    if not isinstance(spec, dict):
        return None
    raw = spec.get("directionDecision") if isinstance(spec.get("directionDecision"), dict) else {}
    intent = spec.get("placementIntent") if isinstance(spec.get("placementIntent"), dict) else {}
    trace = spec.get("placementTrace") if isinstance(spec.get("placementTrace"), list) else []
    if not raw and not intent and not trace:
        return None
    considered = []
    for item in trace[:8]:
        if not isinstance(item, dict):
            continue
        host, result = _host(item.get("host")), item.get("result")
        if not host or result not in RESULTS:
            continue
        reason = item.get("reason") if isinstance(item.get("reason"), str) else ""
        considered.append({"host": host, "result": result, "reason": " ".join(reason.split())[:160]})
    source = intent.get("source") if intent.get("source") in SOURCES else None
    if source is None and raw.get("source") in SOURCES:
        source = raw["source"]
    reason = raw.get("reason")
    reason = " ".join(str(reason).split())[:160] if isinstance(reason, str) and reason else None
    preferred = _host(intent.get("preferred_host"))
    fallbacks = []
    for host in intent.get("allowed_fallbacks") or []:
        name = _host(host)
        if name and name != preferred and name not in fallbacks:
            fallbacks.append(name)
        if len(fallbacks) == 6:
            break
    return {"attempted": raw.get("attempted") is True, "succeeded": raw.get("succeeded") is True,
            "reason": reason, "rulesOnly": raw.get("rulesOnly") is True or source == "rules",
            "source": source, "preferredHost": preferred, "fallbacks": fallbacks,
            "ifBlocked": intent.get("if_blocked") if intent.get("if_blocked") in BLOCKED else None,
            "why": clean_thought(raw.get("why") or intent.get("why") or ""), "considered": considered}


def _considered(task, direction):
    if direction.get("considered"):
        return direction["considered"]
    rows = []
    for alt in (task.get("alternatives") or [])[:8]:
        if not isinstance(alt, dict):
            continue
        blockers = [str(item) for item in (alt.get("blockers") or [])[:4]]
        chosen = bool(alt.get("selected") or alt.get("host") == task.get("host"))
        rows.append({"host": alt.get("host"), "result": "admitted" if chosen else ("refused" if blockers else "unused"),
                     "reason": ", ".join(blockers) or ("selected" if chosen else "eligible")})
    return rows


def from_task(task, hide_notes=False):
    if not isinstance(task, dict) or not task.get("id"):
        return None
    direction = task.get("direction") if isinstance(task.get("direction"), dict) else {}
    alternatives = task.get("alternatives") if isinstance(task.get("alternatives"), list) else []
    selected = next((alt.get("host") for alt in alternatives if isinstance(alt, dict) and alt.get("selected")), None)
    selected = selected or task.get("host")
    advised = any(isinstance(alt, dict) and alt.get("adviser") for alt in alternatives)
    source = direction.get("source") or ("model" if advised else "rules")
    if source not in SOURCES:
        source = "rules"
    # The exact fallback flag belongs to a directed run whose model was absent or failed.
    rules_only = bool(direction) and (direction.get("rulesOnly") is True or direction.get("reason") == "rules-only fallback"
                                      or direction.get("source") == "rules")
    if direction.get("source") == "model" and direction.get("rulesOnly") is not True:
        rules_only = False
    note = task.get("explanation") or task.get("reason") or ""
    return {"id": str(task["id"])[:64], "at": task.get("updated") or task.get("decidedAt") or task.get("created") or 0,
            "project": task.get("project") or "Work", "state": task.get("state") or "", "kind": "placement",
            "source": source, "rulesOnly": rules_only,
            "thinking": "" if hide_notes else clean_thought(direction.get("why") or ""),
            "explanation": "" if hide_notes else clean_thought(" ".join(str(note).split())),
            "preferredHost": direction.get("preferredHost") or selected, "fallbacks": direction.get("fallbacks") or [],
            "selected": selected, "ifBlocked": direction.get("ifBlocked"),
            "inference": {"attempted": direction.get("attempted") is True,
                          "succeeded": direction.get("succeeded") is True,
                          "reason": direction.get("reason")} if direction else None,
            "considered": _considered(task, direction), "open": task.get("state") in OPEN, "steps": []}


def from_plan(result):
    """A preview worth keeping. The user's brief is not stored."""
    steps = []
    for step in (result.get("steps") or [])[:8]:
        if not isinstance(step, dict):
            continue
        place = step.get("placement") if isinstance(step.get("placement"), dict) else {}
        host = place.get("selected") if isinstance(place.get("selected"), str) else None
        steps.append({"name": str(step.get("name") or step.get("id") or "Step")[:80], "host": host,
                      "explanation": clean_thought(place.get("explanation") or "")})
    planner = result.get("planner") or "rules"
    waiting = planner == "waiting"
    model = planner not in ("rules", None, "", "waiting")
    notes = " ".join(item for item in (result.get("notes") or []) if isinstance(item, str))
    if waiting:
        reason = clean_thought(notes) or "The model is unavailable. Nothing was placed."
    elif model:
        reason = None
    else:
        reason = "rules-only fallback"
    return {"kind": "plan", "id": "plan-%d" % int(result.get("at") or 0), "at": result.get("at") or time.time(),
            "project": "Plan preview", "state": "preview", "source": "model" if model or waiting else "rules",
            "rulesOnly": not model and not waiting, "thinking": clean_thought(result.get("thinking") or ""),
            "planner": "waiting" if waiting else ("rules" if not model else str(planner)[:80]),
            "steps": steps, "open": False, "considered": [],
            "preferredHost": next((step["host"] for step in steps if step.get("host")), None),
            "fallbacks": [], "selected": None, "explanation": clean_thought(notes),
            "inference": {"attempted": model or waiting,
                          "succeeded": bool(model and (result.get("thinking") or steps)),
                          "reason": reason}}


def remember_choice(identity, picked):
    """Remember which machine the model named. The planner key is not stored."""
    from .settings import home, private
    if not isinstance(identity, str) or not re.fullmatch(r"[0-9a-f]{16}", identity):
        raise ValueError("Use a sixteen-character lowercase hexadecimal request ID")
    host = picked.get("host") if isinstance(picked, dict) else None
    if not _host(host):
        raise ValueError("The model named a machine that cannot take this job.")
    folder = private(home() / "choices")
    path = folder / f"{identity}.json"
    body = {"model": str(picked.get("model") or "")[:80], "host": host,
            "why": clean_thought(picked.get("why") if isinstance(picked.get("why"), str) else "")}
    others = [name for name in picked.get("others") or [] if _host(name) and name != host]
    if others:
        body["others"] = others[:6]
    raw = json.dumps(body, ensure_ascii=True, allow_nan=False).encode("ascii")
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(descriptor, raw)
    finally:
        os.close(descriptor)
    os.chmod(path, 0o600)
    return body


def remembered_choice(identity):
    """The model choice for one request, or nothing when the file is absent or unusable."""
    from .settings import home
    if not isinstance(identity, str) or not re.fullmatch(r"[0-9a-f]{16}", identity):
        return None
    path = home() / "choices" / f"{identity}.json"
    try:
        data = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return None
    host = _host(data.get("host")) if isinstance(data, dict) else None
    if not host:
        return None
    model_name = data.get("model") if isinstance(data.get("model"), str) else ""
    why = clean_thought(data.get("why") if isinstance(data.get("why"), str) else "")
    others = data.get("others") if isinstance(data.get("others"), list) else []
    return {"model": model_name[:80], "host": host, "why": why, "others": [h for h in others if _host(h)][:6]}


def remember(db, record):
    if not isinstance(record, dict) or record.get("kind") != "plan":
        return
    db.execute("INSERT INTO event(at,task,kind,detail) VALUES(?,?,?,?)",
               (record.get("at") or time.time(), None, "thought",
                json.dumps(record, sort_keys=True, separators=(",", ":"), allow_nan=False)[:3500]))


def recent(limit=40):
    try:
        db = store.connect()
    except (OSError, ValueError):
        return []
    try:
        found = []
        rows = db.execute("SELECT at, detail FROM event WHERE kind='thought' ORDER BY seq DESC LIMIT ?", (limit,))
        for row in rows:
            try:
                item = json.loads(row["detail"])
            except (ValueError, TypeError):
                continue
            if isinstance(item, dict) and item.get("kind") == "plan":
                item["at"] = row["at"]
                item["thinking"] = clean_thought(item.get("thinking") or "")
                found.append(item)
        return found
    finally:
        db.close()


def feed(view, journal=(), hide_notes=False):
    live, history = [], []
    for item in view.get("editors") or []:
        if item.get("activity") not in ("thinking", "working"):
            continue
        live.append({"kind": "editor", "activity": item["activity"], "editor": item.get("editor") or "Editor",
                     "project": item.get("name") or "A project", "host": item.get("host"), "at": item.get("at"),
                     "open": True, "rulesOnly": False, "thinking": "", "explanation": ""})
    for task in view.get("tasks") or []:
        row = from_task(task, hide_notes)
        if row:
            history.append(row)
            if row["open"]:
                live.append(row)
    if not hide_notes:
        history.extend(item for item in journal if isinstance(item, dict))
    history.sort(key=lambda row: -(row.get("at") or 0))
    return {"live": live[:12], "history": history[:80]}
