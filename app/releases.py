"""Background release pipeline.

A release verifies two per-architecture manifests (chunked blob checks),
makes sure both image configs carry the same
``org.opencontainers.image.revision`` and only then builds a multi-arch
index and moves the tag.

Verification runs on a worker thread without holding any lock, so the
live tag stays readable and further releases can be submitted while
layers are being hashed.  The only mutation is the final atomic tag
update, guarded by the digest the operator saw when selecting the
manifests; if verification or the index write fails, the live tag is
left untouched.

Early abort: every job snapshots the tag's in-memory generation when it
is accepted.  Once another release in this process successfully moves
that tag to a different digest, the still-verifying job stops after at
most the chunk it is currently reading and ends in CONFLICT instead of
hashing the remaining layers to no avail.  The same generation is
re-checked inside the commit lock, so a job whose tag was moved — even
moved back to the digest it saw — can never commit.  Moves of other
tags, re-publishing the digest the tag already points at, and failed
commits do not bump the generation and leave verifying jobs alone.
"""

from __future__ import annotations

import threading
import time
import uuid

from .oci import (
    DEFAULT_CHUNK_SIZE,
    MT_OCI_INDEX,
    REVISION_ANNOTATION,
    BlobVerificationError,
    OciError,
    OciLayout,
    TagConflictError,
    build_image_index,
    validate_digest,
)

EXPECTED_ARCHES = ("amd64", "arm64")

VERIFYING = "verifying"
COMMITTING = "committing"
DONE = "done"
FAILED = "failed"
CONFLICT = "conflict"
TERMINAL = {DONE, FAILED, CONFLICT}


class ReleaseJob:
    def __init__(self, tag: str, amd64: str, arm64: str, expected_tag_digest,
                 tag_generation: int = 0):
        self.id = uuid.uuid4().hex[:12]
        self.tag = tag
        self.amd64 = amd64
        self.arm64 = arm64
        self.expected_tag_digest = expected_tag_digest
        # In-memory generation of the tag at accept time; the job aborts
        # as soon as the layout reports a different one.
        self.tag_generation = tag_generation
        self.status = VERIFYING
        self.message = "校验清单与层"
        self.created = time.time()
        self.finished = None
        self.progress = {
            "files_total": 0,
            "files_done": 0,
            "current": None,
            "bytes_done": 0,
            "bytes_total": 0,
        }
        self.result = None
        self.lock = threading.Lock()

    def to_dict(self) -> dict:
        with self.lock:
            return {
                "id": self.id,
                "tag": self.tag,
                "amd64": self.amd64,
                "arm64": self.arm64,
                "expected_tag_digest": self.expected_tag_digest,
                "status": self.status,
                "message": self.message,
                "created": self.created,
                "finished": self.finished,
                "progress": dict(self.progress),
                "result": self.result,
            }


class ReleaseManager:
    def __init__(self, layout: OciLayout, chunk_size: int = DEFAULT_CHUNK_SIZE,
                 pre_commit_hook=None, chunk_hook=None):
        self.layout = layout
        self.chunk_size = chunk_size
        # Test/demo hook invoked after successful verification, just before
        # the index is written and the tag is moved.
        self.pre_commit_hook = pre_commit_hook
        # Test/demo hook invoked as chunk_hook(job, done, total) after
        # every verified chunk.
        self.chunk_hook = chunk_hook
        self._jobs: dict[str, ReleaseJob] = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------------
    # job registry
    # ------------------------------------------------------------------

    def submit(self, tag: str, amd64_digest: str, arm64_digest: str,
               expected_tag_digest) -> ReleaseJob:
        tag = (tag or "").strip()
        if not tag:
            raise OciError("缺少 tag")
        validate_digest(amd64_digest)
        validate_digest(arm64_digest)
        if amd64_digest == arm64_digest:
            raise OciError("两份清单摘要相同，无法构成多架构发布")
        for digest in (amd64_digest, arm64_digest):
            if self.layout.find_descriptor(digest) is None:
                raise OciError(f"清单不在 index.json 中: {digest}")
        job = ReleaseJob(tag, amd64_digest, arm64_digest, expected_tag_digest,
                         tag_generation=self.layout.tag_generation(tag))
        with self._lock:
            self._jobs[job.id] = job
        threading.Thread(target=self._run, args=(job,),
                         name=f"release-{job.id}", daemon=True).start()
        return job

    def get(self, job_id: str):
        with self._lock:
            return self._jobs.get(job_id)

    def list_jobs(self):
        with self._lock:
            return sorted(self._jobs.values(), key=lambda j: j.created,
                          reverse=True)

    # ------------------------------------------------------------------
    # pipeline
    # ------------------------------------------------------------------

    def _set(self, job: ReleaseJob, status: str, message: str = None):
        with job.lock:
            job.status = status
            if message is not None:
                job.message = message
            if status in TERMINAL:
                job.finished = time.time()

    def _fail(self, job: ReleaseJob, message: str):
        self._set(job, FAILED, message)

    def _abort_if_tag_moved(self, job: ReleaseJob):
        """Raise TagConflictError if the tag's generation moved on.

        Cheap in-memory check (no index.json read), safe to call once per
        chunk; the current digest is only read from disk once, when the
        abort actually fires, to build a useful message.
        """
        if self.layout.tag_generation(job.tag) == job.tag_generation:
            return
        current = None
        desc = self.layout.tags().get(job.tag)
        if desc is not None:
            current = desc.get("digest")
        raise TagConflictError(job.tag, job.expected_tag_digest, current)

    def _conflict_message(self, job: ReleaseJob, exc: TagConflictError) -> str:
        expected = exc.expected or "(不存在)"
        current = exc.current or "(不存在)"
        if exc.expected == exc.current:
            # The tag was moved and later moved back to the digest the
            # operator saw; the generation check is what caught it.
            msg = (f"标签 {job.tag} 在本次发布进行中被改动过"
                   "（摘要曾变化，当前恰好又与选择时相同），"
                   "按冲突处理，请刷新后重试")
        else:
            msg = (f"标签 {job.tag} 的摘要已变为 {current}，"
                   f"与选择清单时所见的 {expected} 不同，请刷新后重试")
        if job.status == VERIFYING:
            # Aborted mid-verification: report exactly where it stopped.
            with job.lock:
                stopped = job.progress.get("current")
                done = job.progress.get("bytes_done") or 0
                total = job.progress.get("bytes_total") or 0
            if stopped:
                msg += f"；已停在 {stopped}（该层已读 {done}/{total} 字节）"
        return msg

    def _run(self, job: ReleaseJob):
        try:
            self._execute(job)
        except TagConflictError as exc:
            self._set(job, CONFLICT, self._conflict_message(job, exc))
        except BlobVerificationError as exc:
            self._fail(job, f"校验失败: {exc}")
        except (OciError, ValueError, KeyError) as exc:
            self._fail(job, f"发布失败: {exc}")
        except Exception as exc:  # never take the live tag down on bugs
            self._fail(job, f"内部错误: {exc!r}")

    def _execute(self, job: ReleaseJob):
        # 1. Inspect both manifests: architecture from the image config and
        #    org.opencontainers.image.revision must match expectations.
        infos = {}
        for arch, digest in (("amd64", job.amd64), ("arm64", job.arm64)):
            descriptor = self.layout.find_descriptor(digest)
            if descriptor is None:
                raise OciError(f"清单不在 index.json 中: {digest}")
            info = self.layout.inspect_manifest(descriptor)
            actual = info["architecture"]
            if actual != arch:
                raise OciError(
                    f"清单 {digest} 的架构为 {actual!r}，与目标 {arch!r} 不符"
                )
            if not info["revision"]:
                raise OciError(
                    f"清单 {digest} 缺少 {REVISION_ANNOTATION}，无法确认源码提交"
                )
            infos[arch] = (descriptor, info)

        rev_amd64 = infos["amd64"][1]["revision"]
        rev_arm64 = infos["arm64"][1]["revision"]
        if rev_amd64 != rev_arm64:
            raise OciError(
                "两个架构不是同一提交: "
                f"amd64={rev_amd64} arm64={rev_arm64}"
            )
        revision = rev_amd64

        # 2. Chunked verification of each manifest and every blob it
        #    references (config + layers): size and digest.  If the tag
        #    is moved by another release in the meantime, the abort check
        #    stops the job after at most the chunk already being read.
        files = []
        for arch in EXPECTED_ARCHES:
            descriptor, info = infos[arch]
            manifest = info["manifest"]
            files.append(descriptor)
            files.append(manifest["config"])
            files.extend(manifest.get("layers", []))
        with job.lock:
            job.progress["files_total"] = len(files)
        for index, fdesc in enumerate(files):
            with job.lock:
                job.progress.update(
                    current=fdesc["digest"],
                    bytes_done=0,
                    bytes_total=fdesc.get("size") or 0,
                )

            def on_chunk(done, total, job=job):
                with job.lock:
                    job.progress.update(bytes_done=done, bytes_total=total)
                if self.chunk_hook:
                    self.chunk_hook(job, done, total)

            self.layout.verify_blob(
                fdesc["digest"], fdesc.get("size"),
                chunk_size=self.chunk_size, progress=on_chunk,
                abort_check=lambda: self._abort_if_tag_moved(job),
            )
            with job.lock:
                job.progress["files_done"] = index + 1

        # 3. Both arches verified and from the same commit: build the
        #    multi-arch index, store it, then move the tag.  Skip the
        #    work if the tag already moved; the final update_tag re-checks
        #    digest and generation atomically either way.
        self._abort_if_tag_moved(job)
        self._set(job, COMMITTING, "生成多架构索引并更新标签")
        if self.pre_commit_hook:
            self.pre_commit_hook(job)
        index_obj, index_bytes = build_image_index(
            [
                {
                    "descriptor": infos[arch][0],
                    "platform": {
                        "architecture": arch,
                        "os": infos[arch][1]["os"] or "linux",
                    },
                }
                for arch in EXPECTED_ARCHES
            ],
            revision,
        )
        index_digest = self.layout.write_blob(index_bytes)
        tag_descriptor = {
            "mediaType": MT_OCI_INDEX,
            "digest": index_digest,
            "size": len(index_bytes),
            "annotations": {REVISION_ANNOTATION: revision},
        }
        # Atomic commit: the digest the operator saw plus the generation
        # snapshot from accept time are both re-checked under the index
        # lock; TagConflictError propagates to _run -> CONFLICT.
        self.layout.update_tag(
            job.tag, tag_descriptor, job.expected_tag_digest,
            expected_generation=job.tag_generation,
        )
        with job.lock:
            job.result = {
                "index_digest": index_digest,
                "revision": revision,
                "manifests": {"amd64": job.amd64, "arm64": job.arm64},
            }
        self._set(job, DONE, f"已发布 {job.tag} -> {index_digest}")
