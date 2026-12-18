# PUQU 标签打印机 Linux 驱动 + 网页标签工作台

固美盾 GB20（璞趣贴牌，USB VID `8888` PID `0026`）标签打印机在 Linux 上的原生实现：
**驱动层**负责把位图送进机器，**App 层**负责纸型、排版、批量。

官方只提供 Windows 驱动和手机 App，Linux 无官方支持。本项目从 `puqu-print` Android SDK
字节码逆向出打印协议后，按 Linux 标准（CUPS）重新实现。

```
/home/zsx/tmp/print/
├── puqu-driver/     驱动（CUPS 后端 + 过滤器 + PPD + CLI + 守护进程）
└── puqu-app/        网页标签工作台（浏览器里排版、预览、批量打印）
```

---

## 快速开始

```bash
# 1) 装驱动（同时注册 CUPS 队列 PUQU、装 udev 规则、装 systemd 开机自启）
cd /home/zsx/tmp/print/puqu-driver && sudo ./install.sh

# 2) 打开网页工作台
python3 /home/zsx/tmp/print/puqu-app/server/app.py --port 8790
#   → http://localhost:8790
```

依赖：`python3`、`pyusb`、`pillow`、`qrcode`、`cups`、`ghostscript`。

---

## 命令行

```bash
# 打印
puqu-print text "机房 A-01 网线"      # 文字标签（自动换行）
puqu-print qr "https://example.com"   # 二维码标签
puqu-print image 标签.png             # 图片标签（先缩放到 192 点宽）
puqu-print test                       # 测试页（边框 + 文字 + 二维码 + 时间戳）

# 纸张
puqu-print feed --mm 5                # 走纸 5mm（空白行，不加热打印头）

# 连接与状态
puqu-print ls                         # 列出所有打印机
puqu-print status                     # 读一次状态（纯被动监听，不碰纸）
puqu-print connect                    # 实时状态监控，状态一变就显示，Ctrl-C 退出
```

**通用选项**

| 选项 | 默认 | 说明 |
|---|---|---|
| `--width-mm` | 24 | 页宽（毫米） |
| `--font-size` | 24 | 文字字号（pt），长文本建议 16 |
| `--scale` | 4 | 二维码每模块点数 |
| `--intensity` | 默认 | 打印浓度 0~15 |
| `--dpi` | 200 | 密度模式，200 或 300 |
| `--device` | 第一台 | 按序列号选打印机 |
| `--settle` | 30 | 等机器空闲的最长秒数（状态驱动） |

## CUPS 打印（任意应用）

浏览器、办公软件、PDF 工具里选打印机 **PUQU**，纸型选对应标签尺寸：

```bash
lp -d PUQU -o media=Label24x18 文件.pdf
```

纸型：`Label24x12` `Label24x18` `Label24x24` `Label24x30` `Label24x38` `Label24x40`

## 网页标签工作台

| 功能 | 说明 |
|---|---|
| **纸型档案** | 模切标签 24×12~40、刀型尾签 25×38+40/30、连续纸（长度自由）、**对称双带** 2×10/2×11、自定义 |
| **刀型尾签** | 按真实模切轮廓预览：标签体（可打印）+ 对称肩部 + 窄尾巴；尾巴宽度自动校验 = π×线缆直径（对称粘贴的几何条件） |
| **对称双带** | 一条料带上并排 N 条窄带，带间模切间隙；内容正常印（可选镜像，仅"两半面对面粘"时需要） |
| **安全边** | 纸宽 25mm > 打印头 24mm，左右各留 0.5mm，内容自动避开 |
| **超长警告** | 内容超出标签长度 → 预览红框 + 打印前拦截 |
| **批量打印** | 粘一列编号，每行一张；`{V}` 当前值 `{I}` 序号 `{DATE}` `{TIME}` `{DATETIME}` |
| **元素** | 文字（字号/加粗/对齐）、二维码（边长/对齐）、条形码 Code128（自实现，无外部依赖）、拖动排序 |
| **状态栏** | 每 4 秒刷新机器在线状态与状态码 |

---

## 架构

```
                    ┌──────────────────────────────┐
  puqu-print ──┐    │  puqud (守护进程, root, 自启) │
  CUPS 后端 ───┼───▶│  独占 /dev/usb/lp3            │
  网页 App ────┘    │  /run/puqu.sock (JSON 行协议) │
                    └──────────────────────────────┘
```

**为什么需要守护进程**：内核 `usblp` 节点 `/dev/usb/lp3` 是独占的，pyusb 的 usbfs 占用也是独占的；
而"多进程反复 detach/claim 内核驱动"会让设备枚举失败（`descriptor read/64, error -32`）并从总线消失。
所以设备只由 `puqud` 持有，其他程序通过 Unix socket 发指令。

### socket 协议（每行一个 JSON）

| 请求 | 响应 |
|---|---|
| `{"cmd":"status"}` | `{"ok":1,"state":"就绪(正常稳态)","state_code":"0x02","raw":"..."}` |
| `{"cmd":"discover"}` | `{"ok":1,"devices":[{...}]}` |
| `{"cmd":"raw","data":"<base64>"}` | `{"ok":1,"bytes":N}`（写协议字节流） |
| `{"cmd":"setdevice","serial":"..."}` | `{"ok":1}` |
| `{"cmd":"quit"}` | `{"ok":1,"bye":true}` |

---

## 打印协议

逆向自 `puqu-print` Android SDK（`puqu-print_v1.3.2.aar`）。

**控制帧（8B）** `3A 5A p2 p3 p4 p5 p6 CMD`

| CMD | 含义 | 本机型实测 |
|---|---|---|
| `0x15` | 打印位图 200dpi | ✅ 可用 |
| `0x16` | 打印位图 300dpi | ✅ 可用（未单独验证出纸效果） |
| `0x05`/`0x06` | 压缩位图 200/300dpi | 未验证 |
| `0x0A` | 读状态 | ⚠️ **实参会触发走纸回卷** |
| `0x33` / `0x3A` / `0xCA` / `0xDA` | 取消 / 唤醒 / 设置参数 | 无效（USB 口不实现） |

因此驱动**不发送任何控制帧**，状态完全靠被动监听 bulk IN 流判断。

**打印帧（8B）** `3A 5A 宽mm 高le16 数据长le24 CMD`

**位图**：1bpp、MSB-first、每行按字节对齐、黑=1；分块 384B、块间 8ms；
**必须补齐到打印头全宽**（200dpi = 192px / 24mm，300dpi = 288px）。

**状态码**（实测）

| 码 | 含义 |
|---|---|
| `0x02` | 就绪（正常稳态，打印全程不变码） |
| `0x04` | 就绪（出纸完成） |
| `0x03` / `0x31` | 就绪（其他空闲稳态） |
| `0x01` | 打印中（唯一算"忙"的码） |

---

## 踩过的坑

1. **位图必须补齐打印头全宽**：短于头宽的行会让打印机把上一张的**残留缓冲**当图像打出来（表现为规则杂点，不是随机噪声）。
2. **不要用 pyusb 抢占接口**：`detach_kernel_driver` + `claim_interface` 反复做会让设备枚举失败并从总线消失。改用内核 `usblp` 节点。
3. **不要用 `/dev/usb/lp0` 直写**：CUPS 自带的 usb 后端每 5 秒拆装一次 usblp 驱动，会打断写入。
4. **CUPS 后端必须读 stdin**：`argv[6]` 是未过滤的原始任务文件，不能用；且 CUPS 2.x 可能只传 5 个参数（无 filename），要补齐。
5. **过滤器不要自己抓 USB**：只输出协议字节流，由后端写 USB（否则多份数据会乱）。
6. **机器忙时收到的新任务会被静默丢弃**：打印前后按状态流等空闲。
7. **状态码别猜**：`0x02` 曾被我误判为"报警"，实际是正常就绪态；判断依据只能是实测出纸。
8. **机器固件被乱发指令后会静默吞掉所有打印任务**，断电重启即恢复。

---

## 运维

```bash
systemctl status puqud            # 守护进程状态
sudo systemctl restart puqud      # 重启守护进程
sudo journalctl -u puqud -f       # 实时日志
lsusb | grep 8888                 # 设备是否在总线
ls /dev/usb/                      # lp 节点是否存在
```

**换 USB 口**：拔插即可，守护进程自动重连（`puqu-print status` 能看到新的总线号）。
直插主板口优于扩展坞口。

**改完源码后同步到系统**：

```bash
cd /home/zsx/tmp/print/puqu-driver && sudo ./install.sh
```

---

## 已知边界

- 机器级设置（纸型/自动出纸/浓度/速度）**USB 口不实现**，只能官方 App 在蓝牙下设置；App 里的纸型是本地档案（编辑层）
- 打印头可用宽度 24mm；超过的纸宽（如 25mm 尾签）左右各有 0.5mm 打不到
- 300dpi（`0x16`）模式未单独验证出纸效果，默认用 200dpi
- 高度方向若标签实际长度 > 纸型档案填写值，多出的行会打印残留，需按实物修正长度
