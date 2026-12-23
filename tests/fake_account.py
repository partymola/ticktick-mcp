"""A TickTick account behind the real ``TaskManager``, with only HTTP faked.

``server`` is what TickTick holds and ``state`` is the local copy, so a test
can tell what landed from what the tools were able to see.
"""

import copy
import types
from collections import Counter

from ticktick.managers.tasks import TaskManager

NEXT_DUE = "2026-06-16T09:00:00.000+0000"


class FakeAccount:
    BASE_URL = "https://ticktick.invalid/api/v2/"
    OPEN_API_BASE_URL = "https://ticktick.invalid"
    USER_AGENT = "test"
    HEADERS: dict = {}
    cookies: dict = {}
    time_zone = "Europe/London"
    inbox_id = "inbox1"
    oauth_manager = types.SimpleNamespace(access_token_info={"access_token": "synthetic"})

    def __init__(self, *tasks):
        self.server = {t["id"]: dict(t) for t in tasks}
        self.projects = [{"id": "p1", "name": "One"}, {"id": "p2", "name": "Two"}]
        self.state: dict = {}
        self.sent: list = []
        self.calls: Counter = Counter()
        #: Raised in answer to a write, which changes nothing.
        self.write_error: Exception | None = None
        #: ``id2error`` in answer to a batch write. The ids in it are not changed.
        self.item_errors: dict | list = {}
        #: Ids a delete leaves alone without naming them in ``id2error``.
        self.left_alone: tuple = ()
        #: Every sync after the first write fails.
        self.lost_after_write = False
        #: The open API answers an update with nothing.
        self.empty_reply = False
        #: Fields it answers an update with in place of the stored ones.
        self.echo: dict = {}
        self.task = TaskManager(self)
        self.sync()
        self.calls.clear()

    def sync(self):
        self.calls["sync"] += 1
        if self.lost_after_write and self.sent:
            raise RuntimeError("Could Not Complete Request (HTTP 429)")
        tasks = [t for t in self.server.values() if t.get("status", 0) == 0]
        self.state = {
            "tasks": copy.deepcopy(tasks),
            "projects": copy.deepcopy(self.projects),
            "tags": [],
        }

    def get_by_id(self, obj_id, search=None):
        lists = [self.state[search]] if search else self.state.values()
        return next((o for objects in lists for o in objects if o.get("id") == obj_id), {})

    def get_by_fields(self, search=None, **fields):
        found = [o for o in self.state[search] if fields.items() <= o.items()]
        return found[0] if len(found) == 1 else found

    def http_post(self, url, json=None, **kwargs):
        path = url.removeprefix("https://ticktick.invalid")
        self.sent.append((path, copy.deepcopy(json)))
        if self.write_error is not None:
            raise self.write_error
        if path == "/open/v1/task":
            self.server["new1"] = {"status": 0, "projectId": "inbox1", "id": "new1"}
            self._store(self.server["new1"], json)
            return dict(self.server["new1"])
        if path.endswith("/complete"):
            task = self.server[json["id"]]
            task.update({"dueDate": NEXT_DUE} if task.get("repeatFlag") else {"status": 2})
            return ""
        if path.startswith("/open/v1/task/"):
            self._store(self.server[json["id"]], json)
            return "" if self.empty_reply else {**self.server[json["id"]], **self.echo}
        return self._batch(path, json)

    @staticmethod
    def _store(task, sent):
        """The open API keeps one date for both, the due date if the body names
        one. A null due date clears both, and a body with neither leaves both."""
        task.update({k: v for k, v in sent.items() if k != "id"})
        if sent.keys() & {"startDate", "dueDate"}:
            task["startDate"] = task["dueDate"] = sent.get("dueDate", sent.get("startDate"))

    def _batch(self, path, body):
        if path.endswith("batch/task"):
            for item in body.get("update", []):  # this route keeps both dates
                self.server[item["id"]] = dict(item)
            for item in body["delete"]:
                self._delete(item["taskId"])
        else:
            for item in body:
                if item["taskId"] not in self.item_errors:
                    moved = {"projectId": item["toProjectId"]} if "toProjectId" in item else {}
                    parent = {"parentId": item["parentId"]} if "parentId" in item else {}
                    self.server[item["taskId"]].update(moved | parent)
        return {"id2etag": {}, "id2error": copy.copy(self.item_errors)}

    def _delete(self, task_id):
        if task_id in self.item_errors or task_id in self.left_alone:
            return
        self.server.pop(task_id, None)
        for child in [t["id"] for t in self.server.values() if t.get("parentId") == task_id]:
            self._delete(child)


def task(task_id="t1", **fields):
    return {"id": task_id, "projectId": "p1", "title": f"Task {task_id}", "status": 0, **fields}
