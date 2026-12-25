"""Exact QC regression against pre-optimization repetition algorithm (CPU only)."""
import json
import sys
from pathlib import Path
import unittest
import warnings
from unittest.mock import patch

import numpy as np


def legacy_repetition(quality, data, sample_rate, *, min_span_sec,
                      min_lag_sec=0.20, max_lag_sec=2.50, frame_features=None):
    # Deliberately recompute the historical FFT and use the original scalar
    # loop; frame_features is ignored so the production shared-FFT path can
    # be compared against the same old calculation.
    hop_sec=0.04
    rms, features, _ = quality._frame_features(data, sample_rate, hop_sec=hop_sec)
    n=len(features)
    if n<8:
        return {"detected":False,"span_sec":0.0,"lag_sec":0.0}
    active=rms>10**(-50.0/20.0)
    if int(np.sum(active))<8:
        return {"detected":False,"span_sec":0.0,"lag_sec":0.0}
    feat=features.astype(np.float64)
    mean=np.mean(feat[active],axis=0)
    std=np.std(feat[active],axis=0)
    std[std<1e-8]=1.0
    feat=((feat-mean)/std)[:,1:]
    lag_min=max(1,int(round(min_lag_sec/hop_sec)))
    lag_max=max(lag_min,int(round(max_lag_sec/hop_sec)))
    need=max(2,int(round(min_span_sec/hop_sec)))
    threshold=quality._env_float("NOVEL_TTS_QC_REPEAT_THRESHOLD",0.06)
    best_span=best_lag=0
    for lag in range(lag_min,min(lag_max,n-1)+1):
        pair_active=active[lag:]&active[:-lag]
        if int(np.sum(pair_active))<need:
            continue
        dist=np.mean(np.square(feat[lag:]-feat[:-lag]),axis=1)
        good=np.where(pair_active,dist,np.inf)<threshold
        run=longest=0
        for flag in good:
            if flag:
                run+=1
                if run>longest:
                    longest=run
            else:
                run=0
        if longest>best_span:
            best_span=longest
            best_lag=lag
    return {"detected":best_span>=need,"span_sec":round(best_span*hop_sec,3),
            "lag_sec":round(best_lag*hop_sec,3)}


class QualityEquivalenceTests(unittest.TestCase):
    def setUp(self):
        src=str(Path(__file__).resolve().parents[1]/"synthesis/src")
        self.enterContext(patch.object(sys,"path",[src,*sys.path]))

    def test_same_exact_reports_for_short_long_silence_noise_and_nonfinite(self):
        from novel_tts.services import quality
        rng=np.random.default_rng(98234)
        cases=[]
        for rate in (8000,24000,48000):
            for n in (0,1,int(rate*.079),int(rate*.08),int(rate*.081),rate,3*rate):
                cases.append((rng.uniform(-.2,.2,n).astype(np.float32),rate,"一段测试……"))
        cases += [
            (np.zeros(240000,np.float32),24000,"静音。"),
            (np.ones(48000,np.float32),24000,"饱和值。"),
            (-np.ones(48000,np.float32),24000,"负饱和值！"),
            (np.tile(rng.normal(0,.1,2400).astype(np.float32),50),24000,"重复检测文本。"),
            (np.concatenate((np.zeros(72000,np.float32),rng.normal(0,.1,24000).astype(np.float32),np.zeros(72000,np.float32))),24000,"边缘静音。"),
            (np.array([0.,np.nan,1.],np.float32),24000,"异常"),
            (np.array([-np.inf,1.,np.inf],np.float32),24000,"异常"),
            (np.zeros(2160001,np.float32),24000,"长"*180),
        ]
        opts=({},{"check_repetition":False},{"check_edges":False},
              {"check_duration":False},{"check_repetition":False,"check_edges":False})
        def key(report):
            return json.dumps(report.to_dict(),sort_keys=True,allow_nan=True)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore",RuntimeWarning)
            for pcm,rate,text in cases:
                for opt in opts:
                    result=key(quality.check_audio(pcm,rate,text,**opt))
                    with patch.object(quality,"_repetitive_span",
                                      side_effect=lambda *a,**k:legacy_repetition(quality,*a,**k)):
                        old=key(quality.check_audio(pcm,rate,text,**opt))
                    self.assertEqual(old,result,(len(pcm),rate,opt))

    def test_shared_fft_only_on_checks_that_need_it(self):
        from novel_tts.services import quality
        pcm=np.random.default_rng(17).uniform(-.1,.1,96000).astype(np.float32)
        for repetition,edges,expected in ((True,True,1),(True,False,1),(False,True,1),(False,False,0)):
            with patch.object(quality,"_frame_features",wraps=quality._frame_features) as calc:
                quality.check_audio(pcm,24000,"一段普通文本",check_repetition=repetition,check_edges=edges)
                self.assertEqual(calc.call_count,expected)

    def test_repetition_lag_ties_and_boundary_runs_match_original(self):
        from novel_tts.services import quality
        # Direct feature masks expose all-true, all-false, edge and internal
        # runs without changing the frame feature math.
        rng=np.random.default_rng(5)
        for n in (7,8,19,50,101,251):
            for repeat in (False,True):
                feat=rng.normal(size=(n,5))
                if repeat:
                    feat=np.resize(feat[:5],(n,5))
                rms=np.ones(n)
                if n>10:
                    rms[2:5]=0
                    rms[-3:]=0
                features=(rms,feat,np.arange(n)*.04)
                with patch.object(quality,"_frame_features",return_value=features):
                    pcm=np.empty(0,np.float32)
                    old=legacy_repetition(quality,pcm,24000,min_span_sec=.12)
                    new=quality._repetitive_span(pcm,24000,min_span_sec=.12)
                    self.assertEqual(old,new,(n,repeat))
