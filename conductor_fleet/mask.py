"""Server-side presentation mode. Replace identifying labels before serialization."""
from copy import deepcopy
from threading import Lock


CAUSES = ("RAM short by", "Disk short by", "Memory pressure", "Disk reserve", "Requires macOS", "Requires Linux",
          "Requires Windows", "Platform mismatch", "Unreachable", "CPU busy", "Maintenance", "Lab is busy",
          "Missing tools", "Local work active", "All slots in use", "Waiting for receipt", "Thermal pressure",
          "Not available", "runaway process")


class Mask:
    def __init__(self, config):
        self.lock = Lock()
        self.device = {}
        self.project = {}
        self.task = {}
        self.session = {}
        self.config = config

    def _host(self, alias):
        if not alias:
            return None
        if alias not in self.device:
            self.device[alias] = "device-" + str(len(self.device) + 1)
        return self.device[alias]

    def _project(self, name):
        if name == "conductor-fleet":
            return "Conductor"
        if name not in self.project:
            self.project[name] = f"Project {len(self.project) + 1:02d}"
        return self.project[name]

    def _task(self, name):
        if not name:
            return None
        if name not in self.task:
            self.task[name] = f"Run {len(self.task) + 1:02d}"
        return self.task[name]

    def _choices(self, choices):
        masked = []
        for row in choices:
            blocked = [b if b in CAUSES or b.startswith(("RAM short by", "Disk short by"))
                       else "Not available" for b in row.get("blockers", [])
                       if not b.startswith(("largest in memory", "no room for a job"))]
            masked.append({"host": self._host(row["host"]), "blockers": blocked,
                           "finish": row.get("finish"), "selected": bool(row.get("selected")),
                           "external": row.get("external") is True,
                           "samples": row.get("samples"), "history": row.get("history"),
                           "focus": row.get("focus") if row.get("focus") in
                           ("interactive", "locality", "throughput", "balanced") else None,
                           "rankedByTime": row.get("rankedByTime"),
                           "adviser": "Local model" if row.get("adviser") else None})
        return masked

    def present(self, state):
        with self.lock:
            return self._present(deepcopy(state))

    def _present(self, state):
        state["privacy"] = True
        for i, entry in enumerate(state.get("space", {}).get("moves", [])):
            entry["id"] = f"Item {i+1:02d}"
        state["editors"] = []
        state["local"] = self._host(state["local"])
        state["unavailable"] = [self._host(n) for n in state["unavailable"]]
        state["controllers"] = [self._host(n) for n in state["controllers"]]
        numbers = {}
        for host in state["hosts"]:
            kind = host.get("kind", "computer")
            name = {"laptop": "Notebook", "mini": "Mini", "tower": "Workstation",
                    "compute": "Compute", "portable": "Mobile"}.get(kind, "Computer")
            numbers[name] = numbers.get(name, 0) + 1
            host["label"] = name + (f" {numbers[name]}" if name in ("Compute", "Computer") or numbers[name] > 1 else "")
            host["name"] = self._host(host["name"])
            host["models"] = ["Local model" for _ in host["models"]]
            host["tools"] = []
            for item in host.get("runaways") or []:
                item["label"] = "A process"
                item.pop("pid", None)
            host["reason"] = "No reading" if not host.get("online") else ""
            host["volume"] = None
            host.pop("detail", None)
            host.pop("holding", None)
        for t in state["tasks"]:
            t["id"] = self._task(t["id"])
            t["project"] = self._project(t["project"])
            t["host"], t["pin"] = self._host(t["host"]), self._host(t["pin"])
            t["alternatives"] = self._choices(t["alternatives"])
            if t["step"] not in ("linux build", "macOS build", "windows build", "Fleet build"):
                t["step"] = "Project task"
            t["reason"] = ""
            t["explanation"] = ""
            direction = t.get("direction")
            if isinstance(direction, dict):
                direction["why"] = ""
                direction["preferredHost"] = self._host(direction.get("preferredHost"))
                direction["fallbacks"] = [self._host(host) for host in direction.get("fallbacks") or []]
                for item in direction.get("considered") or []:
                    if isinstance(item, dict):
                        item["host"] = self._host(item.get("host"))
        for p in state["projects"]:
            p["name"] = self._project(p["name"])
            p["id"] = p["name"] if p.get("local") else None
            p["hosts"] = [self._host(h) for h in p["hosts"]]
        for i, s in enumerate(state["sync"]):
            s.update(owner=self._host(s["owner"]), peer=self._host(s["peer"]),
                     projects=[self._project(p) for p in s["projects"]], name=f"Sync {i+1:02d}")
        for v in state["volumes"]:
            v.update(host=self._host(v["host"]),
                     name={"system": "System", "archive": "NAS", "scratch": "Work drive"}[v["role"]])
        for v in state["archives"]:
            v["volume"] = "NAS"
        for i, m in enumerate(state["models"]):
            m.update(hosts=[self._host(n) for n in m["hosts"]], id=f"Local model {i+1}")
        return state

    def plan(self, result):
        with self.lock:
            result["decision"] = {k: v for k, v in result["decision"].items() if k in ("lane", "refused")}
            if result["planner"] != "rules":
                result["planner"] = "Local model"
            # Free text can repeat a real machine name, so privacy mode drops it.
            result["thinking"] = ""
            result["notes"] = []
            for s in result["steps"]:
                if decision := s.get("placement"):
                    decision["selected"] = self._host(decision["selected"])
                    decision["alternatives"] = self._choices(decision["alternatives"])
                    decision["explanation"] = ""
            return result
