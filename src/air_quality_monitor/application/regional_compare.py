"""Compare archived regional results with observations."""

import math
import sqlite3

from ..aq_forecast import wind_vector
from ..domain.environment import env_time
from ..domain.geo import distance_m
from ..domain.regional import REGIONAL_SOURCES, regional_targets
from ..domain.time_slots import STEP, expected_slot


def regional_compare(kind,valid,bbox,spacing,asof=None,tolerance=0,km=60,wind_assumption=False, *, initialize, open_archive):
    # Diagnostic comparison only: nearest source sample to each fixed anchor.
    # One coherent batch per source (no mosaic of different model runs).
    initialize();t=env_time(valid);cut=env_time(asof) if asof is not None else None
    if not 0<=tolerance<=1800 or not 0<km<=200:raise ValueError('時間容許差 0～1800 秒、空間容許差 0～200 km。')
    if kind not in ('pm25','wind'):raise ValueError('比較類型須 pm25 或 wind。')
    if cut is not None and cut>t:raise ValueError('as-of 不得晚於目標時間。')
    targets=regional_targets(bbox,spacing);sources=[k for k,v in REGIONAL_SOURCES.items() if v['kind']==kind];data={};meta={}
    w,s,e,n=bbox;pad=km/110;max_lat=min(90,max(abs(s),abs(n))+pad);lon_pad=180 if max_lat>=89 else min(180,pad/max(.001,math.cos(math.radians(max_lat))))
    west,east=w-lon_pad,e+lon_pad
    if west< -180 or east>180:west,east=-180,180
    bounds=(s-pad,n+pad,west,east)
    with open_archive() as view:
        for source in sources:
            data[source], meta[source] = view.comparison_rows(source, t, cut, bounds, tolerance)
        # Local WoT historical observations are a separate retrospective reference.
        # Current catalog / revised archive cannot prove availability at a past as-of.
        data['wot']=[];meta['wot']={'reason':'本地 WoT 無資料、時點不合，或嚴格 as-of 不支援事後封存。'}
        if cut is None and t%STEP==0 and t<=expected_slot() and (kind=='pm25' or wind_assumption):
            try:
                arc=view.observations()
                if kind=='pm25':
                    p=arc.snapshot(t,0,0,1,True)
                    if p:data['wot']=[(t,y,x,v,None,None) for _,y,x,v,_ in p['map_points']]
                else:
                    p=arc.wind(t);vt=p['wind_slot']
                    if abs(vt-t)<=tolerance:
                        for r in p['points']:
                            v=wind_vector(r['speed'],r['direction'])
                            if v is not None:data['wot'].append((vt,r['lat'],r['lon'],None,*v))
                if data['wot']:meta['wot']={'valid':data['wot'][0][0],'retrospective':True,'wind_assumption':kind=='wind','manifest':arc.manifest}
            except sqlite3.OperationalError:pass  # no existing Taiwanese archive yet
    anchors=[];pairs=[];names=sources+['wot']
    for y,x in targets:
        match={}
        for name in names:
            # WOT point measurements and regional grid values are not equivalent
            # supports; report offset and never interpolate or fill absent values.
            best=None
            for r in data[name]:
                d=distance_m(y,x,r[1],r[2])
                if d<=km*1000 and (best is None or (d,r[1],r[2])<best[0]):best=((d,r[1],r[2]),r)
            if best:
                r=best[1];match[name]=dict(valid=r[0],lat=r[1],lon=r[2],distance_m=best[0][0],offset_seconds=r[0]-t,pm25=r[3],u=r[4],v=r[5])
            else:match[name]=None
        anchors.append(dict(lat=y,lon=x,sources=match))
    # Evaluate pairs on the all-three intersection and also report pairwise
    # availability. Do not interpret agreement as accuracy or calibrate weights.
    common=[a for a in anchors if all(a['sources'][n] is not None for n in names)]
    for i,a in enumerate(names):
        for b in names[i+1:]:
            def differences(rows):
                return [((r['sources'][a]['pm25']-r['sources'][b]['pm25']) if kind=='pm25' else math.hypot(r['sources'][a]['u']-r['sources'][b]['u'],r['sources'][a]['v']-r['sources'][b]['v'])) for r in rows]
            paired=[r for r in anchors if r['sources'][a] is not None and r['sources'][b] is not None];d=differences(paired);dc=differences(common)
            def stats(v):return dict(n=len(v),mean_abs_difference=sum(abs(x) for x in v)/len(v) if v else None,rms_difference=math.sqrt(sum(x*x for x in v)/len(v)) if v else None,signed_mean_difference=sum(v)/len(v) if v and kind=='pm25' else None)
            pairs.append(dict(a=a,b=b,pairwise=stats(d),all_three=stats(dc)))
    return dict(kind=kind,valid=t,asof=cut,bbox=bbox,spacing=spacing,tolerance_seconds=tolerance,max_distance_km=km,source_metadata=meta,anchors=anchors,common=len(common),total=len(anchors),coverage={n:sum(a['sources'][n] is not None for a in anchors)/len(anchors) for n in names},pairs=pairs,unique_matches={n:len({(a['sources'][n]['valid'],a['sources'][n]['lat'],a['sources'][n]['lon']) for a in anchors if a['sources'][n] is not None}) for n in names},weights=None,warning='近鄰配對差異不是準確率；空間支持、RH、平均時段、模式來源相依性及 WoT 風場假設均未消除。')
