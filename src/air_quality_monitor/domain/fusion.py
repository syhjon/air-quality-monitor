"""Regional bias correction, fitting and model comparison rules."""

import math

from ..domain.geo import distance_m

# V2.0 RC7: offline regional forecast calibration, never a live deployment.
REGIONAL_FUSION_PROTOCOL='regional-two-model-bias-convex-v1'


REGIONAL_FUSION_THRESHOLDS={'min_pairs':30,'min_times':10,'min_coverage':.8,'min_time_coverage':.8}


def fusion_nearest(rows,targets,km):
    # Latitude buckets bound work; final ordering uses exact great-circle distance.
    bins={}
    for r in rows:
        bins.setdefault(math.floor(r[1]),[]).append(r)
    out=[];pad=km/110
    for y,x in targets:
        best=None
        for b in range(math.floor(y-pad),math.floor(y+pad)+1):
            for r in bins.get(b,()):
                if abs(r[1]-y)>pad:continue
                d=distance_m(y,x,r[1],r[2]);key=(d,r[1],r[2])
                if d<=km*1000 and (best is None or key<best[0]):best=(key,r)
        out.append((best[1],best[0][0]) if best else None)
    return out


def fusion_vectors(kind,r):
    return (r[3],) if kind=='pm25' else (r[4],r[5])


def fusion_fit(kind,pairs):
    # Bias defined as forecast minus reference. Fit ONLY calibration rows.
    # A shared scalar weight for U/V preserves vector geometry.
    if not pairs:return None
    n=len(pairs);dim=1 if kind=='pm25' else 2
    bias=[[sum(p['values'][i][j]-p['reference'][j] for p in pairs)/n for j in range(dim)] for i in range(2)]
    num=den=0.
    for p in pairs:
        for j in range(dim):
            a=p['values'][0][j]-bias[0][j];b=p['values'][1][j]-bias[1][j];d=a-b
            den+=d*d;num+=d*(p['reference'][j]-b)
    if den<=1e-12*n*dim:return None # indistinguishable corrected inputs, no identifiable weight
    w=max(0.,min(1.,num/den))
    return dict(bias=bias,weights=[w,1-w],objective='calibration squared vector error before PM2.5 nonnegative clipping',training_pairs=n,denominator=den)


def fusion_predictions(kind,values,fit):
    def clip(v):return (max(0.,v[0]),) if kind=='pm25' else tuple(v)
    a,b=values;out={'source_1':tuple(a),'source_2':tuple(b),'equal_raw':clip([(x+y)/2 for x,y in zip(a,b)])}
    if fit is not None:
        c=[[v[j]-fit['bias'][i][j] for j in range(len(v))] for i,v in enumerate(values)]
        w=fit['weights'];out.update(corrected_1=clip(c[0]),corrected_2=clip(c[1]),equal_corrected=clip([(x+y)/2 for x,y in zip(*c)]),fusion=clip([w[0]*x+w[1]*y for x,y in zip(*c)]))
    return out


def fusion_scores(kind,pairs,fit=None):
    errors={}
    for p in pairs:
        for name,pred in fusion_predictions(kind,p['values'],fit).items():
            d=tuple(x-y for x,y in zip(pred,p['reference']));norm=math.hypot(*d)
            a=errors.setdefault(name,[0,0.,0.,[0.]*len(d)]);a[0]+=1;a[1]+=norm;a[2]+=norm*norm
            for j,v in enumerate(d):a[3][j]+=v
    return {k:dict(n=a[0],mae=a[1]/a[0],rmse=math.sqrt(a[2]/a[0]),bias=[v/a[0] for v in a[3]]) for k,a in errors.items()}


def fusion_gate(report,skill=False):
    t=REGIONAL_FUSION_THRESHOLDS;m=report['metrics'];f=m.get('fusion',{})
    checks=dict(pairs=report['common']>=t['min_pairs'],times=report['scored_times']>=t['min_times'],coverage=report['coverage']>=t['min_coverage'],time_coverage=report['time_coverage']>=t['min_time_coverage'])
    if skill:
        # Predeclared, no tuning based on screening or test. Both raw sources
        # and the equal-weight corrected ensemble are meaningful comparators.
        checks.update(fusion_present=bool(f),not_worse_mae_raw=bool(f) and all(f['mae']<=m[k]['mae']+1e-10 for k in ('source_1','source_2','equal_raw')),
                      not_worse_rmse_corrected=bool(f) and all(f['rmse']<=m[k]['rmse']+1e-10 for k in ('corrected_1','corrected_2','equal_corrected')),
                      improves_raw_equal=bool(f) and f['rmse']<m['equal_raw']['rmse']-1e-10)
    return dict(passed=all(checks.values()),checks=checks)
