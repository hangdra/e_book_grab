"""Shared timing rules for a verified one-part replacement."""

def replace_part(m,i,asset,count):
    """Update offsets, duration and logical size in place."""
    r=m["pool"];parts=r["parts"];delta=count-parts[i]["count"]
    parts[i].update(asset_id=asset,count=count)
    for p in parts[i+1:]:p["start"]+=delta
    r["count"]+=delta
    sr=r["sample_rate"];segs=m["segments"];cursor_ms=0;cursor=0
    # Preserve exact inter-part gaps from the existing recipe. Recompute time
    # offsets from sample coordinates just as normal metadata assembly does.
    while cursor<len(parts):
        n=int(segs[cursor]["part_count"])
        if not 1<=n<=len(parts)-cursor or any(segs[k]["index"]!=segs[cursor]["index"] for k in range(cursor,cursor+n)):
            raise ValueError("原块时间轴结构变化")
        start=parts[cursor]["start"]
        for k in range(cursor,cursor+n):
            a=parts[k]["start"]
            end=parts[k+1]["start"] if k+1<cursor+n else a+parts[k]["count"]
            segs[k]["start_ms"]=cursor_ms+round((a-start)*1000/sr)
            segs[k]["duration_ms"]=round((end-start)*1000/sr)-round((a-start)*1000/sr)
        cursor_ms+=round((parts[cursor+n-1]["start"]+parts[cursor+n-1]["count"]-start)*1000/sr)
        cursor+=n
    if parts[0]["start"]!=0 or parts[-1]["start"]+parts[-1]["count"]!=r["count"]:
        raise ValueError("原块不是独立句片的紧凑时间轴")
    m["duration_ms"]=round(r["count"]*1000/sr)
    m["logical_bytes"]=round(r["count"]/sr*(r["bitrate"] or 24000)/8) if r["format"]=="opus" else r["count"]*2+44
    m["bytes"]=m["logical_bytes"]
