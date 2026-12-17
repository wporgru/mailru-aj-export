#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
mailru_aj_export.py — выгрузка писем из почты Mail.ru / VK WorkSpace через
мобильный API (aj-https.mail.ru) и перенос их в любой IMAP-ящик (Beget и др.).

Почему так: на бесплатном тарифе VK WorkSpace доступ по IMAP/POP3 закрыт, но
официальные приложения Mail.ru продолжают работать через мобильный API, и он
этому скрипту доступен. Проверено на доменном ящике тарифа «С рекламой».

Скрипт только читает: ничего не удаляет, не перемещает и не помечает прочитанным.

Режимы:
  probe  — авторизация, список папок, пара писем (ничего не сохраняет)
  dump   — сохранить письма в .eml локально (страховочный слепок)
  sync   — сразу перенести в IMAP (Beget), сохраняя папки, даты и флаги

Примеры:
  python mailru_aj_export.py probe --login zakaz@example.ru
  python mailru_aj_export.py dump  --login zakaz@example.ru --out eml --limit 20
  python mailru_aj_export.py sync  --login zakaz@example.ru \
      --imap-host imap.beget.com --imap-user zakaz@example.ru

Для возобновления после обрыва передавайте --resume state-<ящик>.json:
прогресс записывается после каждого письма, повторный запуск пропускает готовое.
"""

import argparse
import base64
import getpass
import imaplib
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from email.utils import formatdate

API_HOST = "aj-https.mail.ru"
ATTACH_HOST = "af.attachmail.ru"
USER_AGENT = "mobmail android 11.13.0.29089 ru.mail.mailapp"
DEFAULT_DELAY = 0.5          # пауза между запросами, сек
MAX_MSG_SIZE = 70_000_000    # потолок письма на Beget — 75 МБ, берём с запасом

NESTED_SKIP = {"flags", "headers", "correspondents", "body", "attaches",
               "images", "drafts", "replies", "resend", "templates",
               "collector", "meta", "thumbnails", "editors", "avatars",
               "search_snippet", "custom_tags", "cid_to_url_map", "total",
               "tnef", "href", "snippets"}


# --------------------------------------------------------------------------- #
#  IMAP modified UTF-7 (кириллические имена папок)
# --------------------------------------------------------------------------- #

def imap_utf7(text):
    out, pending = [], []

    def flush():
        if not pending:
            return
        b = base64.b64encode("".join(pending).encode("utf-16-be"))
        out.append("&" + b.decode().replace("+", "-").replace("/", ",").rstrip("=") + "-")
        del pending[:]

    for ch in text:
        if ch == "&":
            flush()
            out.append("&-")
        elif 0x20 <= ord(ch) <= 0x7E:
            flush()
            out.append(ch)
        else:
            pending.append(ch)
    flush()
    return "".join(out)


def redact(node):
    if isinstance(node, dict):
        return {k: ("<скрыто>" if re.search(r"(?i)token|cookie|password", str(k))
                    else redact(v)) for k, v in node.items()}
    if isinstance(node, list):
        return [redact(x) for x in node]
    return node


def dump_json(label, obj, limit=1200):
    txt = json.dumps(redact(obj), ensure_ascii=False)
    print("\n--- %s (%d байт) ---\n%s%s" % (label, len(txt), txt[:limit],
                                            "\n..." if len(txt) > limit else ""))


# --------------------------------------------------------------------------- #
#  Транспорт
# --------------------------------------------------------------------------- #

class Client:
    def __init__(self, login, password, delay=DEFAULT_DELAY, verbose=True):
        self.login = login
        self.password = password
        self.delay = delay
        self.verbose = verbose
        self.token = None
        self.cookies = None
        self._last = 0.0
        self.errors = 0

    def log(self, msg):
        if self.verbose:
            print(msg, flush=True)

    def _throttle(self):
        wait = self.delay - (time.time() - self._last)
        if wait > 0:
            time.sleep(wait)
        self._last = time.time()

    def request(self, method, host, path, params=None, form=None, raw=False, tries=5):
        self._throttle()
        url = "https://%s%s" % (host, path)
        if params:
            url += "?" + urllib.parse.urlencode(params)
        headers = {"User-Agent": USER_AGENT,
                   "Accept": "application/json, text/plain, */*",
                   "Accept-Language": "ru-RU,ru;q=0.9"}
        if self.cookies:
            headers["Cookie"] = self.cookies
        body = None
        if form is not None:
            body = urllib.parse.urlencode(form).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"

        for attempt in range(1, tries + 1):
            req = urllib.request.Request(url, data=body, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=180,
                                            context=ssl.create_default_context()) as r:
                    data = r.read()
                    setc = r.headers.get_all("Set-Cookie")
                    if setc:
                        self.cookies = "; ".join(c.split(";")[0] for c in setc)
                    if raw:
                        return data
                    return json.loads(data.decode("utf-8", "replace"))
            except urllib.error.HTTPError as e:
                snippet = e.read()[:300].decode("utf-8", "replace") if e.fp else ""
                if e.code in (429, 500, 502, 503, 504) and attempt < tries:
                    pause = min(2 ** attempt, 30)
                    self.log("  HTTP %s, повтор через %d с (%s)" % (e.code, pause, path))
                    time.sleep(pause)
                    continue
                self.errors += 1
                raise RuntimeError("HTTP %s на %s: %s" % (e.code, path, snippet))
            except Exception as e:
                if attempt < tries:
                    time.sleep(min(2 ** attempt, 20))
                    continue
                self.errors += 1
                raise
        raise RuntimeError("не выполнен запрос %s" % path)

    # ---- API ---------------------------------------------------------- #

    def auth(self):
        res = self.request("POST", API_HOST, "/cgi-bin/auth",
                           params={"mp": "android", "udid": "mailru_app"},
                           form={"Login": self.login, "Password": self.password,
                                 "oauth2": "1", "useragent": "android", "mobile": "1",
                                 "mob_json": "1", "simple": "1"})
        token = find_key(res, "access_token")
        if not token:
            raise RuntimeError(
                "Мобильная авторизация не вернула access_token. Ответ сервера:\n%s"
                % json.dumps(redact(res), ensure_ascii=False)[:1500])
        self.token = token
        self.log("Авторизация OK.")
        return token

    def _p(self, **kw):
        kw["access_token"] = self.token
        kw.setdefault("mp", "android")
        return kw

    def folders(self):
        res = self.request("GET", API_HOST, "/api/v1/folders", params=self._p())
        out = []
        for f in walk_dicts(res):
            if f.get("id") is not None and (f.get("name") or f.get("title")):
                out.append({"id": str(f["id"]),
                            "name": str(f.get("name") or f.get("title")),
                            "parent": str(f.get("parent", "-1")),
                            "type": str(f.get("type") or "").lower(),
                            "system": bool(f.get("system")),
                            "total": f.get("messages_total") or f.get("found") or 0})
        return out

    def thread_page(self, folder_id, offset=0, limit=200, last_modified=0):
        folders = json.dumps([{"folder": int(folder_id) if str(folder_id).isdigit()
                               else folder_id, "offset": offset,
                               "limit": min(limit, 1000)}], separators=(",", ":"))
        res = self.request("GET", API_HOST, "/api/v1/m/threads/status/smart",
                           params=self._p(folders=folders, last_modified=last_modified))
        body = res.get("body") or {}
        content = body.get("folders_content") or []
        threads, total = [], 0
        for fc in content:
            threads.extend(fc.get("threads") or [])
            total = max(total, fc.get("threads_total") or 0)
        if not threads and not content:
            dump_json("неизвестный ответ status/smart", res, 800)
        return threads, total

    def search_page(self, folder_id, offset=0, limit=500):
        """Полный список писем папки: поиск с пустым запросом по folder.

        Проверено на живом ящике: limit до 500, offset шаговый,
        found.count = размер папки, пересечений страниц нет.
        """
        res = self.request("GET", API_HOST, "/api/v1/messages/search",
                           params=self._p(query="", folder=str(folder_id),
                                          offset=str(offset),
                                          limit=str(min(limit, 500))))
        body = res.get("body") or {}
        items = body.get("messages") or []
        found = (body.get("found") or {}).get("count") or 0
        return items, found

    def message(self, mid):
        res = self.request("GET", API_HOST, "/api/v1/messages/message",
                           params=self._p(id=str(mid), mark_read="false"))
        return res.get("body") or res

    def attachment(self, mid, aid):
        return self.request("GET", ATTACH_HOST, "/cgi-bin/readmsg",
                            params={"access_token": self.token,
                                    "id": "%s;%s" % (mid, aid), "notype": "1"},
                            raw=True)


# --------------------------------------------------------------------------- #
#  Разбор JSON
# --------------------------------------------------------------------------- #

def walk_dicts(node):
    if isinstance(node, dict):
        yield node
        for k, v in node.items():
            if k in NESTED_SKIP and k not in ("body", "flags", "correspondents",
                                              "attaches", "headers"):
                continue
            yield from walk_dicts(v)
    elif isinstance(node, list):
        for v in node:
            yield from walk_dicts(v)


def find_key(node, key):
    for d in walk_dicts(node):
        v = d.get(key)
        if isinstance(v, str) and v:
            return v
    return None


def thread_items(threads):
    """thread -> (id, метаданные). id треда у Mail.ru и есть id письма."""
    out = []
    for th in threads:
        if not isinstance(th, dict):
            continue
        mid = th.get("id") or (th.get("base_message") or {}).get("id")
        if mid is None:
            continue
        meta = th.get("base_message") or th
        out.append((str(mid), meta))
    return out


def persons(x, enc):
    """correspondents -> 'Имя' <addr>, addr2"""
    def one(v):
        if isinstance(v, str):
            return [(None, v)]
        if isinstance(v, dict):
            e = v.get("email") or v.get("address")
            return [(v.get("name"), e)] if e else []
        if isinstance(v, list):
            r = []
            for it in v:
                r.extend(one(it))
            return r
        return []

    parts = []
    for n, e in one(x):
        if n:
            parts.append("%s <%s>" % (enc(str(n)), e))
        elif e:
            parts.append(str(e))
    return ", ".join(parts)


def b64_body(blob):
    return base64.encodebytes(blob).strip() + b"\r\n"


def rfc2231_name(name):
    return "UTF-8''" + urllib.parse.quote(str(name), safe="")


def build_eml(c, mid, msg, want_attachments=True, max_size=MAX_MSG_SIZE):
    """Восстанавливает RFC822 из ответа /api/v1/messages/message."""
    def enc(s):
        return "=?UTF-8?B?%s?=" % base64.b64encode(s.encode("utf-8")).decode()

    corr = msg.get("correspondents") or {}
    hdrs = msg.get("headers") or {}
    body = msg.get("body") or {}
    html = body.get("html") or ""
    text = body.get("text") or ""
    ts = msg.get("date") or int(time.time())
    try:
        ts = int(float(ts))
    except Exception:
        ts = int(time.time())

    lines = [
        ("Date", formatdate(ts, localtime=False, usegmt=True)),
        ("From", persons(corr.get("from"), enc) or c.login),
        ("To", persons(corr.get("to"), enc) or "undisclosed-recipients:;"),
        ("Subject", enc(str(msg.get("subject") or "(без темы)"))),
    ]
    for key in ("Cc", "Bcc", "Reply-To"):
        v = persons(corr.get(key.lower() if key != "Reply-To" else "reply_to"), enc)
        if v:
            lines.append((key, v))
    for key in ("Message-Id", "Message-ID"):
        if hdrs.get(key):
            lines.append(("Message-ID", str(hdrs[key])))
            break
    else:
        lines.append(("Message-ID", "<mr-%s@mailru-aj-export>" % mid))
    for key in ("In-Reply-To", "References", "X-Mailru-Msgtype"):
        if hdrs.get(key):
            lines.append((key, str(hdrs[key])))
    for key, val in hdrs.items():
        if key.startswith("X-") and val and key not in ("X-Mailru-Msgtype",):
            lines.append((key, str(val)[:500]))

    attaches = [a for a in ((msg.get("attaches") or {}).get("list") or [])
                if isinstance(a, dict) and a.get("id")]
    content_parts = []
    if text:
        content_parts.append(("text/plain", str(text).encode("utf-8")))
    if html:
        content_parts.append(("text/html", str(html).encode("utf-8")))
    if not content_parts:
        content_parts.append(("text/plain", b""))

    def part(ctype, blob, extra=None):
        h = ["Content-Type: %s; charset=utf-8" % ctype,
             "Content-Transfer-Encoding: base64"]
        if extra:
            h = extra + h
        return ("\r\n".join(h).encode() + b"\r\n\r\n" + b64_body(blob))

    if not attaches:
        head = ["%s: %s" % (k, v) for k, v in lines]
        head.append("MIME-Version: 1.0")
        if len(content_parts) > 1:
            bnd = "_mralt%s" % re.sub(r"\W", "", mid)[:14]
            head.append('Content-Type: multipart/alternative; boundary="%s"' % bnd)
            blob = b"\r\n".join(l.encode() for l in head) + b"\r\n\r\n"
            for ctype, data in content_parts:
                blob += ("--%s\r\n" % bnd).encode() + part(ctype, data) + b"\r\n"
            blob += ("--%s--\r\n" % bnd).encode()
            return blob
        ctype, data = content_parts[0]
        head.append("Content-Type: %s; charset=utf-8" % ctype)
        head.append("Content-Transfer-Encoding: base64")
        return (b"\r\n".join(l.encode() for l in head) + b"\r\n\r\n" + b64_body(data))

    bnd = "_mrmixed%s" % re.sub(r"\W", "", mid)[:14]
    head = ["%s: %s" % (k, v) for k, v in lines]
    head.append("MIME-Version: 1.0")
    head.append('Content-Type: multipart/mixed; boundary="%s"' % bnd)
    out = b"\r\n".join(l.encode() for l in head) + b"\r\n\r\n"

    if len(content_parts) > 1:
        inner = "_mralt%s" % re.sub(r"\W", "", mid)[:14]
        out += ("--%s\r\nContent-Type: multipart/alternative; boundary=\"%s\"\r\n\r\n"
                % (bnd, inner)).encode()
        for ctype, data in content_parts:
            out += ("--%s\r\n" % inner).encode() + part(ctype, data) + b"\r\n"
        out += ("--%s--\r\n" % inner).encode() + b"\r\n"
    else:
        ctype, data = content_parts[0]
        out += ("--%s\r\n" % bnd).encode() + part(ctype, data) + b"\r\n"

    if want_attachments:
        for a in attaches:
            size = a.get("size") or 0
            try:
                size = int(size)
            except Exception:
                size = 0
            name = a.get("name") or a.get("content_name") or "attachment"
            if size and size > max_size:
                c.log("    пропуск вложения %s: %d байт > лимита" % (name, size))
                continue
            try:
                blob = c.attachment(mid, str(a["id"]))
            except Exception as e:
                c.log("    ! вложение %s не скачано: %s" % (name, e))
                continue
            ctype = a.get("content_type") or "application/octet-stream"
            quoted = enc(str(name)).replace('"', "'")
            fname2231 = rfc2231_name(name)
            ahead = ['Content-Type: %s; name="%s"; name*=%s' % (ctype, quoted, fname2231),
                     'Content-Disposition: attachment; filename="%s"; filename*=%s'
                     % (quoted, fname2231),
                     'Content-Transfer-Encoding: base64']
            out += (("--%s\r\n" % bnd).encode()
                    + "\r\n".join(ahead).encode() + b"\r\n\r\n" + b64_body(blob) + b"\r\n")
    out += ("--%s--\r\n" % bnd).encode()
    return out


def flags_of(msg, meta=None):
    """Флаги ОДНОЙ строкой «(\\Seen ...)»: список imaplib кавычит по элементу,
    и Dovecot отвечает «Invalid characters in keyword»."""
    fl = (msg or {}).get("flags") or (meta or {}).get("flags") or {}
    out = []
    if not fl.get("unread"):
        out.append("\\Seen")
    if fl.get("reply") or fl.get("forward"):
        out.append("\\Answered")
    if fl.get("flagged"):
        out.append("\\Flagged")
    return "(%s)" % " ".join(out) if out else ""


def parse_min_date(s):
    if not s:
        return 0
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%Y.%m.%d"):
        try:
            return int(time.mktime(time.strptime(s, fmt)))
        except ValueError:
            continue
    raise SystemExit("Дату надо давать как ГГГГ-ММ-ДД, а не %r" % s)


def keep_item(meta, args, min_ts):
    """Фильтр по метаданным из списка: письмо ещё не скачиваем."""
    fl = (meta or {}).get("flags") or {}
    if args.skip_newsletters and fl.get("newsletter"):
        return False
    if min_ts:
        try:
            if int((meta or {}).get("date") or 0) < min_ts:
                return False
        except Exception:
            pass
    return True


# --------------------------------------------------------------------------- #
#  Состояние
# --------------------------------------------------------------------------- #

def load_state(path):
    if path and os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                d = json.load(f)
            d.setdefault("done", {})
            return d
        except Exception:
            pass
    return {"done": {}}


def save_state(path, st):
    if not path:
        return
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f)
    os.replace(tmp, path)


def folder_paths(folders):
    """'Родитель/Потомок' по полю parent; системные корневые — просто имя."""
    by_id = {f["id"]: f for f in folders}

    def path(f, guard=0):
        name = f["name"]
        p = f.get("parent", "-1")
        if guard > 6 or p in (None, "-1", "") or p not in by_id:
            return name
        return "%s/%s" % (path(by_id[p], guard + 1), name)

    return {f["id"]: path(f) for f in folders}


SPECIAL_BY_TYPE = {"sent": "Sent", "drafts": "Drafts", "queue": "Drafts",
                   "trash": "Trash", "junk": "Junk", "spam": "Junk"}
SPECIAL_BY_RU = {"отправленные": "Sent", "черновики": "Drafts", "корзина": "Trash",
                 "удалённые": "Trash", "спам": "Junk", "нежелательная": "Junk",
                 "шаблоны": "Drafts"}


def imap_layout(M):
    r"""(prefix, delim, special, existing) — как у сервера устроены папки.

    Dovecot на Beget держит почту в личной области 'INBOX.' с разделителем '.'
    и уже имеет служебные \Sent, \Drafts, \Junk, \Trash — в них и кладём
    соответствующие письма, вместо дублей с русскими именами.
    """
    prefix, delim = "INBOX.", "."
    try:
        typ, ns = M.namespace()
        if typ == "OK" and ns and ns[0] and isinstance(ns[0][0], (list, tuple)):
            p, d = ns[0][0][0], ns[0][0][1]
            prefix = (p.decode() if isinstance(p, bytes) else p) or prefix
            delim = (d.decode() if isinstance(d, bytes) else d) or delim
    except Exception:
        pass

    special, existing = {}, set()
    try:
        typ, lst = M.list()
    except Exception:
        lst = []
    # ответ выглядит как: (\HasNoChildren \Sent) "." INBOX.Sent — внутри скобок
    # тоже пробелы, поэтому разбираем регуляркой, а не split()
    pat = re.compile(r'^\(([^)]*)\)\s+"([^"]*)"\s+(.*)$')
    for item in lst or []:
        try:
            s = item.decode("utf-8", "replace").strip()
        except Exception:
            continue
        m = pat.match(s)
        if not m:
            continue
        attrs, _d, name = m.group(1), m.group(2), m.group(3).strip('"')
        existing.add(name)
        for a in attrs.split():
            key = a.lstrip("\\").title()
            if key in ("Sent", "Drafts", "Trash", "Junk", "All"):
                special[key] = name
    return prefix, (delim or "."), special, existing


def dest_box(f, prefix, delim, special):
    path = f["path"]
    if f.get("id") == "0" or f.get("type") == "inbox" or path.lower() in ("входящие", "inbox"):
        return "INBOX"
    leaf = path.split("/")[-1].lower()
    want = SPECIAL_BY_TYPE.get(f.get("type") or "") or SPECIAL_BY_RU.get(leaf)
    if want and want in special:
        return special[want]
    return prefix + path.replace("/", delim)


# --------------------------------------------------------------------------- #
#  Команды
# --------------------------------------------------------------------------- #

def pick_folders(c, args):
    fs = c.folders()
    paths = folder_paths(fs)
    for f in fs:
        f["path"] = paths.get(f["id"], f["name"])
    if args.folders:
        want = {x.strip() for x in args.folders.split(",")}
        fs = [f for f in fs if f["id"] in want or f["path"] in want or f["name"] in want]
    if args.skip_folders:
        skip = {x.strip().lower() for x in args.skip_folders.split(",")}
        fs = [f for f in fs
              if not any(s in f["path"].lower() for s in skip)]
    return fs


def enumerate_folder(c, fid, fname, args, st, on_item):
    """Обходит все письма папки.

    Основной способ — поиск с пустым запросом: он перечисляет именно письма
    и корректно пагинируется offset'ом (проверено на ящике в 8525 писем).
    Запасной — треды status/smart: там на страницу приходится по одному id,
    а письма внутри переписки могут теряться, поэтому он только fallback.
    """
    page = max(1, min(args.page, 500))
    seen = 0
    offset = getattr(args, "start_offset", 0) or 0
    stop_at = getattr(args, "max_offset", 0) or 0
    search_ok = True
    while search_ok:
        if stop_at and offset >= stop_at:
            return seen
        try:
            items, total = c.search_page(fid, offset, page)
        except Exception as e:
            c.log("  ! %s: поиск не сработал (%s), переходу на треды" % (fname, offset, e))
            search_ok = False
            break
        if not items:
            break
        pos = offset
        for it in items:
            if stop_at and pos >= stop_at:
                return seen
            pos += 1
            mid = it.get("id")
            if mid is None:
                continue
            if args.limit and seen >= args.limit:
                return seen
            on_item(str(mid), it)
            seen += 1
        offset += len(items)
        if stop_at and offset >= stop_at:
            return seen
        if total and offset >= total:
            return seen
        if len(items) < page:
            return seen

    if seen:
        return seen

    offset = 0
    while True:
        try:
            threads, total = c.thread_page(fid, offset, page)
        except Exception as e:
            c.log("  ! %s: листание тредов остановлено на offset=%d (%s)" % (fname, offset, e))
            return seen
        items = thread_items(threads)
        if not items:
            return seen
        for mid, meta in items:
            if args.limit and seen >= args.limit:
                return seen
            on_item(mid, meta)
            seen += 1
        offset += len(items)
        if total and offset >= total:
            return seen
        if len(items) < page:
            return seen


def cmd_probe(c, args):
    c.auth()
    fs = c.folders()
    paths = folder_paths(fs)
    print("Папок: %d" % len(fs))
    for f in fs:
        print("  id=%-7s %-28s писем=%s" % (f["id"], paths.get(f["id"], f["name"]),
                                            f.get("total")))
    fid = args.raw_folder or (fs[0]["id"] if fs else "0")
    items, found = c.search_page(fid, 0, 3)
    print("\nПапка %s: всего писем %s, получено %d" % (fid, found, len(items)))
    for it in items[:3]:
        print("  id=%s date=%s subject=%r" % (it.get("id"), it.get("date"),
                                              it.get("subject")))
    if items:
        msg = c.message(str(items[0]["id"]))
        print("\nПолное письмо: ключи %s" % sorted(msg)[:18])
        eml = build_eml(c, str(items[0]["id"]), msg, want_attachments=False)
        print("Размер .eml без вложений: %d байт" % len(eml))
        print(eml[:600].decode("utf-8", "replace"))


def cmd_dump(c, args):
    c.auth()
    out = args.out or "eml"
    os.makedirs(out, exist_ok=True)
    st = load_state(args.resume)
    min_ts = parse_min_date(args.min_date)
    n = skipped = 0
    targets = pick_folders(c, args)
    if not targets:
        sys.exit("Не найдено ни одной папки — проверьте --folders (см. режим probe).")
    for f in targets:
        box = f["path"]
        target = os.path.join(out, re.sub(r"[^\w.\-]+", "_", box))
        os.makedirs(target, exist_ok=True)

        def handle(mid, meta, target=target):
            nonlocal n, skipped
            if mid in st["done"]:
                skipped += 1
                return
            if not keep_item(meta, args, min_ts):
                st["done"][mid] = 0
                skipped += 1
                return
            try:
                msg = c.message(mid)
                eml = build_eml(c, mid, msg,
                                want_attachments=not args.no_attachments,
                                max_size=args.max_size)
            except Exception as e:
                c.log("  ! письмо %s: %s" % (mid, e))
                return
            path = os.path.join(target, "%s.eml" % mid)
            with open(path, "wb") as fh:
                fh.write(eml)
            st["done"][mid] = len(eml)
            n += 1
            if n % 50 == 0:
                save_state(args.resume, st)
                c.log("  сохранено %d (пропущено %d)" % (n, skipped))

        cnt = enumerate_folder(c, f["id"], box, args, st, handle)
        print("папка %s: обработано %d" % (box, cnt))
    save_state(args.resume, st)
    print("\nГотово: файлов %d, пропущено ранее сделанных %d, ошибок %d" %
          (n, skipped, c.errors))


def cmd_sync(c, args):
    if not args.imap_user:
        sys.exit("Для sync нужен --imap-user")
    c.auth()
    targets = pick_folders(c, args)
    if not targets:
        sys.exit("Не найдено ни одной папки для переноса — проверьте --folders "
                 "и что ящик вообще доступен (см. режим probe).")
    imap_pw = (args.password_imap or os.environ.get("IMAP_PASSWORD")
               or getpass.getpass("Пароль IMAP получателя: "))
    print("Подключение к %s:%s" % (args.imap_host, args.imap_port))
    M = imaplib.IMAP4_SSL(args.imap_host, args.imap_port,
                          ssl_context=ssl.create_default_context())
    M.login(args.imap_user, imap_pw)
    prefix, delim, special, have = imap_layout(M)
    print("личная область: %r, разделитель %r, служебные: %s" %
          (prefix, delim, ", ".join("%s=%s" % kv for kv in sorted(special.items())) or "нет"))

    st = load_state(args.resume)
    min_ts = parse_min_date(args.min_date)
    n = skipped = failed = 0
    for f in targets:
        box_path = f["path"]
        box = imap_utf7(dest_box(f, prefix, delim, special))
        if box != "INBOX" and box not in have:
            try:
                typ, res = M.create(box)
                if typ != "OK":
                    c.log("  ! не удалось создать папку %s: %s" % (box_path, res))
                    continue
                have.add(box)
                print("создана папка %s" % box_path)
            except Exception as e:
                c.log("  ! не удалось создать папку %s: %s" % (box_path, e))
                continue

        def handle(mid, meta, box=box, box_path=box_path):
            nonlocal n, skipped, failed
            if mid in st["done"]:
                skipped += 1
                return
            if not keep_item(meta, args, min_ts):
                st["done"][mid] = 0
                skipped += 1
                return
            try:
                msg = c.message(mid)
                eml = build_eml(c, mid, msg,
                                want_attachments=not args.no_attachments,
                                max_size=args.max_size)
            except Exception as e:
                c.log("  ! письмо %s пропущено: %s" % (mid, e))
                failed += 1
                return
            ts = msg.get("date") or meta.get("date") or time.time()
            # Python 3.14 imaplib принимает только число/tuple: строка -> «date_time
            # not of a known type», поэтому отдаём epoch и позволяем серверу
            # отформатировать INTERNALDATE самому.
            internal = float(ts)
            for attempt in (1, 2):
                try:
                    typ, res = M.append(box, flags_of(msg, meta), internal, eml)
                    if typ == "OK":
                        break
                    raise RuntimeError(str(res))
                except Exception as e:
                    if attempt == 2:
                        c.log("  ! APPEND %s не удался: %s" % (mid, e))
                        failed += 1
                        return
                    try:
                        eml = build_eml(c, mid, msg, want_attachments=False,
                                        max_size=args.max_size)
                    except Exception:
                        return

            st["done"][mid] = len(eml)
            n += 1
            if n % 10 == 0:
                save_state(args.resume, st)
                c.log("  перенесено %d (пропущено %d, ошибок %d)" % (n, skipped, failed))

        cnt = enumerate_folder(c, f["id"], box_path, args, st, handle)
        save_state(args.resume, st)
        print("папка %s: просмотрено %d писем" % (box_path, cnt))
    save_state(args.resume, st)
    M.logout()
    print("\nПеренесено: %d, уже было: %d, с ошибками: %d, ошибок сети: %d"
          % (n, skipped, failed, c.errors))


# --------------------------------------------------------------------------- #

def main():
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("mode", choices=["probe", "dump", "sync"])
    p.add_argument("--login", required=True, help="адрес ящика")
    p.add_argument("--password", help="если не указан — спросит")
    p.add_argument("--delay", type=float, default=DEFAULT_DELAY)
    p.add_argument("--folders", help="выбрать папки: id или имена через запятую")
    p.add_argument("--skip-folders", default="спам,spam,корзина,trash,удалённые",
                   help="не переносить эти папки (подстроки, через запятую)")
    p.add_argument("--limit", type=int, default=0, help="максимум писем на папку")
    p.add_argument("--start-offset", type=int, default=0,
                   help="начать обход папки с этого offset (для параллельных процессов)")
    p.add_argument("--max-offset", type=int, default=0,
                   help="остановить обход на этом offset (0 = до конца)")
    p.add_argument("--page", type=int, default=200)
    p.add_argument("--no-attachments", action="store_true")
    p.add_argument("--min-date", help="не переносить письма раньше даты, напр. 2023-01-01")
    p.add_argument("--skip-newsletters", action="store_true",
                   help="не переносить письма с флагом «рассылка»")
    p.add_argument("--max-size", type=int, default=MAX_MSG_SIZE,
                   help="не скачивать вложения больше этого размера, байт")
    p.add_argument("--out", help="куда писать .eml (режим dump)")
    p.add_argument("--resume", default="state.json")
    p.add_argument("--imap-host", default="imap.beget.com")
    p.add_argument("--imap-port", type=int, default=993)
    p.add_argument("--imap-user")
    p.add_argument("--imap-password", dest="password_imap")
    p.add_argument("--raw-folder", help="папка для probe")
    args = p.parse_args()

    pw = (args.password or os.environ.get("MAILRU_PASSWORD")
          or getpass.getpass("Пароль от %s: " % args.login))
    c = Client(args.login, pw, delay=args.delay)
    try:
        {"probe": cmd_probe, "dump": cmd_dump, "sync": cmd_sync}[args.mode](c, args)
    except KeyboardInterrupt:
        print("\nПрервано. Прогресс в %s — перезапустите, продолжит." % args.resume)


if __name__ == "__main__":
    main()
