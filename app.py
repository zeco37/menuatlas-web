from pathlib import Path
import base64,json,io,threading
from contextlib import contextmanager
import pandas as pd
import streamlit as st
from service import FIELDS,MenuError,load_capture,documents,scan,normalize

BASE=Path(__file__).parent
ICON=BASE/'icon.png'
EXT=BASE/'MenuAtlas_Chrome.zip'
st.set_page_config(page_title="MenuAtlas · Menu workspace",page_icon=str(ICON),layout="wide",initial_sidebar_state="collapsed")
st.html("""<style>
:root{color-scheme:light}
[data-testid="stAppViewContainer"],.stApp{background:#f4f6fb!important;color:#142747}
[data-testid="stHeader"]{background:transparent;height:0}header [data-testid="stToolbar"]{opacity:.15}
header [data-testid="stToolbar"]:hover{opacity:1}
[data-testid="stMainBlockContainer"]{max-width:1140px;padding:1.85rem 2rem 4rem}
[data-testid="stVerticalBlock"]{gap:.94rem}
[data-testid="stVerticalBlockBorderWrapper"],[data-testid="stVerticalBlock"][data-border="true"],[data-testid="stContainer"]{border-radius:19px}
[data-testid="stVerticalBlock"][data-border="true"],[data-testid="stVerticalBlockBorderWrapper"]:has(>.atlas-panel),.st-key-source,.st-key-review,.st-key-tools{background:#fff;border:1px solid #dce3ef!important;box-shadow:0 4px 8px #2a477604;padding:22px!important;border-radius:20px}
[data-testid="stMetric"]{border:1px solid #dce3ee;background:white;border-radius:16px;padding:13px 17px}
[data-testid="stMetricValue"]{color:#132950;letter-spacing:-1.2px;font-size:30px;font-weight:680}
[data-testid="stMetricLabel"]{color:#53647c}
[data-testid="stBaseButton-primary"],[data-testid="stBaseButton-primaryFormSubmit"],[data-testid="stBaseButton-primaryDownload"],[data-testid="stDownloadButton"] [kind=primary]{background:#1647d9!important;border-color:#1647d9!important;color:white!important}
.stButton button,.stDownloadButton button,.stFormSubmitButton button{border-radius:11px;min-height:45px;font-weight:600}
.stButton button p,.stDownloadButton button p{font-size:14px;font-weight:650}
.stTextInput input{background:#f8faff;color:#193459}
[data-testid="stTextInputRootElement"]{border-radius:11px;border:1px solid #cdd8e8;min-height:46px}
[data-testid="stCaptionContainer"],[data-testid="stCaptionContainer"] p{font-size:13px;color:#576d8c;line-height:1.45}
[data-testid="stButtonGroup"] button[aria-pressed="true"],[data-testid="stButtonGroup"] button[kind*="Active"]{color:#1647d9!important;background:#ebf1ff!important;border-color:#b9cbfe!important}
[data-testid="stButtonGroup"] button{min-height:42px}
[data-testid="stFileUploaderDropzone"]{background:#f5f8ff;border:1px dashed #bdcfe9;border-radius:12px}
.atbar{display:flex;align-items:center;gap:11px;margin:0 0 4px;color:#12294c}.atbar strong{font-size:24px;font-weight:760;letter-spacing:-1px}.atbar .pill{margin-left:auto;display:flex;align-items:center;gap:7px;border:1px solid #c9e6e0;color:#126551;background:#e9f8f5;border-radius:32px;font-size:12px;padding:6px 13px;font-weight:550}.pill i{height:7px;width:7px;background:#129b73;border-radius:8px}
.athero{background:linear-gradient(112deg,#0f2348,#112f66 68%,#184295);border-radius:22px;color:#f8fbff;min-height:218px;display:flex;align-items:center;justify-content:space-between;overflow:hidden;position:relative}
.atcopy{padding:30px 12px 32px 34px;position:relative;z-index:1}
.atk{font-size:11px;letter-spacing:2px;color:#96f5cf;font-weight:700}.ath{font-size:clamp(30px,3.4vw,46px);line-height:1.09;letter-spacing:-1.85px;margin:12px 0 14px;font-weight:730}
.atdesc{font-size:15px;color:#d6e2fa;line-height:1.6;max-width:505px}.atart{width:37%;align-self:stretch;display:flex;align-items:center;flex-shrink:0}
.atheading{font-size:20px;letter-spacing:-.65px;font-weight:700;color:#142747;line-height:1.35}.atnumber{font-size:11px;font-weight:750;letter-spacing:1.2px;color:#2255d8;margin-bottom:7px}.atnote{line-height:1.6;color:#556c8b;font-size:14px;margin:6px 0 0}.atfoot{color:#637794;text-align:center;font-size:12px;padding:10px}.atlink{display:flex;align-items:center;gap:10px;margin-top:3px}.atlink span{background:#eaf0ff;width:36px;height:36px;border-radius:12px;display:grid;place-items:center}
@media(max-width:720px){[data-testid="stMainBlockContainer"]{padding:16px 12px 50px}.atcopy{padding:25px}.atart{display:none}.st-key-source,.st-key-tools,.st-key-review{padding:15px!important}.atbar strong{font-size:21px}.ath{font-size:34px}}
button[data-variant="segmented_control"][aria-checked="true"],button[kind="segmented_controlActive"]{color:#174ccb!important;background:#eef3ff!important;border-color:#2057d5!important;box-shadow:none!important}
button[data-variant="segmented_control"]{min-height:40px}
[data-testid="stCheckbox"] label[data-selected] > div:first-of-type,[data-testid="stCheckbox"] label:has(input[role=switch]:checked) > div:first-child{background-color:#1647d9!important}
.atart img{display:block;max-height:230px;object-fit:contain}
@media(prefers-color-scheme:dark){.stApp,.stApp [data-testid="stMain"]{background:#101b31!important}.atbar strong,.atheading,[data-testid="stMetricValue"]{color:#eaf1ff}.st-key-source,.st-key-review,.st-key-tools,[data-testid="stMetric"],[data-testid="stVerticalBlock"][data-border="true"]{background:#152540!important;border-color:#2c4267!important;color:#f4f8ff!important}.atnote,.atfoot,[data-testid="stCaptionContainer"] p,[data-testid="stMetricLabel"]{color:#b3c7e8}.atnumber{color:#95cafa}}
</style>""")
logo=base64.b64encode(ICON.read_bytes()).decode()
st.html(f'<div class="atbar"><img width="40" height="40" src="data:image/png;base64,{logo}"><strong>MenuAtlas</strong><div class="pill"><i></i> Session workspace</div></div>')
@st.cache_resource
def capacity():
    return threading.BoundedSemaphore(2)
@contextmanager
def slot():
    lock=capacity()
    if not lock.acquire(blocking=False):
        raise MenuError("All scan slots are busy. Try again shortly, or use the extension locally.")
    try:
        yield
    finally:
        lock.release()

def heading(s): st.html('<div class="atheading">'+s+'</div>')
def guide():
    with st.expander("Install and use the extension"):
        st.markdown("""1. Extract the downloaded ZIP into a folder you can keep.
2. Open **chrome://extensions** in Chrome. Turn on **Developer mode**, choose **Load unpacked** and select the folder containing manifest.json.
3. Open the restaurant menu and click the MenuAtlas icon. Open one item with add-ons and select **Check open product**.
4. Return to the grid and select **Scan this menu**. Keep the tab open. You can download Excel there or select **Save for web app** and upload the JSON here.""")
def activate(data,label):
    st.session_state.output=(data,label,documents(data))
    for k in ['q','filter','section']:
        st.session_state.pop(k,None)
def demo():
    obj={'format':'menuatlas/1','categories':[],'products':[],'addons':[]}
    for i,(c,p,v) in enumerate([('Bowls','Sesame chicken',59),('Bowls','Garden bowl',48),('Sides','Sweet potato fries',22),('Drinks','Orange juice',20)],1):
        obj['products'].append({'Product key':'P%05d'%i,'Category':c,'Product':p,'Price':v,'Currency':'MAD','Detail status':'Demo'})
    for k,group,option,price,low,high in [(1,'Choose a base','Rice',0,1,1),(1,'Choose a base','Quinoa',5,1,1),(2,'Extras','Avocado',9,0,2),(2,'Extras','Lemon',0,0,2)]:
        obj['addons'].append({'Product key':'P%05d'%k,'Group':group,'Option':option,'Price':price,'Price type':'Extra','Currency':'MAD','Min':low,'Max':high,'Required':'Yes' if low else 'No','Source':'Demo'})
    activate(normalize(obj),"Demo menu")
def reset():
    st.session_state.pop('output',None)
    st.session_state.counter=st.session_state.get("counter",0)+1
if 'output' not in st.session_state:
    st.html("""<div class="athero"><div class="atcopy"><div class="atk">MENU EXTRACTION</div><div class="ath">From menu to workbook.</div><div class="atdesc">Capture categories, products and add-ons. Review prices, selection limits and missing photos before exporting to Excel.</div></div><div class="atart">
<img alt="" width="100%" src="data:image/png;base64,"""+base64.b64encode((BASE/'hero.png').read_bytes()).decode()+""""></div></div>""")
    left,right=st.columns([1.85,1],gap="medium")
    with left,st.container(key="source"):
        heading("Import a menu")
        mode=st.segmented_control("Source",["Website","Chrome capture","Saved page"],default="Website",label_visibility="collapsed",required=True,width="stretch")
        url=''; file=None; details=False; speed="Fast"; limit=0
        if mode=="Website":
            url=st.text_input("Menu URL",placeholder="https://restaurant.com/menu",key="url"+str(st.session_state.get('counter',0)))
            c,d=st.columns([1,1.15],vertical_alignment="bottom")
            speed=c.selectbox("Page reader",["Browser","Fast"],help="Browser renders interactive menus. Fast reads HTML and embedded menu data.")
            details=d.toggle("Inspect add-ons",value=True,help="Check product links and supported pop-ups for options, prices and limits.")
            st.caption("Use a public menu URL. For address prompts or local-only processing, use the Chrome extension.")
        else:
            st.caption("Upload the JSON saved by MenuAtlas. This sends the file to the hosted app for this session." if mode=='Chrome capture' else "Read a saved HTML page or a menu JSON file. Scripts in the file will not run.")
            file=st.file_uploader("Choose a file",type=['json'] if mode=='Chrome capture' else ['html','htm','json'],label_visibility="collapsed",key=mode+str(st.session_state.get('counter',0)))
            if mode=="Saved page":
                url=st.text_input("Original page address (optional)",placeholder="Used to resolve relative links")
        trigger=st.button("Scan menu" if mode=="Website" else "Review file",type="primary",icon=":material/arrow_forward:",width="stretch")
        if trigger:
            try:
                if mode!='Website' and not file: raise MenuError("Choose a file first.")
                if file and file.size>12_000_000: raise MenuError("Choose a file smaller than 12 MB.")
                if mode=='Chrome capture':
                    data=load_capture(file.getvalue())
                else:
                    with slot(), st.status("Preparing reader…",expanded=False) as live:
                        data=scan(url,file.getvalue() if file else None,speed,details,limit,lambda s,n:live.update(label=f"{s}  ·  {n}s elapsed"))
                activate(data,"Browser capture" if mode=="Chrome capture" else "Saved menu" if file else "Website scan")
                st.rerun()
            except MenuError as e:st.warning(str(e))
            except Exception:st.warning("Unable to read that menu. Check the URL or upload a fresh browser capture.")
    with right,st.container(key="tools"):
        st.html("""<div class="atnumber">CHROME EXTENSION</div><div class="atheading">Capture in your tab</div><div class="atnote">Choose your store or address first. Preview one product, then scan the menu and save Excel on your device.</div>""")
        st.download_button("Get extension",EXT.read_bytes(),file_name=EXT.name,mime='application/zip',icon=":material/extension:",width="stretch")
        guide()
        st.button("Explore a sample menu",icon=":material/table_view:",width="stretch",on_click=demo)
else:
    data,label,(xlsx,archive)=st.session_state.output
    a,b=st.columns([3,1],vertical_alignment='center')
    a.caption(label.upper()+"   /   WORKBOOK PREVIEW")
    b.button("New import",on_click=reset,icon=":material/add:",width="stretch")
    missing=[r for r in data['Products'] if not r['Image URL']]
    for col,(k,n) in zip(st.columns(4),[('Categories',len(data['Categories'])),('Products',len(data['Products'])),('Add-on choices',len(data['Addons'])),('Missing photos',len(missing))]):
        col.metric(k,n)
    with st.container(key="review"):
        l,r=st.columns([2,1],vertical_alignment='bottom')
        sheet=l.segmented_control("Preview",list(FIELDS)+['Missing photos'],default="Products",required=True,key='section',label_visibility="collapsed")
        q=r.text_input("Filter",key='q',placeholder="Search rows",label_visibility="collapsed")
        table=(missing if sheet=='Missing photos' else data[sheet])
        view=[row for row in table if q.casefold() in ' '.join(map(str,row.values())).casefold()]
        if view:
            st.dataframe(pd.DataFrame(view),hide_index=True,width="stretch",height=min(462,44+35*len(view)),
                         column_config={k:st.column_config.LinkColumn(k,display_text='Open ↗') for k in view[0] if k.endswith('URL')})
        else:st.info("No matching rows in this view.")
        st.caption(f"{len(view)} of {len(table)} shown. Downloads include every row. Blank prices and limits mean unknown. Product keys link choices to products.")
        if not data["Addons"]:st.info("No add-ons detected. Check an open product in the extension if you expect choices.")
        if any(r['Detail status'] in ('Could not inspect','No clear target','No clear detail target','Check manually','No accessible detail','Limit reached') for r in data["Products"]):
            st.warning("Some product details could not be checked. Review Detail status on the Products sheet.")
        l,r=st.columns([1.6,1])
        l.download_button("Download Excel",xlsx,"MenuAtlas.xlsx","application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",type="primary",icon=":material/download:",width="stretch")
        r.download_button("CSV files + photo report",archive,"MenuAtlas_CSV.zip","application/zip",width="stretch")
st.html('<div class="atfoot">MenuAtlas &nbsp; / &nbsp; Use menus you have permission to read. Uploaded files are processed on the server. Use the extension for local-only export.</div>')

