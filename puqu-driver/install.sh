#!/bin/sh
# 安装 PUQU 标签打印机 Linux 驱动 (CUPS 后端 + 过滤器 + PPD + CLI + udev 规则)
# 用法: sudo ./install.sh [--uninstall]
set -e
HERE=$(cd "$(dirname "$0")" && pwd)

if [ "$1" = "--uninstall" ]; then
    rm -f /usr/lib/cups/backend/puqu \
          /usr/lib/cups/filter/rastertopuqu \
          /usr/local/share/ppd/PUQU_GB20.ppd \
          /usr/local/bin/puqu-print \
          /usr/local/lib/puqu/puqu.py \
          /etc/udev/rules.d/99-puqu-printer.rules
    rmdir /usr/local/lib/puqu 2>/dev/null || true
    echo "已卸载驱动 (CUPS 队列需手动 lpadmin -x 删除)"
    exit 0
fi

echo "==> 安装协议库 /usr/local/lib/puqu/puqu.py"
install -Dm644 "$HERE/lib/puqu.py" /usr/local/lib/puqu/puqu.py

echo "==> 安装 CUPS 后端 /usr/lib/cups/backend/puqu"
install -Dm755 "$HERE/cups/backend/puqu" /usr/lib/cups/backend/puqu

echo "==> 安装 CUPS 过滤器 /usr/lib/cups/filter/rastertopuqu"
install -Dm755 "$HERE/cups/filter/rastertopuqu" /usr/lib/cups/filter/rastertopuqu

echo "==> 安装 PPD /usr/local/share/ppd/PUQU_GB20.ppd"
install -Dm644 "$HERE/ppd/PUQU_GB20.ppd" /usr/local/share/ppd/PUQU_GB20.ppd

echo "==> 安装 CLI /usr/local/bin/puqu-print"
install -Dm755 "$HERE/bin/puqu-print" /usr/local/bin/puqu-print

echo "==> 安装守护进程 /usr/local/bin/puqud (独占设备, 其他程序经 socket 转发)"
install -Dm755 "$HERE/bin/puqud" /usr/local/bin/puqud
install -Dm755 "$HERE/bin/puqu-watch" /usr/local/bin/puqu-watch

echo "==> 安装 systemd 单元 (开机自启)"
cat > /etc/systemd/system/puqud.service <<UNIT
[Unit]
Description=PUQU 标签打印机守护进程 (独占 USB 设备, 其他程序经 socket 转发)
After=network.target cups.service
Requires=cups.service

[Service]
Type=simple
ExecStart=/usr/local/bin/puqud
Restart=always
RestartSec=3
KillMode=process

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable puqud 2>/dev/null || true
systemctl restart puqud 2>/dev/null || true

echo "==> 安装 udev 规则 (免 sudo 直打)"
install -Dm644 "$HERE/udev/99-puqu-printer.rules" /etc/udev/rules.d/99-puqu-printer.rules
udevadm control --reload-rules || true
udevadm trigger || true

echo "==> 注册 CUPS 打印队列 PUQU"
SERIAL=$(python3 - "$HERE" <<'PY'
import sys, os
sys.path.insert(0, os.path.join(sys.argv[1], "lib"))
try:
    from puqu import discover
    d = discover()
    print(d[0].serial if d else "")
except Exception:
    print("")
PY
)
if [ -n "$SERIAL" ]; then
    lpadmin -p PUQU -v "puqu://$SERIAL" -P /usr/local/share/ppd/PUQU_GB20.ppd \
            -D "PUQU Label Printer" 2>/dev/null || true
    cupsaccept PUQU 2>/dev/null || true
    echo "    队列 PUQU 已建立 (puqu://$SERIAL)"
else
    echo "    未检测到设备, 插入设备后执行: lpadmin -p PUQU -v puqu://<序列号> -P /usr/local/share/ppd/PUQU_GB20.ppd"
fi

echo
echo "安装完成。用法:"
echo "  systemctl status puqud              # 守护进程状态"
echo "  puqu-print connect                  # 实时状态监控"
echo "  python3 ../puqu-app/server/app.py   # 网页标签工作台"
echo "  lp -d PUQU -o media=Label24x18 文件.pdf     # 任意应用打印"
echo "  puqu-print text \"内容\"                     # 命令行打印"
echo "  puqu-print ls                              # 列出打印机"
