"""A persistent policy working tree and its own HEAD in a shared version store."""

import fcntl
import json
import os
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Self

from .resources import initialize_inputs, publish_inputs
from .versions import Versions, atomic_json, manifest


class Workspace:
    """One folder per learning branch. Opening the folder restores its current HEAD."""

    def __init__(self, directory: str | Path):
        self.directory = Path(directory).resolve()
        metadata = json.loads((self.directory / "workspace.json").read_text())
        if metadata["format"] != 2:
            raise ValueError("Unsupported workspace format. Start a new campaign for split policy workspaces.")
        store = (self.directory / metadata["versions"]).resolve()
        if not store.is_dir():
            raise FileNotFoundError(store)
        self.versions = Versions(store)

    @classmethod
    def open(cls, directory: str | Path) -> Self:
        return cls(directory)

    @classmethod
    def create(
        cls,
        directory: str | Path,
        *,
        source: str | Path | None = None,
        versions: Versions | None = None,
        revision: str | None = None,
        task: str | None = None,
        resources: dict | None = None,
    ) -> Self:
        """Publish a new or empty folder, optionally initialized from code or a commit."""
        directory = Path(directory).resolve()
        if directory.exists() and (not directory.is_dir() or any(directory.iterdir())):
            raise FileExistsError(f"Workspace destination is occupied: {directory}")
        if source is not None:
            if revision is not None:
                raise ValueError("Select one starting point: source or revision")
            if directory.is_relative_to(Path(source).resolve()):
                raise ValueError("Workspace destination is inside the policy source")
        if versions is not None and directory.is_relative_to(versions.root.resolve()):
            raise ValueError("Workspace destination is inside the version store")

        directory.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=directory.parent) as tmp:
            stage = Path(tmp) / "workspace"
            (stage / "trees").mkdir(parents=True)
            store = versions or Versions(
                directory.with_name(directory.name + ".versions")
            )
            location = os.path.relpath(store.root, directory)
            atomic_json(stage / "workspace.json", {"format": 2, "versions": location})
            if source is not None:
                revision = store.create_empty(source)
            cls._switch_tree(stage, store, revision, resources=resources, destination=directory)
            stage.rename(directory)
        return cls.open(directory)

    @property
    def work_root(self) -> Path:
        return self.directory / "current"

    @property
    def code_dir(self) -> Path:
        return self.work_root / "code"

    @property
    def inputs_dir(self) -> Path:
        return self.work_root / "inputs"

    @property
    def worktree(self) -> Path:
        """Stable cwd for the Agent. Version metadata is outside this directory."""
        return self.work_root / "workspace"

    @property
    def head(self) -> str | None:
        with self._lock(shared=True):
            return self._state()["revision"]

    def _active_tree(self):
        tree = (self.directory / "current").resolve(strict=True)
        if tree.parent != self.directory / "trees" or not (tree / "workspace").is_dir():
            raise ValueError("Invalid workspace working tree")
        return tree

    def _state(self):
        value = json.loads((self._active_tree() / "HEAD").read_text())
        if isinstance(value, dict):
            return value
        return {"revision": value, "tips": [value] if value else []}

    def _authorize(self, revision, state):
        for tip in state["tips"]:
            while tip is not None:
                if tip == revision:
                    return
                tip = self.versions.info(tip)["parent"]
        raise ValueError("Revision is outside this branch history")

    @contextmanager
    def _lock(self, *, shared=False):
        fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    @contextmanager
    def worker(self):
        """Pin this cwd until the worker and its children have exited."""
        with (self.directory / "worker.lock").open("a") as lease:
            fcntl.flock(lease, fcntl.LOCK_SH)
            yield self.worktree.resolve(strict=True)

    @contextmanager
    def _stopped(self):
        with (self.directory / "worker.lock").open("a") as lease:
            try:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ValueError("Stop the workspace worker before checkout") from exc
            yield

    @staticmethod
    def _switch_tree(directory, store, revision, tips=None, *, resources=None, destination=None):
        """Publish code and its HEAD in one rename after integrity verification."""
        tree = Path(tempfile.mkdtemp(dir=directory / "trees"))
        try:
            if revision is None:
                (tree / "workspace").mkdir()
            else:
                store.checkout(revision, tree / "workspace")
                code = store.policy_code(revision)
                if code is not None:
                    # The entire run can move with its version store. During create()
                    # the staging directory sits one level below its final location.
                    final_tree = (destination or directory) / tree.relative_to(directory)
                    (tree / "code").symlink_to(os.path.relpath(code, final_tree), target_is_directory=True)
            initialize_inputs(tree)
            publish_inputs(tree, None, resources)
            atomic_json(
                tree / "HEAD",
                {
                    "revision": revision,
                    "tips": tips
                    if tips is not None
                    else ([revision] if revision else []),
                },
            )
            link = tree / "next"
            link.symlink_to(tree.relative_to(directory), target_is_directory=True)
            link.replace(directory / "current")
        except BaseException:
            shutil.rmtree(tree)
            raise

    def fork(self, directory: str | Path, revision: str | None = None, *, task=None, resources=None) -> Self:
        """Create an independent branch from a committed revision, defaulting to HEAD."""
        destination = Path(directory).resolve()
        if destination.is_relative_to(self.directory / "trees"):
            raise ValueError("Fork destination is inside a managed working tree")
        with self._lock(shared=True):
            state = self._state()
            revision = state["revision"] if revision is None else revision
            if revision is None:
                raise ValueError("Commit a policy before forking")
            self._authorize(revision, state)
        return type(self).create(destination, versions=self.versions, revision=revision, task=task, resources=resources)

    def replace_resources(self, task, declaration):
        """Refresh standalone workspace references without keeping a previous task."""
        with self._lock():
            publish_inputs(self._active_tree(), None, declaration)

    def publish_task_inputs(self, documents, resources, info=None):
        with self._lock():
            return publish_inputs(self._active_tree(), documents, resources, info)

    def commit(
        self,
        message: str = "",
        *,
        task: str | None = None,
        reason: str | None = None,
        learning_parent: str | None = None,
        experience_only: bool = False,
        workspace_experience: bool = False,
        compose_experience: bool = False,
        resources: dict | None = None,
    ) -> str:
        """Snapshot all regular files in the policy worktree and advance HEAD."""
        with self._lock():
            state = self._state()
            parent = state["revision"]
            if reason is None:
                reason = "baseline" if parent is None else "commit"
            restored_from = None
            if learning_parent is not None and learning_parent != parent:
                self._authorize(learning_parent, state)
                restored_from, parent = parent, learning_parent
            revision = self.versions.freeze(
                self.worktree,
                parent,
                task,
                reason,
                message=message,
                from_worktree=True,
                restored_from=restored_from,
                experience_only=experience_only,
                workspace_experience=workspace_experience,
                compose_experience=compose_experience,
                resources=resources,
            )
            tips = sorted((set(state["tips"]) - {parent}) | {revision})
            atomic_json(
                self._active_tree() / "HEAD",
                {"revision": revision, "tips": tips},
            )
            return revision

    def checkout(self, revision: str, *, force: bool = False) -> str:
        """Switch the current working tree to a stored commit."""
        with self._stopped(), self._lock():
            state = self._state()
            self._check_switch(revision, force, state)
            if state["revision"] == revision and not force:
                return revision
            old_tree = self._active_tree()
            # Legacy launchers may have entered worktree without taking a lease.
            # Refuse to unlink a live cwd even in that case. Managed launches hold
            # worker.lock across process creation and teardown to close the race.
            for cwd in Path("/proc").glob("[0-9]*/cwd"):
                try:
                    active = Path(os.readlink(cwd))
                except (FileNotFoundError, PermissionError, ProcessLookupError):
                    continue
                if active.is_relative_to(old_tree):
                    raise ValueError("Stop the workspace worker before checkout")
            self._switch_tree(self.directory, self.versions, revision, state["tips"])
            shutil.rmtree(old_tree)
            return revision

    def _check_switch(self, revision, force, state):
        self._authorize(revision, state)
        parent = state["revision"]
        if not force and parent != revision:
            expected = self.versions.info(parent)["files"] if parent else {}
            if manifest(self.worktree, working_tree=True) != expected:
                raise ValueError("Workspace has uncommitted changes")

    def check_switch(self, revision, *, force=False):
        """Preflight a supervised restart before taking down a live policy."""
        with self._lock(shared=True):
            self._check_switch(revision, force, self._state())

    def log(self, revision: str | None = None) -> list[dict]:
        """List the selected commit and its ancestors, newest first."""
        with self._lock(shared=True):
            state = self._state()
            revision = state["revision"] if revision is None else revision
            if revision is not None:
                self._authorize(revision, state)
        entries = []
        while revision is not None:
            record = self.versions.info(revision)
            entries.append(
                {
                    "version": revision,
                    "message": record.get("message", ""),
                    "parent": record["parent"],
                    "seen": record["seen"],
                    "reason": record["reason"],
                }
            )
            revision = record["parent"]
        return entries
