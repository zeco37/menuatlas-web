"""MenuAtlas public web reader. One pinned public destination per request.
Each browser scan runs in a new process without a persistent profile.
"""
import http.client
import ipaddress
import re
import socket
import ssl
import time
from urllib.parse import urlsplit, urljoin, quote, unquote

TLS = ssl.create_default_context()
BLOCK = re.compile(r"(?:add[_-]?to[_-]?cart|remove[_-]?item|checkout|(?:^|/)(?:logout|cart|panier|buy-now|delete|pay|login)(?:[/?#]|$)|[?&](?:action|nonce|token|access_token|password|_wpnonce)=)",re.I)

def endpoint(url):
    if len(url)>3000 or "\\" in url or any(ord(c)<32 for c in url):
        raise ValueError("Invalid URL")
    p=urlsplit(url)
    if p.scheme not in ("https","http") or not p.hostname or p.username is not None:
        raise ValueError("Use a public HTTP or HTTPS menu link.")
    port=443 if p.scheme=="https" else 80
    if p.port is not None and p.port!=port:
        raise ValueError("Only standard web ports are supported.")
    host=p.hostname.rstrip(".").encode("idna").decode("ascii")
    if not re.fullmatch(r"[\w.-]+",host,re.ASCII) or "." not in host or BLOCK.search(unquote(url)):
        raise ValueError("Use a public menu without account or cart actions.")
    endpoints=socket.getaddrinfo(host,port,0,socket.SOCK_STREAM)
    chosen=[]
    for family,kind,proto,_,addr in endpoints:
        ip=ipaddress.ip_address(addr[0])
        if not ip.is_global or ip.is_multicast or ip.is_reserved or getattr(ip,"ipv4_mapped",None) or (
            ip.version==6 and (ip.sixtofour or ip.teredo or ip in ipaddress.ip_network("64:ff9b::/96"))):
            raise ValueError("The destination must be publicly routable.")
        if family==socket.AF_INET:
            chosen.insert(0,(family,addr))
        else:
            chosen.append((family,addr))
    if not chosen:
        raise ValueError("No public address found")
    return host,port,chosen[0],quote((p.path or "/")+("?" + p.query if p.query else ""),safe="/%?=&;!$'()*+,:@-._~[]")

def request(url,timeout=10,method="GET",origin=""):
    host,port,(family,address),path=endpoint(url)
    if method not in ("GET","HEAD"):
        raise ValueError("Read-only access")
    sock=socket.socket(family,socket.SOCK_STREAM)
    sock.settimeout(timeout)
    con=http.client.HTTPConnection(host,port,timeout=timeout)
    try:
        sock.connect(address)
        if port==443:
            sock=TLS.wrap_socket(sock,server_hostname=host)
        con.sock=sock
        headers={"User-Agent":"Mozilla/5.0 (compatible; MenuAtlas/1.0; menu reader)",
                 "Accept":"*/*","Accept-Encoding":"identity","Connection":"close"}
        if origin and re.fullmatch(r"https?://[a-zA-Z0-9.-]+",origin):
            headers["Origin"]=origin
        con.request(method,path,headers=headers)
        reply=con.getresponse()
        head={k.lower():v for k,v in reply.getheaders() if k.lower() in {
             "content-type","location","access-control-allow-origin","content-language",
             "access-control-allow-credentials","content-encoding"}}
        data=reply.read(5500001)
        if len(data)>5500000:
            raise ValueError("Response above the read limit")
        return reply.status,head,data
    finally:
        con.close()
        sock.close()

def read(url,timeout):
    for _ in range(6):
        status,h,body=request(url,min(10,timeout))
        if status in (301,302,303,307,308) and h.get("location"):
            url=urljoin(url,h["location"])
            continue
        if status>=400:
            raise ValueError("Menu returned HTTP %d"%status)
        mime=h.get("content-type","").lower()
        if mime and not any(x in mime for x in ("html","json","text/plain","xml")):
            raise ValueError("This is not a web menu.")
        return body.decode("utf-8-sig",errors="replace"),url
    raise ValueError("Too many redirects")

def install(page):
    tally=[0,0]
    def intercept(route):
        req=route.request
        try:
            if req.method not in ("GET","HEAD") or req.resource_type in ("font","media","websocket","eventsource","ping","image"):
                return route.abort()
            tally[0]+=1
            if tally[0]>700 or tally[1]>90_000_000:
                return route.abort()
            status,h,data=request(req.url,7,req.method,req.headers.get("origin",""))
            tally[1]+=len(data)
            return route.fulfill(status=status,headers=h,body=data)
        except Exception:
            try: route.abort()
            except Exception: pass
    page.context.route("**/*",intercept)
    page.context.route_web_socket("**/*",lambda ws:ws.close())

