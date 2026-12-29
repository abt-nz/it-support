# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Scratch measurement (not for merge): the screen OCR of several refs and variants side by side on drawn pictures."""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import multiprocessing
import os
import random
import subprocess
import sys
import tempfile
import time
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

sys.path.insert(0, "server/src")
import it_support  # noqa: E402,F401

LANG = "eng+rus"
PATH = "server/src/it_support/findtext.py"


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
        self.shorts = []  # lone short words and signs, scored apart: (text, x0, x1, y_mid, size)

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


# ------------------------------------------------------------------ new groups: controls near each other, text lines, short words
def sign_item(p, x, y_mid, s, f, fg):
    """a lone short word or sign: scored apart (``norm`` removes signs, so ``Pic.text`` would not count one)"""
    w = f.getlength(s)
    asc, desc = f.getmetrics()
    p.d.text((x, round(y_mid - (asc + desc) / 2)), s, font=f, fill=fg)
    p.shorts.append((s, x, x + w, y_mid, f.size))
    return w


STYLES = {  # fill, text, border
    "outline": (None, "#1b1b1b", "#8a8a8a"), "blue": ("#1a73e8", "#ffffff", None), "grey": ("#e0e0e0", "#111111", None),
    "red": ("#cf222e", "#ffffff", None)}
NEAR_FONTS = (("lib", 13), ("roboto", 14), ("noto", 16), ("carlito", 18), ("ubuntu", 12), ("lib", 20), ("roboto", 12), ("noto", 14))
GAPS = (8, 16, 24, 40)


def g_near_buttons(rng):
    for f, size in NEAR_FONTS:
        fo = font(f, size)
        for style, (bg, fg, border) in STYLES.items():
            for pad in (8, 14):
                lh = round(size * 2.6)
                p = Pic("near_buttons", f"{style}-{f}{size}-pad{pad}", 900, lh * len(GAPS) + 30, "#ffffff")
                for i, gap in enumerate(GAPS):
                    x = 24
                    for b in rng.sample(BTN, 4):
                        x += p.button(x, 28 + i * lh, b, fo, bg, fg, border, pad) + gap
                yield p


def g_near_plain(rng):
    """labels without a border: menu words, tabs, links; the gap is between the texts themselves"""
    words = ["File", "Edit", "View", "Tools", "Help", "Window", "Share", "Print", "Refresh", "Home", "Reports", "Admin", "Справка", "Вид"]
    for f, size in NEAR_FONTS:
        fo = font(f, size)
        for bg, fg in (("#ffffff", "#1b1b1b"), ("#1e1e1e", "#e0e0e0"), ("#0969da", "#ffffff")):
            lh = round(size * 2.6)
            p = Pic("near_plain", f"{f}{size}-{bg[1:]}", 900, lh * len(GAPS) + 30, bg)
            for i, gap in enumerate(GAPS):
                x = 24
                for b in rng.sample(words, 5):
                    x += p.text(round(x), 28 + i * lh, b, fo, fg) + gap
            yield p


def g_sidebar(rng):
    items = ["All computers", "Online now", "Needs attention", "Warehouse", "Reception", "Remote staff", "Archived", "Updates"]
    for f, size in NEAR_FONTS:
        fo = font(f, size)
        for kind in ("filled", "dark", "rule"):
            for gap in GAPS:
                lh = round(size * 2.4)
                names = rng.sample(items, 6)
                edge = 16 + max(fo.getlength(n) for n in names)
                p = Pic("sidebar", f"{kind}-{f}{size}-gap{gap}", 900, lh * 6 + 30, "#ffffff")
                fg = "#2b2d31"
                if kind == "rule":
                    p.d.line([round(edge + gap / 2), 0, round(edge + gap / 2), lh * 6 + 29], fill="#c0c4cc")
                else:
                    p.d.rectangle([0, 0, round(edge + gap / 2), lh * 6 + 29], fill="#f1f3f5" if kind == "filled" else "#2b2d31")
                    fg = "#2b2d31" if kind == "filled" else "#c9cbd0"
                for i, n in enumerate(names):
                    y = 28 + i * lh
                    p.text(16, y, n, fo, fg)
                    p.text(round(edge + gap), y, rng.choice(EN), fo, "#111111")
                yield p


def segments(p, x, y_mid, parts, fo):
    """one text line drawn in pieces (a link, a highlighted word, bold): one drawn item. parts: (text, fg, fill behind or None)"""
    item = []
    space = fo.getlength(" ")
    for s, fg, fill in parts:
        if fill:
            p.d.rectangle([x - 2, y_mid - fo.size * 0.75, x + fo.getlength(s) + 2, y_mid + fo.size * 0.75], fill=fill)
        p.text(round(x), y_mid, s, fo, fg)
        item += p.items.pop()
        x += fo.getlength(s) + space
    p.items.append(item)


def g_lines(rng):
    for f, size in NEAR_FONTS:
        fo = font(f, size)
        for bg, fg in (("#ffffff", "#1b1b1b"), ("#1e1e1e", "#e0e0e0")):
            lh = round(size * 2.4)
            p = Pic("lines", f"{f}{size}-{bg[1:]}", 1100, lh * 8 + 30, bg)
            link = "#0969da" if bg == "#ffffff" else "#6cb6ff"
            y = [28 + i * lh for i in range(8)]
            segments(p, 24, y[0], [("Read the", fg, None), ("license terms", link, None), ("before you continue", fg, None)], fo)
            segments(p, 24, y[1], [("The word", fg, None), ("certificate", "#000000", "#ffe066"), ("was found twice", fg, None)], fo)
            segments(p, 24, y[2], [("Signed in as", fg, None), ("administrator", "#ffffff", "#1a73e8"), ("on this device", fg, None)], fo)
            segments(p, 24, y[3], [("Press", fg, None), ("Ctrl", fg, "#8a8f98"), ("and", fg, None), ("Alt", fg, "#8a8f98"), ("to unlock", fg, None)], fo)
            for i in (4, 5):
                p.text(24, y[i], rng.choice(EN) + " - " + rng.choice(EN) + ", " + rng.choice(RU), fo, fg)
            p.text(24, y[6], "Total: 7 of 9 files - 3,5 GB = done", fo, fg)
            p.text(24, y[7], "a b c 1 2 3 и я в к о с у", fo, fg)
            yield p


LETTERS = ["a", "I", "в", "я", "о", "и", "с", "к", "у", "x"]
DIGITS = ["0", "1", "3", "7", "8", "5", "42", "17"]
PAIRS = ["OK", "No", "Да", "ок", "на", "to", "ID", "PC"]
SIGNS = ["-", "—", "+", "=", "~", "_", "*", ".", ":", "...", "?", "!", "%", "/", "<", ">", "--", "✓"]


def g_shorts(rng):
    """lone short words and signs: table cells and small buttons"""
    k = 0
    for f in ("lib", "carlito", "roboto", "noto", "ubuntu"):
        for size in (11, 12, 13, 14, 16, 20):
            dark = k % 3 == 1
            k += 1
            bg, fg = ("#1e1e1e", "#dddddd") if dark else ("#ffffff", "#111111")
            fo = font(f, size)
            rh = round(size * 2.4)
            p = Pic("shorts", f"{f}{size}", 1000, rh * 6 + 40, bg)
            for row, pool in enumerate((LETTERS, DIGITS, PAIRS, SIGNS[:9], SIGNS[9:])):
                y = 24 + row * rh
                p.text(16, y, ("Letters", "Digits", "Words", "Signs", "Marks")[row], fo, fg)
                for i, s in enumerate(rng.sample(pool, min(8, len(pool)))):
                    sign_item(p, 130 + i * 100, y, s, fo, fg)
            x = 130
            for s in ("<", "1", "2", "3", ">", "OK", "+", "-"):
                w = max(round(size * 2), round(fo.getlength(s)) + 16)
                p.d.rounded_rectangle([x, 24 + 5 * rh - size, x + w, 24 + 5 * rh + size], radius=5, fill="#1a73e8")
                sign_item(p, x + (w - fo.getlength(s)) / 2, 24 + 5 * rh, s, fo, "#ffffff")
                x += w + 40
            yield p


def g_controls(rng):
    """borders of 24-44 px high buttons and inputs close around their text"""
    words = ["harbor", "walnut", "quartz", "meadow", "saffron", "boulder", "кабинет", "trolley", "Submit", "Отмена", "Illinois", "HELLO"]
    for f, size in (("lib", 13), ("roboto", 14), ("noto", 16), ("carlito", 18), ("ubuntu", 12), ("lib", 18)):
        fo = font(f, size)
        for radius in (0, 3, 6):
            for pad in (3, 8):
                p = Pic("controls", f"{f}{size}-r{radius}-pad{pad}", 1100, 6 * 62 + 20, "#ffffff")
                for i, h in enumerate((24, 27, 30, 34, 38, 44)):
                    y = 34 + i * 62
                    x = 20
                    for j, w in enumerate(rng.sample(words, 4)):
                        tw = round(fo.getlength(w))
                        bw = tw + 2 * pad + (60 if j % 2 == 0 else 0)
                        fill, fg, border = [(None, "#000000", "#767676"), ("#e5e7eb", "#111111", "#4b5563"),
                                            (None, "#000000", "#005fcc"), ("#ffffff", "#000000", "#111111")][j]
                        p.d.rounded_rectangle([x, y - h // 2, x + bw, y - h // 2 + h], radius=radius, fill=fill, outline=border,
                                              width=2 if j == 2 else 1)
                        p.text(x + pad, y, w, fo, fg)
                        x += bw + 40
                yield p


def g_big(rng):
    """large headings: the strokes of their letters are long straight runs"""
    heads = ["Little things", "Initial Kit", "HELP DESK", "TOTAL 1475", "Billing Hill", "Юный житель", "Initial IT", "Network"]
    for f in ("lib", "roboto", "ubuntu", "noto", "libb", "carlito"):
        for size in (40, 52, 72, 96):
            dark = (size + len(f)) % 3 == 1
            bg, fg = ("#14213d", "#ffffff") if dark else ("#ffffff", "#101828")
            p = Pic("big", f"{f}{size}", 900, size * 5, bg)
            for i, h in enumerate(rng.sample(heads, 2)):
                p.text(32, size + i * size * 2.2, h, font(f, size), fg)
            yield p


# ------------------------------------------------------------------ the pictures of tools/ocr_probe.py (the reported losses)
def probe_pictures():
    sys.path.insert(0, "tools")
    import ocr_probe as probe

    orig = probe.Canvas.text

    def text(self, x, y_mid, s, f, fg, panel="p", ct=False):
        n = len(self.pic.tokens)
        w = orig(self, x, y_mid, s, f, fg, panel, ct)
        for t in self.pic.tokens[n:]:
            t.half, t.size = f.getlength(t.text) / 2, f.size
        return w

    def moved(t, dx, dy):
        u = probe.Token(t.text, t.item, t.panel, t.cx - dx, t.cy - dy)
        u.half, u.size = t.half, t.size
        return u

    def dark_alone(p):
        return probe.Pic("b" + p.name[1:], "b", p.img.crop((952, 0, 1895, 414)), [moved(t, 952, 0) for t in p.tokens if t.panel == "R"])

    def input_alone(p):
        b = p.input_box
        x0, y0 = b[0] - 10, (b[1] + b[3]) // 2 - 17
        return probe.Pic("ci" + p.name[1:], "ci", p.img.crop((x0, y0, x0 + 320, y0 + 34)),
                         [moved(t, x0, y0) for t in p.tokens if t.item == "lantern"])

    probe.Canvas.text, probe.dark_alone, probe.input_alone = text, dark_alone, input_alone
    for q in probe.pictures():
        p = Pic.__new__(Pic)
        p.group, p.name, p.img, p.zones, p.shorts = f"probe_{q.group}", f"probe_{q.group}:{q.name}", q.img, [], []
        items = defaultdict(list)
        for t in q.tokens:
            items[(t.panel, t.item)].append((t.text, t.cx - t.half, t.cx + t.half, t.cy, t.size))
        p.items = list(items.values())
        yield p


NEW_GROUPS = [g_near_buttons, g_near_plain, g_sidebar, g_lines, g_shorts, g_controls, g_big]
CROPPED = ("probe_ci",)  # other text of the page is in the crop but not recorded: no junk, join or split counts


def all_pictures():
    """every picture with its find_text queries; the same in each shard"""
    for gi, gen in enumerate(GROUPS + NEW_GROUPS):
        rng, qrng = random.Random(7000 + gi), random.Random(9000 + gi)
        for pic in gen(rng):
            yield pic, queries(pic, qrng)
    qrng = random.Random(9999)
    for pic in probe_pictures():
        yield pic, queries(pic, qrng)


# ------------------------------------------------------------------ variants
FIND_VARIANTS = ("main", "head", "new")


def speck(word, scale, max_h, max_w):
    return len(word.text) <= 2 and word.height <= max_h * scale and (max_w is None or word.width <= max_w * scale)


def speck_merge(mod, state, max_h, max_w, unconfirmed_only, rows_only=False):
    """``mod.merge_lines`` that also drops specks: one or two characters in a box of a few monitor pixels. With
    ``unconfirmed_only`` only those that the normalised picture alone shows; with ``rows_only`` only a row that has
    nothing else (a short word in a text line stays)."""
    def doomed(p):
        return speck(p.word, state["scale"], max_h, max_w) and (not unconfirmed_only or set(p.seen) == {1})

    if rows_only:
        real_line = mod._line
        mod._line = lambda part: None if all(doomed(p) for p in part) else real_line(part)

    def merge_lines(*readings):
        placed = [p for i, words in enumerate(readings) for ws in mod.confident_lines(words) for p in mod._place(ws, i)]
        places, kept = mod._Places(), []
        for p in sorted(placed, key=lambda p: (-p.rank, p.reading)):
            box = mod._union([p.word])
            there = next(places.overlapping(box, p.reading), None)
            if there is None:
                places.add(box, p.reading, p)
                kept.append(p)
            else:
                there.seen.setdefault(p.reading, p.seen[p.reading])
        if not rows_only:
            kept = [p for p in kept if not doomed(p)]
        return mod.reading_order([ln for ln in mod._rows(kept) if ln is not None])[:mod.READ_MAX_LINES]
    return merge_lines


def v(**consts):
    return ("HEAD", consts, None)


def v(**consts):
    return ("HEAD", consts, None)


M = dict(MARK_TOL=1)
Q = dict(MARK_TOL=1, HEIGHT_OF="q", EDGE_REACH=0.5)
def v(**consts):
    return ("HEAD", consts, None)


def v(**consts):
    return ("HEAD", consts, None)


R = dict(EDGE_REACH=0.9)
def v(**consts):
    return ("HEAD", consts, None)


R = dict(EDGE_REACH=0.9)
G = dict(EDGE_REACH=0.9, EDGE_GAP_HEIGHTS=1.0)
def v(**consts):
    return ("HEAD", consts, None)


VARIANTS = {  # name: (ref, constants, speck)
    "main": ("origin/main", {}, None), "head": ("000eda0", {}, None), "new": ("6fe5c8b", {}, None),
}
ONLY_DEBUG = True
DEBUG = ("probe_c:c-os14-light-none-primary-gap4-pad2x1-row", "probe_c:c-os16-dark-chrome-grey-gap8-pad2x1-row",
         "probe_e:e-dv16-light-none-primary-gap8-pad2x1-row")
MODS, STATE, MEMO, TSV = {}, {"scale": 2}, {}, {}


def load(tag, ref, tmp):
    src = subprocess.run(["git", "show", f"{ref}:{PATH}"], check=True, capture_output=True).stdout
    f = Path(tmp) / f"findtext_{tag}.py"
    f.write_bytes(src)
    name = f"it_support.findtext_{tag}"
    spec = importlib.util.spec_from_file_location(name, f)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def setup():
    """One module per variant; prepare, normalise and Tesseract are remembered for the picture at hand."""
    tmp = tempfile.mkdtemp(prefix="heldout-")
    for tag, (ref, consts, sp) in VARIANTS.items():
        mod = load(tag, ref, tmp)
        for n, v in consts.items():
            assert hasattr(mod, n), (tag, n)
            setattr(mod, n, v)
        if sp:
            mod.merge_lines = speck_merge(mod, STATE, *sp)
        real_prepare = mod.prepare

        def prepare(png, region, limit=None, *, _real=real_prepare, **kw):
            k = ("prepare", hashlib.sha1(png).hexdigest())
            if k not in MEMO:
                MEMO[k] = _real(png, region, limit, **kw)
            out = MEMO[k]
            STATE["scale"] = out.scale
            return out

        mod.prepare = prepare
        if hasattr(mod, "normalise"):
            real_normalise, height = mod.normalise, mod.LINE_MIN_H

            def normalise(prep, _real=real_normalise, _h=height):
                k = ("normalise", _h, hashlib.sha1(prep.png).hexdigest())
                if k not in MEMO:
                    MEMO[k] = _real(prep)
                return MEMO[k]

            mod.normalise = normalise
        MODS[tag] = mod


def run_cached(png, lang, psm=11, timeout=60.0):
    k = (hashlib.sha1(png).hexdigest(), lang, psm)
    if k not in TSV:
        TSV[k] = MODS["head"].run_tesseract(png, lang, psm, 120.0)
    return TSV[k]


# ------------------------------------------------------------------ scoring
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


def png_of(img):
    import io
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


def norm_sign(s):
    for a, b in (("—", "-"), ("–", "-"), ("−", "-"), ("…", "..."), ("‘", "'"), ("’", "'"), ("‹", "<"), ("›", ">"), ("«", "<"), ("»", ">")):
        s = s.replace(a, b)
    return s


def over(ln, cx, y, size):
    bx, by, bw, bh = ln.box
    return bx - 2 <= cx <= bx + bw + 2 and by - max(3, size * 0.3) <= y <= by + bh + max(3, size * 0.3)


def read_shorts(pic, res):
    """ids of the lone short words / signs that a row at their place holds"""
    got = set()
    for i, (s, x0, x1, y, size) in enumerate(pic.shorts):
        for ln in res.lines:
            if not over(ln, (x0 + x1) / 2, y, size):
                continue
            tokens = ln.text.split()
            if (norm(s) and norm(s) in norm(ln.text).split()) or norm_sign(s) in [norm_sign(t) for t in tokens] \
                    or (not norm(s) and norm_sign(s) in norm_sign(ln.text)):
                got.add(i)
                break
    return got


def score_junk(pic, res):
    """(read word ids, junk words, junk rows): a short word or a sign at its place is not junk"""
    got, junk_w, _ = score_read(pic, res)
    junk_r, rows = 0, []
    for ln in res.lines:
        if any(over(ln, (x0 + x1) / 2, y, size) for _, x0, x1, y, size in pic.shorts):
            continue
        one = type(res)(res.origin, res.size, [ln])
        if score_read(pic, one)[2]:
            junk_r += 1
            rows.append(f"{ln.text!r} box={tuple(ln.box)} conf={ln.conf}")
    return got, junk_w, junk_r, rows


def layout(pic, res):
    """joins: pairs of drawn strings that one row covers; splits: drawn strings whose words are in several rows.
    Also lone short words count as strings of their own for the joins."""
    strings = [[(w, (x0 + x1) / 2, y, size, x0, x1) for w, x0, x1, y, size in item] for item in pic.items]
    strings += [[(s, (x0 + x1) / 2, y, size, x0, x1)] for s, x0, x1, y, size in pic.shorts]
    joins, per_string = {}, defaultdict(set)
    where_word = {}
    for i, item in enumerate(strings):
        for j, (w, cx, y, size, x0, x1) in enumerate(item):
            cover = [n for n, ln in enumerate(res.lines) if over(ln, cx, y, size) and ln.box[3] <= 2.4 * size]
            if cover:
                key = norm(w)
                best = min(cover, key=lambda n: (bool(key) and key not in norm(res.lines[n].text), res.lines[n].box[2] * res.lines[n].box[3]))
                where_word[(i, j)] = best
                per_string[i].add(best)
    for n, ln in enumerate(res.lines):
        here = sorted({i for (i, j), m in where_word.items() if m == n})
        if len(here) < 2:
            continue
        cx, cy = ln.click
        clicked = [i for i in here if strings[i][0][4] - 6 <= cx <= strings[i][-1][5] + 6]
        for a, b in zip(sorted(here, key=lambda i: strings[i][0][4]), sorted(here, key=lambda i: strings[i][0][4])[1:]):
            joins[(a, b)] = (ln.text, bool(clicked))
    splits = {i: [res.lines[n].text for n in sorted(ns)] for i, ns in per_string.items() if len(ns) > 1}
    return joins, splits


def covered(pic, res):
    """the drawn strings (``layout``'s numbering) that some row lies on"""
    strings = [[((x0 + x1) / 2, y, size) for _, x0, x1, y, size in item] for item in pic.items]
    strings += [[((x0 + x1) / 2, y, size)] for _, x0, x1, y, size in pic.shorts]
    return {i for i, item in enumerate(strings)
            if any(over(ln, cx, y, size) and ln.box[3] <= 2.4 * size for cx, y, size in item for ln in res.lines)}


def pairs_in_one_row(joins):
    """every pair of strings that share a row (chains of neighbours closed)"""
    groups = []
    for a, b in joins:
        for g in groups:
            if a in g or b in g:
                g |= {a, b}
                break
        else:
            groups.append({a, b})
    return {(a, b) for g in groups for a in g for b in g if a < b}


def one_picture(job):
    pic, (present, absent) = job
    MEMO.clear()
    TSV.clear()
    data = png_of(pic.img)
    ids = {(i, j) for i, item in enumerate(pic.items) for j in range(len(item))}
    cropped = pic.group in CROPPED
    seen, stats, details = {}, {}, defaultdict(list)
    for tag, mod in MODS.items():
        st = stats[tag] = Counter(pictures=1, words=len(ids), shorts=len(pic.shorts))
        cur = seen[tag] = {}
        for mode, both in (("full", True), ("look", False)):
            res = mod.read_lines(data, LANG, both=both, run=run_cached, deadline=time.monotonic() + 600.0)
            got, junk_w, junk_r, rows = score_junk(pic, res)
            sh = read_shorts(pic, res)
            joins, splits = ({}, {}) if cropped else layout(pic, res)
            pairs = pairs_in_one_row(joins)
            cur[mode] = (got, sh, pairs, set(splits), joins, splits, rows)
            cur[mode + "_read"] = set() if cropped else covered(pic, res)
            st[f"{mode}_lost"] += len(ids - got)
            st[f"{mode}_shorts_lost"] += len(pic.shorts) - len(sh)
            if not cropped:
                st[f"{mode}_junk_words"] += junk_w
                st[f"{mode}_junk_rows"] += junk_r
            st[f"{mode}_joins"] += len(joins)
            st[f"{mode}_joins_click_between"] += sum(not ok for _, ok in joins.values())
            st[f"{mode}_splits"] += len(splits)
        if tag in FIND_VARIANTS:
            for q, there in [(q, True) for q in present] + [(q, False) for q in absent]:
                res = mod.find_text(data, q, LANG, run=run_cached, timeout=600.0, max_matches=10)
                boxes = where(pic, norm(q)) if there else []
                st["find_exact_wrong"] += sum(m["score"] >= 1.0 and not inside(m, boxes) for m in res.matches) if there or not cropped else 0
                if there:
                    st["find_present"] += 1
                    ok = bool(res.matches) and inside(res.matches[0], boxes)
                    st["find_right"] += ok
                    cur.setdefault("find", {})[q] = ok
                else:
                    st["find_absent"] += 1
                    st["find_absent_hit"] += bool(res.matches)
    name_of = lambda i: " ".join(t[0] for t in pic.items[i]) if i < len(pic.items) else pic.shorts[i - len(pic.items)][0]
    for tag in MODS:
        if tag == "main":
            continue
        st, cur = stats[tag], seen[tag]
        for base in ("main", "head"):
            if tag == base:
                continue
            old = seen[base]
            for mode in ("full", "look"):
                got, sh, pairs, sp, joins, splits, rows = cur[mode]
                bg, bsh, bpairs, bsp, bjoins, bsplits, brows = old[mode]
                st[f"{mode}_broken_vs_{base}"] += len(bg - got) + len(bsh - sh)
                st[f"{mode}_gained_vs_{base}"] += len(got - bg) + len(sh - bsh)
                st[f"{mode}_joins_new_vs_{base}"] += len(pairs - bpairs)
                st[f"{mode}_joins_gone_vs_{base}"] += len(bpairs - pairs)
                st[f"{mode}_splits_new_vs_{base}"] += len(sp - bsp)
                st[f"{mode}_splits_gone_vs_{base}"] += len(bsp - sp)
                new_pairs = pairs - bpairs
                read = old[mode + "_read"]  # strings the base had a row for: apart there, one row here
                st[f"{mode}_joins_apart_in_{base}"] += sum(a in read and b in read for a, b in new_pairs)
                for (a, b), (text, ok) in joins.items():
                    if (min(a, b), max(a, b)) in new_pairs:
                        details[f"{tag} {mode} new join vs {base}"].append(f"{pic.name}: {text!r} click_in_a_control={ok}")
                for i in sorted(sp - bsp):
                    details[f"{tag} {mode} new split vs {base}"].append(f"{pic.name}: {name_of(i)!r} -> {splits[i]}")
                for i, j in sorted(bg - got):
                    details[f"{tag} {mode} broken vs {base}"].append(f"{pic.name}: word {pic.items[i][j][0]!r}")
                for i in sorted(bsh - sh):
                    details[f"{tag} {mode} broken vs {base}"].append(f"{pic.name}: short {pic.shorts[i][0]!r}")
            for q, ok in cur.get("find", {}).items():
                if old.get("find", {}).get(q) and not ok:
                    st[f"find_broken_vs_{base}"] += 1
                    details[f"{tag} find broken vs {base}"].append(f"{pic.name}: {q!r}")
    if pic.name in DEBUG:
        mod = MODS["new"]
        prep = mod.prepare(data, None)
        for i, png in enumerate((prep.png, mod.normalise(prep).png)):
            ws = mod.confident_lines(mod.parse_tsv(run_cached(png, LANG)))
            details[f"dbg {pic.name}"] += [f"r{i} " + " ".join(f"{w.text!r}@{w.left},{w.top},{w.width}x{w.height}:{w.conf:.0f}" for w in line) for line in ws]
        picture = Image.open(__import__("io").BytesIO(prep.png)).convert("L")
        for i, png in enumerate((prep.png, mod.normalise(prep).png)):
            for line in mod.confident_lines(mod.parse_tsv(run_cached(png, LANG))):
                for w in line:
                    a, b = mod._ink(picture, w, prep.scale), MODS["head"]._ink(picture, w)
                    print("DBG", pic.name, i, repr(w.text), "raw", (w.left, w.top, w.width, w.height),
                          "new", (a.left, a.top, a.width, a.height), "head", (b.left, b.top, b.width, b.height), flush=True)
        for r in mod.read_lines(data, LANG, run=run_cached, deadline=time.monotonic() + 600.0).lines:
            print("DBG", pic.name, "ROW", repr(r.text), r.box, flush=True)
        mod.DBG = []
        mod.read_lines(data, LANG, run=run_cached, deadline=time.monotonic() + 600.0)
        details[f"dbg {pic.name}"] += mod.DBG
        mod.DBG = None
        details[f"dbg {pic.name}"] += [f"ROW {ln.text!r} {ln.box}" for ln in mod.read_lines(data, LANG, run=run_cached, deadline=time.monotonic() + 600.0).lines]
    for tag in ("head", "new"):
        details[f"{tag} junk rows"] += [f"{pic.name}: {r}" for r in ([] if cropped else seen[tag]["full"][6][:4])]
    return pic.group, pic.name, stats, dict(details), []


def merge_cost():
    """CPU seconds of merge_lines of the new code without and with a picture full of vertical lines."""
    mod = MODS["new"]
    for per_row in (1, 50, mod.MAX_WORDS):
        def reading():
            return [mod.Word(i // per_row, 1, 1, i % per_row, 60 * (i % per_row), 40 * (i // per_row) + 40, 50, 30, 90.0, f"w{i}")
                    for i in range(mod.MAX_WORDS)]
        width, height = 60 * per_row, 40 * (mod.MAX_WORDS // per_row) + 80
        picture = Image.frombytes("L", (width, height), ((b"\xff" * 6 + b"\x00" * 2) * (width // 8 + 1))[:width] * height)
        a, b = reading(), reading()
        for _ in range(3):
            t0 = time.process_time()
            mod.merge_lines(a, b, scale=2)
            t1 = time.process_time()
            got = mod.merge_lines(a, b, scale=2, picture=picture)
            print(f"MERGECOST per_row={per_row} plain={t1 - t0:.3f} picture={time.process_time() - t1:.3f} lines={len(got)}", flush=True)


def main():
    global NORM
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="out")
    ap.add_argument("--shard", type=int, default=0)
    ap.add_argument("--shards", type=int, default=1)
    args = ap.parse_args()
    setup()
    NORM = MODS["head"].normalize
    jobs = [job for n, job in enumerate(all_pictures()) if n % args.shards == args.shard]
    if ONLY_DEBUG:
        jobs = [job for job in jobs if job[0].name in DEBUG]
    for pic, _ in jobs:
        pic.__dict__.pop("d", None)  # an ImageDraw does not go to a worker process
    stats = defaultdict(lambda: defaultdict(Counter))  # group -> variant -> counts
    details, specks = defaultdict(list), []
    with ProcessPoolExecutor(os.cpu_count(), mp_context=multiprocessing.get_context("fork")) as pool:
        for n, (group, name, st, det, sp) in enumerate(pool.map(one_picture, jobs)):
            for tag, c in st.items():
                stats[group][tag].update(c)
            for k, v in det.items():
                details[k] += v
            specks += sp
            if n % 50 == 0:
                print(n, "of", len(jobs), name, flush=True)
    Path(args.out).mkdir(exist_ok=True)
    Path(args.out, f"shard{args.shard}.json").write_text(json.dumps({"stats": stats, "details": details, "specks": specks}, ensure_ascii=False))


if __name__ == "__main__":
    main()
