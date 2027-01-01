"""Project-private Qwen ICL prompts. No executable object deserialization."""
import hashlib
from importlib.metadata import version
import json
from types import SimpleNamespace

from . import store


class ClonePrompt:
    """One reference per trial candidate or script job, committed with its first output."""

    def __init__(self, project, source):
        self.project = project
        self.source = source
        self.key = None
        self.items = None
        self.pending = None
        self.size = 0

    def get(self, model, audio, text, signature, create):
        from safetensors.torch import load, save
        from safetensors import SafetensorError

        metadata = json.dumps(dict(format=1, qwen=version("qwen-tts"), model=signature,
            reference=hashlib.sha256(audio).hexdigest(), ref_text=text,
            icl_mode=True, x_vector_only_mode=False), sort_keys=True, ensure_ascii=False)
        key = hashlib.sha256(metadata.encode()).hexdigest()
        if self.key == key and self.items is not None:
            return self.items
        self.key, self.items, self.pending = key, None, None
        with store.database() as db:
            row = db.execute("""SELECT metadata, payload, checksum FROM clone_prompts
                WHERE project=? AND source=? AND cache_key=?""",
                (self.project, self.source, key)).fetchone()
        if row and row["metadata"] == metadata and hashlib.sha256(row["payload"]).hexdigest() == row["checksum"]:
            try:
                tensors = load(row["payload"])
                code, vector = tensors["ref_code"], tensors["ref_spk_embedding"]
                if code.ndim == 2 and vector.ndim == 1 and code.numel() and vector.numel():
                    self.items = [SimpleNamespace(ref_code=code.to(model.device),
                        ref_spk_embedding=vector.to(model.device), ref_text=text,
                        x_vector_only_mode=False, icl_mode=True)]
                    self.size = len(row["payload"])
                    return self.items
            except (SafetensorError, KeyError, ValueError):
                pass  # Re-extract only this reference from its verified WAV.
        items = create()
        item, = items
        if item.x_vector_only_mode or not item.icl_mode or item.ref_text != text:
            raise ValueError("克隆提示模式或参考文字不匹配")
        payload = save({name: getattr(item, name).detach().cpu().contiguous()
                        for name in ("ref_code", "ref_spk_embedding")})
        self.pending = metadata, payload, hashlib.sha256(payload).hexdigest()
        self.items = items
        self.size = len(payload)
        return items

    def persist(self, db):
        if self.pending is None:
            return
        db.execute("""INSERT INTO clone_prompts(project,source,cache_key,metadata,payload,checksum)
            VALUES(?,?,?,?,?,?) ON CONFLICT(project,source,cache_key) DO UPDATE SET
            metadata=excluded.metadata,payload=excluded.payload,checksum=excluded.checksum""",
            (self.project, self.source, self.key, *self.pending))
        self.pending = None
