#!/usr/bin/env python3
"""PUQU 标签工作台 v2 — 本地网页版标签编辑 App (App 层)

运行: python3 app.py [--port 8790]
设计要点:
  * 纸型档案(编辑层): 模切标签(锁长度+尾签)/连续纸(自由长度)/自定义
    —— 机器级纸型(连续/间隙/黑标)只能通过蓝牙设置, USB 不可用, 故本地管理
  * 安全边: 打印头可用宽度 24mm < 纸宽, 左右各留 safe_mm
  * 超长警告: 内容超过标签长度 → 预览红框
  * 批量打印: 每行一个值, 文本内 {V} 当前值 {I} 序号
  * 元素拖动排序 + 文字/二维码/条形码
"""
import glob
import io
import json
import os
import re
import sys
import time
from http.server import HTTPServer, BaseHTTPRequestHandler
from urllib.parse import parse_qs

# 优先用同项目内的驱动库, 回落到系统安装路径
_here = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(_here, "..", "..", "puqu-driver", "lib"),
           os.path.join(_here, "..", "lib"),
           "/usr/local/lib/puqu"):
    if os.path.isfile(os.path.join(_p, "puqu.py")):
        sys.path.insert(0, _p)
        break

from puqu import PuquPrinter, PuquClient, discover, describe_state, is_ready  # noqa: E402

DPI = 203
PPM = 8                 # 200dpi: 8 px = 1 mm
HEAD_MM = 24            # 打印头可用宽度(实测)
DEFAULT_SAFE_MM = 0.5   # 左右安全边

INDEX = os.path.join(_here, "..", "web", "index.html")
if not os.path.exists(INDEX):
    INDEX = os.path.join(_here, "index.html")

# ── 纸型档案 ──────────────────────────────────────────────
PAPERS = [
    {"id": "tail-25x38-40", "name": "刀型尾签 25×38 + 40尾巴", "kind": "diecut",
     "width_mm": 25, "length_mm": 38, "tail_mm": 40, "tail_w_mm": 6.3,
     "tail_offset_mm": 0, "shoulder_mm": 2, "safe_mm": 0.5},
    {"id": "tail-25x38-30", "name": "刀型尾签 25×38 + 30尾巴", "kind": "diecut",
     "width_mm": 25, "length_mm": 38, "tail_mm": 30, "tail_w_mm": 6.3,
     "tail_offset_mm": 0, "shoulder_mm": 2, "safe_mm": 0.5},
    {"id": "mod-24x12", "name": "模切标签 24×12", "kind": "diecut",
     "width_mm": 24, "length_mm": 12, "tail_mm": 0, "safe_mm": 0.5},
    {"id": "mod-24x18", "name": "模切标签 24×18", "kind": "diecut",
     "width_mm": 24, "length_mm": 18, "tail_mm": 0, "safe_mm": 0.5},
    {"id": "mod-24x30", "name": "模切标签 24×30", "kind": "diecut",
     "width_mm": 24, "length_mm": 30, "tail_mm": 0, "safe_mm": 0.5},
    {"id": "mod-24x38", "name": "模切标签 24×38", "kind": "diecut",
     "width_mm": 24, "length_mm": 38, "tail_mm": 0, "safe_mm": 0.5},
    {"id": "mod-24x40", "name": "模切标签 24×40", "kind": "diecut",
     "width_mm": 24, "length_mm": 40, "tail_mm": 0, "safe_mm": 0.5},
    {"id": "cont-24", "name": "连续纸 24mm (长度自由)", "kind": "continuous",
     "width_mm": 24, "length_mm": 0, "tail_mm": 0, "safe_mm": 0.5},
    {"id": "sym-2x10", "name": "对称双带 2×10mm (间隙2mm) + 尾签", "kind": "sym",
     "width_mm": 22, "length_mm": 38, "tail_mm": 40, "tail_w_mm": 6.3,
     "shoulder_mm": 2, "safe_mm": 0.5,
     "band_width_mm": 10, "band_gap_mm": 2, "band_count": 2, "mirror_band2": False},
    {"id": "sym-2x11", "name": "对称双带 2×11mm (间隙2mm)", "kind": "sym",
     "width_mm": 24, "length_mm": 38, "tail_mm": 0, "tail_w_mm": 0,
     "shoulder_mm": 0, "safe_mm": 0.5,
     "band_width_mm": 11, "band_gap_mm": 2, "band_count": 2, "mirror_band2": False},
    {"id": "custom", "name": "自定义", "kind": "custom",
     "width_mm": 24, "length_mm": 20, "tail_mm": 0, "safe_mm": 0.5},
]


def find_font(px, bold=False):
    from PIL import ImageFont
    cands = []
    if bold:
        cands += glob.glob("/usr/share/fonts/**/NotoSansCJK-Bold.ttc", recursive=True)
        cands += glob.glob("/usr/share/fonts/**/DejaVuSans-Bold.ttf", recursive=True)
    cands += glob.glob("/usr/share/fonts/**/NotoSansCJK-Regular.ttc", recursive=True)
    cands += glob.glob("/usr/share/fonts/**/NotoSansCJK-Medium.ttc", recursive=True)
    cands += glob.glob("/usr/share/fonts/**/DejaVuSans.ttf", recursive=True)
    cands += glob.glob("/usr/share/fonts/**/*.ttf", recursive=True)
    for c in cands:
        if os.path.exists(c):
            try:
                return ImageFont.truetype(c, px)
            except Exception:
                continue
    raise RuntimeError("无可用字体")


def barcode_img(data, height_px):
    """Code128 编码 → PIL 图 (1=黑)。返回 (L图, 宽px)"""
    from PIL import Image
    patterns = {
        "0": "212222", "1": "222122", "2": "222221", "3": "121223", "4": "121322",
        "5": "131222", "6": "122213", "7": "122312", "8": "132212", "9": "221213",
        "10": "221312", "11": "222213", "12": "222312", "13": "321122", "14": "321221",
        "15": "312212", "16": "322112", "17": "322211", "18": "212123", "19": "212321",
        "20": "232121", "21": "111323", "22": "131123", "23": "131321", "24": "112313",
        "25": "132113", "26": "132311", "27": "211313", "28": "231113", "29": "231311",
        "30": "112133", "31": "112331", "32": "132131", "33": "113123", "34": "113321",
        "35": "133121", "36": "313121", "37": "211331", "38": "231131", "39": "213113",
        "40": "213311", "41": "213131", "42": "311123", "43": "311321", "44": "331121",
        "45": "312113", "46": "312311", "47": "332111", "48": "314111", "49": "221411",
        "50": "431111", "51": "111224", "52": "111422", "53": "121124", "54": "121421",
        "55": "141122", "56": "141221", "57": "112214", "58": "112412", "59": "122114",
        "60": "122411", "61": "142112", "62": "142211", "63": "241211", "64": "221114",
        "65": "413111", "66": "241112", "67": "134111", "68": "111242", "69": "121142",
        "70": "121241", "71": "114212", "72": "124112", "73": "124211", "74": "411212",
        "75": "421112", "76": "421211", "77": "212141", "78": "214121", "79": "412121",
        "80": "111143", "81": "111341", "82": "131141", "83": "114113", "84": "114311",
        "85": "411113", "86": "411311", "87": "113141", "88": "114131", "89": "311141",
        "90": "411131", "91": "211412", "92": "211214", "93": "211232", "94": "2331112",
    }
    s = str(data)
    codes = [104]                                    # Start B
    for ch in s:
        c = ord(ch) - 32
        if 0 <= c <= 94:
            codes.append(c)
    codes.append(106)                                # Stop
    bits = "211412"                                   # Start B pattern
    for c in codes[1:-1]:
        bits += patterns[str(c)]
    bits += "2331112"
    # 条宽 = 2px/模块
    W = len(bits) * 2
    img = Image.new("L", (max(W, 1), max(height_px, 8)), 255)
    px = img.load()
    for i, b in enumerate(bits):
        if b == "1":
            for x in range(i * 2, min(i * 2 + 2, W)):
                for y in range(height_px):
                    px[x, y] = 0
    return img


def substitute(text, value, index):
    t = str(text)
    t = t.replace("{V}", str(value)).replace("{I}", str(index))
    t = t.replace("{DATE}", time.strftime("%Y-%m-%d"))
    t = t.replace("{TIME}", time.strftime("%H:%M"))
    t = t.replace("{DATETIME}", time.strftime("%Y-%m-%d %H:%M"))
    return t


def render_content(width_px, margin, els, value, index):
    """在给定宽度内渲染元素, 返回 (img, content_h)"""
    from PIL import Image, ImageDraw
    meas = ImageDraw.Draw(Image.new("L", (width_px, 10)))
    blocks = []
    total = margin * 2
    for el in els:
        t = el.get("type")
        if t == "text":
            px = max(8, round(float(el.get("pt") or 16) * DPI / 72))
            font = find_font(px, bool(el.get("bold")))
            txt = substitute(el.get("text", ""), value, index)
            lines, cur = [], ""
            for ch in txt:
                if meas.textlength(cur + ch, font=font) > width_px - margin * 2:
                    lines.append(cur); cur = ch
                else:
                    cur += ch
            lines.append(cur)
            lh = int(px * 1.25)
            blocks.append(("text", el, lines, font, lh * len(lines)))
            total += lh * len(lines) + 4
        elif t == "qr":
            mm = min(float(el.get("size_mm") or 16), width_px / PPM)
            blocks.append(("qr", el, None, None, int(mm * PPM)))
            total += int(mm * PPM) + 4
        elif t == "barcode":
            mm = min(float(el.get("size_mm") or 12), width_px / PPM)
            bh = int(mm * PPM * 0.62)
            blocks.append(("barcode", el, None, None, bh))
            total += bh + 4
    H = max(total, 24)
    img = Image.new("L", (width_px, H), 255)
    d = ImageDraw.Draw(img)
    y = margin
    for kindt, el, lines, font, h in blocks:
        if kindt == "text":
            align = el.get("align") or "left"
            lh = int(font.size * 1.25)
            for ln in lines:
                lw = d.textlength(ln, font=font)
                x = margin
                if align == "center":
                    x = max(margin, (width_px - int(lw)) // 2)
                elif align == "right":
                    x = max(margin, width_px - margin - int(lw))
                d.text((x, y), ln, font=font, fill=0)
                y += lh
            y += 4
        elif kindt == "qr":
            import qrcode
            mm = h / PPM
            qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M,
                               box_size=1, border=1)
            qr.add_data(substitute(el.get("data", ""), value, index)); qr.make(fit=True)
            qi = qr.make_image(fill_color="black", back_color="white").convert("L")
            m = qi.size[0]
            scale = max(1, h // m)
            qi = qi.resize((m * scale, m * scale), Image.NEAREST)
            qx = max(margin, (width_px - qi.size[0]) // 2)
            if el.get("align") == "left":
                qx = margin
            img.paste(qi, (qx, y))
            y += h + 4
        elif kindt == "barcode":
            bi = barcode_img(substitute(el.get("data", ""), value, index), h)
            bx = max(margin, (width_px - bi.size[0]) // 2)
            if el.get("align") == "left":
                bx = margin
            img.paste(bi, (bx, y))
            y += h + 4
    return img, total


def compose(spec, value="", index=1):
    """返回 (img, overflow_bool, printable_w_px, content_h_px)"""
    from PIL import Image, ImageDraw
    paper = spec.get("paper") or {}
    kind = paper.get("kind", "continuous")
    width_mm = float(paper.get("width_mm") or HEAD_MM)
    length_mm = float(paper.get("length_mm") or 0)
    safe_mm = float(paper.get("safe_mm") if paper.get("safe_mm") is not None else DEFAULT_SAFE_MM)

    # 可打印宽度 = 纸宽 - 2*安全边, 且不超过打印头 24mm
    usable_mm = min(width_mm - 2 * safe_mm, HEAD_MM)
    W = int(usable_mm * PPM)
    margin = int(safe_mm * PPM)

    els = [e for e in (spec.get("elements") or [])
           if (e.get("type") == "text" and str(e.get("text", "")).strip()) or
              (e.get("type") == "qr" and str(e.get("data", "")).strip()) or
              (e.get("type") == "barcode" and str(e.get("data", "")).strip())]

    # ── 对称双带: 一条料带 n 条并排窄带, 第2条起镜像(左右对称, 粘合后两面同读) ──
    if kind == "sym":
        n_bands = max(1, int(paper.get("band_count") or 2))
        band_w = int(float(paper.get("band_width_mm") or 10) * PPM)
        gap = int(float(paper.get("band_gap_mm") or 2) * PPM)
        band_content_w = max(8, band_w - margin * 2)
        band_img, content_h = render_content(band_content_w, margin, els, value, index)
        total_w = band_w * n_bands + gap * (n_bands - 1)
        H = int(length_mm * PPM) if length_mm else max(content_h, 24)
        out = Image.new("L", (total_w, H), 255)
        for i in range(n_bands):
            b = band_img
            if i > 0 and paper.get("mirror_band2", True):
                b = b.transpose(Image.FLIP_LEFT_RIGHT)
            out.paste(b, (i * (band_w + gap) + margin, 0))
        overflow = content_h > H
        return out, overflow, total_w, content_h

    # 先量高
    meas = ImageDraw.Draw(Image.new("L", (W, 10)))
    blocks = []
    total = margin * 2
    for el in els:
        t = el.get("type")
        if t == "text":
            px = max(8, round(float(el.get("pt") or 16) * DPI / 72))
            font = find_font(px, bool(el.get("bold")))
            txt = substitute(el.get("text", ""), value, index)
            lines, cur = [], ""
            for ch in txt:
                if meas.textlength(cur + ch, font=font) > W - margin * 2:
                    lines.append(cur); cur = ch
                else:
                    cur += ch
            lines.append(cur)
            lh = int(px * 1.25)
            blocks.append(("text", el, lines, font, lh * len(lines)))
            total += lh * len(lines) + 4
        elif t == "qr":
            mm = min(float(el.get("size_mm") or 16), usable_mm)
            blocks.append(("qr", el, None, None, int(mm * PPM)))
            total += int(mm * PPM) + 4
        elif t == "barcode":
            mm = min(float(el.get("size_mm") or 12), usable_mm)
            bh = int(mm * PPM * 0.62)
            blocks.append(("barcode", el, None, None, bh))
            total += bh + 4

    content_h = total
    if kind == "continuous" or not length_mm:
        H = max(total, 24)
        overflow = False
    else:
        H = int(length_mm * PPM)
        overflow = content_h > H
    img = Image.new("L", (W, H), 255)
    d = ImageDraw.Draw(img)
    y = margin
    for kindt, el, lines, font, h in blocks:
        if kindt == "text":
            align = el.get("align") or "left"
            lh = int(font.size * 1.25)
            for ln in lines:
                lw = d.textlength(ln, font=font)
                x = margin
                if align == "center":
                    x = max(margin, (W - int(lw)) // 2)
                elif align == "right":
                    x = max(margin, W - margin - int(lw))
                d.text((x, y), ln, font=font, fill=0)
                y += lh
            y += 4
        elif kindt == "qr":
            import qrcode
            mm = h / PPM
            qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M,
                               box_size=1, border=1)
            qr.add_data(substitute(el.get("data", ""), value, index)); qr.make(fit=True)
            qi = qr.make_image(fill_color="black", back_color="white").convert("L")
            m = qi.size[0]
            scale = max(1, h // m)
            qi = qi.resize((m * scale, m * scale), Image.NEAREST)
            qx = max(margin, (W - qi.size[0]) // 2)
            if el.get("align") == "left":
                qx = margin
            img.paste(qi, (qx, y))
            y += h + 4
        elif kindt == "barcode":
            bi = barcode_img(substitute(el.get("data", ""), value, index), h)
            bx = max(margin, (W - bi.size[0]) // 2)
            if el.get("align") == "left":
                bx = margin
            img.paste(bi, (bx, y))
            y += h + 4
    return img, overflow, W, content_h


def preview_png(spec, grid=False, tail=True):
    """按真实模切轮廓渲染: 标签体(可打印, 白) + 肩部(浅灰) + 窄尾巴(灰, 居中)"""
    from PIL import Image, ImageDraw
    img, overflow, W, ch = compose(spec)
    paper = spec.get("paper") or {}
    width_mm = float(paper.get("width_mm") or HEAD_MM)
    tail_mm = float(paper.get("tail_mm") or 0)
    tail_w_mm = float(paper.get("tail_w_mm") or 0)
    shoulder_mm = float(paper.get("shoulder_mm") or 0)

    body_h = img.size[1]
    sh_h = int(shoulder_mm * PPM)
    tl_h = int(tail_mm * PPM)
    pad = int(3 * PPM)
    kind = paper.get("kind", "continuous")
    is_sym = kind == "sym"
    if is_sym:
        n_bands = max(1, int(paper.get("band_count") or 2))
        band_w = int(float(paper.get("band_width_mm") or 10) * PPM)
        gap = int(float(paper.get("band_gap_mm") or 2) * PPM)
        body_w = band_w * n_bands + gap * (n_bands - 1)
    else:
        n_bands, band_w, gap = 1, 0, 0
        body_w = int(width_mm * PPM)
    total_h = body_h + (sh_h + tl_h if (tail and tail_mm > 0) else 0)
    canvas = Image.new("RGB", (body_w + pad * 2, total_h + pad), (222, 226, 232))
    d = ImageDraw.Draw(canvas)
    x0 = pad

    if tail and tail_mm > 0 and tail_w_mm > 0:
        off_mm = float(paper.get("tail_offset_mm") or 0)
        tw = int(tail_w_mm * PPM)
        # 每条带各自一条尾巴(对称), 单带模式只有一条
        tail_xs = []
        if is_sym:
            for i in range(n_bands):
                bx = x0 + i * (band_w + gap)
                tail_xs.append(bx + (band_w - tw) // 2 + int(off_mm * PPM))
        else:
            tail_xs.append(x0 + (body_w - tw) // 2 + int(off_mm * PPM))
        ty = body_h + pad + sh_h
        for tx in tail_xs:
            tx = max(x0, min(tx, x0 + body_w - tw))
            d.rectangle([x0, body_h + pad, tx - 1, ty - 1], fill=(222, 226, 232))
            d.rectangle([tx + tw, body_h + pad, x0 + body_w - 1, ty - 1], fill=(222, 226, 232))
            d.rectangle([tx, body_h + pad, tx + tw - 1, ty - 1], fill=(238, 239, 243))
            d.rectangle([tx, ty, tx + tw - 1, ty + tl_h - 1], fill=(228, 230, 238))
            d.line([tx, ty, tx + tw - 1, ty], fill=(150, 155, 165))
            d.text((tx + 2, ty + 4), f"{tail_mm:.0f}×{tail_w_mm:.1f}", fill=(110, 115, 125))
            d.text((tx + 2, ty + 16), "绕线缆自身粘贴", fill=(140, 145, 155))
        d = ImageDraw.Draw(canvas)
        _unused = 0
        pass
        if abs(off_mm) > 0.05:
            d.text((tx + 2, ty + 30), f"偏置 {off_mm:+.1f}mm", fill=(150, 150, 160))
    # 标签体
    d.rectangle([x0, pad, x0 + body_w - 1, pad + body_h - 1], fill=(255, 255, 255))
    canvas.paste(img.convert("RGB"), (x0, pad))
    d = ImageDraw.Draw(canvas)
    if is_sym:
        # 带间的模切间隙(切掉的部分) → 背景色
        for i in range(1, n_bands):
            gx = x0 + i * (band_w + gap) - gap
            d.rectangle([gx, pad, gx + gap - 1, pad + body_h - 1], fill=(222, 226, 232))
        for i in range(n_bands):
            bx = x0 + i * (band_w + gap)
            d.text((bx + 2, pad + body_h - 14), f"带{i+1}", fill=(170, 175, 185))
        d.text((x0 + 2, pad + 2), "两条并排 · 左右对称模切", fill=(160, 165, 175))
    if overflow:
        d.rectangle([x0, pad, x0 + body_w - 1, pad + body_h - 1],
                    outline=(220, 40, 40), width=3)
        d.text((x0 + 4, pad + body_h - 16), "超出标签长度!", fill=(220, 40, 40))
    if grid:
        for mm in range(1, int(width_mm)):
            d.line([x0 + mm * PPM, pad, x0 + mm * PPM, canvas.size[1]], fill=(222, 230, 238))
        for mm in range(1, canvas.size[1] // PPM):
            d.line([x0, pad + mm * PPM, canvas.size[0], pad + mm * PPM], fill=(222, 230, 238))
    buf = io.BytesIO()
    canvas.save(buf, "PNG")
    return buf.getvalue(), overflow


def _rows_from_img(img):
    g = img.convert("L")
    w, h = g.size
    px = g.load()
    rows = []
    for y in range(h):
        row = bytearray((w + 7) // 8)
        for x in range(w):
            if px[x, y] < 128:
                row[x // 8] |= 0x80 >> (x % 8)
        rows.append(bytes(row))
    return rows, w


def _wait_idle(cl, timeout=30):
    import time as _t
    deadline = _t.time() + timeout
    while _t.time() < deadline:
        j = cl.status()
        if is_ready(j.get("state_code")):
            return True
        _t.sleep(0.4)
    return False


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="text/html; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path
        if path.startswith("/api/preview"):
            q = parse_qs(path.split("?", 1)[-1])
            spec = json.loads(q.get("spec", ["{}"])[0])
            grid = q.get("grid", ["0"])[0] == "1"
            try:
                png, overflow = preview_png(spec, grid=grid)
                self._send(200, png, "image/png")
            except Exception as e:
                self._send(500, str(e).encode(), "text/plain")
            return
        if path.startswith("/api/papers"):
            self._send(200, json.dumps(PAPERS, ensure_ascii=False).encode(),
                       "application/json; charset=utf-8")
            return
        if path.startswith("/api/status"):
            try:
                if PuquClient.available():
                    cl = PuquClient()
                    info = cl.status()
                    info["online"] = True
                    info["devices"] = [f"{d.get('product') or 'PUQU'} {d.get('serial')}"
                                        for d in cl.discover().get("devices", [])]
                else:
                    with PuquPrinter(read_status=True) as p:
                        info = describe_state(p.get_state())
                    info["online"] = True
                    info["devices"] = [f"{d.product or 'PUQU'} {d.serial}" for d in discover()]
            except Exception as e:
                info = {"online": False, "error": str(e)}
            self._send(200, json.dumps(info, ensure_ascii=False).encode(),
                       "application/json; charset=utf-8")
            return
        if path == "/" or path.startswith("/index"):
            with open(INDEX, "rb") as f:
                self._send(200, f.read())
            return
        self._send(404, b"not found")

    def do_POST(self):
        if self.path.startswith("/api/print"):
            ln = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(ln).decode("utf-8"))
            spec = body.get("spec") or {}
            values = body.get("values") or [""]
            try:
                imgs = []
                overflow = False
                for i, v in enumerate(values):
                    img, ov, W, ch = compose(spec, v, i + 1)
                    imgs.append(img)
                    overflow = overflow or ov
                if overflow:
                    raise RuntimeError("内容超出标签长度，请缩小字号或元素")
                if PuquClient.available():
                    cl = PuquClient()
                    for img in imgs:
                        rows, w = _rows_from_img(img)
                        r = cl.print_rows(rows, w, dpi=200)
                        if not r.get("ok"):
                            raise RuntimeError(r.get("error", "打印失败"))
                        _wait_idle(cl, timeout=60)
                else:
                    with PuquPrinter(read_status=True) as p:
                        if not p.wait_idle(timeout=30):
                            raise RuntimeError("打印机长时间未空闲（红灯/缺纸？）")
                        for img in imgs:
                            p.print_image(img, dpi=200)
                            p.wait_idle(timeout=60)
                out = {"ok": True, "count": len(imgs),
                       "size": f"{imgs[0].size[0]/PPM:.0f}x{imgs[0].size[1]/PPM:.0f}mm"}
            except Exception as e:
                out = {"ok": False, "error": str(e)}
            self._send(200, json.dumps(out, ensure_ascii=False).encode(),
                       "application/json; charset=utf-8")
            return
        self._send(404, b"not found")


if __name__ == "__main__":
    port = 8790
    if "--port" in sys.argv:
        port = int(sys.argv[sys.argv.index("--port") + 1])
    print(f"PUQU 标签工作台 v2: http://localhost:{port}")
    HTTPServer(("127.0.0.1", port), Handler).serve_forever()
