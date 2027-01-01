"""Per-batch checks. The streaming producer owns scheduling and checkpoints."""
from contextlib import ExitStack
from difflib import SequenceMatcher
from tempfile import SpooledTemporaryFile
from typing import Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field

from . import quality, sense_check


class Check(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    retries: int = Field(ge=0, le=20)
    fallback: Literal["previous", "last"] = "previous"
    minimum: float = Field(default=1., ge=0, le=1)


class Pipeline(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str = Field(min_length=1, max_length=80)
    engine_retries: int = Field(default=3, ge=0, le=20)
    checks: dict[Literal["quality","verify","sense","speaker","continuity","final"], Check]

    def stages(self):
        if not self.checks or list(self.checks)[-1] != "final":
            raise ValueError("最终质检必须位于管道末尾")
        return list(self.checks.items())


class BatchChecks:
    def __init__(self, plan, voice, failures):
        self.stages = plan.stages()
        self.voice = voice
        self.failures = failures
        self.pending = {}
        self.stack = ExitStack()
        # Retain only stage inputs awaiting a tail attempt. Bound resident PCM
        # even if recognition fails for every line of an entire novel.
        self.audio = self.stack.enter_context(SpooledTemporaryFile(max_size=16*1024*1024))
        self.embed = self.vector = self.reference = None
        self.reference_error = None
        self.recognize = bool({"sense","verify"} & plan.checks.keys())

    def close(self):
        self.pending.clear()
        self.stack.close()

    def save_input(self, sample):
        pcm, heard, seed = sample
        offset = self.audio.seek(0,2)
        np.save(self.audio,pcm,allow_pickle=False)
        return offset,heard,seed

    def restore_input(self, stored):
        offset,heard,seed = stored
        self.audio.seek(offset)
        return np.load(self.audio,allow_pickle=False),heard,seed

    def speaker_score(self, rate, pcm):
        import soundfile as sf
        from ..assets.store import ref_wav_path
        from ..production import speaker
        if self.reference_error:
            raise ValueError(self.reference_error)
        if self.vector is None:
            try:
                ref, hz = sf.read(ref_wav_path(self.voice), dtype="float32", always_2d=True)
                mono = ref.mean(axis=1)
                speaker.validate_clip(hz, mono)
                self.embed = self.stack.enter_context(speaker.encoder())
                self.vector = self.embed(hz, mono)
            except Exception as exc:
                self.reference_error = f"参考音频或声纹模型不可用 · {exc}"
                raise ValueError(self.reference_error) from exc
        speaker.validate_clip(rate, pcm)
        return speaker.score(self.embed, self.vector, rate, pcm)["cosine"]

    def assess(self, stage, rule, sample, rate, text):
        pcm, heard, seed = sample
        if stage in ("quality", "final"):
            report = (quality.check_audio(pcm, rate, text) if stage=="final" else
                      quality.check_audio(pcm, rate, text, check_edges=False))
            issues = list(report.issues)
            if stage == "final" and quality.is_slow_speech(pcm, rate, text):
                issues.append("slow_speech")
            return ", ".join(issues), {"seconds":round(len(pcm)/rate,3), **report.metrics}
        if stage in ("verify","sense"):
            if isinstance(heard, Exception):
                raise ValueError(f"识别失败 · {heard}")
            if stage == "verify":
                from ..production.evaluate import compare
                result = compare(text,heard)
                a,b = result["reading"],result["actual"]
                exact = result["verdict"] == "读法一致"
            else:
                a,b = ("".join(c for c in s if c.isalnum()) for s in (text,heard))
                exact = sense_check.matches(text,heard)
            score = 1. if exact else SequenceMatcher(None,a,b,autojunk=False).ratio()
            if not b:
                raise ValueError("识别结果为空")
        elif stage == "speaker":
            score = self.speaker_score(rate,pcm)
        else:
            from ..production import selection
            features = selection.features(rate, pcm, text)
            if self.reference is None:
                self.reference = features
                return "", {}
            cost = selection.boundary([self.reference],[features],False)
            if cost is None:
                raise ValueError("无法比较声音特征")
            score = 1-cost(self.reference,features)
        if not np.isfinite(score):
            raise ValueError("无有效相似度")
        metrics = dict(score=round(float(score),6), minimum=rule.minimum)
        if stage in ("verify","sense"):
            metrics["heard"] = heard
        return ("相似度不足" if score < rule.minimum else ""), metrics

    def evaluate(self, keys, locations, text, rate, pcm, heard, seed, error=None):
        """Return chosen sample and optional failure to enqueue. Never retry inline."""
        state = self.pending.get(keys[0])
        sample = (pcm,heard,seed)
        start, used, previous = state or (0,0,None)
        for index in range(start,len(self.stages)):
            stage, rule = self.stages[index]
            try:
                if error is not None:
                    raise ValueError(f"重合成失败 · {error}")
                reason, metrics = self.assess(stage,rule,sample,rate,text)
            except Exception as exc:
                reason, metrics = str(exc) or type(exc).__name__, {}
            if reason:
                if used < rule.retries:
                    pending = (index,used+1,previous or self.save_input(sample))
                    for key in keys:
                        self.pending[key] = pending
                    return sample, quality.QualityReport(False,[stage+": "+reason],metrics), stage
                take_last = rule.fallback=="last" and error is None
                for loc in locations:
                    self.failures.append(dict(**loc,text=text,stage=stage,retries=used,
                        reason=reason,metrics=metrics,seed=seed,
                        fallback="last" if take_last else "previous"))
                if not take_last and previous is not None:
                    sample = self.restore_input(previous)
                error = None
            used, previous = 0,None
        for key in keys:
            self.pending.pop(key,None)
        return sample, quality.QualityReport(), None

