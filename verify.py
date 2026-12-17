#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
verify.py — сверка перенесённого: сравнивает количество писем в исходном
ящике (мобильный API Mail.ru) и в целевом IMAP (Beget) по каждой папке.

  python verify.py --login zakaz@example.ru --imap-user zakaz@example.ru
  ... --fix-namespaces      # показать, как папки легли на сервере
"""

import argparse
import getpass
import imaplib
import importlib.util
import os
import re
import ssl
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
LIST_PAT = re.compile(r'^\(([^)]*)\)\s+"([^"]*)"\s+(.*)$')


def load_export():
    spec = importlib.util.spec_from_file_location(
        "mre", os.path.join(HERE, "mailru_aj_export.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--login", required=True, help="ящик-источник")
    p.add_argument("--password", help="пароль источника (или MAILRU_PASSWORD)")
    p.add_argument("--imap-host", default="imap.beget.com")
    p.add_argument("--imap-port", type=int, default=993)
    p.add_argument("--imap-user", required=True)
    p.add_argument("--imap-password", help="или IMAP_PASSWORD")
    p.add_argument("--skip", default="спам,корзина,spam,trash,junk",
                   help="папки-подстроки, которые не переносили — помечаем их пропущенными")
    args = p.parse_args()

    m = load_export()
    c = m.Client(args.login,
                 args.password or os.environ.get("MAILRU_PASSWORD")
                 or getpass.getpass("Пароль источника: "), delay=0.3)
    c.auth()
    src_folders = c.folders()
    paths = m.folder_paths(src_folders)

    pw = args.imap_password or os.environ.get("IMAP_PASSWORD") or getpass.getpass("Пароль IMAP: ")
    M = imaplib.IMAP4_SSL(args.imap_host, args.imap_port,
                          ssl_context=ssl.create_default_context())
    M.login(args.imap_user, pw)

    # имя -> количество на сервере (берём только реально открывающиеся папки)
    server = {}
    for item in M.list()[1] or []:
        mt = LIST_PAT.match(item.decode("utf-8", "replace").strip())
        if not mt:
            continue
        box = mt.group(3)
        try:
            typ, data = M.select(box, readonly=True)
            if typ == "OK":
                server[box] = int(data[0])
        except Exception:
            pass
    M.logout()

    skip = {s.strip().lower() for s in args.skip.split(",") if s.strip()}
    for f in src_folders:
        f["path"] = paths.get(f["id"], f["name"])
    print("%-34s %8s %8s  %s" % ("папка источника", "источник", "сервер", "статус"))
    print("-" * 70)
    total_src = total_dst = 0
    problems = []
    for f in src_folders:
        path = paths[f["id"]]
        low = path.lower()
        expected = int(f.get("total") or 0)
        if any(s in low for s in skip):
            print("%-34s %8d %8s  пропущена по условию" % (path, expected, "-"))
            continue
        box = m.imap_utf7(m.dest_box(f, "INBOX.", ".", _special_from(server)))
        got = server.get(box, 0)
        total_src += expected
        total_dst += got
        if got >= expected:
            mark = "ok"
        else:
            mark = "не хватает %d" % (expected - got)
            problems.append((path, expected, got))
        print("%-34s %8d %8d  %s" % (path, expected, got, mark))

    print("-" * 70)
    print("%-34s %8d %8d" % ("ИТОГО (без пропущенных)", total_src, total_dst))
    if problems:
        print("\nТребует догрузки:")
        for path, exp, got in problems:
            print("  %-32s %d/%d" % (path, got, exp))
    else:
        print("\nВсе папки не меньше источника. Дубли при этом возможны — "
              "проверьте их через dedupe.py")


def _special_from(server):
    """Грубо: находим служебные папки по именам, если флаги не под рукой."""
    out = {}
    for name in server:
        low = name.lower()
        for key, tag in (("sent", "Sent"), ("draft", "Drafts"),
                         ("trash", "Trash"), ("junk", "Junk"),
                         ("отправлен", "Sent"), ("черновик", "Drafts")):
            if key in low:
                out.setdefault(tag, name)
    return out


if __name__ == "__main__":
    main()
