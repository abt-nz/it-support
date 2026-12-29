# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Scratch measurement (not for merge): the screen OCR of two refs side by side on held-out drawn pictures."""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
import os
import random
import statistics
import subprocess
import sys
import tempfile
import time
from collections import Counter, defaultdict
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

sys.path.insert(0, "server/src")
import it_support  # noqa: E402,F401

LANG = "eng+rus"
REFS = {"old": "origin/main", "new": "origin/it-support_wt3/ocr-lost-text"}
PATH = "server/src/it_support/findtext.py"


def load(tag, tmp):
    src = subprocess.run(["git", "show", f"{REFS[tag]}:{PATH}"], check=True, capture_output=True).stdout
    f = Path(tmp) / f"findtext_{tag}.py"
    f.write_bytes(src)
    name = f"it_support.findtext_{tag}"
    spec = importlib.util.spec_from_file_location(name, f)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


# ------------------------------------------------------------------ fonts
ALL_FONTS = list(Path(os.environ.get("PROBE_FONTS", "/usr/share/fonts")).rglob("*.[to]tf"))
NAMES = {
    "lib": ["LiberationSans-Regular.ttf"], "serif": ["LiberationSerif-Regular.ttf"], "libb": ["LiberationSans-Bold.ttf"],
    "carlito": ["Carlito-Regular.ttf"], "roboto": ["Roboto-Regular.ttf"], "noto": ["NotoSans-Regular.ttf"],
    "ubuntu": ["Ubuntu-R.ttf", "Ubuntu[wdth,wght].ttf"], "mlib": ["LiberationMono-Regular.ttf"],
    "mnoto": ["NotoSansMono-Regular.ttf", "NotoMono-Regular.ttf"], "mubuntu": ["UbuntuMono-R.ttf", "UbuntuMono[wght].ttf"],
    "mdv": ["DejaVuSansMono.ttf"],
}


def font(key, size):
    for n in NAMES[key]:
        for p in ALL_FONTS:
            if p.name == n:
                return ImageFont.truetype(str(p), size)
    raise SystemExit(f"font {key} {NAMES[key]} not found")


# ------------------------------------------------------------------ drawing
class Pic:
    def __init__(self, group, name, w, h, bg):
        self.group, self.name = group, f"{group}:{name}"
        self.img = Image.new("RGB", (w, h), bg)
        self.d = ImageDraw.Draw(self.img)
        self.items = []   # one list of (word, x0, x1, y_mid, size) per drawn string
        self.zones = []   # drawn punctuation runs and icons: a wordless row there is not junk

    def text(self, x, y_mid, s, f, fg):
        asc, desc = f.getmetrics()
        self.d.text((x, round(y_mid - (asc + desc) / 2)), s, font=f, fill=fg)
        pos, item = 0, []
        for word in s.split():
            i = s.index(word, pos)
            pos = i + len(word)
            x0, x1 = x + f.getlength(s[:i]), x + f.getlength(s[:pos])
            if norm(word):
                item.append((word, x0, x1, y_mid, f.size))
            else:
                self.zones.append((x0, y_mid - f.size / 2, x1, y_mid + f.size / 2))
        if item:
            self.items.append(item)
        return f.getlength(s)

    def button(self, x, y_mid, s, f, bg, fg, border=None, pad=12):
        w = round(f.getlength(s)) + 2 * pad
        h = round(f.size * 1.9)
        self.d.rounded_rectangle([x, y_mid - h / 2, x + w, y_mid + h / 2], radius=5, fill=bg, outline=border)
        self.text(x + pad, y_mid, s, f, fg)
        return w


def norm(s):
    return NORM(s)


EN = ["Invoice overview for the quarter", "Export selected records", "Retention period is ninety days", "Connection refused by remote host",
      "Update available for your device", "Choose a backup destination", "Printer queue has three jobs", "Sign out of all sessions",
      "Allow notifications from this site", "Disk space is running low", "Restart required to finish setup", "Enter the recovery key",
      "Shared folders and permissions", "Monthly usage report", "Unable to verify the certificate", "Proxy settings were changed",
      "Add another member", "Last modified yesterday at noon", "Keep my current layout", "Archive older messages"]
RU = ["Настройки учётной записи", "Сохранить изменения", "Срок действия пароля истекает", "Не удалось подключиться к серверу",
      "Добавить нового сотрудника", "Очередь печати пуста", "Выберите папку для резервной копии", "Требуется перезагрузка компьютера",
      "Отчёт за прошлый месяц", "Разрешить уведомления", "Недостаточно места на диске", "Войти под другим именем",
      "Обновление установлено успешно", "Проверьте сетевой кабель", "Закрыть все вкладки", "Удалить выбранные файлы"]
MIX = ["Откройте меню Settings и выберите Network", "Файл report.xlsx не найден", "Ошибка Windows Update код 80070057",
       "Подключение VPN разорвано", "Пароль для Outlook устарел", "Нажмите кнопку Apply чтобы сохранить",
       "Принтер HP LaserJet не отвечает", "Диск C заполнен на 97 процентов", "Служба Print Spooler остановлена",
       "Teams не запускается после обновления", "Скопируйте token из Admin Console", "Сертификат SSL просрочен"]
BTN = ["Apply", "Discard", "Continue", "Remove", "Retry now", "Browse", "Sign in", "Next step", "Save draft", "Отмена", "Готово", "Повторить"]


def g_fonts(rng):
    for f in ("lib", "carlito", "roboto", "ubuntu", "noto", "serif"):
        for size in (12, 13, 18, 24, 32):
            lh = round(size * 2.2)
            p = Pic("fonts_sizes", f"{f}{size}", 1000, 8 * lh + 40, "#ffffff")
            fo = font(f, size)
            for i, s in enumerate(rng.sample(EN, 6)):
                p.text(24, 30 + i * lh, s, fo, "#1b1b1b" if i % 3 else "#505050")
            x = 24
            for b in rng.sample(BTN[:9], 3):
                x += p.button(x, 30 + 6.5 * lh, b, fo, "#f0f0f0", "#111111", "#8a8a8a") + 30
            yield p


THEMES = [("solar", "#002b36", "#93a1a1", "#073642", "#268bd2"), ("nord", "#2e3440", "#d8dee9", "#3b4252", "#88c0d0"),
          ("dracula", "#282a36", "#f8f8f2", "#44475a", "#bd93f9"), ("black", "#000000", "#ffffff", "#1a1a1a", "#ffd400"),
          ("sepia", "#f4ecd8", "#5b4636", "#e8dcc0", "#a0522d"), ("slate", "#eceff4", "#2e3440", "#d8dee9", "#2e7d32")]


def g_themes(rng):
    for name, bg, fg, panel, accent in THEMES:
        for f, size in (("lib", 13), ("roboto", 18), ("noto", 15)):
            p = Pic("themes", f"{name}-{f}{size}", 1100, 460, bg)
            fo = font(f, size)
            p.d.rectangle([0, 0, 1099, 60], fill=panel)
            x = 24
            for t in ("Dashboard", "Devices", "Policies", "Audit"):
                x += p.text(x, 30, t, fo, fg) + 48
            p.d.line([24, 55, 24 + fo.getlength("Dashboard"), 55], fill=accent, width=3)
            for i, s in enumerate(rng.sample(EN, 5)):
                p.text(24, 100 + i * 48, s, fo, fg)
                p.text(520, 100 + i * 48, rng.choice(EN).split()[0] + " details", fo, accent)
            x = 24
            on = "#000000" if sum(Image.new("RGB", (1, 1), accent).getpixel((0, 0))) > 380 else "#ffffff"
            for i, b in enumerate(rng.sample(BTN[:9], 4)):
                x += p.button(x, 380, b, fo, accent if i % 2 == 0 else panel, on if i % 2 == 0 else fg) + 24
            yield p


def g_russian(rng):
    for k, (f, size) in enumerate((("lib", 12), ("lib", 18), ("carlito", 13), ("carlito", 24), ("roboto", 13), ("roboto", 18),
                                   ("ubuntu", 12), ("ubuntu", 24), ("noto", 13), ("noto", 32), ("serif", 18), ("serif", 13))):
        dark = k % 3 == 2
        bg, fg = ("#202124", "#e8eaed") if dark else ("#ffffff", "#202124")
        lh = round(size * 2.3)
        p = Pic("russian", f"{f}{size}-{'dark' if dark else 'light'}", 1100, 8 * lh + 40, bg)
        fo = font(f, size)
        for i, s in enumerate(rng.sample(RU, 6)):
            p.text(24, 30 + i * lh, s, fo, fg)
        x = 24
        for b in ("Отмена", "Готово", "Повторить"):
            x += p.button(x, 30 + 6.5 * lh, b, fo, "#1a73e8", "#ffffff") + 24
        yield p


def g_mixed(rng):
    for k, (f, size) in enumerate((("lib", 13), ("lib", 18), ("carlito", 12), ("carlito", 18), ("roboto", 12), ("roboto", 24),
                                   ("ubuntu", 13), ("ubuntu", 18), ("noto", 12), ("noto", 18), ("serif", 24), ("lib", 32))):
        dark = k % 4 == 3
        bg, fg = ("#1f2430", "#dfe3ea") if dark else ("#fafafa", "#111111")
        lh = round(size * 2.3)
        p = Pic("mixed", f"{f}{size}-{'dark' if dark else 'light'}", 1200, 7 * lh + 30, bg)
        fo = font(f, size)
        for i, s in enumerate(rng.sample(MIX, 7)):
            p.text(20, 30 + i * lh, s, fo, fg)
        yield p


def g_tables(rng):
    names = ["Walker", "Ortega", "Nakamura", "Petrova", "Lindqvist", "Okafor", "Moreau", "Haddad", "Смирнова", "Ковальчук"]
    stat = ["Active", "Blocked", "Pending", "Expired", "Offline", "Ready", "Да", "Нет"]
    for k, (f, size) in enumerate((("lib", 12), ("lib", 13), ("carlito", 13), ("carlito", 18), ("roboto", 12), ("roboto", 18),
                                   ("noto", 13), ("ubuntu", 18), ("lib", 24), ("noto", 12), ("roboto", 24), ("ubuntu", 13))):
        dark = k % 4 == 1
        bg, fg, grid, head = (("#181a1b", "#d8d4cf", "#4a4f52", "#2b2f31") if dark
                              else ("#ffffff", "#1a1a1a", "#b0b0b0" if k % 2 else "#000000", "#e4e9f0"))
        rh = round(size * 2.1)
        cols = [round(size * c) for c in (0, 3.5, 13, 21, 29, 37)]
        p = Pic("tables", f"{f}{size}-{k}", cols[-1] + 40, rh * 9 + 40, bg)
        fo = font(f, size)
        p.d.rectangle([20, 20, 20 + cols[-1], 20 + rh], fill=head)
        rows = [["No", "Surname", "Status", "Logins", "Quota"]]
        for i in range(8):
            rows.append([str(101 + i * 7), rng.choice(names), rng.choice(stat), str(rng.randint(10, 999)), f"{rng.randint(1, 99)}.{rng.randint(0, 9)} GB"])
        for i, row in enumerate(rows):
            for j, cell in enumerate(row):
                p.text(20 + cols[j] + 7, 20 + rh * i + rh / 2, cell, fo, fg)
        for i in range(10):
            p.d.line([20, 20 + rh * i, 20 + cols[-1], 20 + rh * i], fill=grid)
        for c in cols:
            p.d.line([20 + c, 20, 20 + c, 20 + rh * 9], fill=grid)
        yield p


def g_terminal(rng):
    body = ["$ systemctl status nginx", "active (running) since Monday", "---------------------------------------------",
            "Name: ________  Surname: ____________", "drwxr-xr-x 4 root root 4096 backup", "error: cannot open lockfile /var/run/agent.pid",
            "---- summary ---- total 42 failed 3 ----", "PING gateway 56 bytes of data", "______________________________________________",
            "PS C:\\Windows> Get-Service Spooler", "Status   Name     DisplayName", "------   ----     -----------",
            "Stopped  Spooler  Print Spooler", "Sign here: __________ Date: ______", "retrying in 5 seconds ____ done"]
    for k, (f, size) in enumerate((("mlib", 12), ("mlib", 13), ("mlib", 18), ("mnoto", 13), ("mnoto", 18), ("mubuntu", 13),
                                   ("mubuntu", 18), ("mubuntu", 24), ("mdv", 12), ("mdv", 13))):
        light = k % 5 == 4
        bg, fg = ("#ffffff", "#111111") if light else (("#0c0c0c", "#cccccc") if k % 2 else ("#300a24", "#eeeeec"))
        lh = round(size * 1.5)
        p = Pic("terminal", f"{f}{size}", 900, lh * len(body) + 30, bg)
        fo = font(f, size)
        for i, s in enumerate(body):
            p.text(12, 20 + i * lh, s, fo, "#4ec94e" if i == 0 and not light else fg)
        yield p


def g_headings(rng):
    heads = ["Account recovery", "Network Status", "Storage almost full", "Безопасность входа", "HELP DESK PORTAL", "Billing history",
             "Ошибка установки", "Welcome back", "TOTAL 1475", "Little things matter", "Initial Kit Fill", "Параметры печати"]
    k = 0
    for f in ("lib", "roboto", "ubuntu", "noto", "libb", "carlito"):
        for size in (32, 44, 60):
            dark = k % 3 == 1
            k += 1
            bg, fg = ("#14213d", "#ffffff") if dark else ("#ffffff", "#101828")
            p = Pic("headings", f"{f}{size}", 1100, size * 9, bg)
            body = font("lib" if f == "libb" else f, 14)
            a, b, c = rng.sample(heads, 3)
            for i, h in enumerate((a, b, c)):
                y = size + i * size * 2.6
                p.text(32, y, h, font(f, size), fg)
                p.text(32, y + size * 1.1, rng.choice(EN), body, "#9aa4b2" if dark else "#475467")
            yield p


def g_selected(rng):
    rows = ["Quarterly budget.xlsx", "Meeting notes", "Vacation request form", "Server inventory", "Шаблон договора", "Onboarding checklist",
            "Network diagram", "Список оборудования", "Password policy", "Release schedule", "Фото пропуска", "Contracts 2025"]
    k = 0
    for f in ("lib", "carlito", "roboto", "noto", "ubuntu"):
        for size, sel, selfg in ((13, "#0078d7", "#ffffff"), (18, "#cce8ff", "#000000"), (12, "#6b2fbf", "#ffffff")):
            dark = k % 4 == 2
            k += 1
            bg, fg = ("#1e1e1e", "#d0d0d0") if dark else ("#ffffff", "#111111")
            rh = round(size * 2)
            p = Pic("selected", f"{f}{size}-{sel[1:]}", 800, rh * 10 + 30, bg)
            fo = font(f, size)
            chosen = set(rng.sample(range(10), 3))
            for i, s in enumerate(rng.sample(rows, 10)):
                y = 15 + i * rh
                if i in chosen:
                    p.d.rectangle([8, y, 791, y + rh - 2], fill=sel)
                p.text(24, y + rh / 2, s, fo, selfg if i in chosen else fg)
                p.text(520, y + rh / 2, f"{rng.randint(2, 940)} KB", fo, selfg if i in chosen else fg)
            yield p


def icon(p, kind, x, y, s, col):
    d, r = p.d, s / 2
    if kind == 0:
        d.rectangle([x, y - r + 3, x + s, y + r], fill="#e8b339")
        d.rectangle([x, y - r, x + r, y - r + 4], fill="#e8b339")
    elif kind == 1:
        d.ellipse([x, y - r, x + s, y + r], outline=col, width=2)
        d.ellipse([x + r - 2, y - 2, x + r + 2, y + 2], fill=col)
    elif kind == 2:
        d.rectangle([x, y - r, x + s, y + r], outline=col, width=1)
        d.line([x + 3, y, x + r - 1, y + r - 3, x + s - 3, y - r + 3], fill=col, width=2)
    elif kind == 3:
        d.polygon([(x + r, y - r), (x + s, y + r), (x, y + r)], fill="#f59e0b")
        d.line([x + r, y - r + 5, x + r, y + 2], fill="#000000", width=2)
    elif kind == 4:
        d.ellipse([x, y - r, x + s * 0.7, y - r + s * 0.7], outline=col, width=2)
        d.line([x + s * 0.6, y - r + s * 0.6, x + s, y + r], fill=col, width=3)
    elif kind == 5:
        d.rounded_rectangle([x, y - r, x + s, y + r], radius=4, fill="#2563eb")
        d.line([x + 4, y, x + s - 4, y], fill="#ffffff", width=2)
    else:
        for i in (-1, 0, 1):
            d.line([x, y + i * s / 3, x + s, y + i * s / 3], fill=col, width=2)
    p.zones.append((x - 2, y - r - 2, x + s + 2, y + r + 2))


def g_icons(rng):
    labels = ["Downloads", "Settings", "Remember me", "Warning details", "Search mail", "Open ticket", "Menu", "Документы", "Корзина",
              "Trash", "Inbox", "Printers", "Send logs", "Lock screen"]
    for k, (f, size) in enumerate((("lib", 12), ("lib", 13), ("carlito", 13), ("carlito", 18), ("roboto", 13), ("roboto", 24),
                                   ("noto", 12), ("noto", 18), ("ubuntu", 13), ("ubuntu", 18), ("serif", 13), ("lib", 32))):
        dark = k % 3 == 1
        bg, fg = ("#222831", "#eeeeee") if dark else ("#f7f7f7", "#222222")
        rh = round(size * 2.4)
        p = Pic("icons", f"{f}{size}", 900, rh * 7 + 30, bg)
        fo = font(f, size)
        s = round(size * 1.15)
        for i, t in enumerate(rng.sample(labels, 14)):
            x, y = 20 + (i % 2) * 440, 25 + (i // 2) * rh
            icon(p, (i + k) % 7, x, y, s, fg)
            p.text(x + s + 8, y, t, fo, fg)
        yield p


def noisy(w, h, rng, strength):
    small = Image.frombytes("RGB", (w // 40 + 1, h // 40 + 1), rng.randbytes((w // 40 + 1) * (h // 40 + 1) * 3)).resize((w, h), Image.BICUBIC)
    grain = Image.frombytes("L", (w, h), rng.randbytes(w * h)).filter(ImageFilter.GaussianBlur(0.7)).convert("RGB")
    base = Image.blend(Image.new("RGB", (w, h), "#506070"), small, strength)
    return Image.blend(base, grain, 0.18)


def g_backgrounds(rng):
    for k, (f, size) in enumerate((("lib", 13), ("lib", 18), ("roboto", 24), ("carlito", 18), ("noto", 13), ("ubuntu", 18),
                                   ("roboto", 13), ("lib", 32))):
        for kind in ("gradient", "photo"):
            w, h = 1000, max(420, size * 16)
            if kind == "gradient":
                a, b = [("#0f2027", "#2c5364"), ("#ff9a9e", "#fad0c4"), ("#1d2671", "#c33764"), ("#e0eafc", "#cfdef3")][k % 4]
                light = k % 4 in (1, 3)
                mask = Image.linear_gradient("L").rotate(90 if k % 2 else 0).resize((w, h))
                img = Image.composite(Image.new("RGB", (w, h), b), Image.new("RGB", (w, h), a), mask)
            else:
                light = False
                img = noisy(w, h, rng, 0.55)
            p = Pic("backgrounds", f"{kind}-{f}{size}", w, h, "#000000")
            p.img, p.d = img, ImageDraw.Draw(img)
            fo = font(f, size)
            fg = "#111111" if light else "#ffffff"
            for i, s in enumerate(rng.sample(EN, 4) + rng.sample(RU, 2)):
                p.text(30, 40 + i * size * 2.3, s, fo, fg)
            p.button(30, h - size * 1.5, rng.choice(BTN), fo, "#ffffff", "#000000")
            yield p


def page(group, name, rng, w, h, f, size, dark_side):
    p = Pic(group, name, w, h, "#ffffff")
    k = size / 14
    fo, big, small = font(f, size), font(f, round(size * 1.8)), font(f, round(size * 0.9))
    top, side = round(56 * k), round(260 * k)
    p.d.rectangle([0, 0, w, top], fill="#24292f")
    x = 20
    for t in ("Support Console", "Devices", "Requests", "Recordings", "Журнал", "Administration"):
        x += p.text(x, top / 2, t, fo, "#ffffff") + 40 * k
    sbg, sfg = ("#2b2d31", "#c9cbd0") if dark_side else ("#f1f3f5", "#2b2d31")
    p.d.rectangle([0, top, side, h], fill=sbg)
    items = ["All computers", "Online now", "Needs attention", "Бухгалтерия", "Warehouse", "Reception", "Remote staff", "Склад",
             "Archived", "Saved filters", "Updates", "Licences", "Printers", "Отдел продаж"]
    y = top + 30 * k
    for i, t in enumerate(items):
        if y > h - 20 * k:
            break
        if i == 2:
            p.d.rectangle([0, y - 17 * k, side, y + 17 * k], fill="#0969da")
        icon(p, i % 7, 16, y, round(15 * k), "#ffffff" if i == 2 else sfg)
        p.text(16 + 24 * k, y, t, fo, "#ffffff" if i == 2 else sfg)
        y += 40 * k
    x0 = side + 30 * k
    p.text(x0, top + 40 * k, "Computers that need attention", big, "#111111")
    x = x0
    for i, b in enumerate(("Apply filter", "Export list", "Remove", "Отмена")):
        bg = ("#0969da", "#f6f8fa", "#cf222e", "#f6f8fa")[i]
        x += p.button(x, top + 100 * k, b, fo, bg, "#ffffff" if i in (0, 2) else "#24292f", "#d0d7de") + 20 * k
    cols = [0, 220, 440, 640, 900, 1060]
    rh = 36 * k
    y = top + 160 * k
    names = ["FRONT-DESK", "LAPTOP-ANNA", "KASSA-02", "MEETING-ROOM", "DESIGN-MAC", "PRINT-SERVER", "BUH-PC", "SKLAD-7"]
    owners = ["Maria Ortega", "Павел Зайцев", "John Walker", "Aiko Nakamura", "Ирина Белова", "Chidi Okafor"]
    states = ["Disk almost full", "Update pending", "Offline since Friday", "Нет антивируса", "Battery worn out", "Restart required"]
    head = ["Computer", "Owner", "Last seen", "Problem", "Free space"]
    for j, c in enumerate(head):
        p.text(x0 + cols[j] * k + 8, y, c, fo, "#57606a")
    y += rh
    right = w - 30 * k
    i = 0
    while y < h - 40 * k and i < (22 if w < 3000 else 30):
        if i % 2:
            p.d.rectangle([x0, y - rh / 2, min(right, x0 + cols[-1] * k), y + rh / 2], fill="#f6f8fa")
        p.d.line([x0, y - rh / 2, min(right, x0 + cols[-1] * k), y - rh / 2], fill="#d0d7de")
        row = [f"{rng.choice(names)}-{i + 11}", rng.choice(owners), f"{rng.randint(2, 58)} minutes ago", rng.choice(states),
               f"{rng.randint(3, 480)} GB"]
        for j, c in enumerate(row):
            p.text(x0 + cols[j] * k + 8, y, c, fo, "#1f2328")
        y += rh
        i += 1
    if x0 + 1090 * k + 300 * k < w:
        px = x0 + 1100 * k
        p.d.rectangle([px, top + 20 * k, w - 20, h - 20], fill="#0d1117")
        for n, s in enumerate(rng.sample(EN, 12) + rng.sample(RU, 6)):
            y = top + 60 * k + n * 34 * k
            if y < h - 40 * k:
                p.text(px + 16 * k, y, s, small, "#c9d1d9")
    return p


def g_full(rng):
    for k, (f, size) in enumerate((("lib", 13), ("roboto", 14), ("carlito", 18), ("noto", 12))):
        yield page("full_1080", f"{f}{size}", rng, 1920, 1080, f, size, k % 2 == 0)


def g_4k(rng):
    for k, (f, size) in enumerate((("lib", 18), ("roboto", 24), ("noto", 14))):
        yield page("page_4k", f"{f}{size}", rng, 3840, 2160, f, size, k % 2 == 0)


def panels(rng, f, size, k):
    lbg, lfg = [("#ffffff", "#24292f"), ("#f5f5f4", "#44403c")][k % 2]
    dbg, dfg = [("#181818", "#cccccc"), ("#1f2937", "#e5e7eb"), ("#2c2c2c", "#a9b7c6")][k % 3]
    p = Pic("reported_like", f"panels-{f}{size}-{k}", 1895, 414, lbg)
    split = 952
    p.d.rectangle([split, 0, 1894, 413], fill=dbg, outline="#777777" if k % 2 else None)
    left = ["Northern lane walnut 417", "Northern lane cedar 208", "Northern lane maple 560", "Northern lane birch 743", "Northern lane aspen 386"]
    rightw = ["Harbor crate copper 902", "Harbor crate silver 135", "Harbor crate nickel 674", "Harbor crate cobalt 249", "Harbor crate bronze 518"]
    fo = font(f, size)
    for i, (a, b) in enumerate(zip(left, rightw)):
        y = 32 + i * round(size * 2.1)
        p.text(18, y, a, fo, lfg)
        p.text(split + 18, y, b, fo, dfg)
    return p


def field(rng, f, size, k, word):
    dark = k % 3 == 2
    bg, fg, fbg = ("#202020", "#e6e6e6", "#2b2b2b") if dark else ("#ffffff", "#000000", "#ffffff")
    p = Pic("reported_like", f"input-{f}{size}-{k}", 900, 500, bg)
    fo = font(f, size)
    y, x = 130, 10
    x += p.text(x, y, "Search field", fo, fg) + 10
    iw, h = size * 11, round(size * 1.9)
    ring, wd = [("#005fcc", 2), ("#000000", 2), ("#7c3aed", 3), ("#16a34a", 2)][k % 4]
    p.d.rounded_rectangle([x, y - h / 2, x + iw, y + h / 2], radius=3, fill=fbg, outline=ring, width=wd)
    tw = p.text(x + 4 + k % 3 * 3, y, word, fo, fg)
    p.d.line([x + 6 + k % 3 * 3 + tw, y - size / 2, x + 6 + k % 3 * 3 + tw, y + size / 2], fill=fg)
    bx = x + iw + 8
    bb, bf = [("#1d4ed8", "#ffffff"), ("#15803d", "#ffffff"), ("#e5e7eb", "#111111"), ("#dc2626", "#ffffff")][(k + 1) % 4]
    bx += p.button(bx, y, "Send it", fo, bb, bf) + 8
    p.text(bx, y, "Sent: 7", fo, fg)
    p.input_box = (x, y - h / 2, x + iw, y + h / 2)
    return p


def g_reported(rng):
    words = ["harbor", "walnut", "thimble", "quartz", "meadow", "pilgrim", "saffron", "boulder", "кабинет", "trolley", "osprey", "velvet"]
    fonts = [("lib", 13), ("lib", 18), ("roboto", 12), ("roboto", 18), ("carlito", 13), ("carlito", 24), ("noto", 13), ("noto", 18),
             ("ubuntu", 12), ("ubuntu", 18), ("serif", 13), ("lib", 24)]
    for k, (f, size) in enumerate(fonts):
        yield panels(rng, f, size, k)
        p = field(rng, f, size, k, words[k])
        yield p
        b = p.input_box
        x0, y0 = int(b[0]) - 10, int((b[1] + b[3]) / 2) - round(size * 1.2)
        c = Pic("reported_like", f"crop-{f}{size}-{k}", 320, round(size * 2.4), "#000000")
        c.img = p.img.crop((x0, y0, x0 + 320, y0 + round(size * 2.4)))
        c.items = [[(w, a - x0, z - x0, y - y0, s) for w, a, z, y, s in item] for item in p.items if item[0][0] == words[k]]
        yield c


GROUPS = [g_fonts, g_themes, g_russian, g_mixed, g_tables, g_terminal, g_headings, g_selected, g_icons, g_backgrounds, g_full,
          g_4k, g_reported]


# ------------------------------------------------------------------ reading and scoring
CACHE = {}


def key(png, lang, psm):
    return (hashlib.sha1(png).hexdigest(), lang, psm)


def recording(mod):
    def run(png, lang, psm=11, timeout=60.0):
        out = mod.run_tesseract(png, lang, psm, timeout)
        CACHE[key(png, lang, psm)] = out
        return out
    return run


def cached(mod):
    real = recording(mod)

    def run(png, lang, psm=11, timeout=60.0):
        k = key(png, lang, psm)
        return CACHE[k] if k in CACHE else real(png, lang, psm, max(timeout, 60.0))
    return run


def score_read(pic, res):
    """(set of read drawn-word ids, junk words, junk rows)"""
    left = [Counter(norm(ln.text).split()) for ln in res.lines]
    used = [0] * len(res.lines)
    got = set()
    for i, item in enumerate(pic.items):
        for j, (word, x0, x1, y, size) in enumerate(item):
            w, cx, tol = norm(word), (x0 + x1) / 2, max(3, size * 0.3)
            for n, ln in enumerate(res.lines):
                bx, by, bw, bh = ln.box
                if bx - 3 <= cx <= bx + bw + 3 and by - tol <= y <= by + bh + tol and left[n][w] > 0:
                    left[n][w] -= 1
                    used[n] += 1
                    got.add((i, j))
                    break
    junk_w = sum(sum(c.values()) for c in left)
    junk_r = 0
    for n, ln in enumerate(res.lines):
        if used[n]:
            continue
        bx, by, bw, bh = ln.box
        if not norm(ln.text) and any(bx < z[2] and z[0] < bx + bw and by < z[3] and z[1] < by + bh for z in pic.zones):
            continue
        junk_r += 1
    return got, junk_w, junk_r


def where(pic, q):
    """boxes (x0, y0, x1, y1) of the drawn occurrences of the normalised query"""
    n, out = len(q.split()), []
    for item in pic.items:
        ws = [norm(t[0]) for t in item]
        for i in range(len(ws) - n + 1):
            if " ".join(ws[i:i + n]) == q:
                part = item[i:i + n]
                s = part[0][4]
                out.append((part[0][1] - 4, part[0][3] - s * 0.8, part[-1][2] + 4, part[0][3] + s * 0.8))
    return out


def inside(m, boxes):
    x, y = m["click"]["x"], m["click"]["y"]
    return any(a <= x <= c and b <= y <= d for a, b, c, d in boxes)


def queries(pic, rng):
    words = [(i, j) for i, item in enumerate(pic.items) for j, t in enumerate(item) if len(norm(t[0])) >= 4]
    present = []
    for i, j in rng.sample(words, min(3, len(words))):
        present.append(pic.items[i][j][0])
    long = [it for it in pic.items if len(it) >= 2]
    for it in rng.sample(long, min(2, len(long))):
        k = rng.randrange(len(it) - 1)
        present.append(it[k][0] + " " + it[k + 1][0])
    everything = " | ".join(" ".join(norm(t[0]) for t in it) for it in pic.items)
    absent = ["Format partition", "Уволить директора", "Press me"]
    for i, j in rng.sample(words, min(3, len(words))):
        w = pic.items[i][j][0].strip(".,:;()")
        absent.append(rng.choice([w[:-1], w + "s", w + "ed", w[0] + w]))
    pad = f" {everything} "
    absent = [a for a in absent if norm(a) and f" {norm(a)} " not in pad]
    return [p for p in present if norm(p)], absent


def find_stats(mod, pic, data, present, absent):
    out = {"right": [], "exact_wrong": 0, "hit_absent": 0, "exact_wrong_list": []}
    for q, is_there in [(q, True) for q in present] + [(q, False) for q in absent]:
        res = mod.find_text(data, q, LANG, run=cached(mod), timeout=60.0, max_matches=10)
        boxes = where(pic, norm(q)) if is_there else []
        wrong = [m for m in res.matches if m["score"] >= 1.0 and not inside(m, boxes)]
        out["exact_wrong"] += len(wrong)
        out["exact_wrong_list"] += [f"{pic.name} q={q!r} got={m['text']!r}" for m in wrong]
        if is_there:
            out["right"].append(bool(res.matches) and inside(res.matches[0], boxes))
        else:
            out["hit_absent"] += bool(res.matches)
    return out


def png_of(img):
    import io
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


def timed(mod, data, reps):
    times, res = [], None
    for _ in range(reps):
        t = time.perf_counter()
        res = mod.read_lines(data, LANG, run=recording(mod), deadline=time.monotonic() + 49.0)
        times.append(time.perf_counter() - t)
    return res, statistics.median(times)


def why_broken(old, new, pic, data, ids):
    """For each broken word: which stage of the new code lost it, and which single constant change brings it back."""
    run = cached(new)
    prep = new.prepare(data, None)
    first = new.parse_tsv(run(prep.png, LANG, 11, 60.0))
    second = new.parse_tsv(run(new.normalise(prep).png, LANG, 11, 60.0))

    def has(words, t, conf_lines):
        word, x0, x1, y, size = t
        groups = new.confident_lines(words) if conf_lines else [words]
        s = prep.scale
        return any(norm(word) in norm(w.text).split() and w.left - 6 <= (x0 + x1) / 2 * s <= w.left + w.width + 6
                   and w.top - size <= y * s <= w.top + w.height + size for g in groups for w in g)

    stage = {}
    for i, j in ids:
        t = pic.items[i][j]
        if has(first, t, True) or has(second, t, True):
            stage[(i, j)] = "merge_dropped"
        elif has(first, t, False) or has(second, t, False):
            stage[(i, j)] = "under_READ_MIN_CONF"
        else:
            stage[(i, j)] = "not_read_by_first_or_normalised"
    fixes = defaultdict(set)
    variants = {"CYRILLIC_PENALTY=0": {"CYRILLIC_PENALTY": 0.0}, "ROW_GAP_HEIGHTS=1e9": {"ROW_GAP_HEIGHTS": 1e9},
                "LINE_MIN_H=60": {"LINE_MIN_H": 60}, "LINE_MIN_W=80": {"LINE_MIN_W": 80},
                "no_line_removal": {"LINE_MIN_W": 4000, "LINE_MIN_H": 4000}, "INK_DIFF=15": {"INK_DIFF": 15},
                "BG_MEDIAN=15": {"BG_MEDIAN": 15}}
    for label, change in variants.items():
        saved = {n: getattr(new, n) for n in change}
        try:
            for n, v in change.items():
                setattr(new, n, v)
            res = new.read_lines(data, LANG, run=run, deadline=time.monotonic() + 120.0)
            got, _, _ = score_read(pic, res)
            fixes[label] = set(ids) & got
        finally:
            for n, v in saved.items():
                setattr(new, n, v)
    return stage, fixes


def junk_rows(pic, res):
    out = []
    for ln in res.lines:
        one = type(res)(res.origin, res.size, [ln])
        if score_read(pic, one)[2]:
            out.append(f"{ln.text!r} box={tuple(ln.box)} conf={ln.conf}")
    return out


def junk_study(old, new, out):
    """What the extra wordless rows are, and which single constant change removes them."""
    variants = {"old": (old, {}), "new": (new, {}), "no_line_removal": (new, {"LINE_MIN_W": 4000, "LINE_MIN_H": 4000}),
                "LINE_MIN_H=60": (new, {"LINE_MIN_H": 60}), "LINE_MIN_W=80": (new, {"LINE_MIN_W": 80})}
    report = defaultdict(lambda: defaultdict(lambda: {"junk_rows": 0, "lost": 0, "samples": []}))
    for gi, gen in enumerate(GROUPS):
        if gen not in (g_russian, g_headings, g_selected, g_mixed):
            continue
        for pic in gen(random.Random(7000 + gi)):
            data = png_of(pic.img)
            CACHE.clear()
            for label, (mod, change) in variants.items():
                saved = {n: getattr(mod, n) for n in change}
                try:
                    for n, v in change.items():
                        setattr(mod, n, v)
                    res = mod.read_lines(data, LANG, run=cached(mod), deadline=time.monotonic() + 120.0)
                finally:
                    for n, v in saved.items():
                        setattr(mod, n, v)
                rows = junk_rows(pic, res)
                st = report[pic.group][label]
                st["junk_rows"] += len(rows)
                st["lost"] += sum(len(i) for i in pic.items) - len(score_read(pic, res)[0])
                st["samples"] += [f"{pic.name}: {r}" for r in rows[:3]]
    Path(out, "junk.json").write_text(json.dumps(report, ensure_ascii=False, indent=1))


def main():
    global NORM
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="out")
    ap.add_argument("--junk", action="store_true")
    args = ap.parse_args()
    tmp = tempfile.mkdtemp(prefix="heldout-")
    old, new = load("old", tmp), load("new", tmp)
    NORM = new.normalize
    shas = {k: subprocess.run(["git", "rev-parse", "--short", v], check=True, capture_output=True, text=True).stdout.strip() for k, v in REFS.items()}
    Path(args.out).mkdir(exist_ok=True)
    if args.junk:
        return junk_study(old, new, args.out)
    stats = defaultdict(Counter)
    details = defaultdict(lambda: defaultdict(list))
    stages, fixes = defaultdict(Counter), defaultdict(Counter)
    big = []
    for gi, gen in enumerate(GROUPS):
        rng = random.Random(7000 + gi)
        qrng = random.Random(9000 + gi)
        for pic in gen(rng):
            g = pic.group
            data = png_of(pic.img)
            CACHE.clear()
            large = pic.img.width >= 1900 and pic.img.height >= 1000
            reps = 3 if large else 1
            res, sec = {}, {}
            for tag, mod in (("old", old), ("new", new)):
                res[tag], sec[tag] = timed(mod, data, reps)
            st = stats[g]
            st["pictures"] += 1
            ids = {(i, j) for i, item in enumerate(pic.items) for j in range(len(item))}
            st["words"] += len(ids)
            got = {}
            for tag, mod in (("old", old), ("new", new)):
                got[tag], jw, jr = score_read(pic, res[tag])
                st[f"lost_{tag}"] += len(ids - got[tag])
                st[f"junkw_{tag}"] += jw
                st[f"junkr_{tag}"] += jr
                st[f"sec_{tag}"] += sec[tag]
                st[f"skipped_{tag}"] += bool(getattr(res[tag], "second_skipped", getattr(res[tag], "inverted_skipped", False)))
                look = mod.read_lines(data, LANG, both=False, run=cached(mod), deadline=time.monotonic() + 120.0)
                got[tag + "_look"], _, _ = score_read(pic, look)
                st[f"looklost_{tag}"] += len(ids - got[tag + "_look"])
            broken = got["old"] - got["new"]
            st["broken"] += len(broken)
            st["gained"] += len(got["new"] - got["old"])
            st["lookbroken"] += len(got["old_look"] - got["new_look"])
            for i, j in sorted(broken):
                t = pic.items[i][j]
                line = {tag: [ln.text for ln in res[tag].lines if ln.box[1] - 6 <= t[3] <= ln.box[1] + ln.box[3] + 6
                              and ln.box[0] - 6 <= (t[1] + t[2]) / 2 <= ln.box[0] + ln.box[2] + 6] for tag in ("old", "new")}
                details[g]["broken"].append(f"{pic.name} word={t[0]!r} old={line['old']} new={line['new']}")
            if broken:
                stage, fx = why_broken(old, new, pic, data, broken)
                stages[g].update(stage.values())
                for label, s in fx.items():
                    fixes[g][label] += len(s)
            present, absent = queries(pic, qrng)
            st["q_present"] += len(present)
            st["q_absent"] += len(absent)
            fs = {tag: find_stats(mod, pic, data, present, absent) for tag, mod in (("old", old), ("new", new))}
            for tag in ("old", "new"):
                st[f"right_{tag}"] += sum(fs[tag]["right"])
                st[f"exwrong_{tag}"] += fs[tag]["exact_wrong"]
                st[f"abshit_{tag}"] += fs[tag]["hit_absent"]
                details[g][f"exact_wrong_{tag}"] += fs[tag]["exact_wrong_list"]
            for q, a, b in zip(present, fs["old"]["right"], fs["new"]["right"]):
                if a and not b:
                    st["find_broken"] += 1
                    details[g]["find_broken"].append(f"{pic.name} q={q!r}")
            if large:
                row = {"pic": pic.name, "size": pic.img.size, "read_old": round(sec["old"], 2), "read_new": round(sec["new"], 2)}
                for tag, mod in (("old", old), ("new", new)):
                    for label, q in (("find_present", present[0]), ("find_absent", "Format partition")):
                        t = time.perf_counter()
                        r = mod.find_text(data, q, LANG, timeout=49.0)
                        row[f"{label}_{tag}"] = round(time.perf_counter() - t, 2)
                        if getattr(r, "second_skipped", getattr(r, "inverted_skipped", False)):
                            row[f"{label}_{tag}_skipped"] = True
                big.append(row)
            print(f"{pic.name}: words {len(ids)} lost {len(ids - got['old'])}->{len(ids - got['new'])} broken {len(broken)} "
                  f"sec {sec['old']:.2f}->{sec['new']:.2f}", flush=True)
    report = {"refs": shas, "groups": {g: {k: round(v, 2) for k, v in c.items()} for g, c in stats.items()}, "large": big,
              "stages": stages, "fixes": fixes, "details": details}
    Path(args.out, "heldout.json").write_text(json.dumps(report, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
