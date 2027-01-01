"""Continuity features and deterministic sentence path selection."""
import math

import numpy as np

from ..services.quality import spoken_units


def pitch(samples, rate):
    from scipy import signal
    estimates = []
    width = rate // 20
    for i in range(0, len(samples)-width+1, rate//100):
        frame = samples[i:i+width]
        if frame.std() < .001:
            continue
        centered = frame-frame.mean()
        corr = signal.correlate(centered, centered, method="fft")[width-1:]
        peaks = signal.find_peaks(corr[:rate//65], height=.45*corr[0])[0]
        peaks = peaks[peaks >= rate//450]
        if len(peaks):
            estimates.append(rate/peaks[np.argmax(corr[peaks])])
    return float(np.median(estimates)) if len(estimates) >= 3 else None


def loudness(x, rate):
    from scipy import signal
    # Mono K weighting, 400 ms windows and absolute/relative gates.
    if len(x) < .4*rate:
        return None
    k = math.tan(math.pi*1681.97445/rate)
    v = 10**(3.99984/20)
    q = .707175
    y = signal.lfilter([v+v**.499667*k/q+k*k, 2*(k*k-v), v-v**.499667*k/q+k*k],
                       [1+k/q+k*k, 2*(k*k-1), 1-k/q+k*k], x)
    k = math.tan(math.pi*38.13547/rate)
    y = signal.lfilter([1,-2,1],[1+k/.500327+k*k,2*(k*k-1),1-k/.500327+k*k],y)
    energy = np.convolve((y[:len(y)//(rate//10)*(rate//10)]**2).reshape(-1,rate//10).mean(axis=1),
                         np.ones(4)/4, mode="valid")
    energy = energy[energy > 10**((-70+.691)/10)]
    if len(energy):
        return -.691+10*math.log10(energy[energy >= energy.mean()/10].mean())


def features(rate, x, text):
    n = rate//100
    frames = x[:len(x)//n*n].reshape(-1,n)
    active = np.flatnonzero(frames.std(axis=1) >= max(.001, abs(x).max()*.02))
    if len(active) < 8:
        raise ValueError("有效发声不足")
    speech = x[active[0]*n:(active[-1]+1)*n]
    return dict(start=pitch(speech[:rate//5],rate), end=pitch(speech[-rate//5:],rate),
                speed=spoken_units(text)*rate/len(speech), lu=loudness(x,rate))


def boundary(left, right, question):
    terms = []
    for a,b,w,scale in [('end','start',.4,6),('speed','speed',.35,1),('lu','lu',.25,6)]:
        if a == 'end' and question:
            continue
        if all(c.get(a) is not None for c in left) and all(c.get(b) is not None for c in right):
            terms.append((a,b,w,scale))
    if not terms:
        return None

    def cost(x,y):
        total = 0
        for a,b,w,scale in terms:
            delta = x[a]-y[b] if a == 'lu' else math.log2(x[a]/y[b])*(12 if a=='end' else 1)
            total += w*min(1,abs(delta)/scale)
        return total/sum(t[2] for t in terms)
    return cost


def choose(lines, voice=True, continuity=True):
    """Return selected IDs and incoming costs. Locked lines constrain both neighbors."""
    groups = []
    for line in lines:
        candidates = [c for c in line["options"] if c.get("ok") and (not c.get("unverified") or c.get("approval")) and
                      (not voice or c.get("cosine") is not None or line.get("locked"))]
        if line.get("locked"):
            candidates = [c for c in candidates if c["id"] == line["selected"]]
        groups.append(candidates)
    answer = [(None,None)]*len(lines)
    a,b = (.6,.4) if voice and continuity else (1,1)
    i = 0
    while i < len(lines):
        if not groups[i]:
            i += 1
            continue
        start = i
        history = []
        scores = {}
        while i < len(lines) and groups[i]:
            edge = None
            if i > start:
                if continuity and not lines[i].get("break_before"):
                    edge = boundary(groups[i-1],groups[i],lines[i-1].get("question"))
                if not edge:
                    break
            current, back = {}, {}
            for c in groups[i]:
                value = a*(1+(c.get("cosine") or 0))/2 if voice else 0
                parent, cost = None,None
                if edge:
                    best,parent,cost = max(((scores[p["id"]]-b*d,p["id"],d)
                                            for p in groups[i-1] for d in [edge(p,c)]),key=lambda t:t[0])
                    value += best
                current[c["id"]] = value
                back[c["id"]] = parent,cost
            scores = current
            history.append(back)
            i += 1
        key = max(scores,key=scores.get)
        for j in reversed(range(start,i)):
            parent,cost = history[j-start][key]
            if voice or i-start>1 or lines[j].get("locked"):
                answer[j] = key,cost
            key = parent
    return answer
