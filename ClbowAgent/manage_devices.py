#!/usr/bin/env python3
"""设备-账号绑定管理工具

用法:
    python manage_devices.py list
    python manage_devices.py bind <device_id> <phone> [--nickname 昵称] [--stage primary_school|junior_high]
    python manage_devices.py unbind <device_id>
    python manage_devices.py show <device_id>
    python manage_devices.py account <phone>          # 查看账号绑定的所有设备
    python manage_devices.py clear-session <phone>    # 清空账号对话记忆
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from src.core.device_registry import DeviceAccountStore, mask_phone


def main():
    parser = argparse.ArgumentParser(description="设备-账号绑定管理")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list", help="列出所有绑定设备")

    p_bind = sub.add_parser("bind", help="绑定设备到账号 (一台设备只能绑定一个账号)")
    p_bind.add_argument("device_id")
    p_bind.add_argument("phone")
    p_bind.add_argument("--nickname", default="")
    p_bind.add_argument("--stage", default="", choices=["", "primary_school", "junior_high"])

    p_unbind = sub.add_parser("unbind", help="解绑设备")
    p_unbind.add_argument("device_id")

    p_show = sub.add_parser("show", help="查看设备绑定信息")
    p_show.add_argument("device_id")

    p_acc = sub.add_parser("account", help="查看账号绑定的所有设备")
    p_acc.add_argument("phone")

    p_clear = sub.add_parser("clear-session", help="清空账号对话记忆")
    p_clear.add_argument("phone")

    args = parser.parse_args()
    store = DeviceAccountStore()

    if args.cmd == "list":
        devices = store.list_devices()
        if not devices:
            print("(暂无绑定设备)")
            return
        print(f"共 {len(devices)} 台绑定设备:")
        for d in devices:
            print(f"  设备={d['device_id']}  账号={mask_phone(d['phone'])}  "
                  f"昵称={d['nickname'] or '-'}  学段={d['student_stage'] or '-'}  "
                  f"最近活跃={d['last_active_at']}")

    elif args.cmd == "bind":
        result = store.bind_device(args.device_id, args.phone, args.nickname, args.stage)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if not result.get("ok"):
            sys.exit(1)

    elif args.cmd == "unbind":
        print(json.dumps(store.unbind_device(args.device_id), ensure_ascii=False, indent=2))

    elif args.cmd == "show":
        d = store.get_device(args.device_id)
        print(json.dumps(d, ensure_ascii=False, indent=2) if d else "(该设备未绑定)")

    elif args.cmd == "account":
        devices = store.get_account_devices(args.phone)
        if not devices:
            print(f"账号 {mask_phone(args.phone)} 未绑定任何设备")
            return
        print(f"账号 {mask_phone(args.phone)} 绑定 {len(devices)} 台设备:")
        for d in devices:
            print(f"  设备={d['device_id']}  昵称={d['nickname'] or '-'}  最近活跃={d['last_active_at']}")

    elif args.cmd == "clear-session":
        print(json.dumps(store.clear_account_history(args.phone), ensure_ascii=False, indent=2))

    store.close()


if __name__ == "__main__":
    main()