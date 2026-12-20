"""LeRobot worker for one seekable, growing MP4 per camera in a rollout."""

import json
from struct import pack_into, unpack_from

import av

from plugin.dataset import lerobot_stream


class VideoFragments:
    """Append independently encoded fMP4 fragments on one continuous timeline."""

    def __init__(self, path):
        self.path = path
        self.frames = 0
        self.fragments = 0
        self.header = None


class FragmentSink:
    def __init__(self, video):
        self.video = video
        self.offset = video.frames
        self.buffer = bytearray()
        self.output = video.path.open("ab")

    def writable(self):
        return True

    def seekable(self):
        return False

    def write(self, data):
        self.buffer.extend(data)
        while len(self.buffer) >= 8:
            size, kind = unpack_from(">I4s", self.buffer)
            if size < 8:
                raise ValueError("Expected a bounded 32-bit fMP4 box")
            if len(self.buffer) < size:
                break
            box = self.buffer[:size]
            del self.buffer[:size]
            if kind == b"ftyp":
                if self.video.header is None:
                    self.output.write(box)
            elif kind == b"moov":
                if self.video.header is None:
                    self.video.header = box
                    self.output.write(box)
                elif box != self.video.header:
                    raise ValueError("Camera MP4 configuration changed during the rollout")
            elif kind == b"moof":
                self._append_fragment(box)
            elif kind == b"mdat":
                self.output.write(box)
            else:
                raise ValueError(f"Unexpected fMP4 box {kind!r}")
        return len(data)

    def _append_fragment(self, box):
        def children(start, end):
            while start < end:
                size, kind = unpack_from(">I4s", box, start)
                if size < 8 or start + size > end:
                    raise ValueError("Invalid fragment box length")
                yield kind, start + 8, start + size
                start += size

        self.video.fragments += 1
        for kind, body, end in children(8, len(box)):
            if kind == b"mfhd":
                pack_into(">I", box, body + 4, self.video.fragments)
            elif kind == b"traf":
                for field, position, _ in children(body, end):
                    if field == b"tfdt":
                        timestamp_type = ">Q" if box[position] == 1 else ">I"
                        (timestamp,) = unpack_from(timestamp_type, box, position + 4)
                        pack_into(timestamp_type, box, position + 4, timestamp + self.offset)
        self.output.write(box)

    def close(self):
        self.output.close()
        if self.buffer:
            raise ValueError("Incomplete MP4 fragment at episode boundary")


class RolloutCamera(lerobot_stream.CameraStream):
    def __init__(self, video, options):
        super().__init__(video.path, options)
        self.video = video
        self.start = video.frames
        self.sink = None

    def write_batch(self, batch):
        if not batch:
            return
        if self.container is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.sink = FragmentSink(self.video)
            self.container = av.open(self.sink, "w", format="mp4", options={
                "movflags": "empty_moov+default_base_moof+frag_keyframe+skip_trailer",
                "video_track_timescale": str(self.options["fps"]),
            })
            self.stream = self.container.add_stream("libx264", rate=self.options["fps"], options={
                "g": str(self.options["video_gop"]), "bf": "0", "tune": "zerolatency",
                "preset": self.options["video_preset"], "crf": str(self.options["video_crf"]),
            })
            self.stream.height, self.stream.width = batch[0].shape[:2]
            self.stream.pix_fmt = "yuv420p"
            self.stream.thread_count = self.options["encoder_threads"]
        super().write_batch(batch)

    def close(self):
        try:
            super().close()
        finally:
            if self.sink is not None:
                self.sink.close()
                self.sink = None
        self.video.frames = self.start + self.frames

    def time_range(self):
        fps = self.options["fps"]
        return self.start / fps, (self.start + self.frames) / fps


class RolloutEncoder(lerobot_stream.EpisodeEncoder):
    def start_episode(self, video_keys, temp_dir):
        for key in video_keys:
            path = self.dataset.root / self.dataset.meta.video_path.format(
                video_key=key, chunk_index=0, file_index=0)
            if key not in self.dataset.rollout_videos:
                self.dataset.rollout_videos[key] = VideoFragments(path)
            self.cameras[key] = RolloutCamera(self.dataset.rollout_videos[key], self.options)
            self.counts[key] = 0


def rollout_sdk_class():
    from lerobot.datasets.lerobot_dataset import LeRobotDataset
    from lerobot.datasets.video_utils import get_video_info

    class RolloutDataset(LeRobotDataset):
        @classmethod
        def create(cls, *args, **kwargs):
            dataset = super().create(*args, **kwargs)
            dataset.rollout_videos = {}
            return dataset

        def _save_episode_video(self, video_key, episode_index, temp_path=None):
            camera = self._streaming_encoder.cameras[video_key]
            if temp_path != camera.path:
                raise RuntimeError("Unexpected rollout camera path")
            if not self.meta.info["features"][video_key].get("info"):
                self.meta.info["features"][video_key]["info"] = get_video_info(camera.path)
            start, end = camera.time_range()
            return {
                "episode_index": episode_index,
                f"videos/{video_key}/chunk_index": 0,
                f"videos/{video_key}/file_index": 0,
                f"videos/{video_key}/from_timestamp": start,
                f"videos/{video_key}/to_timestamp": end,
            }

    return RolloutDataset


class RolloutWriter(lerobot_stream.LiveWriter):
    def finish_episode(self, identity):
        encoder = self.episodes[identity]["encoder"]
        result = super().finish_episode(identity)
        if encoder is not None:
            segments = {}
            for key, camera in encoder.cameras.items():
                start, end = camera.time_range()
                segments[key] = {"path": camera.path.relative_to(self.root).as_posix(),
                                 "start": start, "end": end, "bytes": camera.path.stat().st_size}
            media = self.root / f"video-env-{identity[1]}-episode-{identity[2]}.json"
            temporary = media.with_suffix(".tmp")
            temporary.write_text(json.dumps(segments))
            temporary.replace(media)
        return result


if __name__ == "__main__":
    # The dedicated SDK process owns these adapters for its entire lifetime.
    lerobot_stream.sdk_class = rollout_sdk_class
    lerobot_stream.EpisodeEncoder = RolloutEncoder
    lerobot_stream.LiveWriter = RolloutWriter
    lerobot_stream.main()
