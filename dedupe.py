#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
dedupe.py — поиск и (по желанию) удаление дублей в IMAP-ящике по Message-ID.

Нужен после переноса: если часть писем успела скопироваться дважды
(например, поток перечитывал диапазон, уже закрытый другим прогоном),
в ящике появляются письма с одинаковым Message-ID.

По умолчанию только показывает отчёт. Удаление — с флагом --apply
(дубли уезжают в корзину сервера, оригиналы не трогаются).

  python dedupe.py --user zakaz@example.ru                 # отчёт
  python dedupe.py --user zakaz@example.ru --apply         # удалить дубли
"""

import argparse
import imaplib
import re
import ssl
from email import message_from_bytes
from email.header import decode_header, make_header

LIST_PAT = re.compile(r'^\(([^)]*)\)\s+"([^"]*)"\s+(.*)$')
MID_PAT = re.compile(rb"message-id:\s*([^\r\n>]*)>?", re.I)


def decode(s):
    try:
        return str(make_header(decode_header(s or "")))
    except Exception:
        return s or ""


def imap_list(M):
    typ, lst = M.list()
    boxes = []
    for item in lst or []:
        m = LIST_PAT.match(item.decode("utf-8", "replace").strip())
        if m:
            boxes.append(m.group(3))
    return boxes


def headers_of(M, box):
    """{uid: (message-id, subject, date)} по всему ящику."""
    typ, data = M.uid("search", None, "ALL")
    if typ != "OK" or not data or not data[0]:
        return {}
    uids = data[0].split()
    out = {}
    CHUNK = 500
    for i in range(0, len(uids), CHUNK):
        batch = b",".join(uids[i:i + CHUNK])
        typ, fetched = M.uid("fetch", batch, "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID SUBJECT DATE)])")
        if typ != "OK":
            continue
        cur_uid = None
        for item in fetched or []:
            if isinstance(item, tuple) and len(item) > 1:
                head = item[0].decode("utf-8", "replace")
                hm = re.search(r"UID (\d+)", head)
                cur_uid = hm.group(1) if hm else cur_uid
                msg = message_from_bytes(item[1])
                mid = (msg["Message-ID"] or "").strip().lower()
                if not mid:
                    m = MID_PAT.search(item[1])
                    mid = m.group(1).decode("utf-8", "replace").strip().lower() if m else ""
                out[cur_uid] = (mid, decode(msg["Subject"]), decode(msg["Date"]))
            elif isinstance(item, bytes):
                hm = re.search(r"UID (\d+)", item.decode("utf-8", "replace"))
                if hm:
                    cur_uid = hm.group(1)
    return out


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--host", default="imap.beget.com")
    p.add_argument("--port", type=int, default=993)
    p.add_argument("--user", required=True)
    p.add_argument("--password")
    p.add_argument("--folders", help="только эти папки, через запятую")
    p.add_argument("--apply", action="store_true", help="удалить найденные дубли")
    args = p.parse_args()

    import getpass
    pw = args.password or getpass.getpass("Пароль IMAP: ")
    M = imaplib.IMAP4_SSL(args.host, args.port, ssl_context=ssl.create_default_context())
    M.login(args.user, pw)

    boxes = imap_list(M)
    if args.folders:
        want = {x.strip() for x in args.folders.split(",")}
        boxes = [b for b in boxes if b in want or b.split(".")[-1] in want]

    total_dupes = 0
    for box in boxes:
        typ, _ = M.select(box, readonly=not args.apply)
        if typ != "OK":
            continue
        hdrs = headers_of(M, box)
        by_mid = {}
        for uid, (mid, subj, date) in hdrs.items():
            if not mid:
                continue
            by_mid.setdefault(mid, []).append(uid)

        dupes = {k: v for k, v in by_mid.items() if len(v) > 1}
        print("\n%s: писем %d, групп дублей %d" % (box, len(hdrs), len(dupes)))
        if not dupes:
            continue
        kill = []
        for mid, uids in sorted(dupes.items(), key=lambda kv: -len(kv[1]))[:15]:
            keep, rest = sorted(uids, key=int)[0], sorted(uids, key=int)[1:]
            subj = hdrs[keep][1]
            print("  %-28s x%d, оставим UID %s" % (subj[:28], len(uids), keep))
            kill.extend(rest)
        if len(dupes) > 15:
            print("  ... и ещё %d групп" % (len(dupes) - 15))
            for uids in dupes.values():
                kill.extend(sorted(uids, key=int)[1:])
        kill = sorted(set(kill), key=int)
        total_dupes += len(kill)
        print("  дублей к удалению: %d" % len(kill))
        if args.apply and kill:
            M.select(box)
            M.uid("store", ",".join(kill), "+FLAGS", "(\\Deleted)")
            print("  помечено удалением, переносим в корзину:",
                  M.expunge()[0])

    print("\nВсего дублей: %d%s" % (total_dupes,
                                    "" if args.apply else "  (для удаления запустите с --apply)"))
    M.logout()


if __name__ == "__main__":
    main()
