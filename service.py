"""Session-scoped conversions for the MenuAtlas workbench."""
from pathlib import Path
import csv, io, os, subprocess, sys, tempfile, json, shutil, time, re, signal, zipfile
from types import SimpleNamespace
import engine as m

FIELDS = {
    "Categories": ["Category","Products","With addons","Status","Image URL","Category URL"],
    "Products": ["Product key","Category","Product","Price","Currency","Groups","Options","Detail status",
                 "Subcategory","Description","Original price","Discounted price","Unit","SKU","Product ID","Availability",
                 "Image URL","Product URL","Source URL"],
    "Addons": ["Product key","Category","Product","Group","Option","Price","Currency","Price type","Min","Max",
               "Required","Rule text","Source","Image URL","Product URL","Source URL"]
}
class MenuError(Exception):
    pass

def clean_table(name,rows):
    result=[]
    if not isinstance(rows,list) or len(rows)>50000:
        raise MenuError("Select a smaller MenuAtlas capture.")
    for src in rows:
        if not isinstance(src,dict):
            raise MenuError("This file does not contain menu rows.")
        row={}
        for key in FIELDS[name]:
            v=m.clean(src.get(key,''))[:8192]
            if key.endswith("URL"):
                try: v=m.safe_url("",v)
                except ValueError: v=""
            if key in m.NUMERIC_FIELDS:
                v=(float(v) if '.' in v else int(v)) if re.fullmatch(r'-?\d{1,12}(?:\.\d{1,5})?',v) else None
            row[key]=v
        result.append(row)
    return result

def normalize(raw):
    data={k:clean_table(k,raw.get(k.lower(),[])) for k in FIELDS}
    rows=data['Products']
    if not rows:
        raise MenuError("No products found. Open the menu in Chrome and try the extension.")
    lookup={p['Product key']:p for p in rows}
    if '' in lookup or len(lookup)!=len(rows):
        raise MenuError("Product keys are missing or repeated. Export a fresh capture.")
    categories={p['Category']:p for p in data['Categories']}
    counts=m.defaultdict(list)
    for a in data['Addons']:
        if not a['Product key']: continue
        parent=lookup.get(a['Product key'])
        if not parent:
            raise MenuError("An option refers to a missing product.")
        a['Category']=parent['Category'] or 'Uncategorized'
        a['Product']=parent['Product']
        counts[a['Product key']].append(a['Group'])
    for p in rows:
        k=p['Product key']
        p['Options']=len(counts[k])
        p['Groups']=len(set(counts[k]))
        p['Category']=p['Category'] or 'Uncategorized'
        categories.setdefault(p['Category'],dict(Category=p['Category'],Status='Read'))
    total=m.Counter(p['Category'] for p in rows)
    modified=m.Counter(p['Category'] for p in rows if p['Options'])
    for k,c in categories.items():
        c.update({'Products':total[k],'With addons':modified[k]})
    data['Categories']=clean_table('Categories',list(categories.values()))
    return data

def load_capture(raw):
    obj=json.loads(raw.decode("utf-8-sig"))
    if not isinstance(obj,dict) or obj.get('format')!='menuatlas/1':
        raise MenuError("Use Save for web app in the MenuAtlas extension, then select the JSON file.")
    return normalize(obj)

def documents(data):
    # All exports are generated in memory for this session.
    book=io.BytesIO()
    m.excel_book(book,*[data[n] for n in FIELDS])
    buf=io.BytesIO()
    with zipfile.ZipFile(buf,'w',compression=zipfile.ZIP_DEFLATED) as out:
        for n,rows in [*data.items(),("Missing photos",[p for p in data['Products'] if not p["Image URL"]])]:
            cols=FIELDS.get(n,FIELDS['Products'])
            sio=io.StringIO()
            writer=csv.writer(sio,quoting=csv.QUOTE_ALL)
            writer.writerow(cols)
            writer.writerows([m.excel_safe(r.get(k,'')) for k in cols] for r in rows)
            out.writestr(n+'.csv',sio.getvalue().encode('utf-8-sig'))
    return book.getvalue(),buf.getvalue()

def scan(url,source,mode,details,limit,update):
    url=url.strip() or ('https://example.invalid/' if source else '')
    if not url:
        raise MenuError("Enter the web address of a public menu.")
    if '://' not in url: url='https://'+url
    if not m.safe_url('',url): raise MenuError("Use a public menu URL without credentials or cart actions.")
    with tempfile.TemporaryDirectory(prefix='atlas-') as folder:
        root=Path(folder)
        if source:
            (root/'page.html').write_bytes(source)
        config={'url':url,'mode':mode,'details':details,'limit':limit,'out':folder}
        job=subprocess.Popen([sys.executable,'-u',str(Path(__file__).with_name('service.py'))],
            stdin=subprocess.PIPE,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True)
        try:
            job.stdin.write(json.dumps(config).encode());job.stdin.close()
            start=time.monotonic()
            while job.poll() is None:
                duration=time.monotonic()-start
                if duration>600: raise MenuError("The scan reached ten minutes. Capture this menu locally with the extension.")
                try: status=(root/'progress').read_text()[:160]
                except OSError: status="Opening menu"
                update(status,int(duration))
                time.sleep(.6)
        finally:
            if job.poll() is None:
                if os.name=='posix': os.killpg(job.pid,signal.SIGTERM)
                else: job.terminate()
                job.wait(timeout=5)
        if job.returncode:
            msg={2:"No products detected. Try Browser mode or the Chrome extension after selecting a location.",
                 3:"This site could not be loaded. Use a public menu link or capture it in your browser.",
                 4:"The server browser is unavailable. Try Fast mode or the Chrome extension."}
            raise MenuError(msg.get(job.returncode,"This page could not be processed. Try the Chrome extension."))
        raw={}
        target=next(root.glob('*/menu.csv')).parent
        for key,file in [('products','menu'),('categories','categories'),('addons','addons')]:
            with (target/(file+'.csv')).open(newline='',encoding='utf-8-sig') as f:
                raw[key]=list(csv.DictReader(f))
        return normalize(raw)

def run_job(job):
    folder=Path(job['out'])
    saved=folder/'page.html'
    browser=not saved.exists() and job['mode']=='Browser'
    path=shutil.which('chromium') or shutil.which('google-chrome')
    if browser and not path:return 4
    kwargs=dict(url=job['url'],out=job['out'],file=str(saved) if saved.exists() else None,
        details=job['details'] and not saved.exists(),browser_path=path if browser else None,browser=browser,
        interactive=False,learn=False,hint='',pick=False,no_auto=False,categories=True,wait=1.6,
        max_pages=40,max_categories=50,max_details=job["limit"],delay=.5,timeout=18,scrolls=12,currency="")
    def progress(*parts,**kwargs):
        if not parts:return
        msg=str(parts[0]).strip()
        if msg.startswith(('[Page','[Product','[Category','[Detail')):
            (folder/'progress').write_text(msg.split(']')[0].lstrip('['))
    m.print=progress
    try:return m.run(SimpleNamespace(**kwargs))
    except Exception:return 3

if __name__=='__main__':
    sys.exit(run_job(json.load(sys.stdin)))

