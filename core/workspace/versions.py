"""Immutable, content-addressed policy snapshots with explicit learning lineage."""

import fcntl
import hashlib
import json
import os
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path

from .resources import INPUT_DIRS, task_directory


def atomic_json(path, value):
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(
                value, stream, ensure_ascii=False, sort_keys=True, allow_nan=False
            )
            stream.write("\n")
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


GIT_METADATA = shutil.ignore_patterns(".git")
# Initial imports may point at a development checkout. Once a policy is running,
# everything it writes in its worktree (including hidden state) belongs to it.
SOURCE_IGNORED = shutil.ignore_patterns(
    ".git", ".codex", ".cache", ".venv", "__pycache__", "*.pyc"
)
EXPERIENCE_DIRS = ("skills", "lessons")
_EXPERIENCE_LOCAL = frozenset({
    "instruction.md", "primitives", "scripts", "observations", "submission", "scratch", ".roborsibench_ipc",
})


def _ignore_worktree(root, directory, names):
    ignored = GIT_METADATA(directory, names)
    if Path(directory) == root:
        ignored.update(INPUT_DIRS)
    return ignored


def _legacy_r2si_trace(path):
    parts = path.parts
    return len(parts) == 5 and parts[:3] == ("state", "r2si", "experience") and parts[-1] == "trace.hdf5"


def _ignore_workspace_experience(root, directory, names):
    ignored = SOURCE_IGNORED(directory, names)
    if Path(directory) == root:
        ignored.update(_EXPERIENCE_LOCAL | INPUT_DIRS)
    relative = Path(directory).relative_to(root)
    if "trace.hdf5" in names and _legacy_r2si_trace(relative / "trace.hdf5"):
        ignored.add("trace.hdf5")
    return ignored


def copy_task_experience(current, inherited, key):
    """Keep ancestor files frozen and publish this practice's reusable files."""
    scoped = current / key
    target = inherited / key
    if scoped.is_symlink() or (scoped.exists() and not scoped.is_dir()):
        raise ValueError(f"Transfer requires a regular directory: {scoped}")
    if scoped.is_dir():
        shutil.copytree(scoped, target, symlinks=True, ignore=GIT_METADATA)
    # Older prompts also allow newly authored files directly in skills/ or lessons/.
    fallback = target / ".unscoped"
    while fallback.exists() or fallback.is_symlink():
        fallback = fallback.with_name(fallback.name + "_")
    for item in sorted(current.iterdir()):
        if item.name in {".git", "example.md", key} or (inherited / item.name).exists():
            continue
        destination = target / item.name
        if destination.exists() or destination.is_symlink():
            destination = fallback / item.name
        destination.parent.mkdir(parents=True, exist_ok=True)
        if item.is_dir() and not item.is_symlink():
            shutil.copytree(item, destination, symlinks=True, ignore=GIT_METADATA)
        else:
            shutil.copy2(item, destination, follow_symlinks=False)


def manifest(tree, *, working_tree=False):
    files = {}
    for directory, directories, filenames in tree.walk():
        if working_tree:
            ignored = _ignore_worktree(tree, directory, [*directories, *filenames])
            directories[:] = [d for d in directories if d not in ignored]
            filenames = [f for f in filenames if f not in ignored]
        if any((directory / d).is_symlink() for d in directories):
            raise ValueError("Policy snapshots cannot contain symlinks")
        for name in filenames:
            path = directory / name
            if path.is_symlink() or not path.is_file():
                raise ValueError(
                    f"Policy snapshot requires regular files: {path.relative_to(tree)}"
                )
            with path.open("rb") as stream:
                files[str(path.relative_to(tree))] = [
                    hashlib.file_digest(stream, "sha256").hexdigest(),
                    path.stat().st_mode & 0o777,
                ]
    return files


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


class Versions:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    @property
    def git_dir(self):
        return self.root / "archive.git"

    def _archive(self, version):
        """Publish immutable version refs, including parents from older stores."""
        env = {
            "PATH": os.defpath,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "RoboRSIBench",
            "GIT_COMMITTER_NAME": "RoboRSIBench",
            "GIT_AUTHOR_EMAIL": "exam@localhost",
            "GIT_COMMITTER_EMAIL": "exam@localhost",
        }

        def git(*args, data=None):
            return subprocess.run(
                ["git", "--git-dir", str(self.git_dir), *args],
                input=data,
                stdout=subprocess.PIPE,
                check=True,
                env=env,
            ).stdout.strip()

        with (
            (self.root / "archive.lock").open("a") as lock,
            tempfile.TemporaryDirectory(dir=self.root) as tmp,
        ):
            fcntl.flock(lock, fcntl.LOCK_EX)
            if not (self.git_dir / "HEAD").exists():
                git("init", "--bare", "--quiet", "--template=")

            def ref(v):
                return f"refs/roborsibench/versions/{v}"

            chain = []
            cursor = version
            while cursor and not git(
                "for-each-ref", "--format=%(objectname)", ref(cursor)
            ):
                record = self.info(cursor)
                chain.append((cursor, record))
                cursor = record["parent"]
            for digest, record in reversed(chain):
                env["GIT_INDEX_FILE"] = str(Path(tmp) / digest)
                tree = self.root / digest / "code"
                if manifest(tree) != record["files"]:
                    raise ValueError("Archived snapshot no longer matches its manifest")
                index = bytearray()
                for name, (_, mode) in record["files"].items():
                    blob = git("hash-object", "-w", "--no-filters", "--", tree / name)
                    git_mode = b"100755" if mode & stat.S_IXUSR else b"100644"
                    index.extend(
                        git_mode + b" " + blob + b"\t" + os.fsencode(name) + b"\0"
                    )
                git("update-index", "-z", "--index-info", data=index)
                parents = ["-p", ref(record["parent"])] if record["parent"] else []
                commit = git(
                    "commit-tree",
                    git("write-tree"),
                    *parents,
                    data=(
                        record.get("message", record["reason"])
                        + "\n\nRoboRSIBench-Version: "
                        + digest
                        + "\n"
                    ).encode(),
                )
                git("update-ref", ref(digest), commit)

    def create_empty(self, policy_directory):
        """Pin the policy once. Only the empty workspace enters the learning history."""
        source = Path(policy_directory).resolve(strict=True)
        if self.root.is_relative_to(source):
            raise ValueError("Versions directory must be outside the policy source")
        policies = self.root / "policies"
        policies.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=self.root) as tmp:
            code = Path(tmp) / "policy"
            shutil.copytree(source, code, symlinks=True, ignore=SOURCE_IGNORED)
            files = manifest(code)
            if "agent.py" not in files:
                raise ValueError("Missing policy entrypoint agent.py")
            for name, entry in files.items():
                entry[1] &= ~0o222
                (code / name).chmod(entry[1])
            digest = fingerprint(files)
            target = policies / digest
            try:
                code.rename(target)
            except OSError:
                if not target.is_dir() or manifest(target) != files:
                    raise
            stage = Path(tmp) / "version"
            (stage / "code").mkdir(parents=True)
            return self._publish(stage, {
                "files": {}, "parent": None, "seen": [], "reason": "baseline",
                "policy_revision": digest,
            })

    def policy_code(self, version):
        """Resolve code independently from the mutable workspace, including on resume."""
        digest = self.info(version).get("policy_revision")
        if digest is None:
            return None
        if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise ValueError("Invalid policy digest")
        code = self.root / "policies" / digest
        if code.is_symlink() or not (code / "agent.py").is_file() or fingerprint(manifest(code)) != digest:
            raise ValueError("Frozen policy no longer matches its manifest")
        return code

    def freeze(
        self,
        source,
        parent=None,
        task=None,
        reason="baseline",
        *,
        message="",
        restored_from=None,
        from_worktree=False,
        experience_only=False,
        workspace_experience=False,
        compose_experience=False,
        resources=None,
    ):
        if parent is None and not from_worktree:
            # Existing single-node callers use freeze(policy_dir) to bootstrap a run.
            return self.create_empty(source)
        source = Path(source).resolve()
        if self.root.resolve().is_relative_to(source):
            raise ValueError("Versions directory must be outside the policy source")
        with tempfile.TemporaryDirectory(dir=self.root) as tmp:
            stage = Path(tmp) / "version"
            tree = stage / "code"
            if experience_only and not workspace_experience:
                stage.mkdir()
                self.checkout(parent, tree)
                for name in EXPERIENCE_DIRS:
                    current, inherited = source / name, tree / name
                    if current.is_symlink() or (current.exists() and not current.is_dir()):
                        raise ValueError(f"Transfer requires a regular {name} directory")
                    if compose_experience:
                        if current.is_dir():
                            copy_task_experience(current, inherited, task_directory(task).name)
                        continue
                    if inherited.is_dir():
                        shutil.rmtree(inherited)
                    elif inherited.exists():
                        inherited.unlink()
                    if current.is_dir():
                        shutil.copytree(current, inherited, symlinks=True, ignore=GIT_METADATA)
            else:
                ignore = _ignore_workspace_experience if experience_only else _ignore_worktree
                shutil.copytree(source, tree, symlinks=True,
                                ignore=lambda directory, names: ignore(source, directory, names))
            history = [] if parent is None else self.info(parent)["seen"]
            if task is not None:
                history.append(task)
            record = {
                "files": manifest(tree),
                "parent": parent,
                "seen": history,
                "reason": reason,
            }
            if parent is not None and (digest := self.info(parent).get("policy_revision")):
                record["policy_revision"] = digest
            if restored_from is not None:
                record["restored_from"] = restored_from
            if message:
                record["message"] = message
            return self._publish(stage, record)

    def compose_experience(self, baseline, sources):
        """Create an input snapshot from the task-owned files of frozen donors."""
        with tempfile.TemporaryDirectory(dir=self.root) as tmp:
            stage = Path(tmp) / "version"
            stage.mkdir()
            tree = self.checkout(baseline, stage / "code")
            policy = self.info(baseline).get("policy_revision")
            for task, version in sorted(sources.items()):
                record = self.info(version)
                donor = self.root / version / "code"
                if not record["seen"] or record["seen"][-1] != task:
                    raise ValueError(f"Expected a frozen practice version for {task}")
                if manifest(donor) != record["files"]:
                    raise ValueError(f"Frozen experience for {task} does not match its manifest")
                if record.get("policy_revision") != policy:
                    raise ValueError("Cannot compose experience from a different policy")
                key = task_directory(task).name
                for path in (Path(name) / key for name in EXPERIENCE_DIRS):
                    if (donor / path).is_dir():
                        (tree / path).parent.mkdir(exist_ok=True)
                        shutil.copytree(donor / path, tree / path, symlinks=True)
            return self._publish(
                stage,
                {
                    "files": manifest(tree),
                    "parent": baseline,
                    "seen": sorted(sources),
                    "reason": "compose_experience",
                    "experience_sources": sources,
                    **({"policy_revision": policy} if policy else {}),
                },
            )

    def import_practice(self, parent, donor, version, task):
        """Import an immutable practice version with exactly the required input revision."""
        record = donor.info(version)
        if (record["parent"] != parent or record["seen"] != [*self.info(parent)["seen"], task]
                or record.get("policy_revision") != self.info(parent).get("policy_revision")):
            raise ValueError(f"Practice checkpoint for {task} does not match the required parent")
        with tempfile.TemporaryDirectory(dir=self.root) as tmp:
            stage = Path(tmp) / "version"
            stage.mkdir()
            donor.checkout(version, stage / "code")
            return self._publish(stage, record)

    def _publish(self, stage, record):
        version = fingerprint(record)
        atomic_json(stage / "version.json", record)
        target = self.root / version
        try:
            stage.rename(target)
        except OSError:
            if not target.is_dir() or self.info(version) != record:
                raise
            if manifest(target / "code") != record["files"]:
                raise ValueError(
                    "Existing snapshot no longer matches its manifest"
                ) from None
        self._archive(version)
        return version

    def info(self, version):
        if (
            not isinstance(version, str)
            or len(version) != 64
            or any(c not in "0123456789abcdef" for c in version)
        ):
            raise ValueError("Invalid version digest")
        record = json.loads((self.root / version / "version.json").read_text())
        if fingerprint(record) != version:
            raise ValueError("Version metadata digest mismatch")
        return record

    def workspace_experience_files(self, version):
        files = []
        for name in self.info(version)["files"]:
            parts = Path(name).parts
            if (parts[0] not in _EXPERIENCE_LOCAL | INPUT_DIRS and not SOURCE_IGNORED(None, parts)
                    and not _legacy_r2si_trace(Path(name))):
                files.append(name)
        return sorted(files)

    def checkout(self, version, directory):
        record = self.info(version)
        with tempfile.TemporaryDirectory(dir=directory.parent) as tmp:
            stage = Path(tmp) / "code"
            shutil.copytree(self.root / version / "code", stage, symlinks=True)
            if manifest(stage) != record["files"]:
                raise ValueError("Frozen policy no longer matches its manifest")
            stage.rename(directory)
        return directory
