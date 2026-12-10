"""Bounded read-only local history inventory; no message bodies, IDs or network output."""
import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import shutil
import sqlite3
import time


def inspect(path, *, max_rows=100000, seconds=3, configured_limit=None):
    if type(max_rows) is not int or not 1<=max_rows<=100000 or not 0<seconds<=10:
        raise ValueError("Invalid read allowance")
    if configured_limit is not None and (type(configured_limit) is not int or configured_limit<1):
        raise ValueError("Invalid configured retention limit")
    path=Path(path).resolve(strict=True)
    deadline=time.monotonic()+seconds
    result=dict(schema=1,mode='read-only local inventory',aws_reads=0,network_calls=0,
                configured_retention_limit=configured_limit,read_limit=max_rows,
                examined_rows=0,scan_complete=False,limit_reached=False,time_limit_reached=False,
                dates=[],candidate_comparisons=[],diagnostics={},
                database_bytes=path.stat().st_size,filesystem_free_bytes=shutil.disk_usage(path.parent).free,
                limitation='Retained observations do not prove continuous capture, direct RF paths or antenna causation.')
    days=defaultdict(lambda:dict(rows=0,signal_rows=0,nodes=set(),pairs=defaultdict(Counter)))
    problems=Counter()
    db=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=.2)
    try:
        db.execute('PRAGMA query_only=ON')
        db.set_progress_handler(lambda: int(time.monotonic()>deadline),1000)
        columns={r[1] for r in db.execute('PRAGMA table_info(packets)')}
        required={'id','source_id','protocol','timestamp','rssi'}
        result['missing_required_columns']=sorted(required-columns)
        if result['missing_required_columns']:
            return result
        for name,order in (('first_retained_row','ASC'),('last_retained_row','DESC')):
            row=db.execute('SELECT id,timestamp FROM packets ORDER BY id '+order+' LIMIT 1').fetchone()
            result[name]=dict(row_id=row[0],timestamp=row[1]) if row else None
        optional=('via_mqtt','frequency_mhz','spreading_factor','bandwidth_khz','capture_source')
        fields=['source_id','protocol','timestamp','rssi']+[name if name in columns else 'NULL AS '+name for name in optional]
        cursor=db.execute('SELECT '+','.join(fields)+' FROM packets ORDER BY id DESC LIMIT ?',(max_rows+1,))
        for row in cursor:
            if result['examined_rows']>=max_rows:
                result['limit_reached']=True
                break
            if time.monotonic()>deadline:
                result['time_limit_reached']=True
                break
            result['examined_rows']+=1
            node,protocol,stamp,rssi,mqtt,freq,sf,bw,capture=row
            try:
                ts=datetime.fromisoformat(stamp)
                if ts.tzinfo is None:
                    raise ValueError()
                ts=ts.astimezone(timezone.utc)
            except (TypeError,ValueError,OverflowError):
                problems['invalid_or_naive_timestamp']+=1
                continue
            day=days[ts.date().isoformat()]
            day['rows']+=1
            if mqtt is None:
                problems['mqtt_provenance_missing']+=1
                continue
            if mqtt:
                problems['mqtt_rows']+=1
                continue
            if not isinstance(node,str) or not node or protocol not in ('meshtastic','meshcore'):
                problems['unknown_source_or_protocol']+=1
                continue
            if not isinstance(rssi,(int,float)) or not math.isfinite(rssi) or not -141<=rssi<=0:
                problems['missing_or_invalid_rssi']+=1
                continue
            day['signal_rows']+=1
            day['nodes'].add((protocol,node))
            if (any(not isinstance(v,(int,float)) or not math.isfinite(v) or v<=0 for v in (freq,sf,bw)) or sf!=int(sf) or not 5<=sf<=12):
                problems['unknown_radio_settings']+=1
                continue
            if not isinstance(capture,str) or not capture.strip():
                problems['unknown_capture_source']+=1
                continue
            day['pairs'][(node,protocol,capture,freq,sf,bw)][ts.hour]+=1
        else:
            result['scan_complete']=True
    except sqlite3.OperationalError as exc:
        if getattr(exc,'sqlite_errorcode',None)==sqlite3.SQLITE_INTERRUPT:
            result['time_limit_reached']=True
        else:
            raise
    finally:
        db.close()
    names=sorted(days)
    for index,name in enumerate(names):
        d=days[name]
        result['dates'].append(dict(date_utc=name,retained_rows=d['rows'],signal_rows=d['signal_rows'],
                                    distinct_nodes=len(d['nodes']),boundary_date=index in (0,len(names)-1)))
    # Keep report bounded and omit identifiers. Candidates are leads, not complete runs.
    for i,before in enumerate(names[-7:]):
        for after in names[-7:][i+1:]:
            a,b=days[before]['pairs'],days[after]['pairs']
            qualifying=0;hours=[];counts=[0,0]
            for key in set(a)&set(b):
                shared=set(a[key])&set(b[key])
                n=[sum(side[key][h] for h in shared) for side in (a,b)]
                if len(shared)>=2 and min(n)>=5:
                    qualifying+=1;hours.append(len(shared));counts=[counts[j]+n[j] for j in (0,1)]
            if qualifying:
                result['candidate_comparisons'].append(dict(before=before,after=after,
                    qualifying_node_radio_groups=qualifying,min_shared_utc_hours=min(hours),signal_rows=counts))
    result['candidate_comparisons']=sorted(result['candidate_comparisons'],key=lambda d:(-d['qualifying_node_radio_groups'],-d['min_shared_utc_hours'],d['after']),reverse=False)[:10]
    result['diagnostics']=dict(problems)
    if names:
        result['observed_date_span']=[names[0],names[-1]]
    result['retention_change_recommended']=False
    result['next']='Review retained dates, settings and operator consent before any export or retention change.'
    return result


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--database',type=Path,required=True)
    parser.add_argument('--configured-limit',type=int)
    parser.add_argument('--max-rows',type=int,default=100000)
    args=parser.parse_args()
    print(json.dumps(inspect(args.database,max_rows=args.max_rows,configured_limit=args.configured_limit),indent=2))
