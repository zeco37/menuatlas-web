"""MenuAtlas web and file parser, built from menu reader v4."""
import argparse
import csv
import html
import json
import re
import sys
import time
import unicodedata
from collections import Counter, defaultdict
from datetime import datetime
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit, urlunsplit, urldefrag, unquote
from urllib.request import Request, urlopen

MENU = ["Category", "Subcategory", "Product", "Description", "Price",
        "Original price", "Discounted price", "Currency", "Unit", "SKU",
        "Product ID", "Availability", "Image URL", "Product URL", "Source URL"]
OPTIONS = ["Product", "Group", "Option", "Price", "Price type", "Currency",
           "Min", "Max", "Required", "Image URL", "Product URL", "Source URL"]
MAX_BODY = 16 * 1024 * 1024
SPACE = re.compile(r"\s+")
NUM = r"(?<!\d)(?:\d{1,3}(?:[ \u00a0\u202f]\d{3})+|\d{1,3}(?:[.,]\d{3})+|\d+)(?:[.,]\d{1,2})?(?!\d)"
CUR = r"(?:\b(?:MAD|DHS?|dirhams?|EUR|USD|GBP|CAD|SAR|AED|TND|DZD|EGP)\b|د\s*[.٫]?\s*م[.٫]?|درهم|[€$£])"
MONEY = re.compile(r"(?:" + NUM + r"\s*" + CUR + "|" + CUR + r"\s*" + NUM + r")", re.I)
NUMBER = re.compile(NUM)
CUR_RE = re.compile(CUR, re.I)
BAD_LINK = re.compile(r"add[_-]?to[_-]?cart|remove[_-]?item|checkout|(?:^|/)(?:logout|cart|panier|buy-now|delete)(?:[/?#]|$)|[?&](?:action|nonce|_wpnonce)=",re.I)
IGNORED = set("script style noscript template svg head iframe nav footer".split())
VOID = set("area base br col embed hr img input link meta param source track wbr".split())
HEADINGS = set("h1 h2 h3 h4 h5 h6".split())


def clean(x):
    return SPACE.sub(" ", str(x if x is not None else "")).strip()


def norm(x):
    return "".join(c for c in unicodedata.normalize("NFKD", clean(x).casefold())
                   if not unicodedata.combining(c))


def number(x):
    value = clean(x).replace("٫", ".").replace("٬", "")
    match = NUMBER.search(value)
    if not match:
        return ""
    value = SPACE.sub("", match[0])
    if re.search(r"[.,]\d{1,2}$", value):
        left, right = re.split(r"[.,](?=\d{1,2}$)", value)
        value = re.sub(r"[.,]", "", left) + "." + right
    else:
        value = re.sub(r"[.,]", "", value)
    try:
        return format(Decimal(value), "f")
    except InvalidOperation:
        return ""


def currency(value, fallback=""):
    match = CUR_RE.search(clean(value))
    if not match:
        return fallback
    x = match[0].upper()
    if x in ("MAD", "DH", "DHS", "DIRHAM", "DIRHAMS") or x.startswith("د"):
        return "MAD"
    return {"€": "EUR", "£": "GBP"}.get(x,x)


def safe_url(base, ref):
    ref = clean(ref)
    if not ref or ref.startswith(("#", "data:", "javascript:", "mailto:", "tel:", "blob:")):
        return ""
    try:
        url = urldefrag(urljoin(base, ref))[0]
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None:
            return ""
        if BAD_LINK.search(unquote(url)):
            return ""
        return url
    except ValueError:
        return ""


def same_host(a, b):
    def host(u):
        p = urlsplit(u)
        return (p.hostname or "").lower().removeprefix("www."), p.port
    return bool(a and b) and host(a) == host(b)


def first(mapping, *keys):
    for key in keys:
        v = mapping.get(key)
        if v is not None and v != "" and v != [] and v != {}:
            return v
    return ""


def many(v):
    return v if isinstance(v, list) else ([] if v is None or v == "" else [v])


def text_value(x):
    if isinstance(x, list):
        return text_value(x[0]) if x else ""
    if isinstance(x, dict):
        return text_value(first(x, "name", "title", "label", "fr", "en", "ar", "value"))
    return clean(html.unescape(re.sub(r"<[^>]+>", " ", clean(x))))


def amount(x):
    if isinstance(x,dict):
        x = first(x, "amount", "value", "price", "formatted")
    return number(x)


def image_value(x, base):
    if isinstance(x,list):
        return next((u for u in (image_value(z,base) for z in x) if u), "")
    if isinstance(x,dict):
        x = first(x, "contentUrl", "url", "src", "original", "large")
    return safe_url(base,x)


def product(category, name, desc, price, cur, url, image="", link="", sku="",
            pid="", old="", unit="", stock="", sub=""):
    if not sub and isinstance(category, (list, tuple)):
        path = list(dict.fromkeys(filter(None, category)))
        category, sub = (path[0] if path else ""), " > ".join(path[1:])
    if not (price and old and Decimal(old) > Decimal(price)):
        old = ""
    fields = [category, sub, name, desc, price, old, price if old else "", cur, unit,
              sku, pid, stock, image, link, url]
    return dict(zip(MENU, map(clean, fields)))


def option(parent, group, name, price, kind, cur, low="", high="", required="",
           image="", source="", link=""):
    fields = [parent.get("Product",""), group, name, price, kind if price else "",
              cur or parent.get("Currency",""), low, high, required, image,
              link or parent.get("Product URL",""), source or parent.get("Source URL","")]
    return dict(zip(OPTIONS, map(clean, fields)))


# Minimal DOM preserving both text order and node ancestry. No HTML dependencies.
class Node:
    def __init__(self, tag, attrs, parent, index):
        self.tag, self.a, self.parent, self.index = tag, dict(attrs), parent, index
        self.parts, self.children = [], []
        self.mark = " ".join(self.attr(k) for k in
                            ("class","itemprop","data-testid","role")).lower()
        self.hidden = (tag in IGNORED or bool(parent and parent.hidden) or
                       "screen-reader-text" in self.mark or "sr-only" in self.mark)
        self._text = None

    def attr(self, key):
        return self.a.get(key) or ""

    @property
    def text(self):
        if self._text is None:
            self._text = "" if self.hidden else clean(" ".join(
                x.text if isinstance(x,Node) else x for x in self.parts))
        return self._text

    def nodes(self):
        yield self
        for child in self.children:
            yield from child.nodes()

    def parents(self):
        n = self
        while n:
            yield n
            n = n.parent


class Tree(HTMLParser):
    def __init__(self, source):
        super().__init__(convert_charrefs=True)
        self.root = self.now = Node("root", [], None, 0)
        self.nodes = []
        self.feed(source)
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag in ("p", "li", "option", "tr", "td") and self.now.tag == tag:
            self.now = self.now.parent
        n = Node(tag, attrs, self.now, len(self.nodes)+1)
        self.nodes.append(n)
        self.now.parts.append(n)
        self.now.children.append(n)
        if tag not in VOID:
            self.now = n

    def handle_endtag(self, tag):
        if tag in VOID:
            return
        for n in self.now.parents():
            if n.tag == tag and n.parent:
                self.now = n.parent
                break

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_data(self, data):
        if data.strip():
            self.now.parts.append(data)


def photo(nodes, base):
    for n in nodes:
        if n.tag in ("img", "source"):
            candidates = []
            for key in ("data-srcset", "srcset"):
                for u, size in re.findall(r"(\S+)\s+([\d.]+)[wx]",n.attr(key)):
                    if safe_url(base,u):
                        candidates.append((float(size),safe_url(base,u)))
            if candidates:
                return max(candidates)[1]
            for k in ("data-src", "data-lazy-src", "data-original", "src"):
                url = safe_url(base,n.attr(k))
                if url and not re.search(r"placeholder|spacer\.|transparent\.gif",url,re.I):
                    return url
        m = re.search(r"background(?:-image)?\s*:[^;]*?url\(['\"]?([^)'\"]+)", n.attr("style"))
        if m and safe_url(base,m[1]):
            return safe_url(base,m[1])
    return ""


def attribute(nodes, *keys):
    return next((n.attr(k) for k in keys for n in nodes if n.attr(k)), "")


def is_price(n):
    return bool(re.search(r"price|prix|(?:^|[-_ ])amount(?:$|[-_ ])",n.mark)) and "currency" not in n.mark


def price_str(n):
    return n.attr("data-price") or n.attr("content") or n.text


def is_name(n):
    return n.tag in HEADINGS or bool(re.search(
        r"(?:product|dish|item|card|menu|food|entry|meal).*?(?:name|title)|(?:^|[ _-])(?:title|name)(?:$|[ _-])",n.mark))


def heading_value(n):
    return n.attr("content") or n.text


def title_node(nodes):
    choices = [n for n in nodes if is_name(n) and 1 <= len(heading_value(n)) <= 190
               and not MONEY.search(heading_value(n)) and not is_price(n)]
    if choices:
        return min(choices,key=lambda t:(t.tag not in HEADINGS, t.index))
    return None


def old_node(n, root):
    for a in n.parents():
        if a.tag in ("del","s","strike") or re.search(r"old.?price|original.?price|regular.?price|price[-_ ]?old|crossed|was-price|compare-at",a.mark):
            return True
        if a is root:
            break
    return False


def card_data(n, seed, url, fallback):
    nodes = [c for c in n.nodes() if not c.hidden and c.tag not in ("script","style")]
    title = title_node(nodes)
    name = n.attr("data-product-name") or n.attr("data-name") or (heading_value(title) if title else "")
    if not name:
        name = next((x.text for x in nodes if x.tag in ("strong","b","td","th") and
                     x.text and not MONEY.search(x.text) and x.index < seed.index), "")
    if not name:
        name = next((x.text for x in nodes if x.tag in ("span","div","p","a") and not x.children
                     and 1 < len(x.text) < 120 and x.index < seed.index and not MONEY.search(x.text)), "")
    if not name:
        name = next((x.attr("alt") for x in nodes if x.tag=="img" and x.attr("alt")), "")
    if not name:
        prefix = MONEY.split(n.text,1)[0].strip(" :–—-.")
        if len(prefix) < 100:
            name = prefix
    if re.match(r"^(?:ajouter au panier|add to (?:cart|basket|bag|order)|commander|valider le panier|passer la commande|checkout)(?:\s|$)",norm(name)):
        return None
    if not name or len(name)>190 or re.match(r"^(?:prix|price|total|subtotal|cart|panier|delivery|livraison(?: express)?|delivery fee|frais de livraison|nous contacter|minimum|discount|promo|shipping|sous-total)\s*[:.]?$",name,re.I):
        return None
    prices = []
    for x in nodes:
        raw = price_str(x)
        if not raw or len(raw)>120 or x.tag in ("option","select","label","fieldset","input"):
            continue
        if any(a.tag in ("select","fieldset","label","option") for a in x.parents() if a is not n):
            continue
        amounts = MONEY.findall(raw)
        if not amounts and (is_price(x) or x.attr("data-price") or x.tag in ("del","ins","s")):
            amounts = [raw]
        if not amounts or (x.children and not x.attr("data-price") and any(
                (MONEY.search(c.text) or (is_price(c) and number(price_str(c)))) for c in x.children)):
            continue
        for a in amounts:
            v = number(a)
            if v:
                prices.append((v,old_node(x,n)))
    price = next((v for v,old in prices if not old), "") or number(price_str(seed))
    old = next((v for v,o in prices if o),"")
    if not price:
        return None
    desc = next((x.text for x in nodes if re.search(r"desc(?:ription)?|excerpt|ingredients|summary-text",x.mark)
                 and x.text and len(x.text)<3000 and x.text!=name), "")
    if not desc:
        desc = next((x.text for x in nodes if x.tag in ("p","small") and x.text and x.text!=name
                     and not MONEY.search(x.text) and not is_price(x)), "")
    if not desc:
        desc=next((x.text for x in nodes if x.tag in ("div","span") and not x.children and
                   not MONEY.search(x.text) and not is_price(x) and x.text!=name and
                   len(x.text)>15 and x.index>(title.index if title else 0) and
                   not re.search("button|badge|promo",x.mark)), "")
    unit = re.search(r"(?:MAD|DHS?|€|د\.م\.?)\s*/\s*([\w-]+)",n.text,re.I)
    pid = attribute(nodes,"data-product_id","data-product-id","data-item-id","data-id")
    if not pid:
        match = re.search(r"(?:post-|store-item-)(\d+)",n.mark)
        pid = match[1] if match else ""
    links = [safe_url(url,a.attr("href")) for a in nodes if a.tag=="a"]
    link = next((href for href in links if href and href!=url),"")
    stock = "Out of stock" if re.search(r"outofstock|out.of.stock|rupture de stock|épuisé|sold out",n.mark+" "+n.text,re.I) else (
        "In stock" if "instock" in n.mark else "")
    return product(n.attr("data-category"), name, desc, price,
                   currency(price_str(seed), currency(n.text, fallback)),url,
                   photo(nodes,url),link,attribute(nodes,"data-product_sku","data-sku"),pid,
                   old,unit[1] if unit else "",stock)


def cards(tree,url,default):
    """Work up from price markers to the nearest complete item block."""
    seeds=[]
    for n in tree.nodes:
        if n.hidden or n.tag in ("option","select","input","label","style","script","root"):
            continue
        raw=price_str(n)
        if len(raw)>160 or not number(raw):
            continue
        if is_price(n) or n.attr("data-price") or MONEY.search(raw):
            if not n.attr("data-price") and any(MONEY.search(x.text) or
                    (is_price(x) and number(price_str(x))) for x in n.children):
                continue
            if not any(a.tag in ("select","fieldset","label","option","header") or is_control(a) or GROUP_MARK.search(a.mark) or re.search(r"(?:mini[-_]?cart|cart[-_]?(?:total|widget|subtotal)|shipping[-_]?(?:fee|cost))", a.mark) for a in n.parents()):
                seeds.append(n)
    # Count price signals to avoid mistaking a page, category, or entire grid for one item.
    counts=Counter(a for seed in seeds for a in seed.parents())
    found={}
    for seed in seeds:
        possible=[]
        for depth,n in enumerate(seed.parents()):
            if depth>10 or n.tag in ("html","body","main","root","ul","ol","table","tbody","form"):
                break
            if counts[n]>5 or len(n.text)>2100:
                break
            if n in found:
                possible=[]
                break
            if n.tag not in ("div","a","li","article","section","tr","button","p","figure","dl","span","ion-card","ion-item","mat-card") and "-" not in n.tag:
                continue
            structural = n.tag in ("li","article","tr","a","figure","button") or bool(re.search(
                r"(?:^|[ _-])(?:product|dish|menu-item|food-item|card|meal|item)(?:$|[ _-])|productcarditem|store-item-|type-product",n.mark))
            hints = bool(n.attr("data-name") or n.attr("data-product-name"))
            if not structural and not hints and depth==0 and not MONEY.search(n.text):
                continue
            if n.tag=="a" and n.parent and n.parent.tag in ("li","article") and counts[n.parent]==counts[n]:
                continue
            children = list(n.nodes())
            names = [x for x in children if x.tag in HEADINGS and x.text]
            if len(names)>1:
                break
            named = hints or title_node(children)
            if not named and not structural and depth<1:
                continue
            if not named and not structural and counts[n]>1:
                continue
            if not named and not structural and len(n.children)<2:
                continue
            if not named and not structural and not any(x.index < seed.index and x.text for x in children if x is not n):
                continue
            score=5*bool(named)+4*structural+3*any(x.tag=="img" for x in children)+2*bool(n.attr("href"))+2*(n.tag in ("li","article","tr"))
            possible.append((score,-depth,n))
            if (structural and named and (n.tag in ("a","li","article","tr","button") or any(x.tag=="img" for x in children))) or n.tag=="tr":
                break
        for _,_,n in sorted(possible,reverse=True):
            row=card_data(n,seed,url,default)
            if row:
                found[n]=row
                break
    # A wrapper can itself be a candidate for a nested block. Keep the more complete result.
    chosen=[]
    for n in sorted(found,key=lambda c:c.index):
        if any(a in found and found[a]["Product"]==found[n]["Product"] for a in list(n.parents())[1:]):
            continue
        chosen.append(n)
    headings = [h for h in tree.nodes if not h.hidden and h.text and len(h.text)<120 and
                (h.tag in HEADINGS or re.search(r"(category|section)[-_ ]?(title|name|heading)",h.mark))
                and not any(a in found for a in h.parents())]
    route = re.search(r"/(?:categorie-produit|product-category|categories|category|collections)/([^/?#]+)",url,re.I)
    route_name = clean(unquote(route[1]).replace("-"," ")).title() if route else ""
    for n in chosen:
        row=found[n]
        if not row["Category"]:
            slug=re.search(r"\bproduct_cat-([^\s]+)",n.mark)
            previous=next((h.text for h in reversed(headings) if h.index<n.index), "")
            row["Category"]=route_name or (slug[1].replace("-"," ").title() if slug else previous)
        yield n,row


# Common menu option groups. Do not assume a hidden price is zero.
GROUP_KEYS = ("modifierGroups","modifier_groups","modifiers","addonGroups","addOnGroups",
              "addon_groups","extraGroups","optionGroups","option_groups","customizationGroups",
              "attributeGroups","toppingGroups","addOns","addons","choices","options",
              "customizations","configurations","modifierGroup","addon_groups_data")
LOW_KEYS = ("min","minimum","minimumSelection","minSelection","minSelections","minChoices",
            "minSelected","minQuantity","minOptions","minSelect","minimumSelections","minAllowed")
HIGH_KEYS=tuple("max"+k[3:] for k in LOW_KEYS)
REQ_KEYS=("required","isRequired","mandatory","isMandatory","ariaRequired")


def field(obj,names):
    def flat(s):
        return re.sub(r"[_-]","",s.casefold()).removeprefix("data")
    by_name={flat(k):v for k,v in obj.items()}
    return first(by_name,*(flat(k) for k in names))


def bounds(rule, low="", high="", required="", single=False):
    """Parse limits from data attributes, control type and written instructions."""
    def integer(a):
        return str(int(clean(a))) if re.fullmatch(r"\d{1,6}",clean(a)) else ""
    lower,upper=integer(low),integer(high)
    txt=norm(rule).translate(str.maketrans("٠١٢٣٤٥٦٧٨٩","0123456789"))
    req=norm(required)
    must="Yes" if req in ("yes","1","true","required","oui") else (
         "No" if req in ("0","false","optional","no","non") else "")
    if not must:
        if re.search(r"\b(optional|facultati[fv]e?s?|optionnel(?:le)?s?|non (?:requis|obligatoire)|not required|اختياري)\b",txt):
            must="No"
        elif re.search(r"\b(required|mandatory|obligatoire|requis(?:e)?|مطلوب|الزامي|اجباري)\b",txt):
            must="Yes"
    txt=re.sub(r"\b(?:one|un|une|واحد|واحدة)\b","1",txt)
    txt=re.sub(r"\b(?:two|deux)\b","2",txt)
    # Distinguish "0 minimum 5 maximum" from "minimum 0 maximum 5".
    post=re.search(r"\b(\d+)\s+min(?:imum)?\s*[,/|•–-]?\s*(\d+)\s+max(?:imum)?\b",txt)
    if post:
        lower=lower or post[1]
        upper=upper or post[2]
    m=re.search(r"(?:between|from|entre|de|من|بين|choose|select|choisissez|selectionnez|اختر)\s*(\d+)\s*(?:-|–|to|and|a|et|الى|و)\s*(\d+)\b",txt)
    if m:
        lower=lower or m[1]
        upper=upper or m[2]
    for dest,pattern in (
            ("min",r"\b(?:min(?:imum)?|au moins|at least|حد ادنى|الحد الادنى)(?:\s+(?:of|de))?\s*[.:=]?\s*(\d+)\b"),
            ("max",r"\b(?:max(?:imum)?|jusqu['’ ]?a|au plus|up to|at most|حد اقصى|الحد الاقصى|حتى)(?:\s+(?:of|de))?\s*[.:=]?\s*(\d+)\b"),
            ("min",r"\b(\d+)\s*(?:(?:choix|selections?|options?|produits?)\s+)?(?:au )?min(?:imum)?\b"),
            ("max",r"\b(\d+)\s*(?:(?:choix|selections?|options?|produits?)\s+)?(?:au )?max(?:imum)?\b")):
        m=re.search(pattern,txt)
        if m:
            if dest=="min":
                lower=lower or m[1]
            else:
                upper=upper or m[1]
    exact=re.search(r"\b(?:choose|select|pick|choisir|choisissez|selectionnez|selectionner|اختر|اختيار|exactly|exactement)\s+(?:exactly |exactement )?(\d+)\b",txt)
    if exact and re.match(r"\s*(?:or more|ou plus)\b",txt[exact.end():]):
        lower=lower or exact[1]
    if exact and not re.match(r"\s*(?:or more|ou plus|to\b|a\b|/|[-–])",txt[exact.end():]):
        if not upper and not lower:
            upper=exact[1]
            if must!="No":
                lower=exact[1]
    upper=upper or ("1" if single else "")
    if not lower:
        lower={"Yes":"1","No":"0"}.get(must,"")
    if lower and not must:
        must="Yes" if int(lower)>0 else "No"
    return lower,upper,must


def annotated(o,parent,rule,source):
    o["_parent"]=parent
    o["Source"]=source
    o["Rule text"]=clean(rule)
    return o


def json_options(d, parent):
    for key in GROUP_KEYS:
        for group in many(d.get(key)):
            if not isinstance(group,dict):
                continue
            choices=first(group,"options","items","choices","values","modifiers","addons",
                          "products","addOns","addonItems","modifierOptions","attributes")
            label=text_value(first(group,"name","title","label","groupName","displayName"))
            if not choices and key in ("configurations","customizations"):
                continue
            if not choices and label:
                choices,label=[group],"Options"
            if isinstance(choices,dict) and not any(k in choices for k in ("name","title","label")):
                choices=list(choices.values())
            cfg=first(group,"constraints","selectionRules","selection","rules","config")
            data={**(cfg if isinstance(cfg,dict) else {}),**group}
            rule=text_value(first(data,"instructions","subtitle","selectionText","hint"))
            low,high,req=bounds(rule or label,field(data,LOW_KEYS),field(data,HIGH_KEYS),
                                field(data,REQ_KEYS),norm(first(data,"selectionType","type")) in
                                ("single","single_choice","radio","singlechoice"))
            for c in many(choices):
                if isinstance(c,str):
                    c={"name":c}
                if not isinstance(c,dict):
                    continue
                name=text_value(first(c,"name","title","label","value","displayName","itemName"))
                if not name:
                    continue
                delta=field(c,("extraPrice","additionalPrice","priceDelta","priceDifference",
                               "surcharge","priceModifier","addonItemPrice"))
                raw=delta if delta!="" else first(c,"price","unitPrice","cost")
                if raw=="" and c.get("isFree") is True:
                    raw=0
                val=amount(raw)
                if val and clean(raw).startswith("-"):
                    val="-"+val
                cur=first(c,"currency","priceCurrency","currencyCode")
                if isinstance(raw,dict):
                    cur=cur or first(raw,"currency","currencyCode")
                result=option(parent,label or "Options",name,val,"Extra" if delta!="" else "Listed",
                              cur or currency(raw),low,high,req,
                              image_value(first(c,"image","imageUrl"),parent["Source URL"]))
                yield annotated(result,parent,rule,"Structured data")



def json_products(obj,url,default,path=(),context=""):
    """Read Schema.org and common embedded menu/category/product arrays."""
    if isinstance(obj,list):
        for item in obj:
            yield from json_products(item,url,default,path,context)
        return
    if not isinstance(obj,dict):
        return
    types = {str(t).lower().rsplit("/",1)[-1] for t in many(obj.get("@type"))}
    name = text_value(first(obj,"name","title","productName","displayName","label"))
    if name and ("menusection" in types or context in
                 ("categories","sections","menusections","hasmenusection","subcategories","collections")):
        path = path+(name,)
    offers=[v for v in many(obj.get("offers")) if isinstance(v,dict)]
    offer=offers[0] if offers else {}
    raw=first(obj,"discountedPrice","salePrice","currentPrice","price","unitPrice","sellingPrice")
    if raw=="":
        raw=first(offer,"price","lowPrice")
    if raw=="" and isinstance(offer.get("priceSpecification"),dict):
        raw=first(offer["priceSpecification"],"price")
    price=amount(raw)
    known=bool(types & {"product","menuitem","foodproduct"})
    if name and (known or ((not types or types & {"item","dish","food"}) and price and context in
          ("products","items","hasmenuitem","menuitems","dishes","product","menu","entries","results","root","data","meals"))):
        cat=text_value(first(obj,"category","categoryName","sectionName"))
        cats = list(path) or ([cat] if cat else [])
        desc=text_value(first(obj,"description","shortDescription","ingredients","subtitle"))
        image=image_value(first(obj,"image","images","imageUrl","photo","picture","thumbnailUrl"),url)
        href=safe_url(url,first(obj,"url","permalink","productUrl","link") or offer.get("url"))
        cur=first(obj,"priceCurrency","currency","currencyCode") or offer.get("priceCurrency")
        if isinstance(raw,dict):
            cur = cur or first(raw,"currency","currencyCode")
        cur=cur or currency(raw,default)
        old=amount(first(obj,"originalPrice","regularPrice","oldPrice","compareAtPrice","listPrice"))
        if not old and any(obj.get(k) is not None for k in ("discountedPrice","salePrice","currentPrice")):
            old=amount(obj.get("price"))
        stock=clean(first(obj,"availability","inStock") if "inStock" in obj or "availability" in obj
                    else offer.get("availability")).rsplit("/",1)[-1]
        row=product(cats,name,desc,price,cur,url,image,href,
                    first(obj,"sku","SKU"),first(obj,"productID","productId","id"),old,
                    text_value(first(obj,"unit","unitText")),stock)
        yield row,list(json_options(obj,row))
        return
    for k,v in obj.items():
        if isinstance(v,(dict,list)) and k not in GROUP_KEYS and k not in ("reviews","review","offers","address","author"):
            yield from json_products(v,url,default,path,k.lower())


GROUP_MARK=re.compile(r"(?:^|[ _-])(?:modifiers?|options?|add[-_]?ons?|extras?|toppings?|choices?|customizations?|supplements?)[- _]?(?:group|set|section|block|category)|(?:^| )(?:modifiers|extras|addons|options|choices)(?: |$)")
ITEM_MARK=re.compile(r"(?:^| )(?:modifier|option|addon|add-on|extra|choice|topping|supplement)(?:[-_]?(?:item|row|card|value))?(?: |$)")
FREE=re.compile(r"\b(?:free|included|gratuit(?:e)?|offert(?:e)?|inclus(?:e)?|sans supplément|no extra charge|مجاني)\b",re.I)
INSTRUCTIONS=re.compile(r"\b(?:choisi(?:ssez|r)|selectionne[zr]|choose|select|optional|required|optionnel|requis|obligatoire|facultatif|maximum|minimum|up to|at least|اختر|مطلوب|اختياري)\b")


def is_group(a):
    return (a.tag in ("fieldset","select") or a.attr("role") in ("group","radiogroup","listbox") or
            GROUP_MARK.search(a.mark) or any(k.startswith(("data-min","data-max","data-group-name")) for k in a.a))


def is_control(a):
    return (a.tag=="option" or a.attr("role") in ("radio","checkbox","option") or
            (a.tag=="input" and a.attr("type") in ("radio","checkbox")))


def parse_choice(label,attrs):
    """Keep the displayed amount, including negative adjustments. Do not invent a base price."""
    label=display_text(label)
    m=MONEY.search(label)
    pm=re.search(r"([+−-])\s*("+NUM+r")\s*(?=\)|$)",label)
    delta=field(attrs,("extraPrice","priceDelta","additionalPrice","surcharge","priceModifier"))
    raw=delta or attrs.get("data-price") or (m[0] if m else pm[0] if pm else "")
    sign=re.search(r"[+−-]\s*$",label[:m.start()]) if m else pm
    value=number(raw)
    if value and (clean(raw).startswith(("-","−")) or (sign and sign[0].startswith(("-","−")))):
        value="-"+value
    kind="Extra" if delta or sign or clean(raw).startswith(("+","-","−")) else "Listed"
    if m:
        label=label[:m.start()]+label[m.end():]
    elif pm:
        label=label[:pm.start()]
    if not value and FREE.search(label) and not re.search(r"\b(?:sugar|gluten|dairy|nut|fat|lactose|caffeine|alcohol)[- ]free\b",norm(label)):
        value,kind="0","Extra"
        label=FREE.sub("",label)
    label=re.sub(r"\(\s*[+−-]?\s*\)","",label)
    return clean(label).strip(" +−•-|:"),value,kind


def html_options(n,parent,source="Listing"):
    """Associate controls with their nearest fieldset, named group or section heading."""
    nodes=[a for a in n.nodes() if not a.hidden]
    labels={a.attr("for"):a for a in nodes if a.tag=="label" and a.attr("for")}
    ids={a.attr("id"):a.text for a in nodes if a.attr("id")}
    def named(a):
        return a.tag in HEADINGS or a.tag in ("legend","summary") or re.search(r"(?:group|section|modifier|option)[-_]?title",a.mark)
    def ancestors(a):
        for p in a.parents():
            yield p
            if p==n:
                break
    groups=defaultdict(list)
    controls={a for a in nodes if is_control(a)}
    for a in nodes:
        if a not in controls:
            if not (ITEM_MARK.search(a.mark) or a.attr("data-option-name") or
                    a.tag in ("label","li","button") or a.attr("data-extra-price")):
                continue
            if a.tag=="label" and a.attr("for"):
                continue
            if any(x in controls or x.tag=="select" for x in a.nodes()) or is_group(a):
                continue
            if any(x in controls or ITEM_MARK.search(x.mark) for x in list(ancestors(a))[1:]):
                continue
            if a.tag=="button" and (a.attr("type")=="submit" or norm(a.text) in ("+","-","x","close","fermer") or
                re.search(r"panier|add to|cart|valider|confirm|checkout|commander|السلة",norm(a.text))):
                continue
        if "disabled" in a.a or a.attr("aria-disabled")=="true":
            continue
        chain=list(ancestors(a))[1:]
        g=next((x for x in chain if is_group(x)),None)
        if not g and (a in controls or ITEM_MARK.search(a.mark) or
                      (a.tag in ("button","label","li") and source in ("Product view","Product page"))):
            g=next((x for x in chain if any(named(c) or
                   (c.tag in ("span","p","div") and len(c.text)<125 and INSTRUCTIONS.search(norm(c.text)))
                   for c in x.children if c.index<a.index)),None)
            if g and a not in controls and not ITEM_MARK.search(a.mark):
                if not any(INSTRUCTIONS.search(norm(c.text)) for c in g.children if c.index<a.index and len(c.text)<175):
                    g=None
        if not g or (a not in controls and g.tag=="select"):
            continue
        if re.search(r"sort|orderby|per.page|language|country|quantity|currency|newsletter|consent|terms|privacy",
                     g.attr("name")+" "+g.mark+" "+a.attr("name"),re.I):
            continue
        groups[g].append(a)
    for g,choices in groups.items():
        is_select=g.tag=="select"
        refs=[x for x in g.nodes() if x!=g and not x.hidden and x.index<choices[0].index
              and x.tag not in ("label","input","option") and x.text and len(x.text)<200
              and not any(c in choices for c in x.nodes())]
        head=next((x for x in refs if named(x)),None)
        if not head and not is_select:
            head=next((x for x in refs if not x.children and not INSTRUCTIONS.search(norm(x.text))),None)
        if not head and g.parent and g!=n and g.parent.tag not in ("body","root","html","main"):
            before=[x for x in g.parent.children if x.index<g.index and x.text and len(x.text)<170]
            last=next((x for x in reversed(before) if named(x) or x.tag=="label"),None)
            if last and not any(is_group(x) for x in before if x.index>last.index):
                head=last
                refs=[x for x in before if x.index>=last.index]+refs
        title=(g.attr("data-group-name") or g.attr("aria-label") or ids.get(g.attr("aria-labelledby")) or
               (labels[g.attr("id")].text if g.attr("id") in labels else "") or
               (head.text if head else "") or g.attr("name") or choices[0].attr("name") or "Options")
        title=title.replace("attribute_","").replace("_"," ").strip(" *[]")
        notes=[x.text for x in refs if x!=head and not x.children and x.text!=title]
        for attr in ("data-instructions","aria-description","data-rule"):
            if g.attr(attr):
                notes.append(g.attr(attr))
        if g.attr("aria-describedby") in ids:
            notes.append(ids[g.attr("aria-describedby")])
        rule=clean(" ".join(dict.fromkeys(notes)))
        single=(is_select and "multiple" not in g.a) or g.attr("role")=="radiogroup" or all(
             a.attr("type")=="radio" or a.attr("role")=="radio" for a in choices)
        must=field(g.a,REQ_KEYS)
        if any("required" in x.a or x.attr("aria-required")=="true" for x in [g]+choices):
            must=True
        config=dict(g.a)
        if g.parent and g!=n and is_group(g.parent):
            config={**g.parent.a,**config}
            if must=="":
                must=field(config,REQ_KEYS)
        lo,hi,req=bounds(title+" "+rule,field(config,LOW_KEYS),field(config,HIGH_KEYS),must,single)
        for a in choices:
            if is_select and a.a.get("value")=="":
                continue
            wrapper=labels.get(a.attr("id"))
            if wrapper is None:
                wrapper=next((x for x in ancestors(a) if x.tag=="label" or x==g or
                              (x.text and (x==a or ITEM_MARK.search(x.mark)))),g)
            if wrapper==g:
                wrapper=a
            if a.tag!="option" and wrapper.parent and wrapper.parent!=g and (
                 MONEY.search(wrapper.parent.text) or not wrapper.text) and len(wrapper.parent.text)<155:
                if sum(x in choices for x in wrapper.parent.nodes())==1 and not any(named(x) for x in wrapper.parent.children):
                    wrapper=wrapper.parent
            label=clean(wrapper.text or a.attr("aria-label") or ids.get(a.attr("aria-labelledby")) or a.attr("data-option-name"))
            if not label or (is_select and re.search(r"^[- ]*(?:choose|select|choisir|choisissez|selectionnez|اختر)\b",norm(label))):
                continue
            attrs={**wrapper.a,**a.a}
            price_node=next((x for x in wrapper.nodes() if is_price(x) and x.text and number(x.text)),None)
            if price_node and not MONEY.search(label) and not re.search(r"[+−-]\s*\d",label):
                attrs.setdefault("data-price",price_node.text)
                label=label.removesuffix(price_node.text)
            name,val,kind=parse_choice(label,attrs)
            name=a.attr("data-option-name") or name
            if name and len(name)<250 and name!=title:
                yield annotated(option(parent,title,name,val,kind,currency(wrapper.text),lo,hi,req,
                                       photo(list(wrapper.nodes()),parent["Source URL"])),parent,rule,source)



def merge_rows(existing, new):
    for k,v in new.items():
        if v and not existing.get(k):
            existing[k]=v
    if existing["Original price"]:
        existing["Discounted price"]=existing["Price"]


def extract(source,url,default):
    tree=None
    rows,opts,objects=[],[],[]
    if source.lstrip("\ufeff \r\n\t")[:1] in ("[","{"):
        objects.append(json.loads(source.lstrip("\ufeff")))
    else:
        tree=Tree(source)
        for n in tree.nodes:
            if n.tag!="script" or not ("json" in n.attr("type").lower() or n.attr("id")=="__NEXT_DATA__"):
                continue
            val="".join(x for x in n.parts if isinstance(x,str)).strip()
            try:
                objects.append(json.loads(val))
            except (ValueError,RecursionError):
                continue
        for node,row in cards(tree,url,default):
            rows.append(row)
            opts.extend(html_options(node,row))
    count=len(rows)
    json_count=0
    for obj in objects:
        for item,groups in json_products(obj,url,default,context="root"):
            json_count+=1
            possible=[r for r in rows if norm(r["Product"])==norm(item["Product"])]
            match=None
            for r in possible:
                if any(r[k] and item[k] and r[k]!=item[k] for k in ("SKU","Product ID")):
                    continue
                if item["Category"] and r["Category"] and norm(item["Category"])!=norm(r["Category"]):
                    continue
                if (r["Price"] and item["Price"] and Decimal(r["Price"])!=Decimal(item["Price"])
                        and item["Price"]!=r["Original price"]):
                    continue
                match=r
                break
            if match is None:
                rows.append(item)
            else:
                merge_rows(match,item)
            if match is not None:
                for o in groups:
                    o["_parent"]=match
            opts.extend(groups)
    return tree,rows,opts,(count,json_count)


def page_links(tree,url,include_categories):
    if tree is None:
        return []
    pages,sections,head_next=[],[],[]
    for a in tree.nodes:
        if a.tag not in ("link","a"):
            continue
        link=safe_url(url,a.attr("href"))
        if not same_host(url,link) or link==url:
            continue
        label=norm(a.attr("aria-label") or a.text)
        if ("next" in a.attr("rel").lower().split() or
            (re.search(r"(?:^|[-_ ])next(?:$|[-_ ])",a.mark) and
             re.search(r"pag|next",a.mark)) or (label in ("next","suivant","suivante","page suivante",
                  "next page","›","»","→","التالي") and re.search(r"pag|offset=|start=",link))):
            if not re.search(r"single-product|post-navigation",a.mark):
                (pages if a.tag=="a" else head_next).append(link)
        elif (include_categories and a.tag=="a" and "page-numbers" not in a.mark
              and not re.search(r"[?&](?:product-page|page|paged)=|/page/\d+",link)
              and re.search(
                r"/(?:product-category|categorie-produit|collections|categories|category|menu-category)/[^/?#]+",link,re.I)):
            sections.append(link)
    return list(dict.fromkeys((pages or head_next)[:1]+sections))


def detail(tree,row,detail_rows):
    if not tree:
        return []
    matched=next((r for r in detail_rows if norm(r["Product"])==norm(row["Product"])),None)
    if matched:
        for key in ("Description","SKU","Product ID","Availability","Image URL","Price","Currency"):
            if not row[key]:
                row[key]=matched[key]
    root=next((x for x in tree.nodes if x.tag=="main"),tree.root)
    elems=list(root.nodes())
    if not row["Description"]:
        desc=next((x.text for x in elems if ("short-description" in x.mark or "product-description" in x.mark)
                   and x.text),"")
        row["Description"]=desc or next((x.attr("content") for x in tree.nodes
                              if x.tag=="meta" and x.attr("name")=="description"),"")
    if not row["Product ID"]:
        m=re.search(r"\bpostid-(\d+)",next((x.mark for x in tree.nodes if x.tag=="body"),""))
        row["Product ID"]=m[1] if m else ""
    if not row["SKU"]:
        row["SKU"]=next((x.text for x in elems if x.attr("class")=="sku" and x.text!="N/A"),"")
    og=next((x.attr("content") for x in tree.nodes if x.attr("property")=="og:image"),"")
    if og and (not row["Image URL"] or re.search(r"-\d{2,4}x\d{2,4}\.",row["Image URL"])):
        row["Image URL"]=safe_url(row["Product URL"],og) or row["Image URL"]
    return list(html_options(root,row,"Product page"))


from public_web import read as http_get, install

GRID_JS = r"""settings => {
 const trim = x => (x||'').replace(/\s+/g,' ').trim();
 const fold = x => trim(x).normalize('NFD').replace(/[\u0300-\u036f]/g,'').toLowerCase();
 const guard = /(?:^|\b)(?:login|checkout|dismiss|register|signup|contact|delivery address|order now|order again|logout|basket|bag|cart|add|buy|delete|remove|share|submit|accept|decline|payment|confirm|ajouter|valider|payer|commander|panier|connexion|livraison|annuler|supprimer|reserver|se connecter|accepter|refuser|partager|download)(?:\b|$)|الدفع|السلة|اطلب الآن|تسجيل الدخول|إضافة إلى/;
 const money = /(?:\d[\d. ,]*\s*(?:mad\b|dhs?\b|d\.?h\b|€|\$|£|eur\b|usd\b|د\.?م|درهم)|(?:mad\b|dhs?\b|€|\$|£|د\.?م)\s*\d)/i;
 const blocked = 'footer,form,[aria-disabled="true"],[disabled],[hidden],[inert],[role="navigation"]';
 for (const prior of document.querySelectorAll('[data-mr-category]'))prior.removeAttribute('data-mr-category');
 const picked = settings.pick ? document.querySelector('[data-mr-selected]') : null;
 if(settings.pick && !picked) return [];
 const trained = new Set((settings.examples||[]).map(fold));
 const viewport = (e) => {
    let b=e.getBoundingClientRect();
    let s=getComputedStyle(e);
    return b.width>30 && b.height>24 && s.visibility!='hidden' && s.display!='none';
 };
 function photo(e) {
    const im=e.matches('img')?e:e.querySelector('img');
    if(im) return [im.getAttribute('data-src'), im.getAttribute('data-original'), im.currentSrc, im.src]
         .find(x=>x && !x.startsWith('data:'))||'';
    let nodes=[e,...Array.from(e.querySelectorAll('div,span,figure,[style]')).slice(0,18)];
    for(let z of nodes) {
       let bg=getComputedStyle(z).backgroundImage;
       let m=bg.match(/url\(["']?([^"')]+)["']?\)/);
       if(m) return m[1];
    }
    return '';
 }
 const candidates=[];
 const parents = new Set();
 for(const el of document.querySelectorAll('img, [style*="background"],[role=tab],button,a,[role=button], [class*="categor" i], [class*="grid" i],picture')) {
    let n=el;
    for(let k=0;n && k<6;k++,n=n.parentElement)
       if(n.childElementCount>=2 && n.childElementCount<250) parents.add(n);
 }
 if(picked) for(let n=picked.parentElement;n;n=n.parentElement)
    if(n.childElementCount>=2) parents.add(n);
 for(const p of parents) {
    if((picked && !p.contains(picked)) || p.closest(blocked) || p.matches('head,html,script'))continue;
    let children=Array.from(p.children).filter(n=>!n.matches('script,style,link,template') && viewport(n));
    if(children.length<2) continue;
    let items=[];
    let ref=picked && children.find(c=>c.contains(picked));
    if(picked && !ref) continue;
    for(const el of children) {
       if(el.closest(blocked)|| el.querySelector('input,select,textarea,form,[type="submit"]'))continue;
       let bounds=el.getBoundingClientRect();
       if(ref && el!==ref && (el.tagName!==ref.tagName || Math.abs(ref.offsetWidth-bounds.width)>Math.max(50,ref.offsetWidth*.45)))continue;
       let label=trim(el.innerText)||trim(el.getAttribute('aria-label'))||trim(el.querySelector('img')?.alt);
       let attrs=fold([el.className,el.id,el.getAttribute('data-testid'),p.className].join(' '));
       if(!label || label.length>82 || money.test(label) || guard.test(fold(label)) ||
          /(?:add-to|checkout|delete|sign-in|logout|product-card|productcard|shopping-cart)/.test(attrs) ||
          el.querySelector('del,[itemprop=price],[data-price],[class*="price" i]'))continue;
       if(el.querySelectorAll('img').length>2 || el.querySelectorAll('a[href]').length>1)continue;
       const anchor = el.matches('a[href]')?el:el.querySelector('a[href]');
       const btn = el.matches('button,[role=tab],[role=button]')?el:el.querySelector('button,[role=tab],[role=button]');
       let url='', action=anchor||btn||el;
       if(anchor) {
         let href=anchor.getAttribute('href')||'';
         if(/^(javascript:|tel:|mailto:|data:)/i.test(href)||anchor.hasAttribute('download'))continue;
         let u;try{u=new URL(href,location.href);}catch{continue;}
         if(u.origin!==location.origin||guard.test(fold(u.pathname))||/add[_-]?to[_-]?cart|\baction=|\.(pdf|webp|png|jpeg|jpg|zip)$/i.test(u.href))continue;
         if(href && !href.startsWith('#') && u.href!==location.href)url=u.href;
       }
       if(guard.test(fold(action.getAttribute('aria-label'))))continue;
       const img=photo(el);
       const tile=!!img||!!el.querySelector('img,picture')||el.matches('img');
       const cat=/categor|rubriqu|section[-_ ]?(tab|link)|collection|taxonomy|menu[-_ ]?(tab|group)/.test(attrs)||action.matches('[role=tab]');
       const click=!!anchor||!!btn||el.hasAttribute('onclick')||getComputedStyle(el).cursor==='pointer'||el.querySelector('[onclick],[tabindex]');
       if(!picked && !trained.has(fold(label)) && !tile && !cat)continue;
       if(!picked && el.closest('header,nav') && !cat)continue;
       items.push({el,action,label,url,img,cat,tile,click:!!click,w:bounds.width,h:bounds.height});
    }
    if(items.length<2 || (!picked && items.length<children.length*.5) ||
        (picked && !items.some(i=>i.el.contains(picked)))) continue;
    const sum=k=>items.filter(x=>x[k]).length;
    let same=items.filter(x=>Math.abs(x.w-items[0].w)<items[0].w*.35+6 && Math.abs(x.h-items[0].h)<items[0].h*.5+6).length;
    let learned=items.filter(x=>trained.has(fold(x.label))).length;
    if(!picked && learned<2 && sum('tile')<2 && sum('cat')<2)continue;
    let score=(sum('cat')*5+sum('tile')*4+sum('click')*2+same*2)/items.length + Math.min(items.length,15)/3;
    if(learned>1)score+=Math.min(15,learned*4);
    if(!picked && score<6)continue;
    candidates.push({score,items});
 }
 if(!candidates.length)return [];
 candidates.sort((a,b)=>b.score-a.score);
 const best=candidates[0], result=[],seen=new Set();
 for(const {items,score} of candidates) {
    if(score<best.score-1.2 || (picked && items!==best.items))continue;
    if(items!==best.items && (items[0].el.tagName!==best.items[0].el.tagName ||
       Math.abs(items[0].w-best.items[0].w)>best.items[0].w*.25))continue;
    for(const it of items) {
       if(seen.has(fold(it.label)))continue;
       seen.add(fold(it.label));
       const key='cat'+result.length;
       it.action.setAttribute('data-mr-category',key);
       result.push({label:it.label,img:it.img,url:it.url,key,cat:it.cat});
    }
 }
 return result;
}"""

# Serialize a visible clone only. Do not change the live storefront. Include
# CSS background photos, currency/price labels and generic numeric price cells.
VISIBLE_JS = r"""() => {
 const root=document.querySelector('dialog[open], [role="dialog"][aria-modal=true]') || document.body;
 if(!root)return '';
 const out=root.cloneNode(true), originals=[root,...root.querySelectorAll('*')], copies=[out,...out.querySelectorAll('*')];
 for(let i=1;i<originals.length;i++){
    const n=originals[i], c=copies[i];
    if(!out.contains(c))continue;
    if(n.matches('script,style,template,noscript,svg,iframe,footer,nav,[hidden],[inert]')){c.remove();continue;}
    const st=getComputedStyle(n);
    if(st.display==='none'||st.visibility==='hidden'){c.remove();continue;}
    if(n.matches('img') && n.currentSrc && n.currentSrc.startsWith('http'))c.setAttribute('src',n.currentSrc);
    if(st.backgroundImage.startsWith('url('))c.setAttribute('style','background-image:'+st.backgroundImage);
    if(st.textDecorationLine.includes('line-through'))c.classList.add('old-price');
    if(!n.childElementCount && /^\s*\d{1,5}[.,]\d{2}\s*$/.test(n.textContent) && !n.closest('button,input,select,label,header')) {
       let pr=n.parentElement;
       for(let j=0;pr && j<4;j++,pr=pr.parentElement)
          if(pr.querySelector('img,h2,h3,h4,strong') && pr.innerText.length<500) {c.classList.add('price');break;}
    }
 }
 return out.outerHTML;
}"""


def static_grids(tree,url):
    """Find sibling photo+caption links even with opaque URLs, e.g. /c/835."""
    out=[]
    if not tree:
        return out
    for node in tree.nodes:
        if node.hidden or not 2<=len(node.children)<250:
            continue
        group=[]
        for item in node.children:
            if item.hidden or len(item.text)>82 or MONEY.search(item.text):
                continue
            parts=list(item.nodes())
            anchors=[n for n in parts if n.tag=="a" and n.attr('href')]
            if len(anchors)!=1 or not any(z.tag=="img" or "background-image" in z.attr("style") for z in parts):
                continue
            dest=safe_url(url,anchors[0].attr("href"))
            name=item.text or attribute(parts,"alt","aria-label")
            if (not same_host(url,dest) or dest==url or not name or
                re.search(r'\b(?:account|login|contact|logout|checkout|cart|panier|payer|download|payment|commander|ajouter|sign up)\b',norm(name)) or
                re.search(r"\.(?:pdf|png|webp|jpe?g|zip)(?:\?|$)",dest,re.I)):
                continue
            group.append((name,dest,photo(parts,url)))
        if len(group)>=2 and len(group)*2>=len(node.children):
            out.extend(group)
    return list(dict.fromkeys(out))


def wait_cards(frame,seconds):
    try:
        frame.wait_for_function(r"""() => {
            const text=document.body?.innerText||'';
            return /\d\s*(?:MAD|DHS?|EUR|USD|€|£|\$|د\.?م|درهم)|(?:MAD|DHS?|€|£|\$|د\.?م)\s*\d/i.test(text)
               || Array.from(document.querySelectorAll('[class*=price i],[itemprop=price],[data-price]')).some(n=>n.offsetWidth && /\d/.test(n.innerText));
        }""",timeout=int(seconds*1000))
    except Exception:
        pass


def pick_sample(frame,page):
    frame.evaluate("""() => {
        window.addEventListener('click',event=>{
            event.preventDefault();event.stopImmediatePropagation();
            event.target.setAttribute('data-mr-selected','1');
        },{once:true,capture:true});
    }""")
    print("Click ONE category picture in the browser to show the layout. This sample click is used to identify similar cards.",flush=True)
    frame.wait_for_selector('[data-mr-selected]',state='attached',timeout=90000)


def discoverable_grid(reader):
    try:
        return bool(reader.page.evaluate(GRID_JS,{"pick":False}))
    except Exception:
        return False


# Exclude hidden dialog content left in the live page after an interactive
# preview. Preserve embedded menu JSON, metadata and pagination links.
LISTING4=r"""()=>{
 const original=document.documentElement, copy=original.cloneNode(true)
 const nodes=original.querySelectorAll('*'), twins=copy.querySelectorAll('*')
 for(let i=0;i<nodes.length;i++){
    let e=nodes[i],c=twins[i]
    if(!copy.contains(c)||e.closest('head')||e.matches('script,style,link,meta,source,template'))continue
    if(!e.matches('dialog,[aria-modal],[role=dialog],[data-mr-panel],aside,section,div,form,article,li,button,main'))continue
    const style=getComputedStyle(e)
    if(e.hidden||style.display==='none'||style.visibility==='hidden'||e.hasAttribute('inert')||
       (e.matches('dialog')&&!e.open)){
       for(let j of c.querySelectorAll('script[type*="json" i],script#__NEXT_DATA__'))copy.querySelector('head')?.appendChild(j)
       c.remove()
    }
 }
 return copy.outerHTML
}"""


# Capture rendered text at row level. Custom menus often draw a radio circle
# with CSS, with no input, role, label, fieldset or named component in the HTML.
LAYOUT_JS=r"""args=>{
 const txt=x=>(x||'').replace(/\s+/g,' ').trim()
 const shown=e=>e&&e.getClientRects().length&&!e.closest('[hidden],[inert],[aria-hidden=true]')&&getComputedStyle(e).visibility!=='hidden'
 const rule=/(?:facultati[fv]|obligatoire|requis\b|optionnel|(?:choix|s[ée]lections?|options?)\s+(?:max|min)|required|optional|select up to|choose (?:up to|between)|مطلوب|اختياري)/i
 const panel='dialog[open],[role=dialog],[aria-modal=true],.modal,.drawer,.offcanvas,[data-radix-dialog-content],[class*="bottom-sheet" i],[class*="modal-content" i],[class*="popup" i]'
 const sig=e=>{
    if(!e||e===document.body||e===document.documentElement)return ''
    let role=e.getAttribute('role')
    if(role==='dialog')return '[role=dialog]'
    if(e.tagName==='DIALOG')return 'dialog[open]'
    let classes=[...e.classList].filter(k=>/^[a-zA-Z_-][\w-]{2,75}$/.test(k)&&!/^active$|^open$|^show$|^selected$|^disabled$/i.test(k)).slice(0,4)
    return classes.length?e.localName+classes.map(k=>'.'+CSS.escape(k)).join(''):''
 }
 const byHint=s=>{if(!s)return null;try{return [...document.querySelectorAll(s)].filter(shown).at(-1)}catch{return null}}
 let root=byHint('[data-mr-panel]')||byHint(args.hint)
 let anchor=null
 if(!root||args.sample){
    const w=document.createTreeWalker(document.body,NodeFilter.SHOW_TEXT)
    while(w.nextNode()){
       const node=w.currentNode,e=node.parentElement
       if(e&&!e.closest('style,script,template,noscript,textarea,nav,header,footer')&&rule.test(node.nodeValue)&&shown(e)){
          anchor=e
          if(e.closest(panel))break
       }
    }
    if(anchor){
       let near=anchor.closest(panel), scroll=null, fixed=null
       for(let a=anchor;a&&a!==document.body;a=a.parentElement){
          const st=getComputedStyle(a)
          if(!scroll&&/auto|scroll/.test(st.overflowY)&&a.clientHeight>120&&a.scrollHeight>a.clientHeight)scroll=a
          if(!fixed&&st.position==='fixed'&&a.offsetHeight>180)fixed=a
       }
       root=near||fixed||scroll||root
    }
    if(!root)root=[...document.querySelectorAll(panel)].filter(shown).at(-1)
 }
 if(!root && (args.sample||args.page))root=document.querySelector('main')||document.body
 if(!root)return {lines:[],hint:'',controls:0}
 const lines=[], range=document.createRange()
 const ignore='style,script,noscript,template,svg,textarea,select,option,input,[hidden],[inert],[aria-hidden=true],[contenteditable=true]'
 function add(t,e,b){
    const y=b.top+b.height/2,h=Math.min(36,b.height)||15,x=b.left
    const strong=/^H\d$/.test(e.tagName)||Number(getComputedStyle(e).fontWeight)>=600
    let last=lines.at(-1)
    if(!last||Math.abs(last.y-y)>Math.max(5,Math.min(h,last.height)*.61)){
       last={y,height:h,p:[]};lines.push(last)
    }
    const native=e.closest('label,[role=radio],[role=checkbox],[role=option]')
    last.p.push({t,x,strong,native})
 }
 function walk(el){
    for(let n of el.childNodes){
       if(n.nodeType===3){
          let t=txt(n.nodeValue)
          if(!t||t.length>1000||!shown(el))continue
          range.selectNodeContents(n)
          let b=range.getBoundingClientRect()
          if(b.width>0&&b.height>0)add(t,el,b)
       }else if(n.nodeType===1&&!n.matches(ignore)){
          walk(n)
          if(n.shadowRoot)walk(n.shadowRoot)
       }
    }
 }
 walk(root)
 const result=[]
 for(const l of lines){
    const parts=l.p.sort((a,b)=>a.x-b.x).map(p=>p.t)
    if(parts.length)result.push({t:txt(parts.join(' ')),bold:l.p.some(p=>p.strong),parts,inline:new Set(l.p.map(p=>p.native).filter(Boolean)).size})
 }
 const controls=root.querySelectorAll('input[type=radio],input[type=checkbox],select,[role=radio],[role=checkbox]').length
 return {lines:result.slice(0,3000),hint:sig(root),controls,markup:args.sample?root.outerHTML.slice(0,2000000):''}
}"""


RULE4=re.compile(r"\b(?:facultatif(?:s)?|facultive|facultative(?:s)?|optionnel(?:le)?s?|obligatoire(?:s)?|requis(?:e)?|optional|required|mandatory|pick (?:up to|between)|select (?:up to|between)|choose (?:up to|between)|(?:jusqu['’]a|au moins)\s+\d+|\d+\s+(?:choix|options?|selections?)\s+(?:max|min)|مطلوب|اختياري|الزامي|اجباري)\b",re.I)
STOP4=re.compile(r"^(?:remarques?\b|note[s]?\s+(?:au|pour|to|for|de)\b|(?:une |vos? |des? )?instructions?\b|commentaire[s]?\b|precisions?\b|informations? supplementaires?|special (?:request|instructions?)|additional note|kitchen note|add a note|quantite\b|quantity\b|modifier le panier|vous aimerez|produits similaires|suggestions?\b|total\b|allergenes?|ملاحظات|تعليمات)|\b(?:ajouter (?:au|a mon|dans le) panier|ajouter a la commande|add to (?:cart|basket|order|bag)|commander maintenant|voir (?:le |mon )?panier|اضف الى السلة)\b")
DECOR4=" \t•·¦|.,;:–—-"
LABEL4=re.compile(r"^(?:close|fermer|back|retour|annuler|cancel|voir plus|voir moins|show more|show less|terminer|valider|ajouter|indisponible|epuise|sold out|unavailable|aucun resultat)$")
JUST4=re.compile(r"^[\W\d_]+$")


def display_text(s):
    s=clean(s.replace("\u200b","").replace("\ufeff",""))
    s=re.sub(r"(?<=\d)(?=(?:dhs?|mad|dirhams?)\b)"," ",s,flags=re.I)
    s=re.sub(r"(\d)\s*([.,])\s*(\d{1,2})\s*(?=(?:dhs?|mad|dirhams?)\b)",r"\1\2\3 ",s,flags=re.I)
    return s


def header4(line):
    """Return the title and badge, including badges placed to the right of the title."""
    s=clean(line["t"])
    tokens=line.get("parts",[])
    # Look at the individual runs before splitting a combined visual line.
    for i,t in enumerate(tokens):
        if RULE4.match(norm(t)):
            title=clean(" ".join(tokens[:i])).strip(DECOR4)
            if re.match(r"^(?:choisissez|selectionnez|choose|select|اختر)\s+\d+",norm(title)):
                return "",s
            rule=clean(" ".join(tokens[i:]))
            return title,rule
    m=RULE4.search(norm(s))
    if m:
        if re.match(r"^(?:choisissez|selectionnez|choose|select|اختر)\s+\d+",norm(s)):
            return "",s
        return s[:m.start()].strip(DECOR4),s[m.start():]
    return None


def modifiers4(note,single=False):
    raw=norm(note)
    lo,hi,req=bounds(note,single=single)
    count=re.search(r"(?<!\d)(\d+)\s*(?:choix|selections?|options?)\s*(?:maximum|maxi?\b)",raw)
    if count:
        hi=count[1]
    least=re.search(r"(?<!\d)(\d+)\s*(?:choix|selections?|options?)\s*(?:minimum|mini?\b)",raw)
    if least:
        lo=least[1]
    span=re.search(r"(\d+)\s*(?:a|to|[-–])\s*(\d+)\s*(?:choix|selections?|options?)",raw)
    if span:
        lo,hi=span[1],span[2]
    meter=re.search(r"(?<!\d)\d+\s*/\s*(\d+)(?!\d)",raw)
    if meter and not hi:
        hi=meter[1]
    exact=re.search(r"(?:obligatoire|requis|required)\s*[-·•:]?\s*(\d+)\s*(?:choix|selections?|options?)\s*$",raw)
    if exact and not hi:
        lo=hi=exact[1]
    if req=="No" and not least:
        lo="0"
    if req=="Yes" and not lo:
        lo="1"
    return lo,hi,req


def split_visual(lines):
    """Start a new group on each selection badge. Never export notes or order totals."""
    data=[]
    for line in lines:
        line={**line,"t":display_text(line["t"])}
        if not line["t"] or line["t"] in ("×","✕","✖","X","x","‹","›","○","●","□","✓"):
            continue
        if STOP4.search(norm(line["t"])) and data and any(header4(x) for x in data):
            break
        data.append(line)
    tags=[]
    for i,line in enumerate(data):
        pair=header4(line)
        if not pair:
            continue
        title,note=pair
        start=i
        if not title and i:
            prev=data[i-1]["t"]
            if not header4(data[i-1]) and not MONEY.search(prev) and not JUST4.fullmatch(prev):
                title=prev
                start=i-1
        if not title and tags and tags[-1][1]==i:
            tags[-1][3]+=" "+note
            tags[-1][1]+=1
            continue
        if not title or len(title)>145 or MONEY.search(title) or STOP4.search(norm(title)):
            continue
        tags.append([start,i+1,title,note])
    for j,(_,begin,title,note) in enumerate(tags):
        end=tags[j+1][0] if j+1<len(tags) else len(data)
        while begin<end and re.fullmatch(r"(?:[-.|•·: ]*)((?:\d+\s*(?:choix|selections?|options?)\s*(?:min(?:imum)?|max(?:imum)?)?)|\d+\s*/\s*\d+)",norm(data[begin]["t"])):
            note+=" "+data[begin]["t"]
            begin+=1
        yield title,note,data[begin:end]


def layout_choices(view,parent):
    for title,note,lines in split_visual(view["lines"]):
        lo,hi,req=modifiers4(note)
        items=[]
        for line in lines:
            if line.get("inline",0)>1:
                continue
            text=line["t"].strip(" ○●□✓◯")
            if STOP4.search(norm(text)):
                break
            if not text or len(text)>190 or LABEL4.fullmatch(norm(text)):
                continue
            # A quantity stepper is never part of an option's price.
            text=re.sub(r"(?:^|\s)[−-]\s*\d+\s*\+\s*$","",text).strip()
            if not text or (JUST4.fullmatch(text) and not re.fullmatch(r"[+−-]\s*\d+(?:[.,]\d{1,2})?",text)):
                continue
            amount_only=re.fullmatch(r"\(?\s*[+−-]?\s*(?:"+MONEY.pattern+r")\s*\)?",text,re.I)
            name,price,kind=parse_choice(text,{})
            if amount_only or (not name and price):
                if items and not items[-1]["Price"]:
                    items[-1].update({"Price":price,"Price type":kind,"Currency":currency(text,parent.get("Currency",""))})
                continue
            if not name or not re.search(r"[^\W\d_]",name) or norm(name)==norm(title):
                continue
            items.append(annotated(option(parent,title,name,price,kind,currency(text),
                     lo,hi,req),parent,note,"Visible rows"))
        yield from items


def visual_read(frame,args,row,sample=False,detail=False):
    view=frame.evaluate(LAYOUT_JS,{"sample":sample,"hint":getattr(args,"hint",""),"page":detail})
    found=list(layout_choices(view,row))
    row["Visible lines"]=max(row.get("Visible lines",0),len(view["lines"]))
    row["Controls"]=max(row.get("Controls",0),view["controls"])
    row["Rule headers"]=max(row.get("Rule headers",0),len(list(split_visual(view["lines"]))))
    return view,found


def combine_views(controls,visible):
    # A select/checkbox and the text drawn beside it are two representations
    # of one choice. Never copy defaults between products or groups.
    for opt in visible:
        def same_name(x):
            return norm(x["Option"]).strip(" ()-")==norm(opt["Option"]).strip(" ()-")
        match=next((x for x in controls if norm(x["Group"])==norm(opt["Group"]) and same_name(x)),None)
        if not match:
            match=next((x for x in controls if x["Group"]=="Options" and same_name(x)),None)
        if match:
            if match["Group"]=="Options":
                match["Group"]=opt["Group"]
            for key in ("Min","Max","Required","Rule text","Price","Price type","Currency"):
                if not match.get(key) and opt.get(key):
                    match[key]=opt[key]
        else:
            controls.append(opt)



def preview_addons(reader):
    """Calibrate on a real popup before spending time on an entire restaurant."""
    args,page=reader.args,reader.page
    while True:
        choices=[]
        best=None
        for frame in page.frames:
            if frame!=page.main_frame and not same_host(page.url,frame.url):
                continue
            try:
                sample=product("","Preview","","",args.currency,frame.url)
                view,visual=visual_read(frame,args,sample,True)
                local=[]
                if view.get("markup"):
                    tree=Tree(view["markup"])
                    local=list(html_options(tree.root,sample,"Product view"))
                combine_views(local,visual)
                score=(len(visual),len(local),sample["Rule headers"],sample["Visible lines"])
                if not best or score>best[0]:
                    best=(score,view,sample)
                    choices=local
            except Exception as ex:
                print("Preview frame unavailable:",type(ex).__name__)
        if best:
            _,view,sample=best
            args.hint=view["hint"]
            print("\nPreview | visible lines %d, rule headers %d, controls %d"%
                  (sample["Visible lines"],sample["Rule headers"],sample["Controls"]))
        groups=defaultdict(list)
        for opt in choices:
            groups[(opt["Group"],opt["Min"],opt["Max"],opt["Required"])].append(opt)
        print("Found %d %s and %d %s in this product."%(len(groups),"group" if len(groups)==1 else "groups",
                                                          len(choices),"choice" if len(choices)==1 else "choices"))
        for (group,lo,hi,required),items in groups.items():
            print("  %s | min %s, max %s, required %s"%(group,lo or "?",hi or "?",required or "?"))
            for o in items[:40]:
                cost=o["Price"]
                if cost and o["Price type"]=="Extra" and not cost.startswith("-"):
                    cost="+"+cost
                print("    - %s  %s"%(o["Option"],(cost+" "+o["Currency"]) if cost else "[price not shown]"))
        if choices:
            print("\nIf the preview is correct, close the product in the browser and RETURN TO THE CATEGORY GRID.")
            cmd=input("Press Enter HERE to scan, R to recheck the open product, or Q to stop: ").strip().lower()
            if cmd not in ("r","q"):
                return
        else:
            print("No choices read. Leave a product open with option names and rules visible. Scroll to a group if needed.")
            cmd=input("Press Enter to recheck, S to skip preview and scan the visible grid, or Q to stop: ").strip().lower()
            if cmd=="s":
                return
        if cmd=="q":
            raise KeyboardInterrupt
        page.wait_for_timeout(350)


def preview_or_options(frame,args,row,controls,detail=False):
    try:
        view,visible=visual_read(frame,args,row,detail=detail)
    except Exception as exc:
        row["Layout check"]="Could not read "+type(exc).__name__
        return
    row["Layout check"]="Visible options" if visible else ("Rules only" if row["Rule headers"] else "No rule marker")
    combine_views(controls,visible)



def response_options(responses,row):
    """Read only matching menu JSON already returned by the site during a product view."""
    def match(value):
        if isinstance(value,list):
            for item in value:
                yield from match(item)
        elif isinstance(value,dict):
            if any(k in value for k in GROUP_KEYS):
                name=text_value(first(value,"name","title","productName","displayName","label"))
                pid=clean(first(value,"productID","productId","id"))
                if name and norm(name)==norm(row["Product"]) and (
                   not pid or not row["Product ID"] or pid==row["Product ID"]):
                    for o in json_options(value,row):
                        o["Source"]="Product data"
                        yield o
                    return
            for k,v in value.items():
                if k not in GROUP_KEYS and isinstance(v,(list,dict)):
                    yield from match(v)
    for response in responses[:12]:
        try:
            if not response.ok or not same_host(row["Source URL"],response.url):
                continue
            if "json" not in response.headers.get("content-type","").lower():
                continue
            if int(response.headers.get("content-length") or 0)>4*1024*1024:
                continue
            body=response.body()
            if len(body)<=4*1024*1024:
                yield from match(json.loads(body))
        except Exception:
            continue


def enrich_choices(choices,more):
    # The visible menu has priority over separately encoded prices (for example cents).
    # Only fill missing values, never replace a user-facing amount.
    for extra in more:
        exact=next((x for x in choices if norm(x["Group"])==norm(extra["Group"]) and
                    norm(x["Option"])==norm(extra["Option"])),None)
        if exact is None:
            choices.append(extra)
        else:
            for key in ("Price","Price type","Min","Max","Required","Rule text","Image URL","Currency"):
                if not exact.get(key) and extra.get(key):
                    exact[key]=extra[key]



# Locate the product by its own visible name. Prefer opening a detail title.
# Never target an order, add-to-cart, quantity, selection, or payment control.
MARK_PRODUCT_JS=r"""args=>{
 const fold=s=>(s||'').normalize('NFD').replace(/[\u0300-\u036f]/g,'').trim().replace(/\s+/g,' ').toLowerCase()
 const vis=e=>e.getClientRects().length&&getComputedStyle(e).visibility!='hidden'
 const action=/add.?to.?(cart|bag|order)|additem|\badd\s*\(|\bcart\b|checkout|order.?now|buy.?now|delete|remove|submit|quantity|increment|decrement|favorite|wishlist|payment|commander|ajouter|panier|supprimer|payer|acheter|valider|السلة|شراء|اضافة/
 const blocked='form,footer,nav,input,select,textarea,label,[role=checkbox],[role=radio],[type=submit],[disabled],[hidden],[inert],[aria-disabled=true],[data-mr-category]'
 for(let previous of document.querySelectorAll('[data-mr-open]'))previous.removeAttribute('data-mr-open')
 const candidates=[]
 const nameKey=s=>fold(s).replace(/[\u200b-\u200f]/g,'').replace(/[‘’]/g,"'").replace(/\s*([()!-])\s*/g,'$1')
 for(let title of document.querySelectorAll('h1,h2,h3,h4,h5,h6,p,div,span,strong,b,a,button,em,small,figcaption,[role=heading],[class*=title i],[class*=name i],[data-product-name],[data-name],img[alt]')){
   if(title.childElementCount>5||!vis(title)||title.closest(blocked))continue
   const match=fold(title.dataset.productName||title.dataset.name||title.alt||title.textContent)
   if(nameKey(match)!==nameKey(args.name)&&nameKey(title.innerText)!==nameKey(args.name)&&
      nameKey(title.getAttribute('aria-label'))!==nameKey(args.name))continue
   let bad=false, hit=false, rate=0, box=null
   for(let t=title,i=0;t&&i<8&&!t.matches('main,html,body,ul,ol');i++,t=t.parentElement){
      let marker=fold([t.className,t.id,t.getAttribute('onclick'),t.getAttribute('aria-label'),t.getAttribute('title'),t.getAttribute('data-action'),t.getAttribute('href')].join(' '))
      if(action.test(marker)||t.matches('[download],[target="_blank"]')){bad=true;break}
      if(t.matches('a[href]')&&!/^#|^javascript:void\(0\);?$|^$/.test(t.getAttribute('href'))){
        try{if(new URL(t.href).origin!==location.origin || new URL(t.href).pathname!==location.pathname){bad=true;break}}catch{bad=true;break}
      }
      if(t.matches('button,[role=button]') && /^(?:add|buy|order|[+−-])\b/.test(fold(t.innerText))){bad=true;break}
      let pid=t.getAttribute('data-product-id')||t.getAttribute('data-item-id')
      if(pid && args.pid && pid!==args.pid){bad=true;break}
      let s=fold(t.innerText)
      if(s.length>1600 || (t.querySelectorAll('h2,h3,h4').length>1&&!t.matches('article')))break
      let amount=s.replace(/(\d),(\d)/g,'$1.$2').match(/\d+(?:\.\d+)?/g)||[]
      if((args.price && amount.some(v=>Number(v)==Number(args.price))) || (pid&&pid===args.pid)){
         hit=true
         if(!box)box=t
      }
      if(t.matches('a,button,[role=button],[onclick],[aria-haspopup=dialog]')||getComputedStyle(t).cursor==='pointer')rate+=3
      if(hit&&(t.matches('article,li')||/product|card|dish|menu.item/.test(marker)))rate+=1
      if(hit&&rate>0 && (t.matches('article,li,button')||i>3))break
   }
   if(bad||!hit||!box||!rate)continue
   if(!title.matches('img') && title.querySelector('button,input,a,select,[role=button]'))continue
   if(title.matches('h1,h2,h3,h4,h5,h6,strong'))rate+=20
   if(title.matches('img'))rate-=7
   if(!candidates.some(x=>x.box===box&&x.rate>=rate)) candidates.push({title,rate,box})
 }
 if(!candidates.length)return false
 candidates.sort((a,b)=>b.rate-a.rate)
 if(candidates.length>1 && candidates[0].rate===candidates[1].rate && !candidates[0].box.contains(candidates[1].box)&& !candidates[1].box.contains(candidates[0].box))return false
 const target=candidates[0].title
 target.setAttribute('data-mr-open','1')
 return true
}"""


PANEL_JS=r"""mode=>{
 const vis=n=>n.getClientRects().length&&getComputedStyle(n).visibility!=='hidden'&&!n.closest('[hidden],[aria-hidden="true"]')
 const modal='dialog[open],[role=dialog],[aria-modal=true],.modal,.popup,.drawer,.offcanvas,.bottom-sheet,[class*="modal-content" i],[class*="drawer-content" i],[class*="ProductModal"],[class*="ProductDetail"],[data-testid*="product-detail"],[data-testid*="modal"]'
 const choices='input[type=radio],input[type=checkbox],select,fieldset,[role=radio],[role=checkbox],[role=group],.modifier-group,.addon-group,.option-group,[data-min-selection]'
 if(typeof mode==='object'){
    window.__mrLayoutHint=mode.hint||''
    mode=mode.action
 }
 const panels=[...document.querySelectorAll(modal)].filter(vis)
 const include=x=>{if(x&&vis(x)&&!panels.includes(x)&&x!==document.body&&x!==document.documentElement)panels.push(x)}
 if(window.__mrLayoutHint){
   try{for(const box of document.querySelectorAll(window.__mrLayoutHint))include(box)}catch{}
 }
 if(mode==='before'){
   for(let el of document.querySelectorAll('[data-mr-before],[data-mr-panel],[data-mr-close]')){
      for(let k of ['data-mr-before','data-mr-panel','data-mr-close'])el.removeAttribute(k)
   }
 }
 // A custom dialog can be made from plain DIVs. Follow the selection badge
 // to its scrollable container or fixed overlay rather than guessing a site.
 if(!panels.length||panels.every(p=>p.hasAttribute('data-mr-before'))){
    const w=document.createTreeWalker(document.body,NodeFilter.SHOW_TEXT)
    while(w.nextNode()){
       let e=w.currentNode.parentElement
       if(!e||!/(?:facultati|obligatoire|optional|required|\d+\s+choix\s+(?:max|min)|اختياري|مطلوب)/i.test(w.currentNode.nodeValue)||!vis(e))continue
       let scroller=null
       for(let n=e;n&&n!==document.body;n=n.parentElement){
          let cs=getComputedStyle(n)
          if(cs.position==='fixed'&&n.clientHeight>120){include(n);break}
          if(!scroller&&/auto|scroll/.test(cs.overflowY)&&n.clientHeight>100&&n.scrollHeight>n.clientHeight)scroller=n
       }
       if(!panels.length)include(scroller)
    }
 }
 for(const box of document.querySelectorAll('aside,[class*="sheet" i],[class*="overlay" i],.fixed,[style*="fixed"]')){
    if(!panels.includes(box)&&vis(box)&&box.offsetWidth>200&&box.offsetHeight>125&&
       getComputedStyle(box).position==='fixed'&&box.querySelector('h2,h3,h4,fieldset,[role=radio],[role=checkbox]'))panels.push(box)
 }
 const controls=[...document.querySelectorAll(choices)].filter(x=>vis(x)||x.parentElement&&vis(x.parentElement))
 if(mode==='before'){
    for(const p of [...panels,...controls])p.setAttribute('data-mr-before','1')
    return ''
 }
 let found=panels.filter(p=>!p.hasAttribute('data-mr-before'))
 let root=found.find(x=>!found.some(y=>y!==x&&y.contains(x)))
 const fresh=controls.filter(x=>!x.hasAttribute('data-mr-before'))
 if(!root && fresh.length){
    root=fresh[0].closest(modal+', [class*="product-detail" i],[class*="overlay" i],form,article,main')||fresh[0].parentElement
    while(root&&root.parentElement && !fresh.every(x=>root.contains(x)))root=root.parentElement
 }
 if(!root&&mode==='page')root=document.querySelector('main')||document.body
 if(!root)return ''
 if(mode==='read'||mode==='page'){
    for(let e of document.querySelectorAll('[data-mr-panel]'))e.removeAttribute('data-mr-panel')
    root.setAttribute('data-mr-panel','1')
 }
 if(mode==='visible')return 'visible'
 if(mode==='close'){
    for(const b of root.querySelectorAll('button,[role=button],a,[aria-label],[class*=close i]')){
       const s=(b.getAttribute('aria-label')||b.title||b.textContent||'').trim().toLowerCase()
       if(!vis(b)||b.matches('[type=submit],input')|| (b.closest('form')&&b.matches('button:not([type])')))continue
       if(b.matches('a[href]') && !/^#|^$/.test(b.getAttribute('href')))continue
       if(/^(?:x|×|✕|✖|close(?: (?:dialog|popup|modal))?|fermer(?: la fen[eê]tre)?|retour|back|cancel|annuler|إغلاق|رجوع)$/i.test(s)||(!s&&/\b(close|btn-close|modal-close)\b/.test(b.className))){
          b.setAttribute('data-mr-close','1')
          return 'close'
       }
    }
    return ''
 }
 if(mode==='scroll'){
    for(let e of [root,...root.querySelectorAll('div,section,ul,article')]){
       if(e.clientHeight>120 && e.scrollHeight>e.clientHeight+e.scrollTop+4 && /auto|scroll/.test(getComputedStyle(e).overflowY)){
          e.scrollTop+=Math.floor(e.clientHeight*.8)
          return 'moved'
       }
    }
    return ''
 }
 return root.outerHTML
}"""


def detail_budget(args):
    if args.max_details and args.visited>=args.max_details:
        return False
    args.visited+=1
    return True


def restore_product_list(reader,frame,prior):
    p=reader.page
    try:
        if frame.evaluate(PANEL_JS,"visible"):
            if frame.evaluate(PANEL_JS,"close"):
                frame.locator('[data-mr-close="1"]:visible').last.click(timeout=1400)
            else:
                p.keyboard.press("Escape")
            p.wait_for_timeout(280)
        if frame.url!=prior:
            if frame==p.main_frame:
                p.go_back(wait_until="domcontentloaded",timeout=5500)
            else:
                frame.goto(prior,wait_until="domcontentloaded",timeout=5500)
            p.wait_for_timeout(500)
            return frame.url==prior
        if frame.evaluate(PANEL_JS,"visible"):
            p.keyboard.press("Escape")
            p.wait_for_timeout(330)
        return not frame.evaluate(PANEL_JS,"visible")
    except Exception:
        return False


def inspect_popups(reader,frame,rows,errors):
    """Keep the category open while reading popup-only products. No option is selected."""
    args,page=reader.args,reader.page
    found=[]
    if not args.details or not page:
        return found
    for row in rows:
        if row.get("Detail status") or (row["Product URL"] and
           page_key(row["Product URL"])!=page_key(frame.url) and same_host(frame.url,row["Product URL"])):
            continue
        name=row["Product"]
        before=frame.url
        clicked=listening=False
        responses=[]
        def received(req):
            if req.resource_type in ("xhr","fetch") and len(responses)<12 and same_host(before,req.url):
                res=req.response()
                if res and res.ok and "json" in res.headers.get("content-type","").lower():
                    responses.append(res)
        try:
            if not frame.evaluate(MARK_PRODUCT_JS,{"name":name,"price":row["Price"],"pid":row["Product ID"]}):
                row["Detail status"]="No clear detail target"
                continue
            if not detail_budget(args):
                row["Detail status"]="Limit reached"
                continue
            print("\n    [Product %d] %s"%(args.visited,name),end=" ",flush=True)
            frame.evaluate(PANEL_JS,{"action":"before","hint":getattr(args,"hint","")})
            loc=frame.locator('[data-mr-open="1"]').first
            page.on("requestfinished",received)
            listening=True
            loc.click(timeout=min(args.timeout*1000,3500))
            clicked=True
            page.wait_for_timeout(int(1000*max(.45,args.delay,args.wait)))
            if not same_host(before,frame.url):
                raise ValueError("Skipped another host")
            route=frame.url!=before
            markup=frame.evaluate(PANEL_JS,"page" if route else "read")
            if not markup:
                page.wait_for_timeout(650)
                markup=frame.evaluate(PANEL_JS,"page" if route else "read")
            extra_data=list(response_options(responses,row))
            if not markup:
                found.extend(extra_data)
                row["Detail status"]="Product data read" if extra_data else "Detail did not appear"
                print("-> %d choices"%len(extra_data) if extra_data else "-> check manually",end=" ",flush=True)
                continue
            seen=set()
            choices=[]
            for step in range(min(12,args.scrolls)+1):
                panel=Tree(markup)
                entry=next((z for z in panel.nodes if z.tag!="html"),panel.root)
                if not row["Description"]:
                    row["Description"]=next((z.text for z in entry.nodes() if "description" in z.mark and z.text and len(z.text)<1400),"")
                if not row["Image URL"]:
                    img=next((z for z in entry.nodes() if z.tag=="img" and not any(is_group(x) for x in z.parents())),None)
                    if img:
                        row["Image URL"]=photo([img],frame.url)
                for o in html_options(entry,row,"Product view"):
                    key=(o["Group"],o["Option"],o["Price"])
                    if key not in seen:
                        seen.add(key)
                        o["Source URL"]=frame.url
                        choices.append(o)
                preview_or_options(frame,args,row,choices,route)
                if step>=args.scrolls or not frame.evaluate(PANEL_JS,"scroll"):
                    break
                page.wait_for_timeout(300)
                markup=frame.evaluate(PANEL_JS,"page" if route else "read")
                if not markup:
                    break
            if not choices and getattr(args,"hint","") and not extra_data:
                page.wait_for_timeout(550)
                preview_or_options(frame,args,row,choices,route)
            enrich_choices(choices,extra_data)
            found.extend(choices)
            row["Detail status"]="View read" if choices else "View read, none detected"
            print("-> %d choices"%len(choices) if choices else
                  "-> 0 choices (%s)"%row.get("Layout check","check manually"),end=" ",flush=True)
        except Exception as e:
            row["Detail status"]="Could not inspect"
            errors.append(name+": view skipped ("+type(e).__name__+")")
        finally:
            if listening and page and not page.is_closed():
                page.remove_listener("requestfinished",received)
            if clicked and not restore_product_list(reader,frame,before):
                errors.append(name+": could not return to the list. Remaining popups in this section were skipped.")
                break
    return found



def scan_grid(reader,base,raw_rows,errors):
    """Discover and inspect category pages, buttons, SPA views and in-page tabs."""
    args=reader.args
    page=reader.page
    if page is None or args.file:
        return None
    frame=page.main_frame
    examples=[]
    def discover(fr,pick=False):
        try:
            return fr.evaluate(GRID_JS,{"pick":pick,"examples":examples})
        except Exception:
            return []
    if args.pick:
        pick_sample(frame,page)
    tiles=discover(frame,args.pick)
    if not tiles and not args.pick:
        for fr in page.frames:
            if fr==page.main_frame or not same_host(base,fr.url):
                continue
            candidates=discover(fr)
            if candidates:
                frame,tiles=fr,candidates
                break
    if not tiles:
        return None
    examples.extend(t['label'] for t in tiles)
    if raw_rows and not (args.categories or args.pick or any(x['cat'] for x in tiles)):
        return None
    if len(tiles)>args.max_categories:
        errors.append("Category limit reached. Increase --max-categories to see the rest.")
    tiles=tiles[:args.max_categories]
    print("Detected %d category cards: "%len(tiles)+", ".join(x["label"] for x in tiles[:15]),flush=True)
    start_url=frame.url
    def identity(x):
        return (norm(x["Product"]),x["Price"],x["Product URL"])
    baseline={identity(x) for x in raw_rows}
    output,options=[],[]
    def find_card(label):
        sample_present=args.pick and frame.locator('[data-mr-selected]').count()>0
        matches=discover(frame,sample_present)
        return next((x for x in matches if norm(x['label'])==norm(label)),None)
    last_signature=None
    for i,card in enumerate(tiles,1):
        label=card["label"]
        print("  [Category %d/%d] %s"%(i,len(tiles),label),end=' ',flush=True)
        count=0
        info={"Category":label, "Category URL":card["url"] or start_url,
              "Image URL":safe_url(start_url,card["img"]),"Status":"No products detected"}
        args.audit.append(info)
        try:
            if frame.is_detached():
                raise ValueError("Embedded menu was replaced. Try opening the embedded menu directly.")
            active=find_card(label)
            if not active and not card["url"]:
                page.keyboard.press("Escape")
                page.wait_for_timeout(180)
                active=find_card(label)
                if not active and frame.url!=start_url:
                    try:
                        if frame==page.main_frame:
                            page.go_back(wait_until="domcontentloaded",timeout=8000)
                            page.wait_for_timeout(450)
                    except Exception:
                        pass
                    active=find_card(label)
                if not active:
                    frame.goto(start_url,wait_until="domcontentloaded",timeout=args.timeout*1000)
                    for _ in range(12):
                        page.wait_for_timeout(250)
                        active=find_card(label)
                        if active:
                            break
            if active:
                key=active['key']
                loc=frame.locator('[data-mr-category="'+key+'"]').first
                if loc.get_attribute("target")=="_blank" and active["url"]:
                    frame.goto(active["url"],wait_until="domcontentloaded",timeout=args.timeout*1000)
                else:
                    loc.click(timeout=4500)
            elif card["url"] and same_host(card["url"],start_url):
                frame.goto(card["url"],wait_until="domcontentloaded",timeout=args.timeout*1000)
            else:
                raise ValueError("Could not return to this category")
            page.wait_for_timeout(int(max(args.delay,.45)*1000))
            if not same_host(frame.url,base):
                raise ValueError("Skipped a link to another host")
            wait_cards(frame,max(2.5,args.wait))
            page.wait_for_timeout(230)
            info["Category URL"]=frame.url
            collected,found_options={},[]
            for step in range(args.scrolls+1):
                if not same_host(frame.url,base):
                    break
                current=frame.evaluate(VISIBLE_JS)
                _,items,extras,_=extract(current,frame.url,args.currency)
                if not items and step==0:
                    _,items,extras,_=extract(frame.content(),frame.url,args.currency)
                for r in items:
                    # A persistent tab bar sometimes sits above ALL menu sections.
                    # In that case retain only the selected section.
                    other=norm(r["Category"])
                    if other and other!=norm(label) and any(norm(x['label'])==other for x in tiles):
                        continue
                    if identity(r) in baseline and other and other!=norm(label) and not args.categories:
                        continue
                    r["Category"]=label
                    collected.setdefault(row_key(r),r)
                found_options.extend(extras)
                if step>=args.scrolls:
                    break
                moved=frame.evaluate("""() => {
                  const nodes=[document.scrollingElement,...document.querySelectorAll('main,section,div,ul,dialog')];
                  const el=nodes.filter(x=>x&&x.clientHeight>140 && x.scrollHeight-x.clientHeight>40 &&
                    (x===document.scrollingElement || /auto|scroll/.test(getComputedStyle(x).overflowY)))
                    .sort((a,b)=>b.scrollHeight-a.scrollHeight)[0];
                  if(!el || el.scrollTop+el.clientHeight>=el.scrollHeight-4)return false;
                  el.scrollTop+=Math.floor(el.clientHeight*.85);return true;
                }""")
                if not moved:
                    break
                page.wait_for_timeout(370)
            sig=frozenset(identity(x) for x in collected.values())
            if sig and len(sig)>1 and (sig==last_signature or (sig==baseline and len(tiles)>1 and not any(norm(r["Category"])==norm(label) for r in raw_rows))):
                info["Status"]="Unchanged page - verify manually"
                errors.append(label+": unchanged items after category selection. Skipped to prevent copying the wrong menu.")
            elif collected:
                output.extend(collected.values())
                count=len(collected)
                names={r['Product'] for r in collected.values()}
                options.extend(o for o in found_options if o["Product"] in names and
                               o.get("_parent",{}).get("Category")==label)
                options.extend(inspect_popups(reader,frame,list(collected.values()),errors))
                info["Status"]="Read"
                last_signature=sig
            else:
                errors.append(label+": no product rows detected")
            print("->",count,"rows",flush=True)
        except Exception as exc:
            info["Status"]="Could not open"
            errors.append(label+": "+type(exc).__name__+" "+str(exc).split("\n")[0][:135])
            print("-> skipped:",str(exc).split("\n")[0][:100],flush=True)
    return output,options



class Reader:
    def __init__(self,args):
        self.args=args
        self.driver=self.browser=self.page=None
        self.asked=False
        self.last=0

    def start_browser(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            raise RuntimeError("Browser runtime unavailable")
        self.driver=sync_playwright().start()
        last_error=""
        for channel in [None]:
            try:
                settings={"headless":True,"args":["--disable-dev-shm-usage","--disable-background-networking","--proxy-server=http://127.0.0.1:9","--proxy-bypass-list=<-loopback>"]}
                if self.args.browser_path:
                    settings["executable_path"]=self.args.browser_path
                if channel:
                    settings["channel"]=channel
                self.browser=self.driver.chromium.launch(**settings)
                break
            except Exception as exc:
                last_error=str(exc).splitlines()[0]
                continue
        if self.browser is None:
            raise RuntimeError("No supported browser launched. Run: py -m playwright install chromium. "+last_error)
        self.page=self.browser.new_page(viewport={"width":1366,"height":850},accept_downloads=False,service_workers="block")
        install(self.page)

    def get(self,url,is_detail=False):
        if self.args.file:
            filename=Path(self.args.file)
            if filename.stat().st_size>MAX_BODY:
                raise ValueError("Saved page larger than 16 MB")
            raw=filename.read_bytes()
            try:
                return raw.decode("utf-8-sig"),url
            except UnicodeError:
                return raw.decode("cp1252",errors="replace"),url
        time.sleep(max(0,self.args.delay-(time.monotonic()-self.last)))
        self.last=time.monotonic()
        if not (self.args.browser or self.args.interactive):
            return http_get(url,self.args.timeout)
        if not self.page:
            self.start_browser()
        p=self.page
        response=p.goto(url,wait_until="domcontentloaded",timeout=self.args.timeout*1000)
        if response and response.status>=400:
            raise ValueError("Browser received HTTP "+str(response.status))
        if self.args.interactive and not self.asked:
            self.asked=True
            if self.args.learn:
                input("In the browser, OPEN ONE PRODUCT with add-ons. Leave the options visible, then press Enter HERE: ")
            else:
                input("Choose a store/location if needed. Leave the category grid or menu visible. Press Enter HERE to begin: ")
            if p.context.pages and (p.is_closed() or len(p.context.pages)>1):
                # Prefer the selected store if the user opened a same-site menu in a new tab.
                possible=[tab for tab in p.context.pages if same_host(url,tab.url)]
                if possible:
                    self.page=p=possible[-1]
            if self.args.learn:
                preview_addons(self)
                if p.is_closed():
                    possible=[tab for tab in p.context.pages if same_host(url,tab.url)]
                    if not possible:
                        raise ValueError("The menu was closed before the scan.")
                    self.page=p=possible[-1]
        p.wait_for_timeout(int(self.args.wait*1000))
        if not is_detail and not self.args.pick and not discoverable_grid(self):
            for _ in range(self.args.scrolls):
                p.evaluate("window.scrollBy(0, Math.round(window.innerHeight*0.85))")
                p.wait_for_timeout(450)
                if p.evaluate("window.scrollY+window.innerHeight>=document.documentElement.scrollHeight-3"):
                    p.wait_for_timeout(700)
                    if p.evaluate("window.scrollY+window.innerHeight>=document.documentElement.scrollHeight-3"):
                        break
        if not is_detail and self.args.details:
            return p.evaluate(LISTING4),p.url
        return p.content(),p.url

    def frame_menu(self,base):
        """Look for menu content in embedded frames on the same host only."""
        if self.page is None:
            return None
        choices=[]
        for frame in self.page.frames:
            if frame==self.page.main_frame:
                continue
            try:
                u=safe_url("",frame.url)
                if not same_host(base,u):
                    continue
                data=extract(frame.content(),u,self.args.currency)
                if data[1]:
                    choices.append((u,data))
            except Exception:
                continue
        return max(choices,key=lambda pair:len(pair[1][1]),default=None)

    def close(self):
        if self.browser:
            self.browser.close()
        if self.driver:
            self.driver.stop()


def page_key(u):
    s=urlsplit(u)
    return (s.netloc,s.path.rstrip("/"),s.query)


def row_key(r):
    return tuple(norm(r[k]) for k in ("Category","Subcategory","Product","Price","SKU","Product ID","Product URL"))


def excel_safe(x):
    s=clean(x).replace("\0","")
    if s.startswith(("=","+","-","@")) and not re.fullmatch(r"[+-]?\d+(?:\.\d+)?",s):
        s="'"+s
    return s


def write_csv(path,fields,records):
    with path.open("w",encoding="utf-8-sig",newline="") as f:
        writer=csv.writer(f,quoting=csv.QUOTE_ALL)
        writer.writerow(fields)
        for row in records:
            writer.writerow([excel_safe(row.get(k,"")) for k in fields])


# An empty three-sheet Excel template (styles and column headers only).
# It is filled locally with standard-library ZIP and XML functions.
TEMPLATE=(
    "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"
    "VKz1aXtMgsscis3rFFZgkb/XzRZytIaB1JGtelSV26rUtTIVmyNhOabHJelxZ16a4u3delZd2LlZBsSXrIAzcl7VGh"
    "ObJWS7F9SoptkQJDTrHQunKK69KkLt3WpWk+v6zNhGbKNucKbaHQ7hTavUJb1l1ZCakt5zknLTnPCs2RtSLP+j+nR3"
    "qFXrlkgyIKAn5j5YfPBS8tQETSRYPfdotXcbctWlt+S4ckO7DWGDPxqktX8yQGmCAY8Vtw+qOgBW7kU8+NoSYu7OUB"
    "J5rFtzZyl8ufh9FfUEsDBBQAAAAAAJl0mV0hFspTKAEAACgBAAALAAAAX3JlbHMvLnJlbHPvu788P3htbCB2ZXJzaW"
    "9uPSIxLjAiIGVuY29kaW5nPSJ1dGYtOCI/PjxSZWxhdGlvbnNoaXBzIHhtbG5zPSJodHRwOi8vc2NoZW1hcy5vcGVu"
    "eG1sZm9ybWF0cy5vcmcvcGFja2FnZS8yMDA2L3JlbGF0aW9uc2hpcHMiPjxSZWxhdGlvbnNoaXAgVHlwZT0iaHR0cD"
    "ovL3NjaGVtYXMub3BlbnhtbGZvcm1hdHMub3JnL29mZmljZURvY3VtZW50LzIwMDYvcmVsYXRpb25zaGlwcy9vZmZp"
    "Y2VEb2N1bWVudCIgVGFyZ2V0PSIveGwvd29ya2Jvb2sueG1sIiBJZD0iUjgzYTliZGFmNGYwZDQ3ZTEiIC8+PC9SZW"
    "xhdGlvbnNoaXBzPlBLAwQUAAAACACZdJldPkXqKzEBAAAwBAAAGgAAAHhsL19yZWxzL3dvcmtib29rLnhtbC5yZWxz"
    "zZNNbsMgEIWvYrFv+DE4UMXJpptu01wA24NtxTYWkDY5Wxc9Uq9QmlaVXXXRjaVsQLxhnj7eiPfXt83u3HfJMzjf2i"
    "FHdEVQAkNpq3aoc3QK5k6i3Xazh06HeMM37eiT2DL4HDUhjPcY+7KBXvuVHWGIFWNdr0M8uhqPujzqGjAjJMNu6oHm"
    "nsnhMsJ/HK0xbQkPtjz1MIQ/jLEPlw48Sg7a1RByhM/dt7aKXih5rHK0Z0SuC8MVFULwtRIowYsBhdgLc56r9LXSCZ"
    "VMC6U4BZ7xgjNRLEnlG+2gegouDvp3WtPSBI9kRhEpDVFFxQthlsR7se7oG4AwR/uRPx8Qt2l6RnMijIhzBcMlsBvA"
    "YxO8jFCpM6bUmmnO6S2kl07xUp4yTgwtiOSVoVc8PPv32w9QSwMEFAAAAAgAmXSZXX2bDIsgAQAAZQQAABMAAABbQ2"
    "9udGVudF9UeXBlc10ueG1szVRNSgMxFL7KkK1MMq0gIjPThbpVQS8QMm9mQvNH3mttz+bCI3kF01SKilBKW3CTR5L3"
    "/SUhH2/v9WxlTbGEiNq7hk14xQpwynfaDQ1bUF9es1lbv6wDYJFaHTZsJAo3QqAawUrkPoBLO72PVlKaxkEEqeZyAD"
    "GtqiuhvCNwVNKGg7X1HfRyYai4X6XlrWyCs+J227eRapgMwWglKW2Lpet+iZS+77WCzquFTRCOIYLscAQga3iu3Ert"
    "LjKx+FMzgsHDRL9S8YTMPTjqgDuJx3SIUXdQPMlID9ImPrEyAmltAPmJE2bSfdKU7ge24+RoA5lmb9hRRuieKabXc/"
    "LM37n3GXn1cZ6BKHI5Pv9PMzv+Q41M/4uRy7MbEfnTaD8BUEsBAhQDFAAAAAgAmXSZXSuH9OBxAQAAxQMAAA8AAAAA"
    "AAAAAAAAAKSBAAAAAHhsL3dvcmtib29rLnhtbFBLAQIUAxQAAAAIAJl0mV3nd731nwIAAP4bAAANAAAAAAAAAAAAAA"
    "CkgZ4BAAB4bC9zdHlsZXMueG1sUEsBAhQDFAAAAAgAmXSZXeQnJ+0GAwAA4g0AABMAAAAAAAAAAAAAAKSBaAQAAHhs"
    "L3RoZW1lL3RoZW1lMS54bWxQSwECFAMUAAAACACZdJldDR656GcAAABzAAAAFAAAAAAAAAAAAAAApIGfBwAAeGwvc2"
    "hhcmVkU3RyaW5ncy54bWxQSwECFAMUAAAACACZdJldXZh2TlQCAAB7BgAAGAAAAAAAAAAAAAAApIE4CAAAeGwvd29y"
    "a3NoZWV0cy9zaGVldDEueG1sUEsBAhQDFAAAAAgAmXSZXXQDuEqUAwAAaA4AABgAAAAAAAAAAAAAAKSBwgoAAHhsL3"
    "dvcmtzaGVldHMvc2hlZXQyLnhtbFBLAQIUAxQAAAAIAJl0mV2s+yFROAMAAHEMAAAYAAAAAAAAAAAAAACkgYwOAAB4"
    "bC93b3Jrc2hlZXRzL3NoZWV0My54bWxQSwECFAMUAAAAAACZdJldIRbKUygBAAAoAQAACwAAAAAAAAAAAAAApIH6EQ"
    "AAX3JlbHMvLnJlbHNQSwECFAMUAAAACACZdJldPkXqKzEBAAAwBAAAGgAAAAAAAAAAAAAApIFLEwAAeGwvX3JlbHMv"
    "d29ya2Jvb2sueG1sLnJlbHNQSwECFAMUAAAACACZdJldfZsMiyABAABlBAAAEwAAAAAAAAAAAAAApIG0FAAAW0Nvbn"
    "RlbnRfVHlwZXNdLnhtbFBLBQYAAAAACgAKAI8CAAAFFgAAAAA="
)
NUMERIC_FIELDS={"Price","Original price","Discounted price","Min","Max","Products","With addons","Groups","Options"}


def excel_book(path, categories, products, addons):
    import base64
    import io
    import zipfile
    import xml.etree.ElementTree as ET
    rels="http://schemas.openxmlformats.org/package/2006/relationships"
    office="http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    ns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    ET.register_namespace("x",ns)
    ET.register_namespace("r",office)
    def tag(x):
        return "{"+ns+"}"+x
    def xml(x):
        return ET.tostring(x,encoding="UTF-8",xml_declaration=True)
    def text(x):
        return re.sub(r"[\000-\010\013\014\016-\037\ud800-\udfff\ufffe\uffff]","",clean(x))[:32767]
    with zipfile.ZipFile(io.BytesIO(base64.b64decode(TEMPLATE))) as template:
        parts={name:template.read(name) for name in template.namelist()}
    for i,records in enumerate((categories,products,addons),1):
        name="xl/worksheets/sheet%d.xml"%i
        sheet=ET.fromstring(parts[name])
        data=sheet.find(tag("sheetData"))
        columns=[a.findtext(tag("v")) for a in data[0]]
        widths=[float(w.get("width")) for w in sheet.find(tag("cols"))]
        styles=[[a.get("s","0") for a in r] for r in list(data)[1:]]
        del data[1:]
        links=ET.Element(tag("hyperlinks"))
        targets=ET.Element("Relationships",{"xmlns":rels})
        for num,record in enumerate(records[:1048575],2):
            cells=ET.SubElement(data,tag("row"),r=str(num),customHeight="1")
            lines=1
            for col,key in enumerate(columns):
                value=text(record.get(key,""))
                ref=chr(65+col)+str(num)
                cell=ET.SubElement(cells,tag("c"),r=ref,s=styles[num%2][col])
                if not value:
                    continue
                if key in NUMERIC_FIELDS and re.fullmatch(r"-?\d+(?:\.\d+)?",value):
                    cell.set("t","n")
                    ET.SubElement(cell,tag("v")).text=value
                else:
                    cell.set("t","inlineStr")
                    ET.SubElement(ET.SubElement(cell,tag("is")),tag("t")).text=value
                if key.endswith("URL"):
                    if len(value)<=2048 and safe_url("",value) and len(links)<65000:
                        rid="rId"+str(len(links)+1)
                        ET.SubElement(links,tag("hyperlink"),{"ref":ref,"{"+office+"}id":rid})
                        ET.SubElement(targets,"Relationship",Id=rid,Type=office+"/hyperlink",Target=value,TargetMode="External")
                elif key in ("Product","Group","Option","Description","Rule text","Detail status","Category","Subcategory","Status"):
                    lines=max(lines,1+int(len(value)/max(7,widths[col]*.91)))
            cells.set("ht",str(min(162,max(28,lines*14+6))))
        pos=list(sheet).index(data)+1
        sheet.insert(pos,ET.Element(tag("autoFilter"),ref="A1:"+chr(64+len(columns))+str(len(data))))
        if len(links):
            sheet.insert(pos+1,links)
            parts["xl/worksheets/_rels/sheet%d.xml.rels"%i]=xml(targets)
        parts[name]=xml(sheet)
    with zipfile.ZipFile(path,"w",compression=zipfile.ZIP_DEFLATED) as out:
        for name,content in parts.items():
            out.writestr(name,content)


def assign_keys(rows,opts):
    """Give each occurrence its own worksheet key, even for identical product names."""
    by_key=defaultdict(list)
    for i,row in enumerate(rows,1):
        row["Product key"]="P%05d"%i
        by_key[row_key(row)].append(row)
    pending={}
    for o in opts:
        p=o.get("_parent")
        if p and not p.get("Product key"):
            matches=by_key.get(row_key(p),[])
            p=matches[0] if len(matches)==1 else None
        o["Product key"]=p.get("Product key","") if p else ""
        o["Category"]=p.get("Category","") if p else ""
        o.setdefault("Source","Separate section" if not o["Product"] else "Listing")
        key=(o["Product key"],norm(o["Product"]),norm(o["Group"]),norm(o["Option"]))
        if not o["Product key"]:
            key+=(o["Product URL"],o["Source URL"])
        records=pending.setdefault(key,[])
        # Prefer richer evidence for the same option. Keep genuine conflicting prices.
        duplicate=None
        for prev in records:
            if any(o.get(k) and prev.get(k) and o[k]!=prev[k] for k in ("Min","Max","Required","Currency")):
                continue
            if prev["Price"] and o["Price"] and Decimal(prev["Price"])!=Decimal(o["Price"]):
                continue
            duplicate=prev
            break
        if duplicate is None:
            records.append(o)
        else:
            for k,v in o.items():
                if v and (not duplicate.get(k) or (k=="Price type" and v=="Extra")):
                    duplicate[k]=v
    grouped=defaultdict(list)
    for batch in pending.values():
        grouped[batch[0]["Product key"]].extend(batch)
    result=[]
    for row in rows:
        items=grouped[row["Product key"]]
        row["Options"]=len(items)
        row["Groups"]=len({norm(o["Group"]) for o in items})
        row.setdefault("Detail status","Listing only")
        if items and row["Detail status"] in ("View read, none detected","Page read, none detected"):
            row["Detail status"]="Options on listing"
        result.extend(items)
    result.extend(grouped[""])
    return result



def export(args,host,rows,opts,errors,summary):
    others=[]
    for r in rows:
        cat = r["Subcategory"].split(" > ")[-1] or r["Category"]
        if re.search(r"^(?:nos |les |your )?(?:extras?|suppl[eé]ments?|sauces?|add[- ]?ons?|toppings?|options?)(?:\b|$)|^(?:إضافات|صلصات)",norm(cat)):
            others.append(option({},cat,r["Product"],r["Price"],"Listed",r["Currency"],
                                 image=r["Image URL"],source=r["Source URL"],link=r["Product URL"]))
    # Keep direct option prices as listed. Never infer a surcharge from a size's full price.
    opts=assign_keys(rows,opts+others)
    if len(rows)>1048575 or len(opts)>1048575:
        errors.append("Excel row limit reached. Use the full CSV files.")
    missing=[r for r in rows if not r["Image URL"]]
    root=Path(args.out).expanduser()
    root.mkdir(parents=True,exist_ok=True)
    stem=re.sub(r"[^A-Za-z0-9.-]+","_",host)[:60]+"_"+datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    target=root/stem
    target.mkdir()
    product_headers=MENU+["Product key","Groups","Options","Detail status"]
    option_headers=OPTIONS+["Product key","Category","Rule text","Source"]
    write_csv(target/"menu.csv",product_headers,rows)
    write_csv(target/"addons.csv",option_headers,opts)
    if args.details:
        write_csv(target/"addon_checks.csv",["Product key","Detail status","Visible lines","Controls",
                  "Rule headers","Layout check","Groups","Options"],rows)
        if not any(o["Product key"] for o in opts):
            errors.append("No options were linked. Run with --learn and open a product with visible options for a live check.")
            print("No add-ons linked: verify a product with --learn. See addon_checks.csv for counts.")
        else:
            print("Products with linked add-ons: %d / %d"%(sum(bool(x["Options"]) for x in rows),len(rows)))
    write_csv(target/"missing_images.csv",product_headers,missing)
    counts=Counter(r["Category"] or "(uncategorized)" for r in rows)
    audit={norm(entry["Category"]):dict(entry) for entry in args.audit}
    for row in rows:
        name=row['Category'] or "(uncategorized)"
        audit.setdefault(norm(name),{"Category":name,"Category URL":row["Source URL"],"Image URL":"","Status":"Read"})
    for entry in audit.values():
        entry["Products"]=sum(n for k,n in counts.items() if norm(k)==norm(entry["Category"]))
        if entry["Products"] and entry.get("Status")=="Link found":
            entry["Status"]="Read"
        elif not entry["Products"] and entry.get("Status")=="Link found":
            entry["Status"]="No rows - check page limit or site"
        entry["With addons"]=sum(1 for p in rows if p["Options"] and norm(p["Category"] or "(uncategorized)")==norm(entry["Category"]))
    write_csv(target/"categories.csv",["Category","Products","Status","Image URL","Category URL","With addons"],list(audit.values()))
    excel_book(target/"menu.xlsx",list(audit.values()),rows,opts)
    report=["Menu export", "Pages read: "+str(len(summary)), "Menu rows: "+str(len(rows)),
            "Menu rows with no image: "+str(len(missing)),
            "Menu rows with no price: "+str(sum(not r["Price"] for r in rows)),
            "Linked options: "+str(sum(bool(o["Product key"]) for o in opts)),
            "Unassigned section items: "+str(sum(not o["Product"] for o in opts)),
            "", "Category counts:"]+["  "+k+": "+str(v) for k,v in counts.items()]
    report+=["","Detail status:"]+["  %s: %d"%(k,v) for k,v in Counter(r["Detail status"] for r in rows).items()]
    report+=["","Group limits are repeated per option. A blank value means unknown.",
             "Options with no Product key have no verified assignment.",
             "None detected does not prove that a product has no choices.",
             "The menu includes every detected section, including extras.",
             "A blank Product in addons.csv means the site lists the option separately.",
             "Listed = the price shown. Extra = explicit surcharge. Blank = unknown.",
             "Check the website for unexpanded choices, missing pages and lazy-loaded rows.",
             "", "Extraction by listing page:"]+summary+["","Warnings:"]+(errors or ["None"])
    (target/"report.txt").write_text("\n".join(report)+"\n",encoding="utf-8-sig")
    print("\n".join(report[:7]))
    if errors:
        print("Check report.txt for",len(errors),"warning(s). Some data may be missing.")
    print("Saved in:",target.resolve())
    print("Workbook:",(target/"menu.xlsx").resolve())
    print("Files: menu.csv, categories.csv, addons.csv, missing_images.csv, report.txt"+(", addon_checks.csv" if args.details else ""))
    return target


def menu_destinations(tree,url):
    """Only obvious menu/store links on this host. Do not click ordering controls."""
    if not tree:
        return []
    found=[]
    for n in tree.nodes:
        if n.tag!='a':
            continue
        u=safe_url(url,n.attr("href"))
        if not same_host(url,u) or page_key(url)==page_key(u):
            continue
        path=unquote(urlsplit(u).path).strip("/").lower()
        if re.search(r"\.(?:pdf|jpg|jpeg|png|webp|gif|zip)$",path):
            continue
        label=norm(n.attr("aria-label") or n.text)
        if (re.search(r"(?:^|/)(?:menus?|la-carte|notre-carte|carte|shop|boutique|nos-produits|our-menu|food-menu|notre-menu|carte-du-restaurant)(?:\.html?)?$",path)
            or label in ("view menu","food menu","our menu","menu","la carte","notre carte",
                         "nos produits","voir le menu","voir la carte","قائمة الطعام")):
            found.append(u)
    return list(dict.fromkeys(found))[:3]


def inspect_empty(tree,url,mode):
    """Count public structure signals. Avoid dumping HTML, query strings, or form data."""
    if tree is None:
        return [mode+": JSON returned without recognized product records."],False
    visible=tree.root.text
    tags=Counter(n.tag for n in tree.nodes)
    prices=len(MONEY.findall(visible))
    marked=sum(is_price(n) or bool(n.attr("data-price")) for n in tree.nodes)
    jsons=sum(n.tag=="script" and "json" in n.attr("type") for n in tree.nodes)
    pdfs=sum(bool(re.search(r"\.pdf(?:[?#]|$)",n.attr('href') or n.attr('src'),re.I)) for n in tree.nodes)
    js=bool(tags['script'])
    diag=[mode,
          "Visible characters: %d | prices with currency: %d | price markers: %d"%(len(visible),prices,marked),
          "Images: %d | scripts: %d | JSON blocks: %d | embedded frames: %d | PDF links: %d"%(
              tags["img"],tags["script"],jsons,tags["iframe"],pdfs)]
    challenge=bool(re.search(r"verify (?:you are|that you are) human|access denied|checking your browser|captcha|just a moment\.\.\.",visible[:1800],re.I))
    if challenge:
        diag.append("This looks like an access check. No menu was extracted.")
    elif prices or marked:
        diag.append("Possible prices were found, but the product layout was not recognized.")
    elif tags["iframe"]:
        diag.append("This page embeds another page. Try opening the restaurant menu itself.")
    elif js and len(visible)<200:
        diag.append("Little text was returned. A browser may need to render the menu.")
    elif pdfs:
        diag.append("PDF link detected. PDF and photo menus require separate extraction.")
    elif tags['img'] and len(visible)<700:
        diag.append("Very little readable menu text. Check whether the menu is a picture.")
    else:
        diag.append("No recognizable item prices. Check whether a store or location must be selected.")
    return diag, (js or bool(tags['iframe'])) and not challenge


def write_diagnostic(args,lines):
    folder=Path(args.out).expanduser()
    folder.mkdir(parents=True,exist_ok=True)
    filename=folder/("menu_debug_"+datetime.now().strftime("%Y%m%d_%H%M%S_%f")+".txt")
    msg=["Menu scraper v2 - no menu rows"]+lines
    filename.write_text("\n".join(msg)+"\n",encoding="utf-8-sig")
    print("Diagnostic report:",filename.resolve())
    if args.audit:
        for entry in args.audit:
            entry["Products"]=0
        cfile=folder/(filename.stem.replace("menu_debug_","categories_")+".csv")
        write_csv(cfile,["Category","Products","Status","Image URL","Category URL"],args.audit)
        print("Category links saved separately:",cfile.resolve())


def run(args):
    url=args.url.strip().strip('"') if args.url else input("Paste the menu URL here: ").strip().strip('"')
    if "://" not in url and url:
        url="https://"+url
    route=urlsplit(url).fragment
    url=safe_url("",url)
    if url and route.startswith(("/", "!/")) and not BAD_LINK.search(unquote(route)):
        url+="#"+route
    if not url:
        raise ValueError("Enter a valid public HTTP(S) menu link, without login details or cart actions.")
    reader=Reader(args)
    todo=[url]
    seen=set()
    rows=[]
    previous={}
    options=[]
    summary=[]
    warnings=[]
    base=url
    mode="offline mode" if args.file else ("browser mode" if args.browser or args.interactive else "HTTP mode")
    print("Reading public menu in",mode,flush=True)
    try:
        attempts=0
        category_by_url={}
        scanned_grid=False
        args.audit=[]
        args.visited=0
        diagnostics=[]
        fallback_tried=False
        while todo and attempts<args.max_pages:
            link=todo.pop(0)
            if page_key(link) in seen:
                continue
            seen.add(page_key(link))
            attempts+=1
            print("[Page %d] %s"%(attempts,link),flush=True)
            try:
                src,final=reader.get(link)
                if attempts==1:
                    base=final
                elif not same_host(base,final):
                    raise ValueError("Skipped a page redirected to a different site")
                seen.add(page_key(final))
                tree,page_rows,page_opts,signals=extract(src,final,args.currency)
            except Exception as exc:
                if attempts==1:
                    raise
                warnings.append("Page skipped: "+link+" - "+str(exc))
                print("  Skipped:",str(exc)[:160],flush=True)
                continue
            if not page_rows and not rows:
                info,renderable=inspect_empty(tree,final,mode)
                diagnostics.extend(info)
                print("  "+info[-1],flush=True)
                candidates=menu_destinations(tree,final)
                if not args.file and not args.no_auto and not reader.page and not candidates and not category_by_url:
                    for label,dest,img in static_grids(tree,final)[:args.max_categories]:
                        category_by_url[page_key(dest)]=label
                        args.audit.append({"Category":label,"Image URL":img,"Category URL":dest,"Status":"Link found"})
                        candidates.append(dest)
                    if candidates:
                        print("  Detected %d linked category cards."%len(candidates),flush=True)
                if not page_rows and not args.file and not args.no_auto and not (reader.page and discoverable_grid(reader)):
                    if not candidates and not todo and not args.categories:
                        candidates=page_links(tree,final,True)
                    for u in candidates:
                        if page_key(u) not in seen and u not in todo and same_host(base,u):
                            todo.append(u)
                    if todo and attempts<args.max_pages:
                        print("  Found a same-site menu or category link. Checking it next.",flush=True)
            if not page_rows and reader.page is not None:
                embedded=reader.frame_menu(base)
                if embedded:
                    final,(tree,page_rows,page_opts,signals)=embedded
                    print("  Detected a menu inside an embedded frame.",flush=True)
            grid_result=None
            if reader.page and not scanned_grid and not args.no_auto and (not page_rows or args.categories or args.pick) and page_key(link) not in category_by_url:
                grid_result=scan_grid(reader,base,page_rows,warnings)
                if grid_result is not None:
                    scanned_grid=True
                    if grid_result[0]:
                        page_rows,page_opts=grid_result
                        todo.clear()
                        signals=(len(page_rows),0)
            if page_key(link) in category_by_url:
                selected=category_by_url[page_key(link)]
                for entry in page_rows:
                    entry['Category']=selected
            if args.details and reader.page and page_rows and not (grid_result and grid_result[0]):
                frame=next((f for f in reader.page.frames if f.url==final),reader.page.main_frame)
                page_opts.extend(inspect_popups(reader,frame,page_rows,warnings))
            old_len=len(rows)
            current=defaultdict(list)
            for row in page_rows:
                key=row_key(row)
                # Preserve repeated listings on one page. Suppress overlapping pagination results.
                if key in previous and (row["Product URL"] or row["Product ID"] or row["SKU"]):
                    merge_rows(previous[key],row)
                else:
                    current[key].append(row)
                    rows.append(row)
            for key,items in current.items():
                previous[key]=items[0]
            options.extend(page_opts)
            note="HTML: %s, structured: %s, new rows: %s"%(signals[0],signals[1],len(rows)-old_len)
            print("  "+note,flush=True)
            summary.append(final+" | "+note)
            if not page_rows and not todo and not (attempts==1 and category_by_url):
                warnings.append("No menu rows detected at "+final)
            if args.file or (scanned_grid and grid_result and grid_result[0]):
                break
            if not args.categories and attempts==1 and page_links(tree,final,True)!=page_links(tree,final,False):
                warnings.append("Category links found. Add --categories if you want other store sections too.")
            links=page_links(tree,final,args.categories and not category_by_url)
            if page_key(link) in category_by_url:
                for u in links:
                    category_by_url[page_key(u)]=category_by_url[page_key(link)]
            for u in links:
                if same_host(base,u) and page_key(u) not in seen and u not in todo:
                    todo.append(u)
        if todo and any(page_key(u) not in seen for u in todo):
            warnings.append("Page limit reached. Use --max-pages with a higher number.")
        if not rows:
            print("No menu detected. No empty CSV was written.")
            if args.audit:
                print("Categories identified:",len(args.audit))
                diagnostics.extend(["Detected category count: "+str(len(args.audit))]+[f"{k}: {v}" for k,v in Counter(e["Status"] for e in args.audit).items()])
            write_diagnostic(args,diagnostics)
            print("Try the exact menu/category URL, --categories for a store, or --interactive for a JavaScript page.")
            print("PDFs, photos and some custom ordering apps are unsupported.")
            return 2
        if args.details:
            by_url=defaultdict(list)
            for r in rows:
                href=r["Product URL"]
                if same_host(base,href) and page_key(href) not in seen:
                    by_url[href].append(r)
            for i,(u,parents) in enumerate(by_url.items(),1):
                if not detail_budget(args):
                    for parent in parents:
                        parent["Detail status"]="Limit reached"
                    continue
                print("[Detail %s/%s] %s"%(i,len(by_url),parents[0]["Product"]),flush=True)
                try:
                    responses=[]
                    def finished(request):
                        if request.resource_type in ("xhr","fetch") and len(responses)<12 and same_host(u,request.url):
                            res=request.response()
                            if res and res.ok and "json" in res.headers.get("content-type","").lower():
                                responses.append(res)
                    if reader.page:
                        reader.page.on("requestfinished",finished)
                    try:
                        src,final=reader.get(u,True)
                    finally:
                        if reader.page and not reader.page.is_closed():
                            reader.page.remove_listener("requestfinished",finished)
                    if not same_host(base,final):
                        raise ValueError("Product page on a different site")
                    tree,more,extras,_=extract(src,final,args.currency)
                    for parent in parents:
                        found=detail(tree,parent,more)
                        for opt in extras:
                            if norm(opt["Product"])==norm(parent["Product"]):
                                found.append(dict(opt,_parent=parent))
                        if reader.page:
                            preview_or_options(reader.page.main_frame,args,parent,found,True)
                        enrich_choices(found,response_options(responses,parent))
                        for opt in found:
                            opt["Product URL"]=u
                            opt["Source URL"]=final
                            if opt.get("Source")=="Listing":
                                opt["Source"]="Product page"
                        options.extend(found)
                        parent["Detail status"]="Page read" if found else "Page read, none detected"
                except Exception as exc:
                    for parent in parents:
                        parent["Detail status"]="Could not inspect"
                    warnings.append("Product skipped: "+u+" - "+str(exc))
                    print("  Detail skipped:",str(exc)[:160])
            for r in rows:
                r.setdefault("Detail status","No accessible detail")
            missed=[r for r in rows if r["Detail status"] in ("Limit reached","Could not inspect",
                    "No accessible detail","Detail did not appear","No clear detail target")]
            if missed:
                warnings.append("%d product(s) need review. See Detail status in Products."%len(missed))
        export(args,urlsplit(base).hostname,rows,options,warnings,summary)
        return 0
    finally:
        reader.close()


