"""Run the saved MicroCast operational cells on a disposable Linux runner."""
from pathlib import Path
from datetime import datetime, timezone, timedelta
import argparse, json, re, shutil, subprocess, sys, os

ROOT_OLD='/content/drive/MyDrive/Ithaca_MicroCast_V3'
CYCLE=re.compile(r'\d{8}_\d{2}')
KEEP_HOURS=72
MAX_RUNS=12
MAX_MB=600

def load(p): return json.loads(p.read_text(encoding='utf-8'))
def write(p,data): p.write_text(json.dumps(data,separators=(',',':'),ensure_ascii=False),encoding='utf-8')
def stamp(x): return datetime.fromisoformat(x.replace('Z','+00:00')).astimezone(timezone.utc)
def size(p): return sum(f.stat().st_size for f in p.rglob('*') if f.is_file())
def prune(p, target, reserve=0, protect=None):
    """Operate ONLY on the disposable public directory, never scientific data."""
    p=Path(p)
    cat=p/'catalog.json'
    runs=p/'runs'; runs.mkdir(parents=True,exist_ok=True)
    entries=load(cat).get('runs',[]) if cat.exists() else []
    good=[]
    for e in entries:
        cid=e.get('id','')
        if not CYCLE.fullmatch(cid): raise ValueError('Invalid run identifier')
        expected=f'runs/{cid}/run.json'
        if e.get('path') != expected: raise ValueError('Unexpected catalog path')
        dt=stamp(e['initialization'])
        if dt.strftime('%Y%m%d_%H')!=cid: raise ValueError('Catalog initialization mismatch')
        if (p/expected).is_file() and (target-timedelta(hours=KEEP_HOURS)<dt<=target or cid==protect): good.append(e)
    good.sort(key=lambda e: e['initialization'],reverse=True)
    good=good[:MAX_RUNS-(1 if reserve else 0)]
    def remove_unlisted():
        ids={x['id'] for x in good}
        for d in runs.iterdir():
            if not d.is_dir() or d.is_symlink() or not CYCLE.fullmatch(d.name): raise ValueError(f'Unexpected run folder: {d}')
            if d.name not in ids: shutil.rmtree(d)
    remove_unlisted()
    while size(p)>((MAX_MB-reserve)*1024**2) and len(good)>int(bool(protect)):
        candidates=[i for i,x in enumerate(good) if x['id']!=protect]
        if not candidates: break
        good.pop(candidates[-1]); remove_unlisted()
    write(cat,{'schema':1,'runs':good})
    return good

def check_public(p):
    cat=load(p/'catalog.json')
    if not cat['runs']: raise RuntimeError('Empty public catalog')
    for f in p.rglob('*'):
        if f.is_symlink(): raise RuntimeError('Symlinks are not allowed')
        if not f.is_file(): continue
        r=f.relative_to(p); parts=r.parts
        allowed=r.as_posix() in {'index.html','catalog.json','.nojekyll','map_context.json','station_summary.json','station_observations.json'}
        allowed |= parts[0]=='science' and len(parts)==2 and f.suffix=='.png'
        allowed |= parts[0]=='runs' and len(parts)>=3 and bool(CYCLE.fullmatch(parts[1])) and (f.name=='run.json' or f.suffix=='.png')
        if not allowed: raise RuntimeError('Unexpected public file: '+str(r))
    for e in cat['runs']:
        rp=p/e['path']; d=load(rp)
        if stamp(d['initialization'])!=stamp(e['initialization']): raise RuntimeError('Run mismatch')
        for product in d['products'].values():
            for layers in product['resolutions'].values():
                for paths in layers.values():
                    for f in paths:
                        if f:
                            dest=rp.parent/f
                            if not dest.resolve().is_relative_to(rp.parent.resolve()) or not dest.is_file(): raise RuntimeError('Missing or unsafe forecast frame')
    if size(p)>MAX_MB*1024**2: raise RuntimeError('Public package exceeds configured size cap')

def run():
    ap=argparse.ArgumentParser()
    ap.add_argument('--root',required=True,type=Path);ap.add_argument('--public-cache',required=True,type=Path);ap.add_argument('--cycle',default='')
    a=ap.parse_args(); root=a.root.resolve(); rolling=a.public_cache.resolve()
    if not (root/'runtime/stages').is_dir() or not (root/'registry').is_dir(): raise RuntimeError('Invalid private runtime bundle')
    if rolling==root or rolling.is_relative_to(root): raise RuntimeError('Cache must be separate from runtime')
    now=datetime.now(timezone.utc)
    target=stamp(a.cycle) if a.cycle else (now-timedelta(hours=2,minutes=30)).replace(minute=0,second=0,microsecond=0)
    if not a.cycle: target=target.replace(hour=(target.hour//6)*6)
    if target.minute or target.second or target.microsecond or target.hour%6 or target>now: raise ValueError('Specify a past 00/06/12/18Z cycle (ISO 8601 UTC).')
    cid=target.strftime('%Y%m%d_%H')
    print('Target HRRR cycle',target.isoformat(),flush=True)
    # Registry paths are portable, rebase the original absolute Colab path.
    for p in [p for p in root.rglob('*.json') if 'runtime' not in p.relative_to(root).parts]:
        p.write_text(p.read_text().replace(ROOT_OLD,str(root)))
    def execute(name,required=True,manifest=None):
        src=(root/'runtime/stages'/f'{name}.py').read_text()
        src=re.sub(r'^[ \t]*from google\.colab import drive[ \t]*$', '',src,flags=re.M)
        src=re.sub(r'^([ \t]*)drive\.mount\([^\n]*\).*$',r'\1pass',src,flags=re.M)
        src=src.replace(ROOT_OLD,str(root))
        if name=='41': src=re.sub(r'^RUN_UTC\s*=\s*None.*$',f'RUN_UTC = {target.isoformat()!r}',src,flags=re.M)
        if name=='export':
            src=src.replace('MAX_NEW_RUNS = 8','MAX_NEW_RUNS = 1').replace('MAX_PUBLIC_MB = 700','MAX_PUBLIC_MB = 600').replace('REBUILD_EXISTING = False','REBUILD_EXISTING = True')
        dst=root/'runtime'/f'executing_{name}.py'
        dst.write_text('from IPython.display import display\n'+src)
        try:
            if manifest: (root/'registry'/manifest).unlink(missing_ok=True)
            subprocess.run([sys.executable,str(dst)],cwd=root,check=True,env=dict(os.environ,MPLBACKEND='Agg',OMP_NUM_THREADS='2',OPENBLAS_NUM_THREADS='2'))
            if manifest:
                m=load(root/'registry'/manifest)
                if stamp(m['initialization_utc'])!=target: raise RuntimeError('Stage returned different forecast cycle')
            return True
        except Exception:
            if manifest: (root/'registry'/manifest).unlink(missing_ok=True)
            if required: raise
            print('Optional stage failed; publishing remaining verified guidance:',name,flush=True)
            return False
    for name,manifest in [('41','latest_live_hrrr_v3.json'),('42A','latest_live_features_v3.json'),('42B','latest_live_microcast_v3.json')]: execute(name,manifest=manifest)
    if (root/'registry/latest_precipitation_model_v3.json').exists(): execute('42C',False,'latest_live_precipitation_v3.json')
    for name,manifest in [('42D','latest_live_winter_v3.json'),('42E','latest_live_winter_bounds_v3.json'),('43','latest_operational_products_v3.json')]: execute(name,manifest=manifest)
    if execute('47',False,'latest_extended_hrrr_v3.json'):
        if not execute('48',False,'latest_extended_microcast_v3.json'):
            for f in (root/'data/operational/HRRR').rglob('microcast_extended_forecast_100m.nc'): f.unlink()
    p=root/'website_portal_public'
    if p.exists(): raise RuntimeError('Expected fresh private runtime workspace')
    if rolling.exists(): shutil.copytree(rolling,p)
    else: p.mkdir()
    template=root/'runtime/site_template'
    if not (template/'station_observations.json').exists(): (p/'station_observations.json').unlink(missing_ok=True)
    shutil.copytree(template,p,dirs_exist_ok=True)
    prune(p,target,reserve=150)
    # Free extra cache space if necessary, retry export once without older public frames.
    try: execute('export')
    except Exception:
        print('Retrying export with an empty disposable public run cache',flush=True)
        shutil.rmtree(p/'runs'); (p/'catalog.json').unlink(missing_ok=True); (p/'runs').mkdir()
        execute('export')
    entries=prune(p,target,protect=cid)
    if not entries or entries[0]['id']!=cid: raise RuntimeError('New cycle was not exported')
    check_public(p)
    if rolling.exists(): shutil.rmtree(rolling)
    shutil.copytree(p,rolling)
    print('PUBLICATION READY',cid,len(entries),'runs',round(size(rolling)/1024**2,1),'MB',flush=True)

if __name__=='__main__': run()
