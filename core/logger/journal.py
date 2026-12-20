import hashlib
import json
import queue
import threading
import time
import uuid
from collections import Counter, defaultdict


class Journal:
    """A single ordered writer per node. Flush all accepted events before reporting."""

    def __init__(self, directory, *, full_trace=False):
        self.full_trace = full_trace
        self.directory = directory
        self.file = (directory / "events.jsonl").open("x", encoding="utf8")
        self.queue = queue.SimpleQueue()
        self.thread = threading.Thread(target=self._write, daemon=True)
        self.calls = Counter()
        self.by_env = defaultdict(Counter)
        self.error = None
        self.closed = False
        self.thread.start()

    def _write(self):
        try:
            with self.file:
                while (event := self.queue.get()) is not None:
                    for field, payloads in event.pop("_media", {}).items():
                        event[field] = self.media_refs(payloads)
                    self.file.write(
                        json.dumps(event, ensure_ascii=False, allow_nan=False) + "\n"
                    )
                    self.file.flush()
        except (OSError, TypeError, ValueError) as exc:
            self.error = exc

    def emit(self, event, **fields):
        if event == "tool.request":
            self.calls[fields["tool"]] += 1
            self.by_env[fields["env"]][fields["tool"]] += 1
        self.queue.put({"event": event, "time": time.time(), **fields})

    def media_refs(self, images):
        """Image order matches the wire. Shared camera payloads are stored once."""
        refs = []
        for image in images:
            digest = hashlib.sha256(image).hexdigest()
            ext = "npy" if image.startswith(b"\x93NUMPY") else "png"
            relative = f"media/{digest}.{ext}"
            path = self.directory / relative
            path.parent.mkdir(exist_ok=True)
            try:
                with path.open("xb") as stream:
                    stream.write(image)
            except FileExistsError:
                pass
            refs.append({"file": relative, "bytes": len(image), "sha256": digest})
        return refs

    def save_frame(self, env, observation, images):
        ref = uuid.uuid4().hex
        directory = self.directory / "observations" / str(env) / ref
        directory.mkdir(parents=True)
        files = []
        for index, data in enumerate(images):
            ext = "npy" if data.startswith(b"\x93NUMPY") else "png"
            files.append(f"{index}.{ext}")
            (directory / files[-1]).write_bytes(data)
        (directory / "frame.json").write_text(
            json.dumps(
                {"observation": observation, "images": len(images), "files": files},
                allow_nan=False,
            )
        )
        return ref

    def read_frame(self, env, ref, *, images=True, channels=None):
        if (
            not isinstance(ref, str)
            or len(ref) != 32
            or any(c not in "0123456789abcdef" for c in ref)
        ):
            raise ValueError("Invalid observation reference")
        directory = self.directory / "observations" / str(env) / ref
        if not (directory / "frame.json").is_file():
            raise ValueError("Unknown observation reference for this lane")
        record = json.loads((directory / "frame.json").read_text())
        observation = record["observation"]
        if not images:
            return observation, []
        files = record.get("files", [f"{i}.png" for i in range(record["images"])])
        if channels is not None:
            selected = [(attachment, name) for attachment, name in
                        zip(observation.get("attachments", []), files, strict=True)
                        if (attachment["camera"], attachment["field"]) in channels]
            observation["attachments"] = [attachment for attachment, _ in selected]
            files = [name for _, name in selected]
        return observation, [(directory / name).read_bytes() for name in files]

    def save_fields(self, env, metadata, items, blobs):
        encoded = json.dumps(items, allow_nan=False)
        ref = self.save_frame(env, metadata, [])
        directory = self.directory / "observations" / str(env) / ref
        for i, data in enumerate(blobs):
            (directory / f"field-{i}.bin").write_bytes(data)
        (directory / "fields.json").write_text(encoded)
        return ref

    def read_fields(self, env, ref, keys):
        from ..interface.observation import select_items
        metadata, _ = self.read_frame(env, ref, images=False)
        directory = self.directory / "observations" / str(env) / ref
        index = directory / "fields.json"
        if not index.exists():
            return metadata, None, []
        items = json.loads(index.read_text())
        present = [key for key in keys if key in items]
        selected, blobs = select_items(items, present, lambda i: (directory / f"field-{i}.bin").read_bytes())
        return metadata, selected, blobs

    def close(self):
        if not self.closed:
            self.closed = True
            self.queue.put(None)
            self.thread.join()
        if self.error:
            raise self.error
