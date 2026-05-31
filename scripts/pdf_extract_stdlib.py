#!/usr/bin/env python3
"""
Pure-stdlib PDF text extractor for the FIFA jurisprudence book.

Handles PDF 1.6 with cross-reference streams (/XRef) and object streams
(/ObjStm), FlateDecode with PNG/TIFF predictors. Emits page-attributed text
so citations can carry an accurate page reference.

Output:
  full_text.txt        — all pages, each prefixed by a page marker
  pages.json           — list of {pdf_page, folio, text} for precise lookup
"""
import zlib, re, sys, json
from pathlib import Path

PDF = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("book/FIFA jurisdiction .pdf")
OUT = Path(sys.argv[2]) if len(sys.argv) > 2 else Path("/tmp/fifa_work")
OUT.mkdir(parents=True, exist_ok=True)
data = PDF.read_bytes()

# ---------- low level helpers ----------
def find_all(sub, s=data):
    i = 0
    while True:
        j = s.find(sub, i)
        if j == -1: return
        yield j
        i = j + 1

def apply_predictor(buf, predictor, colors, bpc, columns):
    if predictor < 2:
        return buf
    bpp = max(1, (colors * bpc + 7) // 8)
    rowlen = (colors * bpc * columns + 7) // 8
    if predictor == 2:  # TIFF
        out = bytearray(buf)
        for r in range(0, len(out), rowlen):
            row = out[r:r+rowlen]
            for i in range(bpp, len(row)):
                row[i] = (row[i] + row[i-bpp]) & 0xFF
            out[r:r+rowlen] = row
        return bytes(out)
    # PNG predictors: each row prefixed with a filter-type byte
    out = bytearray()
    prev = bytearray(rowlen)
    i = 0
    while i + 1 + rowlen <= len(buf) + 0:
        ft = buf[i]; i += 1
        row = bytearray(buf[i:i+rowlen]); i += rowlen
        if len(row) < rowlen: break
        if ft == 0:
            pass
        elif ft == 1:  # Sub
            for x in range(bpp, rowlen): row[x] = (row[x] + row[x-bpp]) & 0xFF
        elif ft == 2:  # Up
            for x in range(rowlen): row[x] = (row[x] + prev[x]) & 0xFF
        elif ft == 3:  # Average
            for x in range(rowlen):
                a = row[x-bpp] if x >= bpp else 0
                row[x] = (row[x] + ((a + prev[x]) >> 1)) & 0xFF
        elif ft == 4:  # Paeth
            for x in range(rowlen):
                a = row[x-bpp] if x >= bpp else 0
                b = prev[x]
                c = prev[x-bpp] if x >= bpp else 0
                p = a + b - c
                pa, pb, pc = abs(p-a), abs(p-b), abs(p-c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                row[x] = (row[x] + pr) & 0xFF
        out += row
        prev = row
    return bytes(out)

def flate(raw, parms=None):
    for cand in (raw, raw.rstrip(b"\r\n "), raw.lstrip(b"\r\n ")):
        try:
            d = zlib.decompress(cand); break
        except Exception:
            d = None
    if d is None:
        d = zlib.decompressobj().decompress(raw)
    if parms:
        pred = int(parms.get(b"Predictor", 1))
        if pred >= 2:
            cols = int(parms.get(b"Columns", 1))
            colors = int(parms.get(b"Colors", 1))
            bpc = int(parms.get(b"BitsPerComponent", 8))
            d = apply_predictor(d, pred, colors, bpc, cols)
    return d

def has_flate(d):
    f = d.get(b"Filter")
    if f == b"FlateDecode": return True
    if isinstance(f, list) and b"FlateDecode" in f: return True
    return False

def decode_stream(d, raw):
    """Filter-aware: inflate only when /Filter is FlateDecode, else raw."""
    parms = d.get(b"DecodeParms") or d.get(b"DP")
    parms = parms if isinstance(parms, dict) else None
    if has_flate(d):
        out = flate(raw, parms)
    else:
        out = raw
        if parms:  # rare: predictor on uncompressed
            pred = int(parms.get(b"Predictor", 1))
            if pred >= 2:
                out = apply_predictor(out, pred, int(parms.get(b"Colors",1)),
                                      int(parms.get(b"BitsPerComponent",8)),
                                      int(parms.get(b"Columns",1)))
    return out

# ---------- tiny object parser ----------
NUMRE = re.compile(rb"[+-]?\d*\.?\d+")
def parse_dict(b, i):
    """Parse a PDF dictionary starting at b[i]=='<' '<'. Return (dict,i_after)."""
    assert b[i:i+2] == b"<<"
    i += 2
    d = {}
    while True:
        i = skip_ws(b, i)
        if b[i:i+2] == b">>":
            return d, i+2
        assert b[i:i+1] == b"/", f"expected key at {i}: {b[i:i+20]!r}"
        key, i = parse_name(b, i)
        i = skip_ws(b, i)
        val, i = parse_value(b, i)
        d[key] = val

def skip_ws(b, i):
    while i < len(b):
        c = b[i:i+1]
        if c in b" \t\r\n\x00\f":
            i += 1
        elif c == b"%":
            j = b.find(b"\n", i); i = len(b) if j == -1 else j+1
        else:
            break
    return i

def parse_name(b, i):
    assert b[i:i+1] == b"/"
    i += 1; start = i
    while i < len(b) and b[i:i+1] not in b" \t\r\n\x00\f/<>[](){}%":
        i += 1
    return b[start:i], i

def parse_value(b, i):
    i = skip_ws(b, i)
    c = b[i:i+1]
    if b[i:i+2] == b"<<":
        return parse_dict(b, i)
    if c == b"/":
        return parse_name(b, i)
    if c == b"[":
        i += 1; arr = []
        while True:
            i = skip_ws(b, i)
            if b[i:i+1] == b"]":
                return arr, i+1
            v, i = parse_value(b, i); arr.append(v)
    if c == b"(":
        return parse_string(b, i)
    if c == b"<":
        j = b.find(b">", i); return ("hex", b[i+1:j]), j+1
    # number, ref, bool, null, keyword
    m = NUMRE.match(b, i)
    if m and c in b"+-.0123456789":
        # could be "num gen R" reference
        save = i
        n1 = m.group(); i2 = m.end()
        i3 = skip_ws(b, i2)
        m2 = NUMRE.match(b, i3)
        if m2:
            i4 = skip_ws(b, m2.end())
            if b[i4:i4+1] == b"R":
                return ("ref", int(n1), int(m2.group())), i4+1
        # plain number
        try: return (float(n1) if b"." in n1 else int(n1)), i2
        except: return 0, i2
    if b[i:i+4] == b"true": return True, i+4
    if b[i:i+5] == b"false": return False, i+5
    if b[i:i+4] == b"null": return None, i+4
    # unknown keyword
    j = i
    while j < len(b) and b[j:j+1] not in b" \t\r\n\x00\f/<>[](){}%": j += 1
    return ("kw", b[i:j]), j

def parse_string(b, i):
    assert b[i:i+1] == b"("
    i += 1; depth = 1; out = bytearray()
    while i < len(b) and depth:
        c = b[i]
        if c == 0x5C:  # backslash
            nxt = b[i+1:i+2]
            esc = {b"n":b"\n",b"r":b"\r",b"t":b"\t",b"b":b"\b",b"f":b"\f",
                   b"(":b"(",b")":b")",b"\\":b"\\"}.get(nxt)
            if esc is not None:
                out += esc; i += 2; continue
            if nxt.isdigit():
                oct_ = b[i+1:i+4]
                mo = re.match(rb"[0-7]{1,3}", oct_)
                val = int(mo.group(),8); out.append(val & 0xFF); i += 1+len(mo.group()); continue
            i += 1; continue
        if c == 0x28: depth += 1
        elif c == 0x29:
            depth -= 1
            if depth == 0: i += 1; break
        out.append(c); i += 1
    return ("str", bytes(out)), i

# ---------- cross reference parsing ----------
xref = {}   # objnum -> ('n', offset) | ('c', objstm_num, index)
trailer = {}

def parse_xref_stream_at(off):
    m = re.compile(rb"\d+\s+\d+\s+obj").match(data, off) or re.search(rb"\d+\s+\d+\s+obj", data[off:off+40])
    p = data.find(b"obj", off) + 3
    d, p = parse_dict(data, skip_ws(data, p))
    p = skip_ws(data, p)
    assert data[p:p+6] == b"stream", data[p:p+10]
    p += 6
    if data[p:p+2] == b"\r\n": p += 2
    elif data[p:p+1] in (b"\n", b"\r"): p += 1
    end = data.find(b"endstream", p)
    raw = data[p:end]
    if isinstance(d.get(b"Length"), int) and d[b"Length"] <= len(raw):
        raw = raw[:d[b"Length"]]
    stream = decode_stream(d, raw)
    W = d[b"W"]; w0,w1,w2 = [int(x) for x in W]
    size = int(d.get(b"Size", 0))
    index = d.get(b"Index", [0, size])
    index = [int(x) for x in index]
    entw = w0+w1+w2
    pos = 0
    pairs = list(zip(index[0::2], index[1::2]))
    for (start, count) in pairs:
        for k in range(count):
            objn = start + k
            chunk = stream[pos:pos+entw]; pos += entw
            if len(chunk) < entw: break
            f0 = int.from_bytes(chunk[:w0], "big") if w0 else 1
            f1 = int.from_bytes(chunk[w0:w0+w1], "big")
            f2 = int.from_bytes(chunk[w0+w1:], "big")
            if objn in xref:  # earlier (newer) wins
                continue
            if f0 == 1:
                xref[objn] = ('n', f1)
            elif f0 == 2:
                xref[objn] = ('c', f1, f2)
    for k in (b"Root", b"Size", b"Prev", b"Info"):
        if k in d and k not in trailer:
            trailer[k] = d[k]
    return int(d[b"Prev"]) if b"Prev" in d else None

# locate startxref
last = data.rfind(b"startxref")
sx = int(re.search(rb"\d+", data[last+9:last+40]).group())
seen = set()
while sx is not None and sx not in seen:
    seen.add(sx)
    # could be xref stream or classic table
    if re.match(rb"\s*\d+\s+\d+\s+obj", data[sx:sx+40]):
        sx = parse_xref_stream_at(sx)
    elif data[sx:sx+4] == b"xref":
        # classic table (rare here) — parse offsets, find trailer/XRefStm
        p = sx+4
        while True:
            p = skip_ws(data, p)
            mm = re.match(rb"(\d+)\s+(\d+)", data[p:p+40])
            if not mm: break
            start, count = int(mm.group(1)), int(mm.group(2))
            p += mm.end()
            p = skip_ws(data, p)
            for k in range(count):
                ent = data[p:p+20]; p += 20
                off = int(ent[0:10]); typ = ent[17:18]
                if typ == b"n" and (start+k) not in xref:
                    xref[start+k] = ('n', off)
            if data[skip_ws(data,p):skip_ws(data,p)+7] == b"trailer":
                break
        tp = data.find(b"trailer", sx)
        td, _ = parse_dict(data, skip_ws(data, data.find(b"<<", tp)))
        nxt = int(td[b"Prev"]) if b"Prev" in td else None
        if b"XRefStm" in td:
            parse_xref_stream_at(int(td[b"XRefStm"]))
        for k in (b"Root", b"Size", b"Info"):
            if k in td and k not in trailer: trailer[k] = td[k]
        sx = nxt
    else:
        break

print(f"xref entries: {len(xref)}", file=sys.stderr)

# ---------- object loader ----------
_cache = {}
_objstm_cache = {}

def get_obj(num):
    if num in _cache: return _cache[num]
    loc = xref.get(num)
    if not loc: return None
    if loc[0] == 'n':
        off = loc[1]
        p = data.find(b"obj", off)
        if p == -1: return None
        val, _ = load_indirect(off)
        _cache[num] = val
        return val
    else:  # compressed
        _, stmnum, idx = loc
        objs = load_objstm(stmnum)
        v = objs.get(num)
        _cache[num] = v
        return v

def load_indirect(off):
    p = data.find(b"obj", off) + 3
    p = skip_ws(data, p)
    val, p2 = parse_value(data, p)
    p2 = skip_ws(data, p2)
    if data[p2:p2+6] == b"stream" and isinstance(val, dict):
        p2 += 6
        if data[p2:p2+2] == b"\r\n": p2 += 2
        elif data[p2:p2+1] in (b"\n", b"\r"): p2 += 1
        length = val.get(b"Length")
        if isinstance(length, tuple) and length[0] == "ref":
            length = get_obj(length[1])
        end = -1
        if isinstance(length, int):
            end = p2 + length
            if data[end:end+9].lstrip() [:9] != b"endstream" and data.find(b"endstream", p2) != -1:
                # length unreliable; fall back to search
                if not (0 <= end <= len(data)) or data[skip_ws(data,end):skip_ws(data,end)+9] != b"endstream":
                    end = data.find(b"endstream", p2)
        else:
            end = data.find(b"endstream", p2)
        raw = data[p2:end]
        return ("stream", val, raw), p2
    return val, p2

def load_objstm(stmnum):
    if stmnum in _objstm_cache: return _objstm_cache[stmnum]
    obj = get_obj_raw_stream(stmnum)
    if obj is None:
        _objstm_cache[stmnum] = {}; return {}
    sval, raw = obj
    if isinstance(sval.get(b"Length"), int) and sval[b"Length"] <= len(raw):
        raw = raw[:sval[b"Length"]]
    dec = decode_stream(sval, raw)
    N = int(sval[b"N"]); first = int(sval[b"First"])
    header = dec[:first]
    nums = [int(x) for x in re.findall(rb"\d+", header)]
    table = list(zip(nums[0::2], nums[1::2]))[:N]
    result = {}
    for i, (onum, ooff) in enumerate(table):
        start = first + ooff
        end = first + (table[i+1][1] if i+1 < len(table) else len(dec)-first)
        v, _ = parse_value(dec, skip_ws(dec, start))
        result[onum] = v
    _objstm_cache[stmnum] = result
    return result

def get_obj_raw_stream(num):
    loc = xref.get(num)
    if not loc or loc[0] != 'n': return None
    res, _ = load_indirect(loc[1])
    if isinstance(res, tuple) and res[0] == "stream":
        return res[1], res[2]
    return None

def deref(v):
    if isinstance(v, tuple) and v and v[0] == "ref":
        return get_obj(v[1])
    return v

# ---------- walk page tree ----------
root = deref(trailer[b"Root"])
pages_root = deref(root[b"Pages"])

page_objs = []
def walk(node, inh=None):
    node = deref(node)
    if not isinstance(node, dict): return
    inh = dict(inh or {})
    for k in (b"Resources", b"MediaBox", b"CropBox"):
        if k in node: inh[k] = node[k]
    typ = node.get(b"Type")
    if typ == b"Pages" or b"Kids" in node:
        for kid in node.get(b"Kids", []):
            walk(kid, inh)
    else:  # Page
        page_objs.append((node, inh))

walk(pages_root)
print(f"pages found: {len(page_objs)}", file=sys.stderr)

# ---------- WinAnsi decode + text extraction ----------
WIN = {0x80:"€",0x82:"‚",0x83:"ƒ",0x84:"„",0x85:"…",
0x86:"†",0x87:"‡",0x88:"ˆ",0x89:"‰",0x8a:"Š",
0x8b:"‹",0x8c:"Œ",0x8e:"Ž",0x91:"‘",0x92:"’",
0x93:"“",0x94:"”",0x95:"•",0x96:"–",0x97:"—",
0x98:"˜",0x99:"™",0x9a:"š",0x9b:"›",0x9c:"œ",
0x9e:"ž",0x9f:"Ÿ",
0x1f:"fi",0x1e:"ff",0x1d:"fl",0x1c:"ffi",0x0c:""}

def dec_bytes(bs):
    out=[]
    for ch in bs:
        if ch in WIN: out.append(WIN[ch])
        elif 0x20 <= ch <= 0xff: out.append(bytes([ch]).decode("latin-1"))
        elif ch in (0x09,0x0a,0x0d): out.append(" ")
        else: out.append("")
    return "".join(out)

# content stream text: handle Tj, ', ", TJ arrays, Td/TD/T* newlines, BT/ET
showtok = re.compile(rb"""
    \((?:[^()\\]|\\.|\\\n)*\) |   # literal string (simplified, depth handled below)
    <[0-9A-Fa-f\s]*> |           # hex string
    \[ (?:[^\[\]]|\\.)* \] |     # TJ array
    BT|ET|T\*|Tj|TJ|'|"|Td|TD|Tm |
    [-\d.]+ |
    /[^\s/<>\[\]()]+
""", re.VERBOSE)

def extract_text(content):
    # We do a light tokenizer over the byte content.
    res = []
    i = 0; n = len(content)
    last_was_text = False
    def read_lit(i):
        # i at '('
        depth=1; i+=1; buf=bytearray()
        while i < n and depth:
            c=content[i]
            if c==0x5C:
                nxt=content[i+1:i+2]
                m={b"n":10,b"r":13,b"t":9,b"b":8,b"f":12,b"(":40,b")":41,b"\\":92}.get(nxt)
                if m is not None: buf.append(m); i+=2; continue
                if 0x30<=content[i+1]<=0x37:
                    mo=re.match(rb"[0-7]{1,3}",content[i+1:i+4]); buf.append(int(mo.group(),8)&0xFF); i+=1+len(mo.group()); continue
                i+=1; continue
            if c==40: depth+=1
            elif c==41:
                depth-=1
                if depth==0: i+=1; break
            buf.append(c); i+=1
        return bytes(buf), i
    while i < n:
        c = content[i:i+1]
        if c == b"(":
            s,i = read_lit(i)
            res.append(dec_bytes(s)); continue
        if c == b"[":
            # TJ array: read strings until ']'
            j=i+1; parts=[]
            while j<n and content[j:j+1]!=b"]":
                if content[j:j+1]==b"(":
                    s,j=read_lit(j); parts.append(dec_bytes(s))
                elif content[j:j+1]==b"<":
                    k=content.find(b">",j); parts.append(""); j=k+1
                else:
                    # number => kerning; large negative implies space
                    mm=re.match(rb"\s*(-?\d+\.?\d*)",content[j:j+20])
                    if mm:
                        try:
                            if float(mm.group(1))<=-100: parts.append(" ")
                        except: pass
                        j+=mm.end()
                    else: j+=1
            res.append("".join(parts)); i=j+1; continue
        if c == b"<" and content[i:i+2]!=b"<<":
            k=content.find(b">",i); i=k+1; continue
        # operators that imply line breaks
        if content[i:i+2] in (b"Td",b"TD",b"Tm") :
            res.append(" "); i+=2; continue
        if content[i:i+2]==b"T*":
            res.append("\n"); i+=2; continue
        i+=1
    return "".join(res)

def stream_text_from_contents(node):
    contents = node.get(b"Contents")
    parts=[]
    refs=[]
    if isinstance(contents, tuple) and contents[0]=="ref":
        refs=[contents]
    elif isinstance(contents, list):
        refs=[x for x in contents if isinstance(x,tuple) and x[0]=="ref"]
    for r in refs:
        obj = get_obj(r[1])
        if isinstance(obj, tuple) and obj[0]=="stream":
            sval, raw = obj[1], obj[2]
            if isinstance(sval.get(b"Length"), int) and sval[b"Length"] <= len(raw):
                raw = raw[:sval[b"Length"]]
            try:
                dec = decode_stream(sval, raw)
            except Exception:
                continue
            parts.append(extract_text(dec))
    return "\n".join(parts)

# normalize spacing
def clean(t):
    t = t.replace("\x00"," ")
    t = re.sub(r"[ \t]+"," ", t)
    t = re.sub(r" *\n *","\n", t)
    t = re.sub(r"\n{3,}","\n\n", t)
    return t.strip()

def detect_folio(text):
    # look at first 3 and last 3 non-empty lines for a standalone number
    lines=[l.strip() for l in text.splitlines() if l.strip()]
    cands=lines[:3]+lines[-3:]
    for l in cands:
        m=re.fullmatch(r"(\d{1,4})", l)
        if m: return int(m.group(1))
    # number with running header e.g. "332  Chapter ..." or "... 332"
    for l in cands:
        m=re.match(r"^(\d{1,4})\b", l) or re.search(r"\b(\d{1,4})$", l)
        if m:
            v=int(m.group(1))
            if v<2000: return v
    return None

pages_out=[]
allparts=[]
for idx,(node,inh) in enumerate(page_objs, start=1):
    n2=dict(inh); n2.update(node)
    raw_text = stream_text_from_contents(n2)
    txt = clean(raw_text)
    folio = detect_folio(txt)
    pages_out.append({"pdf_page": idx, "folio": folio, "text": txt})
    allparts.append(f"\n===== PDF_PAGE {idx} | FOLIO {folio} =====\n{txt}")

(OUT/"pages.json").write_text(json.dumps(pages_out, ensure_ascii=False), encoding="utf-8")
(OUT/"full_text.txt").write_text("".join(allparts), encoding="utf-8")
tot=sum(len(p["text"].split()) for p in pages_out)
print(f"wrote {len(pages_out)} pages, ~{tot} words, ~{tot//750}K tokens", file=sys.stderr)
print(f"folios detected: {sum(1 for p in pages_out if p['folio'] is not None)}/{len(pages_out)}", file=sys.stderr)
