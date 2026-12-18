#!/usr/bin/env python3
"""puqu.py — 通用璞趣(PUQU)热敏标签打印机 USB 协议库 (Linux)

适用于 VID 0x8888 的璞趣家族设备（GB20 / PQ / AQ / TQ / Q1 / U20 等），
使用 USB 打印接口（bulk OUT + bulk IN）。

协议（逆向自 puqu-print SDK 与 Windows SPPrinterService）：
  控制帧(8B): 3A 5A p2 p3 p4 p5 p6 CMD
      CMD: 0x0A 读状态  0x33 取消打印  0x3A 唤醒  0xCA/0xDA 设置机器参数
  打印帧(8B): 3A 5A 宽mm 高le16 数据长le24 CMD
      CMD: 0x15=200dpi(8px/mm)  0x16=300dpi(12px/mm)  0x05/0x06=压缩模式
  位图数据: 1bpp, MSB-first, 每行按字节对齐, 黑=1；分块发送(384B, 8ms 间隔)
  压缩模式数据: 对每段相同连续行: 3C 行数le16 前导零字节 尾零字节 中段行数据

状态流: 打印接口 bulk IN 持续输出 63B 帧: 08 21 XX 00*5 01 06 02 00... (XX=状态)
"""
import base64
import glob
import json
import os
import socket
import struct
import subprocess
import threading
import time

try:
    import usb.core
    import usb.util
except ImportError as e:  # pragma: no cover
    raise ImportError("pyusb 未安装: pip3 install pyusb") from e

VENDOR_ID = 0x8888
PRINTER_CLASS = 7

CMD_GET_STATE = 0x0A
CMD_CANCEL = 0x33
CMD_WAKE = 0x3A
CMD_SET_DETAILS = 0xDA      # bool=False 变体
CMD_SET_DETAILS_ALT = 0xCA  # bool=True 变体
CMD_PRINT_200 = 0x15
CMD_PRINT_300 = 0x16
CMD_PRINT_200C = 0x05       # 压缩
CMD_PRINT_300C = 0x06

CHUNK = 384
CHUNK_SLEEP = 0.008
HEADER_SLEEP = 0.02

# 打印头可用宽度(点) @200dpi = 24mm。位图必须补齐到这个宽度:
# 短于头宽的行会让打印机把上一张的残留缓冲当图像打出来(表现为规则杂点)。
HEAD_PX_200 = 192
HEAD_PX_300 = 288


def crc8_not_used():
    """3A/5A 协议无校验；此函数仅为文档占位。"""
    return None


class PuquDevice:
    """一台璞趣打印机的 USB 端描述。"""

    def __init__(self, bus, address, serial, ifaces, product=""):
        self.bus = bus
        self.address = address
        self.serial = serial
        self.ifaces = ifaces          # [(ifnum, out_ep, in_ep), ...]
        self.product = product

    @property
    def id(self):
        return self.serial or f"{self.bus}-{self.address}"

    def __repr__(self):
        return f"<PuquDevice {self.product or 'PUQU'} serial={self.serial} bus={self.bus} addr={self.address}>"


def discover():
    """枚举所有璞趣 USB 打印机（含未绑定驱动的）。"""
    out = []
    for dev in usb.core.find(find_all=True, idVendor=VENDOR_ID):
        try:
            serial = dev.serial_number
        except Exception:
            serial = ""
        try:
            product = dev.product or ""
        except Exception:
            product = ""
        ifaces = []
        try:
            for cfg in dev:
                for itf in cfg:
                    cls = itf.bInterfaceClass
                    if cls != PRINTER_CLASS:
                        continue
                    outs = [ep.bEndpointAddress for ep in itf
                            if usb.util.endpoint_direction(ep.bEndpointAddress) == usb.util.ENDPOINT_OUT]
                    ins = [ep.bEndpointAddress for ep in itf
                           if usb.util.endpoint_direction(ep.bEndpointAddress) == usb.util.ENDPOINT_IN]
                    # 数据口: 有 OUT；只读状态口(仅 IN)也记录
                    if outs:
                        ifaces.append((itf.bInterfaceNumber, outs[0], ins[0] if ins else None))
        except Exception:
            continue
        if ifaces:
            out.append(PuquDevice(dev.bus, dev.address, serial, ifaces, product))
    return out


# 已观测到的状态码（语义为经验值，随固件可能变化）
STATE_NAMES = {
    # 0x02 是本机实测的**正常可打印**稳态(打印全程不变码, 全黑页/空页/超高页都正常出纸)
    0x02: "就绪(正常稳态)",
    0x04: "就绪(出纸完成)",
    0x03: "就绪(空闲稳态)",
    0x31: "就绪(另一空闲稳态)",
    0x01: "处理中/打印中",
}
# 可接受打印的状态: 除 0x01(忙) 外都算可打印 —— 只观测到 0x01 是忙
READY_STATES = ("0x02", "0x03", "0x04", "0x31")


def is_ready(state_code):
    """机器是否可接受打印。只有 0x01(打印中) 视为不可。"""
    return state_code in READY_STATES


def is_busy(state_code):
    return state_code == "0x01"

def describe_state(frame):
    """63B 状态帧 → 可读 dict。帧结构: 08 21/31 XX 00*5 01 06 02 00..."""
    if not frame or len(frame) < 12:
        return {"raw": frame.hex(" ") if frame else "", "state": "无数据"}
    st = frame[2]
    return {
        "state_code": f"0x{st:02X}",
        "state": STATE_NAMES.get(st, f"未知(0x{st:02X})"),
        "frame_head": frame[:11].hex(" "),
        "raw": frame.hex(" "),
    }


def _find_dev(ident):
    """按 serial 或 bus-addr 字符串找设备。"""
    devs = discover()
    if not devs:
        raise RuntimeError("未找到璞趣 USB 打印机")
    if ident:
        for d in devs:
            if d.id == ident or d.serial == ident:
                return d
        raise RuntimeError(f"未找到指定打印机: {ident} (可用: {devs})")
    return devs[0]


class StatusStream:
    """后台线程读取 bulk IN 状态帧。"""

    def __init__(self, handle, ep_in):
        self.handle = handle
        self.ep_in = ep_in
        self.frames = []
        self.lock = threading.Lock()
        self.stop_flag = False
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        while not self.stop_flag:
            try:
                chunk = self.handle.read(self.ep_in, 4096, timeout=500)
                with self.lock:
                    self.frames.append(bytes(chunk))
                    if len(self.frames) > 64:
                        self.frames.pop(0)
            except usb.core.USBError as e:
                if "timeout" not in str(e):
                    break

    def latest_state(self):
        """返回最近状态帧的字节（63B: 08 21 XX ...），无则 None。"""
        with self.lock:
            return self.frames[-1] if self.frames else None

    def state_byte(self):
        """最近状态帧第 3 字节（机器状态码），无则 None。"""
        f = self.latest_state()
        if f and len(f) > 2:
            return f[2]
        return None

    def majority_state(self, seconds=1.0):
        """取一段时间内出现最多的状态码（即稳态值）。"""
        time.sleep(seconds)
        with self.lock:
            if not self.frames:
                return None
            recent = self.frames[-max(3, int(seconds * 10)):]
            vals = [f[2] for f in recent if len(f) > 2]
        if not vals:
            return None
        return max(set(vals), key=vals.count)

    def stop(self):
        self.stop_flag = True
        self.thread.join(timeout=2)


def _lp_node_for(bus, address):
    """找到该设备对应的内核 usblp 节点 (/dev/usb/lpN)。

    优先用内核节点而不是 pyusb 抢占接口: 反复 detach/claim 会让设备枚举失败
    (descriptor read error -32), 设备就此从总线消失。
    """
    out = []
    # usblp 的类设备在 /sys/class/usbmisc/ 下(不是 /sys/class/usb/)
    for pat in ("/sys/class/usbmisc/lp*", "/sys/class/usb/lp*"):
        for lp in sorted(glob.glob(pat)):
            iface = os.path.realpath(os.path.join(lp, "device"))
            parent = os.path.dirname(iface)          # .../1-10.2.3
            try:
                vid = open(os.path.join(parent, "idVendor")).read().strip()
                pid = open(os.path.join(parent, "idProduct")).read().strip()
            except Exception:
                continue
            if vid.lower() != "8888" or pid.lower() != "0026":
                continue
            node = "/dev/usb/" + os.path.basename(lp)
            if os.path.exists(node):
                out.append(node)
    return out


class StatusStreamFd:
    """从内核 usblp 节点读状态帧（不抢占接口，不影响设备枚举）。"""

    def __init__(self, fd):
        self.fd = fd
        self.frames = []
        self.lock = threading.Lock()
        self.stop_flag = False
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        buf = b""
        while not self.stop_flag:
            try:
                chunk = os.read(self.fd, 4096)
                if not chunk:
                    time.sleep(0.05)
                    continue
                buf += chunk
                while len(buf) >= 63:
                    self._push(buf[:63])
                    buf = buf[63:]
                if len(buf) > 4096:
                    buf = buf[-4096:]
            except BlockingIOError:
                time.sleep(0.05)
            except OSError:
                break

    def _push(self, frame):
        with self.lock:
            self.frames.append(bytes(frame))
            if len(self.frames) > 64:
                self.frames.pop(0)

    def latest_state(self):
        with self.lock:
            return self.frames[-1] if self.frames else None

    def state_byte(self):
        f = self.latest_state()
        if f and len(f) > 2:
            return f[2]
        return None

    def majority_state(self, seconds=1.0):
        time.sleep(seconds)
        with self.lock:
            if not self.frames:
                return None
            recent = self.frames[-max(3, int(seconds * 10)):]
            vals = [f[2] for f in recent if len(f) > 2]
        if not vals:
            return None
        return max(set(vals), key=vals.count)

    def stop(self):
        self.stop_flag = True
        self.thread.join(timeout=2)


def _rebind_usblp():
    """设备在总线上但没有 lp 节点(usblp 没绑上) → 试着重新绑定, 返回节点列表。"""
    try:
        ifaces = []
        for dev in usb.core.find(find_all=True, idVendor=VENDOR_ID):
            try:
                for cfg in dev:
                    for itf in cfg:
                        if itf.bInterfaceClass == PRINTER_CLASS:
                            ifaces.append(itf.bInterfaceNumber)
            except Exception:
                pass
        for ifnum in ifaces:
            path = f"/sys/bus/usb/drivers/usblp/bind"
            # bind 期望接口路径, 不是编号
            for base in glob.glob("/sys/bus/usb/devices/*/usb3"):
                pass
        # 直接用 sysfs 里的接口节点名
        for ipath in glob.glob("/sys/bus/usb/devices/*:*"):
            base = os.path.basename(ipath)
            if ":" not in base:
                continue
            try:
                if open(os.path.join(ipath, "bInterfaceClass")).read().strip() != "07":
                    continue
            except Exception:
                continue
            try:
                with open("/sys/bus/usb/drivers/usblp/bind", "w") as f:
                    f.write(base)
            except Exception:
                try:
                    subprocess.run(["sudo", "-n", "sh", "-c",
                                    f"echo {base} > /sys/bus/usb/drivers/usblp/bind"],
                                   capture_output=True, timeout=10)
                except Exception:
                    pass
    except Exception:
        pass
    time.sleep(0.5)
    return _lp_node_for(0, 0)


class PuquPrinter:
    """打开一台打印机并打印。用法:
        p = PuquPrinter()          # 自动找第一台
        p.print_image(img)          # PIL Image, 黑白
        p.close()
    """

    def __init__(self, ident=None, intensity=None, read_status=True):
        self.desc = _find_dev(ident)
        self._usb = None
        self._fd_w = None
        self._fd_r = None
        self.ifnum, self.ep_out, self.ep_in = self.desc.ifaces[0]

        # 首选内核 usblp 节点(/dev/usb/lpN): 不抢占接口, 不会导致设备枚举失败
        nodes = _lp_node_for(self.desc.bus, self.desc.address)
        if not nodes:
            nodes = _rebind_usblp()          # 设备在但 usblp 没绑上 → 试着绑
        if nodes:
            try:
                self._fd_w = os.open(nodes[0], os.O_RDWR)
                self._fd_r = self._fd_w       # 同一 fd 读状态
                self._mode = "lp"
                try:
                    self._dev_path = os.path.realpath(
                        os.path.join("/sys/class/usbmisc",
                                     os.path.basename(nodes[0]), "device"))
                except Exception:
                    self._dev_path = None
            except Exception as e:
                # 关键: lp 节点存在却打不开时**绝不回退 pyusb** ——
                # pyusb 会 detach 内核驱动, 连带删掉 lp 节点, 形成死循环
                raise RuntimeError(
                    f"内核 usblp 节点 {nodes[0]} 打开失败: {e}; "
                    "请检查权限(udev 规则)或用 sudo 重新绑定 usblp")
        else:
            # 回退: pyusb 抢占接口（会 detach 内核驱动, 之后 lp 节点会消失）
            self._usb = usb.core.find(bus=self.desc.bus, address=self.desc.address)
            if self._usb is None:
                raise RuntimeError("设备消失")
            try:
                if self._usb.is_kernel_driver_active(self.ifnum):
                    self._usb.detach_kernel_driver(self.ifnum)
            except Exception:
                pass
            usb.util.claim_interface(self._usb, self.ifnum)
            self._mode = "usb"

        self.status = None
        if read_status:
            if self._mode == "lp" and self._fd_r is not None:
                self.status = StatusStreamFd(self._fd_r)
            elif self._mode == "usb" and self.ep_in:
                self.status = StatusStream(self._usb, self.ep_in)
        if intensity is not None:
            self.set_intensity(intensity)

    # ---------- 底层 ----------

    def _write(self, data):
        off = 0
        if self._mode == "lp":
            while off < len(data):
                n = os.write(self._fd_w, data[off:off + 16384])
                if n <= 0:
                    raise IOError(f"USB 写失败 @ {off}")
                off += n
            return
        while off < len(data):
            n = self._usb.write(self.ep_out, data[off:off + 16384], timeout=5000)
            if n <= 0:
                raise IOError(f"USB 写失败 @ {off}")
            off += n

    def send_raw(self, data):
        """直接发送任意字节（CUPS 后端管道用）。"""
        self._write(data)

    def refresh(self):
        """设备可能被重新枚举(换口/重插) → 句柄已失效, 重新连接。返回 True=已重连。"""
        nodes = _lp_node_for(self.desc.bus, self.desc.address)
        if self._mode == "lp":
            # 节点还在但可能指向别的设备 → 用 sysfs 路径比对
            try:
                cur = os.path.realpath(os.path.join("/sys/class/usbmisc",
                                                     os.path.basename(nodes[0]), "device"))
                old = getattr(self, "_dev_path", None)
                if old and cur != old:
                    self.close()
                    return self._reopen()
            except Exception:
                pass
            if not nodes:
                self.close()
                return self._reopen()
        return False

    def _reopen(self):
        try:
            self.__init__(ident=self.desc.serial)
            return True
        except Exception:
            return False

    def close(self):
        if self.status:
            self.status.stop()
            self.status = None
        for fd in (self._fd_w, self._fd_r):
            if fd is not None:
                try:
                    os.close(fd)
                except Exception:
                    pass
        self._fd_w = self._fd_r = None
        if self._usb is not None:
            try:
                usb.util.dispose_resources(self._usb)
            except Exception:
                pass
            self._usb = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()

    # ---------- 控制 ----------

    def _control(self, cmd, p2=0, p3=0, p4=0, p5=0, p6=0):
        self._write(bytes([0x3A, 0x5A, p2 & 0xFF, p3 & 0xFF, p4 & 0xFF,
                           p5 & 0xFF, p6 & 0xFF, cmd & 0xFF]))

    def wake(self):
        self._control(CMD_WAKE)

    def cancel(self):
        self._control(CMD_CANCEL)

    def get_state(self):
        """读状态：纯被动监听状态流，不发送任何指令（发指令会触发走纸）。
        返回最近帧或 None（等最多 1 秒）。"""
        if not self.status:
            return None
        t0 = time.time()
        while time.time() - t0 < 1.0:
            f = self.status.latest_state()
            if f:
                return f
            time.sleep(0.05)
        return None

    def set_details(self, darkness=1, speed=0, paper_type=0, paper_feed=0,
                    close_=0, language=0, sound=0, alt=False):
        b2 = ((darkness & 0xF) << 4 | (speed & 0xF)) & 0xFF
        b3 = ((paper_type & 0xF) << 4 | (paper_feed & 0xF)) & 0xFF
        b4 = ((close_ & 0xF) << 4 | (language & 0xF)) & 0xFF
        b5 = ((sound & 0xF) << 4) & 0xFF
        self._control(CMD_SET_DETAILS_ALT if alt else CMD_SET_DETAILS,
                      b2, b3, b4, b5, 0)

    def set_intensity(self, level):
        """level 0~15（映射到 darkness 半字节）。"""
        self.set_details(darkness=max(0, min(15, int(level))))

    # ---------- 打印 ----------

    @staticmethod
    def to_raster_rows(pixels, width, height):
        """pixels: 可索引 [y][x]，非零=黑。返回 1bpp 行列表(MSB-first)。"""
        rb = (width + 7) // 8
        rows = []
        for y in range(height):
            row = bytearray(rb)
            for x in range(width):
                if pixels[y][x]:
                    row[x // 8] |= 0x80 >> (x % 8)
            rows.append(bytes(row))
        return rows

    def wait_idle(self, timeout=30.0, quiet=1.5):
        """等机器回到打开时的稳态（空闲）。状态码语义未完全确认，
        因此以"打开时采样到的稳态"作为空闲基准。超时返回 False。"""
        if not self.status:
            return False
        idle = self.status.majority_state(1.0)
        if idle is None:
            return False
        t0 = time.time()
        stable_since = None
        while time.time() - t0 < timeout:
            cur = self.status.state_byte()
            if cur == idle:
                if stable_since is None:
                    stable_since = time.time()
                if time.time() - stable_since >= quiet:
                    return True
            else:
                stable_since = None
            time.sleep(0.15)
        return False

    def print_raster(self, rows, width_dots, dpi=200, compress=False, offset_px=0):
        """发送一页位图。rows: 1bpp 行字节列表(等长, 每行 width_dots 点)。
        dpi=200 → cmd 0x15(压缩 0x05)，300 → 0x16(0x06)，宽mm=宽px/(8|12)。
        行会被补齐到打印头全宽(白=0), 避免打印机打印残留缓冲。"""
        if not rows:
            return
        if dpi == 300:
            ppm, cmd, cmd_c = 12, CMD_PRINT_300, CMD_PRINT_300C
            head_px = HEAD_PX_300
        else:
            ppm, cmd, cmd_c = 8, CMD_PRINT_200, CMD_PRINT_200C
            head_px = HEAD_PX_200
        width_mm = max(1, head_px // ppm)
        rb = len(rows[0])
        head_rb = head_px // 8
        if rb < head_rb:
            pad = b"\x00" * (head_rb - rb)
            off = max(0, offset_px) // 8
            rows = [b"\x00" * off + r + pad for r in rows]
            rb = head_rb
        height = len(rows)
        if compress:
            payload = self._compress_rows(rows)
            cmd = cmd_c
        else:
            payload = b"".join(rows)
        header = bytes([0x3A, width_mm & 0xFF,
                        height & 0xFF, (height >> 8) & 0xFF,
                        len(payload) & 0xFF, (len(payload) >> 8) & 0xFF,
                        (len(payload) >> 16) & 0xFF, cmd])
        self._write(header)
        time.sleep(HEADER_SLEEP)
        off = 0
        while off < len(payload):
            self._write(payload[off:off + CHUNK])
            off += CHUNK
            time.sleep(CHUNK_SLEEP)

    @staticmethod
    def _compress_rows(rows):
        """V2 压缩: 对每段相同连续行 → 3C 行数le16 前导零 尾零 中段行。"""
        n = len(rows)
        rb = len(rows[0]) if n else 0
        out = bytearray()
        start = 0
        while start < n:
            cnt = 1
            while start + cnt < n and rows[start + cnt] == rows[start]:
                cnt += 1
            first = rows[start]
            lead = 0
            while lead < rb and first[lead] == 0:
                lead += 1
            if lead == rb:
                lead, trail = 0, rb
            else:
                trail = 0
                while trail < rb - lead and first[rb - 1 - trail] == 0:
                    trail += 1
            out += bytes([0x3C, cnt & 0xFF, (cnt >> 8) & 0xFF, lead, trail])
            mid = cnt - lead - trail
            for k in range(mid):
                out += first if mid == 1 else rows[start + lead + k][lead:rb - trail]
            if mid > 1:
                # 上面循环已写入; 修正: 若只有一段相同行且 mid==1, 直接整行
                pass
            start += cnt
        return bytes(out)

    def print_image(self, img, dpi=200, compress=False, max_width_mm=None,
                    threshold=128, invert=False):
        """打印 PIL Image（L/RGB 均可）。亮度 < threshold 为黑。
        图像宽度即页宽(点)；超过纸宽请先缩放。"""
        g = img.convert("L")
        if invert:
            g = g.point(lambda v: 255 - v)
        w, h = g.size
        px = g.load()
        def row_iter(y):
            row = bytearray((w + 7) // 8)
            for x in range(w):
                if px[x, y] < threshold:
                    row[x // 8] |= 0x80 >> (x % 8)
            return bytes(row)
        rows = [row_iter(y) for y in range(h)]
        return self.print_raster(rows, w, dpi=dpi, compress=compress)


def build_page(rows, width_dots, dpi=200, compress=False):
    """生成完整的协议字节流(打印帧头 + 光栅), 供守护进程/客户端复用。"""
    if not rows:
        return b""
    if dpi == 300:
        ppm, cmd = 12, CMD_PRINT_300
        head_px = HEAD_PX_300
    else:
        ppm, cmd = 8, CMD_PRINT_200
        head_px = HEAD_PX_200
    rb = len(rows[0])
    head_rb = head_px // 8
    if rb < head_rb:
        pad = b"\x00" * (head_rb - rb)
        rows = [r + pad for r in rows]
    payload = b"".join(rows)
    width_mm = max(1, head_px // ppm)
    height = len(rows)
    header = bytes([0x3A, width_mm & 0xFF,
                    height & 0xFF, (height >> 8) & 0xFF,
                    len(payload) & 0xFF, (len(payload) >> 8) & 0xFF,
                    (len(payload) >> 16) & 0xFF, cmd])
    return header + payload


def write_stream(printer, data, chunk=CHUNK, sleep=CHUNK_SLEEP, header_sleep=HEADER_SLEEP):
    """按协议节奏写字节流: 帧头先停 20ms, 数据按 384B 分块、块间 8ms。"""
    if not data:
        return
    head = data[:8]
    body = data[8:]
    printer.send_raw(head)
    time.sleep(header_sleep)
    off = 0
    while off < len(body):
        printer.send_raw(body[off:off + chunk])
        off += chunk
        time.sleep(sleep)


class PuquClient:
    """与 puqud 守护进程通信的客户端。"""

    def __init__(self, path=None):
        self.path = path or ("/run/puqu.sock" if os.path.exists("/run/puqu.sock")
                             else "/tmp/puqu.sock")

    def _connect(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(120)
        s.connect(self.path)
        return s

    def request(self, obj):
        s = self._connect()
        try:
            s.sendall((json.dumps(obj) + "\n").encode())
            f = s.makefile("rb")
            line = f.readline()
            if not line:
                raise IOError("守护进程无响应")
            return json.loads(line.decode("utf-8"))
        finally:
            s.close()

    def status(self):
        return self.request({"cmd": "status"})

    def discover(self):
        return self.request({"cmd": "discover"})

    def send_page(self, data):
        return self.request({"cmd": "raw",
                              "data": base64.b64encode(data).decode("ascii")})

    def print_rows(self, rows, width_dots, dpi=200, compress=False):
        return self.send_page(build_page(rows, width_dots, dpi=dpi, compress=compress))

    @staticmethod
    def available():
        for p in ("/run/puqu.sock", "/tmp/puqu.sock"):
            if os.path.exists(p):
                return True
        return False


# ---------- 自测 ----------

if __name__ == "__main__":
    import sys
    devs = discover()
    for d in devs:
        print(d)
    if "--print-test" in sys.argv:
        with PuquPrinter() as p:
            W, H = 192, 96
            rows = []
            for y in range(H):
                row = bytearray(W // 8)
                if y in (0, 1, H - 2, H - 1):
                    for x in range(W):
                        row[x // 8] |= 0x80 >> (x % 8)
                elif 20 <= y < H - 20:
                    for x in range(40, 60):
                        row[x // 8] |= 0x80 >> (x % 8)
                    for x in range(120, 140):
                        row[x // 8] |= 0x80 >> (x % 8)
                rows.append(bytes(row))
            p.print_raster(rows, W, dpi=200)
            print("test page sent")
