"""Prospective scoring summaries and block bootstrap diagnostics."""

import gzip
import json
import math
import time
from datetime import datetime

from ..domain.time_slots import TAIPEI


def reliability_metrics(days):
    n=sum(d[2] for d in days);eligible=sum(d[1] for d in days);a=sum(d[3] for d in days);b=sum(d[4] for d in days)
    return dict(origins=sum(d[0] for d in days),eligible=eligible,paired=n,coverage=n/eligible if eligible else None,model_mae=a/n if n else None,baseline_mae=b/n if n else None,mae_delta=(a-b)/n if n else None,mae_skill=1-a/b if b>0 else None)


def reliability_bootstrap(days,block,repeats=2000):
    import random
    # Moving contiguous calendar-day blocks; preserve all station pairs within an origin/day.
    # No wraparound between oldest/newest days. Deterministic for reproducibility.
    rng=random.Random(20261210+block);samples=[];skills=[];length=len(days)
    for _ in range(repeats):
        sample=[]
        while len(sample)<length:
            i=rng.randrange(length-block+1);sample.extend(days[i:i+block])
        m=reliability_metrics(sample[:length])
        if m['mae_delta'] is not None:samples.append(m['mae_delta'])
        if m['mae_skill'] is not None:skills.append(m['mae_skill'])
    def interval(values):
        if len(values)<.95*repeats:return None
        values.sort();return [values[math.floor(.025*(len(values)-1))],values[math.ceil(.975*(len(values)-1))]]
    return dict(block_days=block,repeats=repeats,valid_delta=len(samples),valid_skill=len(skills),delta_ci=interval(samples),skill_ci=interval(skills))


def registry_reliability(ident,now=None,audit_conn=None, *, initialize, read_scores):
    if audit_conn is None:initialize()
    now=int(time.time()) if now is None else int(now)
    # Exclude current partial Taipei day. Use at most 28 complete calendar days.
    midnight=int(datetime.fromtimestamp(now,TAIPEI).replace(hour=0,minute=0,second=0,microsecond=0).timestamp());start=midnight-28*86400
    days=[[0,0,0,0.,0.] for _ in range(28)];matured=[0]*28;scored=[0]*28
    with read_scores(ident, start, midnight, now, audit_conn) as rows:
        for slot,done,blob in rows:
            i=(slot-start)//86400;matured[i]+=1
            if done is None or done>now or blob is None:continue
            v=json.loads(gzip.decompress(blob));n=v['model']['n'];eligible=v['eligible']
            if not 0<=n<=eligible or n!=v['baseline']['n']:raise ValueError('評分配對不一致。')
            scored[i]+=1;d=days[i];d[0]+=int(n>0);d[1]+=eligible;d[2]+=n
            if n:d[3]+=n*v['model']['mae'];d[4]+=n*v['baseline']['mae']
    m=reliability_metrics(days);active=sum(d[2]>0 for d in days);total=sum(matured);complete=sum(scored)
    enough=active>=14 and m['origins']>=30 and (m['coverage'] or 0)>=.8 and total>0 and complete/total>=.8
    intervals=[reliability_bootstrap(days,b) for b in (1,2,3)] if enough else []
    recent=reliability_metrics(days[-7:]);recent_days=sum(d[2]>0 for d in days[-7:]);rm=sum(matured[-7:]);rs=sum(scored[-7:])
    recent_ok=recent_days>=5 and recent['origins']>=10 and (recent['coverage'] or 0)>=.8 and rm>0 and rs/rm>=.8
    warning=bool(recent_ok and recent['mae_delta']>=0)
    robust_worse=bool(intervals and all(i['delta_ci'] is not None and i['delta_ci'][0]>0 for i in intervals))
    return dict(start=start,end_exclusive=midnight,active_days=active,matured=total,scored=complete,metrics=m,intervals=intervals,sufficient=enough,recent=recent,recent_days=recent_days,recent_matured=rm,recent_scored=rs,recent_sufficient=recent_ok,warning=warning,robust_worse=robust_worse,automatic_retirement=False)
