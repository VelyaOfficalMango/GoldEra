from __future__ import annotations

__version__ = "1.0.0"

import argparse
import configparser
import getpass
import hashlib
import io
import ipaddress
import json
import math
import os
import re
import shutil
import socket
import ssl
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import quote
from html import unescape as _html_unescape

try:
    import requests
    from requests.adapters import HTTPAdapter, Retry
except ImportError:
    sys.stderr.write("Tребуется пакет requests (pip install requests)\n")
    raise SystemExit(2)


def _api_keys() -> dict[str, str]:
    keys: dict[str, str] = {}
    path = Path(__file__).with_name("api_keys.txt")
    if path.exists():
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if line and not line.startswith("#") and "=" in line:
                name, _, value = line.partition("=")
                if value.strip():
                    keys[name.strip()] = value.strip()
    for name in list(keys):
        override = os.environ.get(name)
        if override:
            keys[name] = override
    return keys


KEYS = _api_keys()
NUMVERIFY_KEY = KEYS.get("NUMVERIFY_KEY", "")
DADATA_API_KEY = KEYS.get("DADATA_API_KEY", "")
DADATA_SECRET = KEYS.get("DADATA_SECRET", "")
KPRO_API_KEY = KEYS.get("KPRO_API_KEY", "")

HAVE_RICH = True
try:
    from rich import box
    from rich.align import Align
    from rich.console import Console
    from rich.panel import Panel
    from rich.table import Table
    from rich.text import Text
except ImportError:
    HAVE_RICH = False

try:
    from pystyle import Colorate

    HAVE_PYSTYLE = True
except Exception:
    HAVE_PYSTYLE = False

try:
    import phonenumbers
    from phonenumbers import carrier as _pn_carrier
    from phonenumbers import geocoder as _pn_geocoder
    from phonenumbers import timezone as _pn_timezone

    HAVE_PHONENUMBERS = True
except ImportError:
    HAVE_PHONENUMBERS = False


class ProviderError(Exception):
    """Ошибка обращения к API провайдера."""


class RateLimitError(ProviderError):
    """Исчерпан лимит запросов (HTTP 429)."""


class OsintError(Exception):
    """Ошибка бесплатного OSINT-источника."""


DEFAULTS: dict[str, dict[str, str]] = {
    "settings": {"timeout": "30", "limit": "0", "proxy": ""},
    "pwnedpasswords": {"base_url": "https://api.pwnedpasswords.com"},
    "leakcheck-public": {"base_url": "https://leakcheck.io/api"},
    "xposedornot": {"base_url": "https://api.xposedornot.com/v1"},
    "psbdmp": {"base_url": "https://psbdmp.ws/api"},
    "emailrep": {"base_url": "https://api.emailrep.io"},
    "htmlweb": {"base_url": "https://htmlweb.ru/geo/api.php"},
}

CONFIG_LOCATIONS: tuple[Path, ...] = (
    Path("leaksearch.ini"),
    Path.home() / ".config" / "leaksearch" / "config.ini",
    Path.home() / ".leaksearch.ini",
)


class Config:
    """Доступ к настройкам и адресам бесплатных источников."""

    def __init__(self, path: str | None = None) -> None:
        self.path: Path | None = None
        self.parser = configparser.ConfigParser(interpolation=None)
        for section, options in DEFAULTS.items():
            self.parser[section] = dict(options)
        if path:
            candidate = Path(path).expanduser()
            if not candidate.is_file():
                raise FileNotFoundError(f"файл конфигурации не найден: {path}")
            self._read_file(candidate)
        else:
            for candidate in CONFIG_LOCATIONS:
                if candidate.is_file():
                    self._read_file(candidate)
                    break

    def _read_file(self, candidate: Path) -> None:
        self.parser.read(candidate, encoding="utf-8-sig")
        self.path = candidate

    def provider_cfg(self, name: str) -> dict[str, str]:
        if self.parser.has_section(name):
            return dict(self.parser.items(name))
        return dict(DEFAULTS.get(name, {}))

    @property
    def timeout(self) -> int:
        try:
            value = int(self.parser.get("settings", "timeout", fallback="30"))
        except (TypeError, ValueError):
            return 30
        return max(1, min(value, 300))

    @property
    def limit(self) -> int:
        try:
            value = int(self.parser.get("settings", "limit", fallback="0"))
        except (TypeError, ValueError):
            return 0
        return max(0, min(value, 100000))

    @property
    def proxy(self) -> str | None:
        value = str(self.parser.get("settings", "proxy", fallback="") or "").strip()
        return value or None


GOLD = "#FFD700"
GOLD_LIGHT = "#FFEC8B"
GOLD_SOFT = "#FFE97F"
GOLD_DEEP = "#DAA520"
GOLD_DARK = "#B8860B"

THEME: dict[str, str] = {
    "title": f"bold {GOLD}",
    "header": f"bold {GOLD}",
    "border": GOLD_DEEP,
    "key": GOLD_SOFT,
    "accent": GOLD,
    "link": GOLD_LIGHT,
    "ok": "green",
    "warn": "yellow",
    "err": "red",
    "dim": "grey58",
}

GOLD_ANSI = "\033[38;2;255;215;0m"
GOLD_DEEP_ANSI = "\033[38;2;218;165;32m"
GOLD_DARK_ANSI = "\033[38;2;184;134;11m"
RESET_ANSI = "\033[0m"

GOLD_STOPS: tuple[tuple[int, int, int], ...] = (
    (255, 243, 196),
    (255, 215, 0),
    (218, 165, 32),
    (184, 134, 11),
)


def gold(text: str) -> str:
    return f"{GOLD_ANSI}{text}{RESET_ANSI}"


def gold_dim(text: str) -> str:
    return f"{GOLD_DARK_ANSI}{text}{RESET_ANSI}"


def _lerp(start: int, end: int, position: float) -> int:
    return round(start + (end - start) * position)


NEON_STOPS: list[tuple[int, int, int]] = [(255, 32, 240), (176, 58, 255), (104, 40, 214)]


def _ramp_rgb(stops: list[tuple[int, int, int]], steps: int) -> list[tuple[int, int, int]]:
    if steps <= 0:
        return []
    if steps == 1:
        return [stops[0]]
    segments = len(stops) - 1
    ramp: list[tuple[int, int, int]] = []
    for index in range(steps):
        position = index * segments / (steps - 1)
        segment = min(int(position), segments - 1)
        local = position - segment
        start, end = stops[segment], stops[segment + 1]
        ramp.append(tuple(_lerp(start[channel], end[channel], local) for channel in range(3)))
    return ramp


def gold_ramp_rgb(steps: int) -> list[tuple[int, int, int]]:
    return _ramp_rgb(GOLD_STOPS, steps)


def gold_ramp(steps: int) -> list[str]:
    return [";".join(str(value) for value in rgb) for rgb in gold_ramp_rgb(steps)]


def fade(text: str, steps: int = 78, stops: list[tuple[int, int, int]] | None = None, phase: int = 0) -> str:
    """Горизонтальный градиент; phase сдвигает цветовую волну (переливание)."""
    ramp = _ramp_rgb(stops if stops is not None else GOLD_STOPS, steps)
    if HAVE_PYSTYLE and stops is None and not phase:
        try:
            return Colorate.Horizontal(gold_ramp(steps), text, speed=1)
        except Exception:
            pass
    if not ramp:
        return text
    out_lines: list[str] = []
    for line in text.splitlines():
        buffer: list[str] = []
        for index, char in enumerate(line):
            if phase:
                red, green, blue = ramp[(index + phase) % len(ramp)]
            else:
                red, green, blue = ramp[min(index, len(ramp) - 1)]
            buffer.append(f"\033[38;2;{red};{green};{blue}m{char}{RESET_ANSI}")
        out_lines.append("".join(buffer))
    return "\n".join(out_lines)


ART = r"""
▓▓▓▓▓▓▓▓▓▓▌▐ ▓▓▓▓▓▓▓▓▓▓▌▐ ▓▓▌▐         ▓▓▓▓▓▓▓▓▓▓▌▐ ▓▓▓▓▓▓▓▓▓▓▌▐ ▓▓▓▓▓▓▓▓▓▓▌▐ ▓▓▌▐    ▓▓▌▐ ▓▓▓▓▓▓▓▓▓▓▌▐      ▓▓▓▓▓▓▓▓▓▓▌▐ ▓▓▓▓▓▓▓▓▓▓▌▐  ▓▓▓▓▓▓▓▓▓▓▌▐  ▓▓▓▓▓▓▓▓▓▓▌▐
▓▓▌▐    ▓▓▌▐ ▓▓▌▐    ▓▓▌▐ ▓▓▌▐         ▓▓▌▐    ▓▓▌▐    ▓▓▌▐      ▓▓▌▐    ▓▓▌▐ ▓▓▌▐    ▓▓▌▐ ▓▓▌▐    ▓▓▌▐      ▓▓▌▐    ▓▓▌▐ ▓▓▌▐    ▓▓▌▐  ▓▓▌▐    ▓▓▌▐  ▓▓▌▐    ▓▓▌▐
        ▓▓▌▐ ▓▓▌▐    ▓▓▌▐ ▓▓▌▐         ▓▓▌▐    ▓▓▌▐    ▓▓▌▐      ▓▓▌▐    ▓▓▌▐ ▓▓▌▐    ▓▓▌▐ ▓▓▌▐    ▓▓▌▐      ▓▓▌▐    ▓▓▌▐ ▓▓▌▐    ▓▓▌▐  ▓▓▌▐    ▓▓▌▐  ▓▓▌▐    ▓▓▌▐
▓▓▓▓▓▓▓▓▓▓▌▐ ▓▓▌▐    ▓▓▌▐ ▓▓▌▐         ▓▓▌▐    ▓▓▌▐    ▓▓▌▐      ▓▓▌▐    ▓▓▌▐ ▓▓▌▐    ▓▓▌▐ ▓▓▌▐    ▓▓▌▐      ▓▓▌▐    ▓▓▌▐ ▓▓▓▓▓▓▓▓▓▓▓▌▐ ▓▓▌▐    ▐▓▓▌▐ ▓▓▌▐    ▓▓▌▐
██▌▐         ██▌▐    ██▌▐ ██▌▐         ██▌▐    ██▌▐    ██▌▐      ██████████▌▐ ██████████▌▐ ██████████▌▐      ██▌▐    ██▌▐ ██▌▐     ██▌▐ ██▌▐     ██▌▐ ██████████▌▐
▓▓▌▐         ▓▓▌▐    ▓▓▌▐ ▓▓▌▐         ▓▓▌▐    ▓▓▌▐    ▓▓▌▐      ▓▓▌▐    ▓▓▌▐         ▓▓▌▐ ▓▓▌▐    ▓▓▌▐      ▓▓▌▐    ▓▓▌▐ ▓▓▌▐     ▓▓▌▐ ▓▓▌▐     ▓▓▌▐ ▓▓▌▐    ▓▓▌▐
▒▒▌▐    ▒▒▌▐ ▒▒▌▐    ▒▒▌▐ ▒▒▌▐         ▒▒▌▐    ▒▒▌▐    ▒▒▌▐      ▒▒▌▐    ▒▒▌▐ ▒▒▌▐    ▒▒▌▐ ▒▒▌▐    ▒▒▌▐      ▒▒▌▐    ▒▒▌▐ ▒▒▌▐     ▒▒▌▐ ▒▒▌▐     ▒▒▌▐ ▒▒▌▐    ▒▒▌▐
░░░░░░░░░░▌▐ ░░░░░░░░░░▌▐ ░░░░░░░░░░▌▐ ░░░░░░░░░░▌▐    ░░▌▐      ░░▌▐    ░░▌▐ ░░░░░░░░░░▌▐ ░░▌▐    ░░▌▐      ░░░░░░░░░░▌▐ ░░▌▐     ░░▌▐ ░░░░░░░░░░░▌▐ ░░▌▐    ░░▌▐
"""

ART_WIDTH = max((len(line) for line in ART.splitlines()), default=78)

_SUBTITLE_1 = f"Золотая Орда v{__version__} · OSINT-Tool Owner - @kartelmapk67 (TIKTOK)"
_SUBTITLE_2 = ""
_LEGAL = "Только законное использование. Вы отвечаете за соблюдение закона."


def _pad(text_length: int, width: int) -> str:
    return " " * max(0, (width - text_length) // 2)


NEON_CYAN_ANSI = "\033[38;2;64;200;255m"
NEON_BLUE_ANSI = "\033[38;2;86;128;255m"


def banner(
    no_color: bool = False,
    width: int | None = None,
    stats_line: str | None = None,
    palette: str = "gold",
    phase: int = 0,
) -> str:
    neon = palette == "neon"
    if width is None:
        width = shutil.get_terminal_size((120, 24)).columns
    width = max(40, width)
    pad = " " * max(0, (width - ART_WIDTH) // 2)
    lines: list[str] = []
    if no_color:
        lines.extend(pad + line for line in ART.splitlines())
        lines.append(pad + "═" * ART_WIDTH if neon else pad + "─" * ART_WIDTH)
        lines.append(_pad(len(_SUBTITLE_1), width) + _SUBTITLE_1)
        lines.append(_pad(len(_SUBTITLE_2), width) + _SUBTITLE_2)
        if stats_line:
            lines.append(_pad(len(stats_line), width) + stats_line)
        lines.append(_pad(len(_LEGAL), width) + _LEGAL)
    elif neon:
        lines.extend(pad + line for line in fade(ART, stops=NEON_STOPS, phase=phase).splitlines())
        lines.append(pad + f"{NEON_CYAN_ANSI}{'═' * ART_WIDTH}{RESET_ANSI}")
        lines.append(_pad(len(_SUBTITLE_1), width) + f"{NEON_BLUE_ANSI}{_SUBTITLE_1}{RESET_ANSI}")
        lines.append(_pad(len(_SUBTITLE_2), width) + f"{NEON_BLUE_ANSI}{_SUBTITLE_2}{RESET_ANSI}")
        if stats_line:
            lines.append(_pad(len(stats_line), width) + f"{NEON_CYAN_ANSI}{stats_line}{RESET_ANSI}")
        lines.append(_pad(len(_LEGAL), width) + f"{NEON_BLUE_ANSI}{_LEGAL}{RESET_ANSI}")
    else:
        lines.extend(pad + line for line in fade(ART, phase=phase).splitlines())
        lines.append(pad + gold_dim("─" * ART_WIDTH))
        lines.append(_pad(len(_SUBTITLE_1), width) + gold(_SUBTITLE_1))
        lines.append(_pad(len(_SUBTITLE_2), width) + f"{GOLD_DEEP_ANSI}{_SUBTITLE_2}{RESET_ANSI}")
        if stats_line:
            lines.append(_pad(len(stats_line), width) + f"{GOLD_DEEP_ANSI}{stats_line}{RESET_ANSI}")
        lines.append(_pad(len(_LEGAL), width) + gold_dim(_LEGAL))
    return "\n".join(lines)


_MARKUP_RE = re.compile(r"\[[^\]]*\]")


def _plain(value: Any) -> str:
    text = value if isinstance(value, str) else str(value)
    return _MARKUP_RE.sub("", text)


if not HAVE_RICH:
    class box:
        HEAVY = "heavy"
        SQUARE = "square"

    class Text:
        def __init__(self, text: str = "", style: str | None = None) -> None:
            self.parts: list[tuple[str, str | None]] = [(text, style)]

        def append(self, text: str, style: str | None = None) -> "Text":
            self.parts.append((text, style))
            return self

        def append_text(self, text: "Text") -> "Text":
            self.parts.extend(text.parts)
            return self

        def __str__(self) -> str:
            return "".join(part for part, _ in self.parts)

    def _wrap(text: str, width: int) -> list[str]:
        width = max(8, width)
        out: list[str] = []
        for line in text.splitlines() or [""]:
            while len(line) > width:
                cut = line.rfind(" ", 0, width)
                if cut <= 0:
                    nxt = line.find(" ", width)
                    if nxt == -1:
                        break
                    cut = nxt
                out.append(line[:cut].rstrip())
                line = line[cut:].lstrip()
            out.append(line)
        return out

    def _render_lines(obj: Any, width: int) -> list[str]:
        if isinstance(obj, Table):
            return obj.render(width)
        if isinstance(obj, Panel):
            return obj.render(width)
        if isinstance(obj, Text):
            return str(obj).splitlines() or [""]
        return _plain(obj).splitlines() or [""]

    class Table:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.title = _plain(kwargs.get("title") or "")
            self.is_grid = False
            self.columns: list[str] = []
            self.rows: list[list[str]] = []

        @classmethod
        def grid(cls, **kwargs: Any) -> "Table":
            table = cls()
            table.is_grid = True
            return table

        def add_column(self, header: str = "", **kwargs: Any) -> None:
            self.columns.append(_plain(header))

        def add_row(self, *cells: Any, **kwargs: Any) -> None:
            self.rows.append([
                str(cell) if isinstance(cell, Text) else _plain(cell)
                for cell in cells
            ])

        def render(self, width: int) -> list[str]:
            if not self.columns:
                return []
            natural: list[int] = []
            minimum: list[int] = []
            for index, column in enumerate(self.columns):
                cells = [column] + [row[index] for row in self.rows if index < len(row)]
                longest = 0
                longest_word = 0
                for cell in cells:
                    for line in cell.splitlines() or [""]:
                        longest = max(longest, len(line))
                        for word in line.split():
                            longest_word = max(longest_word, len(word))
                natural.append(min(longest, 44))
                if longest <= 12:
                    minimum.append(longest)
                else:
                    minimum.append(min(max(longest_word, 4), 24))
            total = sum(natural) + 3 * (len(natural) - 1)
            limit = max(30, width - 4)
            if total > limit:
                scale = limit / total
                widths = [
                    max(minimum[index], int(natural[index] * scale))
                    for index in range(len(natural))
                ]
            else:
                widths = natural
            lines: list[str] = []
            if self.title:
                lines.append(self.title)
                lines.append("")
            if not self.is_grid:
                lines.append(" | ".join(
                    column.ljust(widths[index])
                    for index, column in enumerate(self.columns)
                ))
                lines.append("-+-".join("-" * value for value in widths))
            for row in self.rows:
                cells = [
                    _wrap(cell, widths[index] if index < len(widths) else widths[-1])
                    for index, cell in enumerate(row)
                ]
                height = max((len(cell) for cell in cells), default=1)
                for line_index in range(height):
                    parts: list[str] = []
                    for index, cell in enumerate(cells):
                        value = widths[index] if index < len(widths) else widths[-1]
                        parts.append((cell[line_index] if line_index < len(cell) else "").ljust(value))
                    lines.append(" | ".join(parts))
            return lines

    class Panel:
        def __init__(self, content: Any, title: str | None = None, subtitle: str | None = None, **kwargs: Any) -> None:
            self.content = content
            self.title = _plain(title) if title else ""
            self.subtitle = _plain(subtitle) if subtitle else ""

        def render(self, width: int) -> list[str]:
            lines: list[str] = []
            header = self.title
            if self.subtitle:
                header = f"{header}  ·  {self.subtitle}" if header else self.subtitle
            if header:
                lines.append(header)
                lines.append("=" * max(10, min(width, 78)))
            lines.extend("  " + line for line in _render_lines(self.content, max(20, width - 2)))
            return lines

    class Console:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.file = kwargs.get("file") or sys.stdout
            self.no_color = bool(kwargs.get("no_color"))
            self.width = int(kwargs.get("width") or 120)

        def print(self, *objects: Any, **kwargs: Any) -> None:
            if not objects:
                self.file.write("\n")
                self.file.flush()
                return
            for obj in objects:
                for line in _render_lines(obj, self.width):
                    self.file.write(line + "\n")
            self.file.flush()

        def rule(self, title: Any = "", **kwargs: Any) -> None:
            text = str(title) if isinstance(title, Text) else _plain(title)
            width = min(self.width, 120)
            if not text:
                self.print("─" * width)
                return
            pad = max(0, (width - len(text) - 2) // 2)
            tail = max(0, width - pad - len(text) - 2)
            self.print("─" * pad + " " + text + " " + "─" * tail)


def _cell(value: Any) -> Text:
    return Text(str(value))


QTYPE_TITLES: dict[str, str] = {
    "email": "Email",
    "phone": "Телефон",
    "username": "Логин / никнейм",
    "password": "Пароль",
}


@dataclass
class LeakRecord:
    """Одна найденная запись из утечки."""

    provider: str
    source: str
    breach_date: str | None = None
    fields: dict[str, str] = field(default_factory=dict)


@dataclass
class ProviderResult:
    """Итог запроса к одному провайдеру."""

    provider: str
    status: str
    records: list[LeakRecord] = field(default_factory=list)
    message: str = ""
    meta: dict[str, object] = field(default_factory=dict)
    raw: str | None = None


_PHONE_NON_DIGITS = re.compile(r"\D+")


def normalize_phone(raw: str) -> list[str]:
    """Приводит телефон к вариантам поиска: +79XXXXXXXXX и 79XXXXXXXXX."""
    raw = (raw or "").strip()
    digits = _PHONE_NON_DIGITS.sub("", raw)
    if not digits:
        return [raw]
    if len(digits) == 11 and digits.startswith("8"):
        digits = "7" + digits[1:]
    elif len(digits) == 10:
        digits = "7" + digits
    candidates = ["+" + digits, digits]
    unique: list[str] = []
    for candidate in candidates:
        if candidate not in unique:
            unique.append(candidate)
    return unique[:3]


def _search_one(provider: "BaseProvider", qtype: str, query: str) -> ProviderResult:
    try:
        records = provider.search(qtype, query)
    except ProviderError as exc:
        return ProviderResult(
            provider=provider.name,
            status="error",
            message=str(exc),
            meta=dict(provider.last_meta),
            raw=provider.last_raw,
        )
    except requests.RequestException as exc:
        return ProviderResult(
            provider=provider.name,
            status="error",
            message=f"сетевая ошибка: {exc.__class__.__name__}: {exc}",
            meta=dict(provider.last_meta),
        )
    except Exception as exc:
        return ProviderResult(
            provider=provider.name,
            status="error",
            message=f"неожиданная ошибка: {exc.__class__.__name__}: {exc}",
        )

    meta = dict(provider.last_meta)
    total = len(records)
    if provider.limit and total > provider.limit:
        meta["truncated"] = f"показаны первые {provider.limit} из {total}"
        records = records[: provider.limit]
    return ProviderResult(
        provider=provider.name,
        status="ok" if records else "empty",
        records=records,
        message="" if records else "в базах провайдера ничего не найдено",
        meta=meta,
        raw=provider.last_raw,
    )


def run_search(providers: Sequence["BaseProvider"], qtype: str, query: str, max_workers: int = 8) -> list[ProviderResult]:
    """Выполняет запрос одного типа по всем провайдерам параллельно."""
    skipped: list[ProviderResult] = []
    active: list[BaseProvider] = []
    for provider in providers:
        if qtype not in provider.supported_types:
            skipped.append(
                ProviderResult(
                    provider=provider.name,
                    status="skipped",
                    message="тип запроса не поддерживается этим провайдером",
                )
            )
        else:
            active.append(provider)
    if not active:
        return skipped
    workers = max(1, min(len(active), max(1, int(max_workers))))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ls") as pool:
        futures = {pool.submit(_search_one, provider, qtype, query): provider for provider in active}
        by_name = {provider.name: future.result() for future, provider in futures.items()}
    return skipped + [by_name[provider.name] for provider in active]


def dedupe_results(results: Sequence[ProviderResult]) -> list[ProviderResult]:
    """Убирает дубли записей одного провайдера."""
    merged: dict[str, ProviderResult] = {}
    seen: dict[str, set] = {}
    for result in results:
        target = merged.get(result.provider)
        if target is None:
            target = ProviderResult(
                provider=result.provider,
                status=result.status,
                message=result.message,
                meta=dict(result.meta),
                raw=result.raw,
            )
            merged[result.provider] = target
            seen[result.provider] = set()
        for record in result.records:
            key = (record.source, record.breach_date, tuple(sorted(record.fields.items())))
            if key in seen[result.provider]:
                continue
            seen[result.provider].add(key)
            target.records.append(record)
        if target.records:
            target.status = "ok"
            target.message = ""
    return list(merged.values())


def combine_records(results: Sequence[ProviderResult]) -> list[dict]:
    """Совмещает записи всех провайдеров: один источник — одна строка."""
    merged: dict[str, dict] = {}
    for result in results:
        if result.status != "ok":
            continue
        for record in result.records:
            key = record.source.strip().lower()
            if not key:
                continue
            entry = merged.get(key)
            if entry is None:
                entry = {
                    "source": record.source.strip(),
                    "date": record.breach_date or "",
                    "providers": [],
                    "fields": {},
                }
                merged[key] = entry
            if result.provider not in entry["providers"]:
                entry["providers"].append(result.provider)
            if not entry["date"] and record.breach_date:
                entry["date"] = record.breach_date
            for field_key, field_value in record.fields.items():
                if field_value and field_key not in entry["fields"]:
                    entry["fields"][field_key] = str(field_value)
    return sorted(merged.values(), key=lambda item: item["source"].lower())


USER_AGENT = "ZolotayaOrda/2.8 (OSINT research tool; authorized use only)"


def _retry(total: int, backoff: float, statuses: tuple[int, ...], methods: tuple[str, ...]) -> Retry:
    base = {"total": total, "backoff_factor": backoff, "status_forcelist": statuses}
    try:
        return Retry(allowed_methods=methods, respect_retry_after_header=True, **base)
    except TypeError:
        pass
    try:
        return Retry(method_whitelist=methods, **base)
    except TypeError:
        return Retry(**base)


class BaseProvider:
    """Родитель всех провайдеров."""

    name = "base"
    display_name = "Base"
    description = ""
    requires: tuple[str, ...] = ()
    supported_types: tuple[str, ...] = ()
    free = True

    def __init__(
        self,
        cfg: dict | None = None,
        timeout: int = 30,
        limit: int = 0,
        debug: bool = False,
        proxy: str | None = None,
    ) -> None:
        self.cfg: dict = cfg or {}
        self.timeout = max(1, int(timeout))
        self.limit = max(0, int(limit))
        self.debug = debug
        self.last_meta: dict = {}
        self.last_raw: str | None = None
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT})
        if proxy:
            self.session.proxies.update({"http": proxy, "https": proxy})
        adapter = HTTPAdapter(max_retries=_retry(2, 1.0, (429, 500, 502, 503, 504), ("GET", "POST")))
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)

    def search(self, qtype: str, query: str) -> list[LeakRecord]:
        self.last_meta, self.last_raw = {}, None
        if qtype not in self.supported_types:
            raise ProviderError(f"провайдер '{self.name}' не поддерживает тип '{qtype}'")
        return list(self._search(qtype, query))

    def _base_url(self, default: str) -> str:
        return str(self.cfg.get("base_url") or default).rstrip("/")

    def _parse_json(self, resp: requests.Response) -> Any:
        try:
            data = resp.json()
        except ValueError as exc:
            raise ProviderError(
                f"некорректный JSON в ответе (HTTP {resp.status_code}): {exc}"
            ) from exc
        if self.debug:
            self.last_raw = json.dumps(data, ensure_ascii=False)[:8000]
        return data

    def _get_json(
        self,
        url: str,
        *,
        context: str,
        timeout: int | None = None,
        params: dict | None = None,
        headers: dict | None = None,
    ) -> Any:
        """GET + проверка статуса + разбор JSON: общий путь для провайдеров."""
        resp = self.session.get(
            url,
            params=params,
            headers=headers,
            timeout=self.timeout if timeout is None else max(1, int(timeout)),
        )
        self._raise_for_status(resp, context)
        return self._parse_json(resp)

    def _raise_for_status(self, resp: requests.Response, context: str = "") -> None:
        if resp.status_code < 400:
            return
        if resp.status_code == 429:
            raise RateLimitError(f"{context}: HTTP 429 — лимит запросов исчерпан, повторите позже")
        if resp.status_code in (401, 403):
            raise ProviderError(
                f"{context}: HTTP {resp.status_code} — доступ запрещён "
                f"(ограничение сервиса или блокировка по IP)"
            )
        body = resp.text[:200].replace("\n", " ")
        raise ProviderError(f"{context}: HTTP {resp.status_code} — {body}")


HIBP_DEFAULT_BASE = "https://haveibeenpwned.com/api/v3"


class PwnedPasswordsProvider(BaseProvider):
    name = "pwnedpasswords"
    display_name = "Pwned Passwords (HIBP)"
    description = "Проверка пароля по миллиардам слитых паролей; k-анонимность"
    requires = ()
    supported_types = ("password",)
    free = True

    def _search(self, qtype: str, query: str) -> list[LeakRecord]:
        base = self._base_url("https://api.pwnedpasswords.com")
        sha1 = hashlib.sha1(query.encode("utf-8"), usedforsecurity=False).hexdigest().upper()
        resp = self.session.get(
            f"{base}/range/{sha1[:5]}",
            headers={"Add-Padding": "true", "User-Agent": USER_AGENT},
            timeout=self.timeout,
        )
        self._raise_for_status(resp, "pwnedpasswords/range")
        count: int | None = None
        for line in resp.text.splitlines():
            line = line.strip()
            if not line or ":" not in line:
                continue
            suffix, _, raw_count = line.partition(":")
            if suffix.strip().upper() == sha1[5:]:
                try:
                    count = int(raw_count.strip())
                except ValueError:
                    count = None
                break
        if not count:
            return []
        return [
            LeakRecord(
                provider=self.name,
                source="Pwned Passwords (HIBP)",
                fields={
                    "exposure_count": f"{count:,}".replace(",", " "),
                    "verdict": "пароль найден в слитых базах — использовать его нельзя",
                },
            )
        ]


def fetch_all_breaches(
    cfg: dict | None = None,
    timeout: int = 30,
    domain: str | None = None,
    debug: bool = False,
    proxy: str | None = None,
) -> list[dict]:
    """Каталог известных утечек HIBP (/breaches), бесплатно и без ключа."""
    base = str((cfg or {}).get("base_url") or HIBP_DEFAULT_BASE).rstrip("/")
    params = {"Domain": domain} if domain else {}
    session = make_session(proxy)
    resp = session.get(f"{base}/breaches", params=params, timeout=timeout)
    if resp.status_code == 404:
        return []
    if resp.status_code >= 400:
        raise ProviderError(f"hibp/breaches: HTTP {resp.status_code} — {resp.text[:200]}")
    try:
        data = resp.json()
    except ValueError as exc:
        raise ProviderError(f"hibp/breaches: некорректный JSON: {exc}") from exc
    if debug:
        print("[debug] /breaches:", json.dumps(data, ensure_ascii=False)[:8000], file=sys.stderr)
    if not isinstance(data, list):
        raise ProviderError("hibp/breaches: ожидался список утечек в ответе")
    return [item for item in data if isinstance(item, dict)]


LEAKCHECK_PUBLIC_DEFAULT_BASE = "https://leakcheck.io/api"


class LeakCheckPublicProvider(BaseProvider):
    name = "leakcheck-public"
    display_name = "LeakCheck (public)"
    description = "Публичный API LeakCheck: число записей и источники"
    requires = ()
    supported_types = ("email", "phone", "username")
    free = True

    def _search(self, qtype: str, query: str) -> list[LeakRecord]:
        base = self._base_url(LEAKCHECK_PUBLIC_DEFAULT_BASE)
        resp = self.session.get(
            f"{base}/public",
            params={"check": query},
            headers={"Accept": "application/json"},
            timeout=self.timeout,
        )
        self._raise_for_status(resp, "leakcheck-public")
        data = self._parse_json(resp)
        if not isinstance(data, dict):
            raise ProviderError("leakcheck-public: ожидался JSON-объект в ответе")
        if not data.get("success"):
            error = data.get("error") or data.get("message") or data
            raise ProviderError(f"leakcheck-public: {str(error)[:300]}")
        try:
            found = int(data.get("found") or 0)
        except (TypeError, ValueError):
            found = 0
        self.last_meta["found"] = f"найдено записей: {found:,}".replace(",", " ")
        fields_present = ", ".join(str(item) for item in (data.get("fields") or []))
        common: dict[str, str] = {}
        if fields_present:
            common["fields_present"] = fields_present
        if found:
            common["found_records"] = f"{found:,}".replace(",", " ")
        records: list[LeakRecord] = []
        for index, src in enumerate(data.get("sources") or []):
            if not isinstance(src, dict):
                continue
            records.append(
                LeakRecord(
                    provider=self.name,
                    source=str(src.get("name") or "неизвестный источник"),
                    breach_date=str(src.get("date")) if src.get("date") else None,
                    fields=dict(common) if index == 0 else {},
                )
            )
        return records


XPOSEDORNOT_DEFAULT_BASE = "https://api.xposedornot.com/v1"


class XposedOrNotProvider(BaseProvider):
    name = "xposedornot"
    display_name = "XposedOrNot"
    description = "Проверка email по агрегированной базе утечек"
    requires = ()
    supported_types = ("email",)
    free = True

    def _search(self, qtype: str, query: str) -> list[LeakRecord]:
        base = self._base_url(XPOSEDORNOT_DEFAULT_BASE)
        url = f"{base}/check-email/{quote(query, safe='')}"
        resp = self.session.get(url, timeout=self.timeout)
        if resp.status_code in (400, 404):
            return []
        self._raise_for_status(resp, "xposedornot/check-email")
        data = self._parse_json(resp)
        if not isinstance(data, dict):
            raise ProviderError("xposedornot: ожидался JSON-объект в ответе")
        if data.get("Error"):
            raise ProviderError(f"xposedornot: {data['Error']}")
        names: list[str] = []
        stack = list(data.get("breaches") or [])
        while stack:
            item = stack.pop(0)
            if isinstance(item, (list, tuple)):
                stack.extend(item)
            elif item:
                names.append(str(item))
        records: list[LeakRecord] = []
        for index, name in enumerate(names):
            fields: dict[str, str] = {}
            if index == 0:
                fields["found_records"] = f"всего утечек с этим email: {len(names)}"
            records.append(LeakRecord(provider=self.name, source=name, fields=fields))
        return records


PSBDMP_DEFAULT_BASE = "https://psbdmp.ws/api"


def _epoch_to_date(value: Any) -> str | None:
    """Эпоха (сек или мс) → 'YYYY-MM-DD'; неудача — None."""
    try:
        stamp = int(value)
    except (TypeError, ValueError):
        return None
    if stamp > 10**12:
        stamp //= 1000
    try:
        return datetime.fromtimestamp(stamp, tz=timezone.utc).strftime("%Y-%m-%d")
    except (OverflowError, OSError, ValueError):
        return None


def _fmt_num(value: Any) -> str | None:
    """Число → строка с пробелами между разрядами; не-число — как есть."""
    if value in (None, ""):
        return None
    try:
        return f"{int(value):,}".replace(",", " ")
    except (TypeError, ValueError):
        return str(value)


def _ru_flag(value: Any) -> str | None:
    if value is None:
        return None
    return "да" if value else "нет"


def parse_psbdmp_payload(data: Any, provider: str) -> list[LeakRecord]:
    """Разбирает ответ psbdmp.ws; незнакомая структура не приводит к падению."""
    if not isinstance(data, dict):
        raise ProviderError("psbdmp: ожидался JSON-объект в ответе")
    items = data.get("data")
    if not isinstance(items, list):
        raise ProviderError("psbdmp: нет списка паст")
    count = _parse_count(data.get("count")) or len(items)
    records: list[LeakRecord] = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        paste_id = str(item.get("id") or item.get("_id") or "").strip()
        if not paste_id:
            continue
        fields: dict[str, str] = {}
        date = _epoch_to_date(item.get("date") or item.get("time"))
        if date:
            fields["дата"] = date
        if index == 0:
            fields["всего_паст"] = str(count)
        records.append(
            LeakRecord(provider=provider, source=f"Pastebin {paste_id}", fields=fields)
        )
    return records


class PsbdmpProvider(BaseProvider):
    """psbdmp.ws — публичный индекс дампов Pastebin (без ключа)."""

    name = "psbdmp"
    display_name = "Pastebin Dumps (psbdmp.ws)"
    description = "Поиск запроса по индексу слитых паст Pastebin; без ключа"
    requires = ()
    supported_types = ("email", "username")
    free = True

    def _search(self, qtype: str, query: str) -> list[LeakRecord]:
        base = self._base_url(PSBDMP_DEFAULT_BASE)
        data = self._get_json(f"{base}/search/{quote(query, safe='')}", context="psbdmp/search")
        return parse_psbdmp_payload(data, provider=self.name)


EMAILREP_DEFAULT_BASE = "https://api.emailrep.io"


def parse_emailrep_payload(data: Any, provider: str) -> list[LeakRecord]:
    """Разбирает ответ emailrep.io; пустые/неизвестные поля пропускаются."""
    if not isinstance(data, dict):
        raise ProviderError("emailrep: ожидался JSON-объект в ответе")
    if data.get("status") == "fail":
        raise ProviderError(f"emailrep: {short(str(data.get('info') or data), 160)}")
    rows: list[tuple[str, str | None]] = [
        ("репутация", data.get("reputation")),
        ("подозрительный", _ru_flag(data.get("suspicious"))),
        ("упоминаний в сети", _fmt_num(data.get("references"))),
        (
            "утечки",
            "email есть в утечках" if data.get("leaked")
            else ("в утечках не замечен" if data.get("leaked") is False else None),
        ),
        ("реклама/спам", _ru_flag(data.get("spam"))),
    ]
    details = data.get("data") or {}
    if isinstance(details, dict):
        rows.append(("учётные данные слиты", _ru_flag(details.get("credentials_leaked"))))
        rows.append(("взломы домена", _ru_flag(details.get("data_breach"))))
        rows.append(("публичные профили", _ru_flag(details.get("profiles"))))
    pairs = [(key, str(value)) for key, value in rows if value not in (None, "", "None")]
    if not pairs:
        raise ProviderError("emailrep: пустой ответ")
    return [LeakRecord(provider=provider, source="EmailRep", fields=dict(pairs))]


class EmailRepProvider(BaseProvider):
    """EmailRep — репутация email и признак утечки (анонимно, без ключа)."""

    name = "emailrep"
    display_name = "EmailRep"
    description = "Репутация email: подозрительность, упоминания, признак утечки"
    requires = ()
    supported_types = ("email",)
    free = True

    def _search(self, qtype: str, query: str) -> list[LeakRecord]:
        base = self._base_url(EMAILREP_DEFAULT_BASE)
        return parse_emailrep_payload(
            self._get_json(
                f"{base}/scan/{quote(query, safe='')}",
                context="emailrep/scan",
                headers={"Accept": "application/json"},
            ),
            provider=self.name,
        )


def password_strength_fields(password: str) -> dict[str, str]:
    """Длина, набор символов и энтропия по Шеннону; пароль никуда не отправляется."""
    length = len(password)
    has_lower = any(char.islower() for char in password)
    has_upper = any(char.isupper() for char in password)
    has_digit = any(char.isdigit() for char in password)
    has_special = any(not char.isalnum() for char in password)
    present = []
    if has_lower:
        present.append("строчные")
    if has_upper:
        present.append("заглавные")
    if has_digit:
        present.append("цифры")
    if has_special:
        present.append("спецсимволы")
    alphabet = (26 if has_lower else 0) + (26 if has_upper else 0)
    alphabet += (10 if has_digit else 0) + (33 if has_special else 0)
    if not alphabet:
        alphabet = max(100, length * 2)
    entropy = length * math.log2(alphabet) if length and alphabet > 1 else 0.0
    if entropy < 28:
        verdict = "слабый — подобрать легко"
    elif entropy < 50:
        verdict = "средний — для важных аккаунтов недостаточно"
    elif entropy < 70:
        verdict = "хороший — подходит для обычных сервисов"
    else:
        verdict = "сильный"
    return {
        "длина": str(length),
        "набор": ", ".join(present) if present else "символы вне ASCII",
        "алфавит": f"{alphabet} символов",
        "энтропия": f"~{entropy:.0f} бит",
        "оценка": verdict,
    }


class LocalPasswordStrengthProvider(BaseProvider):
    """Офлайн-оценка стойкости пароля: без сети, пароль не покидает машину."""

    name = "local-password"
    display_name = "Локальный анализ пароля"
    description = "Длина, набор символов и энтропия; без сети и передачи пароля"
    requires = ()
    supported_types = ("password",)
    free = True

    def _search(self, qtype: str, query: str) -> list[LeakRecord]:
        return [
            LeakRecord(provider=self.name, source="Локальный анализ", fields=password_strength_fields(query))
        ]


PROVIDER_CLASSES: tuple[type[BaseProvider], ...] = (
    PwnedPasswordsProvider,
    XposedOrNotProvider,
    LeakCheckPublicProvider,
    PsbdmpProvider,
    EmailRepProvider,
    LocalPasswordStrengthProvider,
)

PROVIDER_ALIASES: dict[str, str] = {
    "pwned-passwords": "pwnedpasswords",
    "lcfree": "leakcheck-public",
    "leakcheckfree": "leakcheck-public",
    "xon": "xposedornot",
    "pastebin": "psbdmp",
    "dumps": "psbdmp",
    "erep": "emailrep",
}


def resolve_provider_names(raw: str | None) -> list[str] | None:
    """Разбирает --providers 'xposedornot, leakcheck-public' в список имён или None."""
    if not raw:
        return None
    names: list[str] = []
    known = {cls.name for cls in PROVIDER_CLASSES}
    for token in raw.replace(";", ",").split(","):
        token = token.strip().lower()
        if not token:
            continue
        token = PROVIDER_ALIASES.get(token, token)
        if token not in known:
            raise ProviderError(
                f"неизвестный провайдер '{token}'. Доступны: {', '.join(sorted(known))}"
            )
        if token not in names:
            names.append(token)
    return names or None


def build_providers(
    config: Config,
    timeout: int,
    limit: int,
    debug: bool = False,
    only: list[str] | None = None,
    proxy: str | None = None,
) -> list[BaseProvider]:
    """Создаёт экземпляры провайдеров по конфигурации."""
    providers: list[BaseProvider] = []
    for cls in PROVIDER_CLASSES:
        if only and cls.name not in only:
            continue
        providers.append(
            cls(
                config.provider_cfg(cls.name),
                timeout=timeout,
                limit=limit,
                debug=debug,
                proxy=proxy,
            )
        )
    return providers


OSINT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)


def make_session(proxy: str | None = None) -> requests.Session:
    """Сессия для OSINT-запросов с браузерным User-Agent и ретраями."""
    session = requests.Session()
    session.headers.update({
        "User-Agent": OSINT_UA,
        "Accept-Language": "ru,en;q=0.8",
        "Accept": "application/json, text/plain, */*",
    })
    if proxy:
        session.proxies.update({"http": proxy, "https": proxy})
    adapter = HTTPAdapter(max_retries=_retry(1, 0.5, (500, 502, 503, 504), ("GET", "POST", "HEAD")))
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def short(obj: Any, length: int = 200) -> str:
    """Короткое текстовое представление тела ответа для сообщений об ошибках."""
    return str(obj)[:length].replace("\n", " ")


DEFAULT_BASE_URL = "https://htmlweb.ru/geo/api.php"


@dataclass
class PhoneGeoInfo:
    """Структурированные данные о номере телефона."""

    number: str = ""
    country: str | None = None
    country_full: str | None = None
    country_code: str | None = None
    country_telcod: str | None = None
    region: str | None = None
    okrug: str | None = None
    rajon: str | None = None
    city: str | None = None
    operator: str | None = None
    operator_brand: str | None = None
    operator_range: str | None = None
    is_mobile: bool | None = None
    mcc: str | None = None
    telcod: str | None = None
    post: str | None = None
    latitude: str | None = None
    longitude: str | None = None
    timezone: str | None = None
    language: str | None = None
    location: str | None = None
    wiki: str | None = None
    limit: int | None = None
    raw: dict = field(default_factory=dict, repr=False)

    def to_dict(self) -> dict:
        data = asdict(self)
        data.pop("raw", None)
        return {key: value for key, value in data.items() if value is not None}


def _first_city(data: dict) -> dict:
    block = data.get("0")
    if isinstance(block, dict) and block:
        return block
    block = data.get("capital")
    if isinstance(block, dict) and block:
        return block
    return {}


def lookup_phone(
    number: str,
    proxy: str | None = None,
    timeout: int = 12,
    base_url: str | None = None,
) -> PhoneGeoInfo:
    """Запрашивает гео/оператора по номеру через htmlweb.ru."""
    session = make_session(proxy)
    url = f"{(base_url or DEFAULT_BASE_URL).rstrip('/')}?json&telcod={quote(number)}"
    try:
        resp = session.get(url, timeout=timeout)
    except requests.RequestException as exc:
        raise OsintError(f"htmlweb.ru недоступен: {exc.__class__.__name__}: {exc}") from exc
    if resp.status_code >= 400:
        raise OsintError(f"htmlweb.ru: HTTP {resp.status_code} — {short(resp.text)}")
    try:
        data = resp.json()
    except ValueError as exc:
        raise OsintError(
            "htmlweb.ru вернул не JSON — проверьте формат номера, нужен код страны (например +7 вместо 8…)"
        ) from exc
    if not isinstance(data, dict):
        raise OsintError("htmlweb.ru: неожиданный формат ответа")
    if data.get("error"):
        raise OsintError(f"htmlweb.ru: {short(data.get('error'))}")
    raw_limit = data.get("limit")
    try:
        limit = int(raw_limit)
    except (TypeError, ValueError):
        limit = None
    if limit is not None and limit <= 0:
        raise OsintError("htmlweb.ru: суточный лимит бесплатных запросов исчерпан, повторите позже")
    if data.get("status_error"):
        raise OsintError("htmlweb.ru: данные по номеру не найдены")

    country = data.get("country") or {}
    region = data.get("region") or {}
    city_block = _first_city(data)
    info = PhoneGeoInfo(
        number=number,
        country=country.get("name"),
        country_full=data.get("fullname") or country.get("fullname"),
        country_code=country.get("country_code3") or country.get("id"),
        country_telcod=str(country.get("telcod")) if country.get("telcod") is not None else None,
        region=region.get("name"),
        okrug=data.get("okrug") or region.get("okrug"),
        rajon=(data.get("rajon") or {}).get("name"),
        city=data.get("city") or city_block.get("name"),
        operator=city_block.get("oper"),
        operator_brand=city_block.get("oper_brand"),
        operator_range=city_block.get("def"),
        is_mobile=bool(city_block.get("mobile")) if city_block.get("mobile") is not None else None,
        mcc=str(country.get("mcc")) if country.get("mcc") is not None else None,
        telcod=str(data.get("city_telcod")) if data.get("city_telcod") is not None else None,
        post=str(city_block.get("post") or data.get("post") or "") or None,
        latitude=str(city_block.get("latitude") or data.get("latitude") or "") or None,
        longitude=str(city_block.get("longitude") or data.get("longitude") or "") or None,
        timezone=city_block.get("tz") or data.get("tz"),
        language=country.get("lang"),
        location=country.get("location") or data.get("location"),
        wiki=city_block.get("wiki"),
        limit=limit,
        raw=data,
    )
    return info


def phone_quick_links(number: str) -> list[tuple[str, str]]:
    """Ссылки для ручной проверки номера в мессенджерах и поисковиках."""
    digits = re.sub(r"\D", "", number)
    if len(digits) == 11 and digits.startswith("8"):
        digits = "7" + digits[1:]
    elif len(digits) == 10:
        digits = "7" + digits
    e164 = f"+{digits}" if digits else number
    return [
        ("WhatsApp (профиль по номеру)", f"https://api.whatsapp.com/send?phone={e164}"),
        ("Viber (профиль по номеру)", f"viber://add?number={e164}"),
        ("Skype (звонок)", f"skype:{e164}?call"),
        ("Instagram (сброс пароля)", "https://www.instagram.com/accounts/password/reset"),
        ("Facebook (восстановление)", "https://facebook.com/login/identify/?ctx=recover&ars=royal_blue_bar"),
        ("LinkedIn (восстановление)", "https://www.linkedin.com/checkpoint/rp/request-password-reset"),
        ("Одноклассники (восстановление)", "https://ok.ru/dk?st.cmd=anonymRecoveryStartPhoneLink"),
        ("X/Twitter (сброс пароля)", "https://twitter.com/account/begin_password_reset"),
        ("Telegram (профиль по номеру)", f"https://t.me/{digits}"),
        ("Поиск в Яндекс", f"https://yandex.ru/yandsearch?text={quote(number)}"),
        ("Поиск в Google", f"https://www.google.com/search?q={quote(number)}"),
        ("Avito (объявления с номером)", f"https://www.avito.ru/all?q={digits}"),
        ("Youla (объявления с номером)", f"https://youla.ru/search?q={digits}"),
        ("Прямой звонок", f"tel:{e164}"),
    ]


def debug_dump_phone(info: PhoneGeoInfo) -> str:
    return json.dumps(info.raw, ensure_ascii=False)[:8000]


CALLTRACER_URL = "https://calltracer.io/api/lookup"
NUMVERIFY_URL = "http://apilayer.net/api/validate"

_PN_TYPES = {
    0: "фиксированный",
    1: "мобильный",
    2: "фиксированный или мобильный",
    3: "бесплатный",
    4: "платный",
    5: "коллективный",
    6: "VOIP",
    7: "личный номер",
    8: "пейджер",
    9: "универсальный аккаунт",
    10: "голосовая почта",
}


def _phone_digits(number: str) -> str:
    digits = re.sub(r"\D", "", number)
    if len(digits) == 11 and digits.startswith("8"):
        digits = "7" + digits[1:]
    elif len(digits) == 10:
        digits = "7" + digits
    return digits


def _phone_local_analysis(digits: str) -> list[tuple[str, str]] | None:
    """Офлайн-разбор номера библиотекой phonenumbers (если установлена)."""
    if not HAVE_PHONENUMBERS:
        return [("статус", "библиотека phonenumbers не установлена — pip install phonenumbers")]
    try:
        parsed = phonenumbers.parse("+" + digits)
    except Exception as exc:
        return [("ошибка разбора", short(str(exc), 120))]
    rows: list[tuple[str, str | None]] = [
        ("валидный", "да" if phonenumbers.is_valid_number(parsed) else "нет"),
        ("возможный", "да" if phonenumbers.is_possible_number(parsed) else "нет"),
        (
            "международный формат",
            phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.INTERNATIONAL),
        ),
        ("E.164", phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)),
        ("страна/гео", _pn_geocoder.description_for_number(parsed, "ru") or None),
        ("оператор", _pn_carrier.name_for_number(parsed, "ru") or None),
        ("тип линии", _PN_TYPES.get(phonenumbers.number_type(parsed))),
        ("часовые пояса", ", ".join(_pn_timezone.time_zones_for_number(parsed)) or None),
    ]
    return [(key, str(value)) for key, value in rows if value not in (None, "")]


def _phone_calltracer(session: requests.Session, digits: str, timeout: int) -> list[tuple[str, str]]:
    resp = session.get(f"{CALLTRACER_URL}/{digits}", timeout=timeout)
    if resp.status_code >= 400:
        raise ValueError(f"HTTP {resp.status_code}")
    data = resp.json()
    if not isinstance(data, dict):
        raise ValueError("неожиданный формат ответа")
    reports = data.get("reports") if isinstance(data.get("reports"), dict) else {}
    valid = data.get("is_valid")
    rows: list[tuple[str, str | None]] = [
        ("международный формат", data.get("international")),
        ("национальный формат", data.get("national")),
        ("страна", data.get("country")),
        ("тип номера", data.get("number_type")),
        ("валидный", ("да" if valid else "нет") if valid is not None else None),
        ("оператор", data.get("carrier")),
        ("локация", data.get("location")),
        ("спам-жалоб", str(reports["total"]) if reports.get("total") is not None else None),
        ("спам-оценка", str(reports["spam_score"]) if reports.get("spam_score") is not None else None),
        ("последняя жалоба", reports.get("last_reported_at")),
    ]
    pairs = [(key, str(value)) for key, value in rows if value not in (None, "")]
    if not pairs:
        raise ValueError("пустой ответ")
    return pairs


def _phone_numverify(session: requests.Session, digits: str, timeout: int) -> list[tuple[str, str]]:
    resp = session.get(
        NUMVERIFY_URL,
        params={"access_key": NUMVERIFY_KEY, "number": digits},
        timeout=timeout,
    )
    if resp.status_code >= 400:
        raise ValueError(f"HTTP {resp.status_code}")
    data = resp.json()
    if not isinstance(data, dict):
        raise ValueError("неожиданный формат ответа")
    error = data.get("error")
    if error:
        info = error.get("info") if isinstance(error, dict) else error
        raise ValueError(short(f"ключ: {info}", 160))
    valid = data.get("valid")
    rows: list[tuple[str, str | None]] = [
        ("валидный", ("да" if valid else "нет") if valid is not None else None),
        ("страна", data.get("country_name")),
        ("локация", data.get("location")),
        ("оператор", data.get("carrier")),
        ("тип линии", data.get("line_type")),
        ("международный формат", data.get("international_format")),
    ]
    pairs = [(key, str(value)) for key, value in rows if value not in (None, "")]
    if not pairs:
        raise ValueError("пустой ответ")
    return pairs


def deep_phone_lookup(
    number: str,
    proxy: str | None = None,
    timeout: int = 12,
) -> list[tuple[str, list[tuple[str, str]]]]:
    """Дополнительные источники по номеру: phonenumbers, CallTracer, Numverify."""
    digits = _phone_digits(number)
    if not digits:
        return []
    tasks: dict[str, Any] = {
        "Локальный разбор · phonenumbers": lambda session: _phone_local_analysis(digits),
        "CallTracer (спам-жалобы)": lambda session: _phone_calltracer(session, digits, timeout),
        "Numverify (валидация и оператор)": lambda session: _phone_numverify(session, digits, timeout),
        "DaData (оператор и регион)": lambda session: _dadata_phone_pairs(_dadata_clean(session, "phone", f"+{digits}", timeout)),
    }

    def run(name: str, fn: Any) -> tuple[str, list[tuple[str, str]] | None, str | None]:
        try:
            session = make_session(proxy)
            return name, fn(session), None
        except requests.RequestException as exc:
            return name, None, f"недоступен ({exc.__class__.__name__})"
        except Exception as exc:
            return name, None, short(f"{exc.__class__.__name__}: {exc}", 140)

    sections: list[tuple[str, list[tuple[str, str]]]] = []
    errors: list[tuple[str, str]] = []
    with ThreadPoolExecutor(max_workers=len(tasks), thread_name_prefix="phdeep") as pool:
        futures = {name: pool.submit(run, name, fn) for name, fn in tasks.items()}
        for name in tasks:
            result_name, pairs, error = futures[name].result()
            if pairs:
                sections.append((result_name, pairs))
            elif error:
                errors.append((result_name, error))
    if errors:
        sections.append(("Недоступные источники", errors))
    return sections


def print_source_sections(
    console: Console,
    sections: Sequence[tuple[str, list[tuple[str, str]]]],
    kind: str = "",
    target: str | None = None,
) -> None:
    if not sections:
        return
    title = Text("OSINT", style=THEME["title"])
    if kind:
        title.append(" · " + kind, style=GOLD_LIGHT)
    if target:
        title.append(" · " + target, style=GOLD_LIGHT)
    console.rule(title, style=THEME["border"])
    console.print()
    for name, pairs in sections:
        table = Table(
            title=name,
            title_style=THEME["title"],
            show_header=True,
            header_style=THEME["header"],
            border_style=THEME["border"],
            expand=True,
            pad_edge=False,
        )
        table.add_column("Параметр", style=THEME["key"], width=32, no_wrap=False)
        table.add_column("Значение", ratio=2, no_wrap=False)
        for key, value in pairs:
            table.add_row(_cell(key), _cell(value))
        console.print(table)
        console.print()


MAILRU_URL = "https://account.mail.ru/api/v1/user/exists"
DUOLINGO_URL = "https://www.duolingo.com/2017-06-30/users"
GRAVATAR_URL = "https://www.gravatar.com/{hash}.json"
PROTON_URL = "https://api.protonmail.ch/pks/lookup"
DNS_GOOGLE_URL = "https://dns.google/resolve"

MAILRU_DOMAINS = ("mail.ru", "bk.ru", "inbox.ru", "list.ru", "internet.ru")


@dataclass
class PresenceCheck:
    """Результат одной проверки email."""

    service: str
    status: str
    registered: bool | None
    note: str = ""
    details: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        data = asdict(self)
        return {key: value for key, value in data.items() if value not in (None, "", {})}


def _check_mailru(session: requests.Session, email: str, timeout: int) -> PresenceCheck:
    resp = session.get(MAILRU_URL, params={"email": email}, timeout=timeout)
    data = resp.json()
    body = data.get("body") or {}
    if data.get("status") != 200 or not isinstance(body, dict):
        domain = email.rsplit("@", 1)[-1].lower()
        if domain not in MAILRU_DOMAINS:
            return PresenceCheck(
                "mailru",
                "ok",
                None,
                note="эндпоинт отвечает только для доменов Mail.ru Group (mail.ru, bk.ru, inbox.ru, list.ru, internet.ru)",
            )
        return PresenceCheck("mailru", "error", None, note=f"HTTP {data.get('status')}: {short(body)}")
    exists = bool(body.get("exists"))
    alternatives = [item for item in (body.get("alternatives") or []) if isinstance(item, str)][:5]
    return PresenceCheck(
        "mailru",
        "ok",
        exists,
        note="аккаунт Mail.ru существует" if exists else "не зарегистрирован",
        details={"alternatives": ", ".join(alternatives)} if alternatives else {},
    )


def _check_duolingo(session: requests.Session, email: str, timeout: int) -> PresenceCheck:
    resp = session.get(DUOLINGO_URL, params={"email": email}, timeout=timeout)
    data = resp.json()
    users = data.get("users")
    if users is None:
        return PresenceCheck("duolingo", "error", None, note=f"неожиданный ответ: {short(data)}")
    if not users:
        return PresenceCheck("duolingo", "ok", False, note="не зарегистрирован")
    username = users[0].get("username") or ""
    return PresenceCheck(
        "duolingo",
        "ok",
        True,
        note=f"аккаунт Duolingo существует (логин: {username})",
        details={"username": username},
    )


def _check_gravatar(session: requests.Session, email: str, timeout: int) -> PresenceCheck:
    digest = hashlib.md5(email.strip().lower().encode("utf-8"), usedforsecurity=False).hexdigest()
    resp = session.get(GRAVATAR_URL.format(hash=digest), timeout=timeout)
    if resp.status_code == 404:
        return PresenceCheck("gravatar", "ok", False, note="публичный профиль Gravatar не найден")
    if resp.status_code != 200:
        return PresenceCheck("gravatar", "error", None, note=f"HTTP {resp.status_code}")
    try:
        entry = (resp.json().get("entry") or [{}])[0]
    except ValueError:
        return PresenceCheck("gravatar", "error", None, note="некорректный JSON")
    name = entry.get("displayName") or (entry.get("name") or {}).get("formatted") or ""
    urls = ", ".join(item.get("value", "") for item in entry.get("urls") or [])[:100]
    return PresenceCheck(
        "gravatar",
        "ok",
        True,
        note=f"профиль Gravatar существует{' — ' + name if name else ''}",
        details={"display_name": name, "urls": urls} if (name or urls) else {},
    )


def _check_proton(session: requests.Session, email: str, timeout: int) -> PresenceCheck:
    resp = session.get(
        PROTON_URL,
        params={"email": email, "op": "get", "search": email},
        timeout=timeout,
    )
    if resp.status_code == 200 and "BEGIN PGP PUBLIC KEY BLOCK" in resp.text:
        return PresenceCheck("proton", "ok", True, note="аккаунт Proton Mail существует")
    if resp.status_code == 404:
        return PresenceCheck("proton", "ok", False, note="не зарегистрирован")
    return PresenceCheck("proton", "unavailable", None, note=f"HTTP {resp.status_code}")


def _check_twitter(session: requests.Session, email: str, timeout: int) -> PresenceCheck:
    return PresenceCheck(
        "twitter",
        "unavailable",
        None,
        note="публичный API X закрыт; вручную: https://x.com/i/flow/signup",
    )


def _check_instagram(session: requests.Session, email: str, timeout: int) -> PresenceCheck:
    return PresenceCheck(
        "instagram",
        "unavailable",
        None,
        note="публичный API закрыт; вручную: https://www.instagram.com/accounts/emailsignup/",
    )


def _check_mx(session: requests.Session, email: str, timeout: int) -> PresenceCheck:
    if "@" not in email:
        return PresenceCheck("mx", "error", None, note="в email нет символа @")
    domain = email.rsplit("@", 1)[-1].lower()
    if "." not in domain:
        return PresenceCheck("mx", "error", None, note="в email нет корректного домена")
    resp = session.get(DNS_GOOGLE_URL, params={"name": domain, "type": "MX"}, timeout=timeout)
    data = resp.json()
    if data.get("Status") != 0:
        return PresenceCheck("mx", "error", None, note=f"DNS-статус {data.get('Status')}")
    answers = [item.get("data", "") for item in data.get("Answer") or [] if item.get("type") == 15]
    if answers:
        return PresenceCheck("mx", "ok", None, note=f"домен принимает почту (MX: {'; '.join(answers[:3])})")
    return PresenceCheck("mx", "ok", None, note="MX-записей нет — домен почту не принимает")


def _check_wordpress(session: requests.Session, email: str, timeout: int) -> PresenceCheck:
    """Проба сброса пароля wordpress.com: аккаунт есть/нет по тексту ответа."""
    resp = session.post(
        "https://wordpress.com/wp-login.php?action=lostpassword",
        data={"log": email, "redirect_to": "", "wp-submit": "Get New Password"},
        timeout=timeout,
    )
    if resp.status_code != 200:
        raise ValueError(f"HTTP {resp.status_code}")
    text = resp.text
    if "There is no account with that username or email address" in text:
        return PresenceCheck("wordpress", "ok", False, note="аккаунт не найден")
    if "check your email" in text.lower():
        return PresenceCheck("wordpress", "ok", True, note="аккаунт существует (письмо о сбросе ушло)")
    return PresenceCheck("wordpress", "unknown", None, note="неоднозначный ответ сервиса")

CHECKS: dict[str, Any] = {
    "mailru": _check_mailru,
    "duolingo": _check_duolingo,
    "gravatar": _check_gravatar,
    "proton": _check_proton,
    "mx": _check_mx,
    "twitter": _check_twitter,
    "instagram": _check_instagram,
    "wordpress": _check_wordpress,
}

CHECK_NAMES: tuple[str, ...] = ("mailru", "duolingo", "gravatar", "proton", "mx", "twitter", "instagram", "wordpress")


def check_email_presence(
    email: str,
    proxy: str | None = None,
    timeout: int = 10,
    checks: Sequence[str] | None = None,
) -> list[PresenceCheck]:
    """Параллельно выполняет проверки email; сбой одной не прерывает остальные."""
    names = tuple(checks or CHECK_NAMES)
    if not names:
        return []
    unknown = [name for name in names if name not in CHECKS]
    if unknown:
        raise ValueError(f"неизвестные проверки: {', '.join(unknown)}")

    def run(name: str) -> PresenceCheck:
        try:
            session = make_session(proxy)
            return CHECKS[name](session, email, timeout)
        except requests.RequestException as exc:
            return PresenceCheck(name, "error", None, note=f"сетевая ошибка: {exc.__class__.__name__}")
        except (ValueError, KeyError) as exc:
            return PresenceCheck(name, "error", None, note=f"неожиданный ответ: {exc}")
        except Exception as exc:
            return PresenceCheck(name, "error", None, note=f"{exc.__class__.__name__}: {exc}")

    with ThreadPoolExecutor(max_workers=max(1, min(len(names), 8)), thread_name_prefix="osint") as pool:
        return list(pool.map(run, names))


def debug_dump_email(checks: Sequence[PresenceCheck]) -> str:
    return json.dumps([check.to_dict() for check in checks], ensure_ascii=False)


GITHUB_URL = "https://github.com"
GITLAB_API_URL = "https://gitlab.com/api/v4/users"
GITLAB_URL = "https://gitlab.com"
TELEGRAM_URL = "https://t.me"
SOUNDCLOUD_URL = "https://soundcloud.com"


@dataclass
class ProfileCheck:
    """Результат проверки одного сайта по логину."""

    site: str
    url: str
    status: str
    exists: bool | None
    note: str = ""

    def to_dict(self) -> dict:
        data = asdict(self)
        return {key: value for key, value in data.items() if value not in (None, "", {})}


def _check_github(session: requests.Session, username: str, timeout: int) -> ProfileCheck:
    url = f"{GITHUB_URL}/{quote(username, safe='')}"
    resp = session.head(url, timeout=timeout, allow_redirects=False)
    if resp.status_code == 200:
        return ProfileCheck("github", url, "ok", True, "профиль существует")
    if resp.status_code == 404:
        return ProfileCheck("github", url, "ok", False, "профиль не найден")
    raise ValueError(f"HTTP {resp.status_code}")


def _check_gitlab(session: requests.Session, username: str, timeout: int) -> ProfileCheck:
    url = f"{GITLAB_URL}/{quote(username, safe='')}"
    resp = session.get(GITLAB_API_URL, params={"username": username}, timeout=timeout)
    data = resp.json()
    if resp.status_code != 200 or not isinstance(data, list):
        raise ValueError(short(data))
    if data:
        name = data[0].get("name") or username
        return ProfileCheck("gitlab", url, "ok", True, f"профиль существует ({name})")
    return ProfileCheck("gitlab", url, "ok", False, "профиль не найден")


def _check_telegram(session: requests.Session, username: str, timeout: int) -> ProfileCheck:
    url = f"{TELEGRAM_URL}/{quote(username, safe='')}"
    resp = session.get(url, timeout=timeout)
    if resp.status_code != 200:
        raise ValueError(f"HTTP {resp.status_code}")
    if "tgme_page_title" in resp.text:
        return ProfileCheck("telegram", url, "ok", True, "публичный канал/профиль существует")
    return ProfileCheck("telegram", url, "ok", False, "профиль не найден")


def _check_soundcloud(session: requests.Session, username: str, timeout: int) -> ProfileCheck:
    url = f"{SOUNDCLOUD_URL}/{quote(username, safe='')}"
    resp = session.head(url, timeout=timeout, allow_redirects=False)
    if resp.status_code == 200:
        return ProfileCheck("soundcloud", url, "ok", True, "профиль существует")
    if resp.status_code in (404, 303):
        return ProfileCheck("soundcloud", url, "ok", False, "профиль не найден")
    raise ValueError(f"HTTP {resp.status_code}")


def _check_steam(session: requests.Session, username: str, timeout: int) -> ProfileCheck:
    url = f"https://steamcommunity.com/id/{quote(username, safe='')}"
    resp = session.get(url, timeout=timeout)
    if resp.status_code == 429:
        return ProfileCheck("steam", url, "unavailable", None, "Steam ограничил частоту запросов")
    if resp.status_code != 200:
        raise ValueError(f"HTTP {resp.status_code}")
    if "g_rgProfileData" in resp.text:
        return ProfileCheck("steam", url, "ok", True, "профиль Steam существует")
    return ProfileCheck("steam", url, "ok", False, "профиль не найден")


def _check_dribbble(session: requests.Session, username: str, timeout: int) -> ProfileCheck:
    url = f"https://dribbble.com/{quote(username, safe='')}"
    resp = session.get(url, timeout=timeout, allow_redirects=False)
    if resp.status_code == 200:
        return ProfileCheck("dribbble", url, "ok", True, "профиль существует")
    if resp.status_code == 404:
        return ProfileCheck("dribbble", url, "ok", False, "профиль не найден")
    raise ValueError(f"HTTP {resp.status_code}")


def _check_youtube(session: requests.Session, username: str, timeout: int) -> ProfileCheck:
    url = f"https://www.youtube.com/@{quote(username, safe='')}"
    resp = session.get(url, timeout=timeout, allow_redirects=False)
    if resp.status_code == 200:
        return ProfileCheck("youtube", url, "ok", True, "канал YouTube существует")
    if resp.status_code == 404:
        return ProfileCheck("youtube", url, "ok", False, "канал не найден")
    raise ValueError(f"HTTP {resp.status_code}")


def _check_replit(session: requests.Session, username: str, timeout: int) -> ProfileCheck:
    url = f"https://replit.com/@{quote(username, safe='')}"
    resp = session.get(url, timeout=timeout, allow_redirects=True)
    if resp.status_code == 404:
        return ProfileCheck("replit", url, "ok", False, "профиль не найден")
    if resp.status_code == 200 and "/login" in str(resp.url):
        return ProfileCheck("replit", url, "unavailable", None, "Replit показывает профиль только после входа")
    if resp.status_code == 200:
        return ProfileCheck("replit", url, "ok", True, "профиль Replit существует")
    raise ValueError(f"HTTP {resp.status_code}")


def _check_devto(session: requests.Session, username: str, timeout: int) -> ProfileCheck:
    url = f"https://dev.to/{quote(username, safe='')}"
    resp = session.get(url, timeout=timeout, allow_redirects=False)
    if resp.status_code == 200:
        return ProfileCheck("devto", url, "ok", True, "профиль DEV существует")
    if resp.status_code == 404:
        return ProfileCheck("devto", url, "ok", False, "профиль не найден")
    raise ValueError(f"HTTP {resp.status_code}")


def _check_kick(session: requests.Session, username: str, timeout: int) -> ProfileCheck:
    url = f"https://kick.com/{quote(username, safe='')}"
    resp = session.get(url, timeout=timeout, allow_redirects=False)
    if resp.status_code == 200:
        return ProfileCheck("kick", url, "ok", True, "канал Kick существует")
    if resp.status_code == 404:
        return ProfileCheck("kick", url, "ok", False, "канал не найден")
    raise ValueError(f"HTTP {resp.status_code}")


def _get_profile(site: str, url: str, session: requests.Session, timeout: int) -> ProfileCheck:
    """GET-проверка страницы профиля: 200 — есть, 404 — нет, прочее — сбой."""
    resp = session.get(url, timeout=timeout)
    if resp.status_code == 200:
        return ProfileCheck(site, url, "ok", True, note="профиль существует")
    if resp.status_code == 404:
        return ProfileCheck(site, url, "ok", False, note="профиль не найден")
    raise ValueError(f"HTTP {resp.status_code}")


def _check_reddit(session: requests.Session, username: str, timeout: int) -> ProfileCheck:
    url = f"https://www.reddit.com/user/{quote(username, safe='')}/about.json"
    resp = session.get(url, timeout=timeout)
    if resp.status_code == 200:
        try:
            data = resp.json().get("data") or {}
        except ValueError:
            data = {}
        title = str(data.get("title") or data.get("name") or username)
        return ProfileCheck("reddit", url, "ok", True, note=f"профиль существует ({title})")
    if resp.status_code == 404:
        return ProfileCheck("reddit", url, "ok", False, note="профиль не найден")
    raise ValueError(f"HTTP {resp.status_code}")


def _check_tiktok(session: requests.Session, username: str, timeout: int) -> ProfileCheck:
    url = f"https://www.tiktok.com/@{quote(username, safe='')}"
    resp = session.get(url, timeout=timeout)
    if resp.status_code != 200:
        raise ValueError(f"HTTP {resp.status_code}")
    if "Couldn't find this account" in resp.text:
        return ProfileCheck("tiktok", url, "ok", False, note="профиль не найден")
    if '"uniqueId"' in resp.text or "webapp.user-detail" in resp.text:
        return ProfileCheck("tiktok", url, "ok", True, note="профиль существует")
    return ProfileCheck("tiktok", url, "unknown", None, note="страница-заглушка (бот-защита)")


def _check_vk(session: requests.Session, username: str, timeout: int) -> ProfileCheck:
    url = f"https://vk.com/{quote(username, safe='')}"
    resp = session.get(url, timeout=timeout)
    if resp.status_code == 404 or "Такой страницы нет" in resp.text or "Sorry, this page is unavailable" in resp.text:
        return ProfileCheck("vk", url, "ok", False, note="профиль не найден")
    if resp.status_code != 200:
        raise ValueError(f"HTTP {resp.status_code}")
    if "og:title" in resp.text:
        return ProfileCheck("vk", url, "ok", True, note="профиль существует")
    return ProfileCheck("vk", url, "unknown", None, note="неоднозначный ответ")


def _check_ok(session: requests.Session, username: str, timeout: int) -> ProfileCheck:
    url = f"https://ok.ru/{quote(username, safe='')}"
    resp = session.get(url, timeout=timeout)
    if resp.status_code == 404 or "Страница не найдена" in resp.text:
        return ProfileCheck("ok", url, "ok", False, note="профиль не найден")
    if resp.status_code != 200:
        raise ValueError(f"HTTP {resp.status_code}")
    if "og:title" in resp.text:
        return ProfileCheck("ok", url, "ok", True, note="профиль существует")
    return ProfileCheck("ok", url, "unknown", None, note="неоднозначный ответ")


def _check_pinterest(session: requests.Session, username: str, timeout: int) -> ProfileCheck:
    return _get_profile("pinterest", f"https://www.pinterest.com/{quote(username, safe='')}/", session, timeout)


def _check_medium(session: requests.Session, username: str, timeout: int) -> ProfileCheck:
    return _get_profile("medium", f"https://medium.com/@{quote(username, safe='')}", session, timeout)


def _check_spotify(session: requests.Session, username: str, timeout: int) -> ProfileCheck:
    return _get_profile("spotify", f"https://open.spotify.com/user/{quote(username, safe='')}", session, timeout)


def _check_twitch(session: requests.Session, username: str, timeout: int) -> ProfileCheck:
    return _get_profile("twitch", f"https://www.twitch.tv/{quote(username, safe='')}", session, timeout)


def _check_lastfm(session: requests.Session, username: str, timeout: int) -> ProfileCheck:
    return _get_profile("lastfm", f"https://www.last.fm/user/{quote(username, safe='')}", session, timeout)


def _check_imgur(session: requests.Session, username: str, timeout: int) -> ProfileCheck:
    return _get_profile("imgur", f"https://imgur.com/user/{quote(username, safe='')}", session, timeout)


def _check_keybase(session: requests.Session, username: str, timeout: int) -> ProfileCheck:
    return _get_profile("keybase", f"https://keybase.io/{quote(username, safe='')}", session, timeout)


def _check_npm(session: requests.Session, username: str, timeout: int) -> ProfileCheck:
    return _get_profile("npm", f"https://www.npmjs.com/~{quote(username, safe='')}", session, timeout)


def _check_pypi(session: requests.Session, username: str, timeout: int) -> ProfileCheck:
    return _get_profile("pypi", f"https://pypi.org/user/{quote(username, safe='')}/", session, timeout)


def _check_vimeo(session: requests.Session, username: str, timeout: int) -> ProfileCheck:
    return _get_profile("vimeo", f"https://vimeo.com/{quote(username, safe='')}", session, timeout)


def _check_flickr(session: requests.Session, username: str, timeout: int) -> ProfileCheck:
    return _get_profile("flickr", f"https://www.flickr.com/people/{quote(username, safe='')}", session, timeout)


def _check_docker(session: requests.Session, username: str, timeout: int) -> ProfileCheck:
    return _get_profile("docker", f"https://hub.docker.com/u/{quote(username, safe='')}", session, timeout)


def _check_hackernews(session: requests.Session, username: str, timeout: int) -> ProfileCheck:
    url = f"https://news.ycombinator.com/user?id={quote(username, safe='')}"
    resp = session.get(url, timeout=timeout)
    if resp.status_code != 200:
        raise ValueError(f"HTTP {resp.status_code}")
    if "No such user." in resp.text:
        return ProfileCheck("hackernews", url, "ok", False, note="профиль не найден")
    if "created:" in resp.text:
        return ProfileCheck("hackernews", url, "ok", True, note="профиль существует")
    return ProfileCheck("hackernews", url, "unknown", None, note="неоднозначный ответ")


def _check_chess(session: requests.Session, username: str, timeout: int) -> ProfileCheck:
    url = f"https://api.chess.com/pub/player/{quote(username, safe='').lower()}"
    resp = session.get(url, timeout=timeout)
    if resp.status_code == 200:
        name = username
        try:
            name = str(resp.json().get("name") or username)
        except ValueError:
            pass
        return ProfileCheck("chess", url, "ok", True, note=f"профиль существует ({name})")
    if resp.status_code == 404:
        return ProfileCheck("chess", url, "ok", False, note="профиль не найден")
    raise ValueError(f"HTTP {resp.status_code}")


def _check_lichess(session: requests.Session, username: str, timeout: int) -> ProfileCheck:
    return _get_profile("lichess", f"https://lichess.org/@/{quote(username, safe='')}", session, timeout)

SITES: dict[str, Any] = {
    "github": _check_github,
    "gitlab": _check_gitlab,
    "telegram": _check_telegram,
    "soundcloud": _check_soundcloud,
    "steam": _check_steam,
    "dribbble": _check_dribbble,
    "youtube": _check_youtube,
    "replit": _check_replit,
    "devto": _check_devto,
    "kick": _check_kick,
    "reddit": _check_reddit,
    "tiktok": _check_tiktok,
    "vk": _check_vk,
    "ok": _check_ok,
    "pinterest": _check_pinterest,
    "medium": _check_medium,
    "spotify": _check_spotify,
    "twitch": _check_twitch,
    "lastfm": _check_lastfm,
    "imgur": _check_imgur,
    "keybase": _check_keybase,
    "npm": _check_npm,
    "pypi": _check_pypi,
    "vimeo": _check_vimeo,
    "flickr": _check_flickr,
    "docker": _check_docker,
    "hackernews": _check_hackernews,
    "chess": _check_chess,
    "lichess": _check_lichess,
}

SITE_NAMES: tuple[str, ...] = (
    "github", "gitlab", "telegram", "soundcloud", "steam", "dribbble",
    "youtube", "replit", "devto", "kick", "reddit", "tiktok", "vk", "ok",
    "pinterest", "medium", "spotify", "twitch", "lastfm", "imgur",
    "keybase", "npm", "pypi", "vimeo", "flickr", "docker", "hackernews",
    "chess", "lichess",
)


def check_username_profiles(
    username: str,
    proxy: str | None = None,
    timeout: int = 10,
    sites: Sequence[str] | None = None,
) -> list[ProfileCheck]:
    """Параллельно проверяет логин на сайтах; сбой одного сайта не прерывает остальные."""
    names = tuple(sites or SITE_NAMES)
    if not names:
        return []
    unknown = [name for name in names if name not in SITES]
    if unknown:
        raise ValueError(f"неизвестные сайты: {', '.join(unknown)}")

    def run(name: str) -> ProfileCheck:
        try:
            session = make_session(proxy)
            return SITES[name](session, username, timeout)
        except requests.RequestException as exc:
            return ProfileCheck(name, "", "error", None, note=f"сетевая ошибка: {exc.__class__.__name__}")
        except Exception as exc:
            return ProfileCheck(name, "", "error", None, note=short(f"{exc.__class__.__name__}: {exc}", 120))

    with ThreadPoolExecutor(max_workers=max(1, min(len(names), 4)), thread_name_prefix="prof") as pool:
        return list(pool.map(run, names))


IPAPI_URL = "http://ip-api.com/json/{ip}"
IPWHOIS_URL = "https://ipwho.is/{ip}"
IPINFO_URL = "https://ipinfo.io/{ip}/json"
RIPESTAT_WHOIS_URL = "https://stat.ripe.net/data/whois/data.json"
RIPESTAT_ABUSE_URL = "https://stat.ripe.net/data/abuse-contact-finder/data.json"
TOR_EXIT_URL = "https://check.torproject.org/torbulkexitlist"

WHOIS_KEYS = (
    "inetnum", "netname", "descr", "NetRange", "CIDR", "NetName", "NetType",
    "Organization", "OrgName", "Organization Name", "country", "Country",
    "admin-c", "tech-c", "mnt-by", "created", "last-modified", "RegDate",
    "source", "OriginAS", "org",
)
ABUSE_KEYS = ("OrgAbuseEmail", "abuse-mailbox", "OrgAbusePhone", "abuse-c")


@dataclass
class IpReport:
    """Собранный по IP отчёт: секции «название → пары ключ/значение»."""

    ip: str
    sections: list[tuple[str, list[tuple[str, str]]]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "ip": self.ip,
            "sections": {name: dict(pairs) for name, pairs in self.sections},
            "warnings": list(self.warnings),
        }

    def add(self, name: str, pairs: list[tuple[str, str]]) -> None:
        pairs = [(key, value) for key, value in pairs if value]
        if pairs:
            self.sections.append((name, pairs))

    def add_error(self, name: str, message: str) -> None:
        self.sections.append((name, [("статус", f"ошибка: {message}")]))


def _geo_ipapi(session: requests.Session, ip: str, timeout: int) -> list[tuple[str, str]]:
    fields = (
        "status,message,country,countryCode,region,regionName,city,district,"
        "zip,lat,lon,timezone,offset,currency,isp,org,as,asname,"
        "mobile,proxy,hosting,query"
    )
    resp = session.get(IPAPI_URL.format(ip=ip), params={"fields": fields}, timeout=timeout)
    data = resp.json()
    if data.get("status") != "success":
        raise ValueError(short(data.get("message") or data))

    def flag(name: str, title: str) -> tuple[str, str | None]:
        return (title, "да" if data.get(name) else "нет") if name in data else (title, None)

    return [
        ("страна", f"{data.get('country')} ({data.get('countryCode')})"),
        ("регион", data.get("regionName")),
        ("город", data.get("city")),
        ("район", data.get("district")),
        ("индекс", data.get("zip")),
        ("координаты", f"{data.get('lat')}, {data.get('lon')}"),
        ("часовой пояс", data.get("timezone")),
        ("валюта", data.get("currency")),
        ("ISP", data.get("isp")),
        ("организация", data.get("org")),
        ("AS", data.get("as")),
        flag("mobile", "мобильная сеть"),
        flag("proxy", "признак прокси/VPN"),
        flag("hosting", "хостинг/дата-центр"),
    ]


def _geo_ipwhois(session: requests.Session, ip: str, timeout: int) -> list[tuple[str, str]]:
    resp = session.get(IPWHOIS_URL.format(ip=ip), timeout=timeout)
    data = resp.json()
    if data.get("success") is False:
        raise ValueError(short(data.get("message") or data))
    conn = data.get("connection") or {}
    tz = data.get("timezone") or {}
    return [
        ("континент", data.get("continent")),
        ("страна", data.get("country")),
        ("регион", data.get("region")),
        ("город", data.get("city")),
        ("индекс", data.get("postal")),
        ("координаты", f"{data.get('latitude')}, {data.get('longitude')}"),
        ("ASN", str(conn.get("asn")) if conn.get("asn") else None),
        ("организация", conn.get("org")),
        ("домен оператора", conn.get("domain")),
        ("часовой пояс", tz.get("id")),
    ]


def _geo_ipinfo(session: requests.Session, ip: str, timeout: int) -> list[tuple[str, str]]:
    resp = session.get(IPINFO_URL.format(ip=ip), timeout=timeout)
    data = resp.json()
    if "error" in data:
        raise ValueError(short(data["error"]))
    return [
        ("hostname", data.get("hostname")),
        ("город", data.get("city")),
        ("регион", data.get("region")),
        ("страна", data.get("country")),
        ("координаты", data.get("loc")),
        ("организация", data.get("org")),
        ("anycast", "да" if data.get("anycast") else None),
    ]


def _whois_pairs(session: requests.Session, ip: str, timeout: int) -> list[tuple[str, str]]:
    resp = session.get(RIPESTAT_WHOIS_URL, params={"resource": ip}, timeout=timeout)
    data = resp.json()
    if data.get("status") != "ok":
        raise ValueError(short(data.get("messages") or data.get("status")))
    flat: list[tuple[str, str]] = []
    abuse: list[tuple[str, str]] = []
    for group in (data.get("data") or {}).get("records", []):
        for item in group:
            key, value = str(item.get("key", "")), str(item.get("value", ""))
            if not key or not value:
                continue
            if key in ABUSE_KEYS:
                abuse.append((key, value))
            elif key in WHOIS_KEYS:
                flat.append((key, value))
    if abuse:
        flat.append(("abuse-контакты из whois", "; ".join(f"{key}: {value}" for key, value in abuse)))
    seen: set[tuple[str, str]] = set()
    unique = [pair for pair in flat if not (pair in seen or seen.add(pair))]
    return unique[:24]


def _abuse_contacts(session: requests.Session, ip: str, timeout: int) -> list[tuple[str, str]]:
    resp = session.get(RIPESTAT_ABUSE_URL, params={"resource": ip}, timeout=timeout)
    data = resp.json()
    if data.get("status") != "ok":
        raise ValueError(short(data.get("messages") or data.get("status")))
    contacts = (data.get("data") or {}).get("abuse_contacts") or []
    return [("email", "; ".join(contacts))] if contacts else []


_TOR_CACHE: tuple[float, frozenset[str]] | None = None


def _tor_exit(session: requests.Session, ip: str, timeout: int) -> list[tuple[str, str]]:
    global _TOR_CACHE
    now = time.monotonic()
    cache = _TOR_CACHE
    if cache is not None and now - cache[0] < 3600:
        ips = cache[1]
    else:
        resp = session.get(TOR_EXIT_URL, timeout=timeout)
        resp.raise_for_status()
        ips = frozenset(resp.text.split())
        _TOR_CACHE = (now, ips)
    return [("Tor exit-нода", "да — адрес в списке Tor Project" if ip in ips else "нет")]


def _ptr(ip: str) -> list[tuple[str, str]]:
    try:
        host = socket.gethostbyaddr(ip)[0]
        return [("PTR-запись (локальный DNS)", host)]
    except (socket.herror, socket.gaierror, OSError):
        return [("PTR-запись (локальный DNS)", "нет")]


def _geo_ipsb(session: requests.Session, ip: str, timeout: int) -> list[tuple[str, str]]:
    resp = session.get(f"https://api.ip.sb/geoip/{ip}", timeout=timeout)
    data = resp.json()
    if data.get("error"):
        raise ValueError(short(data.get("error")))
    return [
        ("страна", f"{data.get('country')} ({data.get('country_code')})" if data.get("country") else None),
        ("регион", data.get("region")),
        ("город", data.get("city")),
        ("координаты", f"{data.get('latitude')}, {data.get('longitude')}" if data.get("latitude") else None),
        ("ISP", data.get("isp")),
        ("организация", data.get("organization")),
        ("ASN", f"AS{data.get('asn')} {data.get('asn_organization')}" if data.get("asn") else None),
        ("континент", data.get("continent_code")),
        ("часовой пояс", data.get("timezone")),
    ]


def _geo_freeipapi(session: requests.Session, ip: str, timeout: int) -> list[tuple[str, str]]:
    resp = session.get(f"https://freeipapi.com/api/json/{ip}", timeout=timeout)
    data = resp.json()
    if data.get("errorMessage"):
        raise ValueError(short(data.get("errorMessage")))
    timezones = data.get("timeZones") or []
    return [
        ("страна", f"{data.get('countryName')} ({data.get('countryCode')})" if data.get("countryName") else None),
        ("столица", data.get("capital")),
        ("координаты", f"{data.get('latitude')}, {data.get('longitude')}" if data.get("latitude") else None),
        ("индекс", data.get("zipCode")),
        ("телефонные коды", ", ".join(str(code) for code in data.get("phoneCodes") or []) or None),
        ("часовой пояс", timezones[0] if timezones else None),
        ("версия IP", f"IPv{data.get('ipVersion')}" if data.get("ipVersion") else None),
    ]


def _rdap_ip(session: requests.Session, ip: str, timeout: int) -> list[tuple[str, str]]:
    resp = session.get(f"https://rdap.org/ip/{ip}", timeout=timeout)
    if resp.status_code == 404:
        raise ValueError("RDAP-запись не найдена")
    if resp.status_code >= 400:
        raise ValueError(f"HTTP {resp.status_code}")
    data = resp.json()
    pairs: list[tuple[str, str]] = []
    if data.get("handle"):
        pairs.append(("handle", str(data["handle"])))
    if data.get("startAddress") or data.get("endAddress"):
        pairs.append(("диапазон", f"{data.get('startAddress')} — {data.get('endAddress')}"))
    for cidr in data.get("cidr0_cidrs") or []:
        if isinstance(cidr, dict) and cidr.get("v4prefix"):
            pairs.append(("CIDR", f"{cidr.get('v4prefix')}/{cidr.get('length')}"))
        if isinstance(cidr, dict) and cidr.get("v6prefix"):
            pairs.append(("CIDR", f"{cidr.get('v6prefix')}/{cidr.get('length')}"))
    for event in data.get("events") or []:
        action = str(event.get("eventAction") or "")
        date = str(event.get("eventDate") or "")
        if action and date:
            pairs.append((f"событие · {action}", date[:19].replace("T", " ")))
    for entity in data.get("entities") or []:
        if not isinstance(entity, dict):
            continue
        roles = ", ".join(str(role) for role in entity.get("roles") or [])
        handle = str(entity.get("handle") or "")
        if handle:
            pairs.append(("объект", f"{handle} ({roles})" if roles else handle))
        vcard = entity.get("vcardArray")
        if isinstance(vcard, list) and len(vcard) > 1:
            for item in vcard[1]:
                if isinstance(item, list) and item and item[0] == "email" and len(item) > 3 and item[3]:
                    pairs.append(("email объекта", str(item[3])))
                if isinstance(item, list) and item and item[0] == "fn" and len(item) > 3 and item[3]:
                    pairs.append(("имя объекта", str(item[3])))
    seen: set[tuple[str, str]] = set()
    unique = [pair for pair in pairs if not (pair in seen or seen.add(pair))]
    return unique[:20]


def _prefix_overview(session: requests.Session, ip: str, timeout: int) -> list[tuple[str, str]]:
    resp = session.get(
        "https://stat.ripe.net/data/prefix-overview/data.json",
        params={"resource": ip},
        timeout=timeout,
    )
    data = resp.json()
    if data.get("status") != "ok":
        raise ValueError(short(data.get("messages") or data.get("status")))
    payload = data.get("data") or {}
    pairs: list[tuple[str, str]] = [("ресурс", str(payload.get("resource") or ip))]
    if payload.get("announced") is not None:
        pairs.append(("анонсируется", "да" if payload.get("announced") else "нет"))
    for asn in payload.get("asns") or []:
        if isinstance(asn, dict):
            pairs.append(("ASN", f"AS{asn.get('asn')} {asn.get('holder')}".strip()))
    for prefix in payload.get("related_prefixes") or []:
        pairs.append(("связанный префикс", str(prefix)))
    return pairs[:12]


def _reverse_dns_ht(session: requests.Session, ip: str, timeout: int) -> list[tuple[str, str]]:
    resp = session.get("https://api.hackertarget.com/reversedns/", params={"q": ip}, timeout=timeout)
    if resp.status_code != 200:
        raise ValueError(f"HTTP {resp.status_code}")
    body = resp.text.strip()
    if "error" in body.lower() or not body:
        raise ValueError(short(body or "пустой ответ"))
    hosts = [line.split(None, 1)[1].strip() for line in body.splitlines() if line.strip()]
    if not hosts:
        return [("PTR (hackertarget)", "нет")]
    return [("PTR (hackertarget)", "; ".join(hosts[:8]))]


DOMAIN_RE = re.compile(r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}$", re.IGNORECASE)


CRTSH_URL = "https://crt.sh/"
DNS_DOH_URL = "https://dns.google/resolve"


def parse_crtsh_payload(data: Any, domain: str) -> list[tuple[str, str]]:
    """Разбирает JSON crt.sh: поддомены, число сертификатов, эмитенты."""
    if not isinstance(data, list) or not data:
        raise ValueError("сертификатов в CT-логах нет")
    subs: set[str] = set()
    issuers: set[str] = set()
    latest = ""
    for row in data:
        if not isinstance(row, dict):
            continue
        for line in str(row.get("name_value") or "").splitlines():
            name = line.strip().lower().lstrip("*.")
            if name == domain or name.endswith("." + domain):
                subs.add(name)
        m = re.search(r"O=([^,]+)", str(row.get("issuer_name") or ""))
        if m:
            issuers.add(m.group(1).strip())
        not_after = str(row.get("not_after") or "")
        if not_after > latest:
            latest = not_after
    if not subs:
        raise ValueError("поддоменов в CT-логах нет")
    ordered = sorted(subs)
    pairs: list[tuple[str, str]] = [
        ("сертификатов в CT", str(len(data))),
        ("поддоменов найдено", str(len(ordered))),
    ]
    pairs.extend((f"поддомен {index}", sub) for index, sub in enumerate(ordered[:15], 1))
    if len(ordered) > 15:
        pairs.append(("примечание", f"показаны первые 15 из {len(ordered)}"))
    if latest:
        pairs.append(("последний сертификат действителен до", latest[:10]))
    if issuers:
        pairs.append(("эмитенты", ", ".join(sorted(issuers)[:3])))
    return pairs


def _domain_crtsh(session: requests.Session, domain: str, timeout: int) -> list[tuple[str, str]]:
    """Поддомены и сертификаты из Certificate Transparency (crt.sh, без ключа)."""
    resp = session.get(
        CRTSH_URL,
        params={"q": f"%.{domain}", "output": "json"},
        timeout=max(timeout, 30),
    )
    if resp.status_code == 404:
        raise ValueError("сертификатов в CT-логах нет")
    if resp.status_code >= 400:
        raise ValueError(f"HTTP {resp.status_code}")
    return parse_crtsh_payload(resp.json(), domain)


_DBL_CODES = {
    "127.0.1.2": "спам-домен",
    "127.0.1.4": "фишинг",
    "127.0.1.5": "малварь",
    "127.0.1.6": "ботнет/C&C",
    "127.0.1.102": "усиленные условия выдачи",
    "127.0.1.103": "усиленные условия выдачи (low)",
    "127.0.1.104": "усиленные условия выдачи (most restrictive)",
}


def _spamhaus_status(answers: Sequence[str]) -> list[tuple[str, str]]:
    """Коды ответов Spamhaus DBL → человекочитаемый статус (офлайн-тестируемо)."""
    listed: list[str] = []
    for answer in answers:
        answer = str(answer).strip()
        if answer.startswith("127.255.255."):
            return [("статус", "запрос отклонён Spamhaus (публичный резольвер)")]
        if answer in _DBL_CODES:
            listed.append(f"{answer} — {_DBL_CODES[answer]}")
        elif answer.startswith("127.0.1."):
            listed.append(answer)
    if listed:
        rows: list[tuple[str, str]] = [("статус", "числится в DBL")]
        rows.extend((f"запись {index}", item) for index, item in enumerate(listed[:3], 1))
        return rows
    return [("статус", "не числится в DBL")]


def _domain_spamhaus(domain: str) -> list[tuple[str, str]]:
    """Проверка домена в блэклисте Spamhaus DBL через локальный DNS (без ключа)."""
    try:
        answers = socket.gethostbyname_ex(f"{domain}.dbl.spamhaus.org")[2]
    except OSError:
        return _spamhaus_status([])
    return _spamhaus_status(answers)


def _domain_doh(session: requests.Session, domain: str, timeout: int) -> list[tuple[str, str]]:
    """DNS-записи через Google DoH (A/AAAA/MX/NS/TXT) без лимитов."""
    pairs: list[tuple[str, str]] = []
    for rtype, title in (("A", "A"), ("AAAA", "AAAA"), ("MX", "MX"), ("NS", "NS"), ("TXT", "TXT")):
        try:
            resp = session.get(DNS_DOH_URL, params={"name": domain, "type": rtype}, timeout=timeout)
        except requests.RequestException:
            continue
        if resp.status_code >= 400:
            continue
        try:
            data = resp.json()
        except ValueError:
            continue
        answers = [
            item.get("data")
            for item in (data.get("Answer") or [])
            if isinstance(item, dict) and item.get("data")
        ]
        if answers:
            pairs.append((f"DNS {title}", "; ".join(str(value)[:120] for value in answers[:6])))
    if not pairs:
        raise ValueError("DNS-записей не найдено (домен без зоны?)")
    return pairs


def _domain_wayback(session: requests.Session, domain: str, timeout: int) -> list[tuple[str, str]]:
    """История домена в веб-архиве: ближайший и самый первый снапшот."""
    pairs: list[tuple[str, str]] = []
    try:
        resp = session.get(WAYBACK_AVAIL_URL, params={"url": domain}, timeout=timeout)
        if resp.status_code < 400:
            snap = ((resp.json().get("archived_snapshots") or {}).get("closest") or {})
            if snap:
                pairs.append(
                    ("ближайший снапшот", f"{_ts_to_date(str(snap.get('timestamp') or ''))} — {snap.get('url')}")
                )
    except (requests.RequestException, ValueError):
        pass
    first = _wayback_first_snapshot(session, domain, timeout)
    if not first:
        first = _wayback_first_snapshot(session, f"https://{domain}", timeout)
    if first:
        pairs.append(("в архиве с", first))
    if not pairs:
        raise ValueError("в веб-архиве пусто")
    return pairs

def lookup_domain(domain: str, proxy: str | None = None, timeout: int = 12) -> IpReport:
    """Отчёт по домену: RDAP, DNS через hackertarget, поддомены."""
    report = IpReport(ip=domain)
    if not DOMAIN_RE.match(domain.strip()):
        report.warnings.append(f"'{domain}' не похоже на домен")
        return report

    tasks: dict[str, Any] = {
        "RDAP": lambda session: _rdap_domain(session, domain, timeout),
        "DNS · hackertarget": lambda session: _dns_records(session, domain, timeout),
        "Поддомены · hackertarget": lambda session: _host_search(session, domain, timeout),
        "HTTP-заголовки · hackertarget": lambda session: _http_headers(session, domain, timeout),
        "Поддомены · crt.sh (CT)": lambda session: _domain_crtsh(session, domain, timeout),
        "Безопасность · Spamhaus DBL": lambda session: _domain_spamhaus(domain),
        "DNS · Google DoH": lambda session: _domain_doh(session, domain, timeout),
        "Архив · Wayback Machine": lambda session: _domain_wayback(session, domain, timeout),
    }

    def run(name: str, fn: Any) -> tuple[str, list[tuple[str, str]] | None, str | None]:
        try:
            session = make_session(proxy)
            return name, fn(session), None
        except requests.RequestException as exc:
            return name, None, f"недоступен ({exc.__class__.__name__})"
        except Exception as exc:
            return name, None, short(f"{exc.__class__.__name__}: {exc}", 120)

    with ThreadPoolExecutor(max_workers=max(1, len(tasks)), thread_name_prefix="domosint") as pool:
        futures = {name: pool.submit(run, name, fn) for name, fn in tasks.items()}
        for name in tasks:
            result_name, pairs, error = futures[name].result()
            if pairs:
                report.add(name, pairs)
            elif error:
                report.add_error(result_name, error)
    return report


def _rdap_domain(session: requests.Session, domain: str, timeout: int) -> list[tuple[str, str]]:
    resp = session.get(f"https://rdap.org/domain/{quote(domain, safe='')}", timeout=timeout)
    if resp.status_code == 404:
        raise ValueError("домен не найден в RDAP")
    if resp.status_code >= 400:
        raise ValueError(f"HTTP {resp.status_code}")
    data = resp.json()
    pairs: list[tuple[str, str]] = []
    if data.get("ldhName"):
        pairs.append(("домен", str(data["ldhName"])))
    if data.get("handle"):
        pairs.append(("handle", str(data["handle"])))
    statuses = data.get("status") or []
    if statuses:
        pairs.append(("статусы", ", ".join(str(status) for status in statuses)))
    for entity in data.get("entities") or []:
        if not isinstance(entity, dict):
            continue
        roles = [str(role) for role in entity.get("roles") or []]
        vcard = entity.get("vcardArray")
        name = ""
        email = ""
        phone = ""
        if isinstance(vcard, list) and len(vcard) > 1:
            for item in vcard[1]:
                if not isinstance(item, list) or not item:
                    continue
                if item[0] == "fn" and len(item) > 3 and item[3]:
                    name = str(item[3])
                if item[0] == "email" and len(item) > 3 and item[3]:
                    email = str(item[3])
                if item[0] == "tel" and len(item) > 3 and item[3]:
                    phone = str(item[3])
        handle = str(entity.get("handle") or "")
        if "registrar" in roles:
            if name:
                pairs.append(("регистратор", name))
            if handle:
                pairs.append(("ID регистратора", handle))
            if email:
                pairs.append(("email регистратора", email))
        if "abuse" in roles and email:
            pairs.append(("abuse-контакт", email))
            if phone:
                pairs.append(("abuse-телефон", phone))
    for event in data.get("events") or []:
        action = str(event.get("eventAction") or "")
        date = str(event.get("eventDate") or "")
        if action and date:
            pairs.append((f"событие · {action}", date[:19].replace("T", " ")))
    nameservers = []
    for ns in data.get("nameservers") or []:
        if isinstance(ns, dict) and ns.get("ldhName"):
            nameservers.append(str(ns["ldhName"]))
    if nameservers:
        pairs.append(("NS", "; ".join(nameservers[:6])))
    return pairs[:24]


def _dns_records(session: requests.Session, domain: str, timeout: int) -> list[tuple[str, str]]:
    resp = session.get("https://api.hackertarget.com/dnslookup/", params={"q": domain}, timeout=timeout)
    if resp.status_code != 200:
        raise ValueError(f"HTTP {resp.status_code}")
    body = resp.text.strip()
    if "error" in body.lower() or not body:
        raise ValueError(short(body or "пустой ответ"))
    grouped: dict[str, list[str]] = {}
    for line in body.splitlines():
        if ":" not in line:
            continue
        rtype, _, value = line.partition(":")
        rtype = rtype.strip()
        value = value.strip()
        if rtype and value:
            grouped.setdefault(rtype, []).append(value)
    pairs: list[tuple[str, str]] = []
    for rtype in ("A", "AAAA", "CNAME", "MX", "NS", "TXT", "SOA", "SRV", "CAA"):
        values = grouped.get(rtype)
        if values:
            pairs.append((rtype, "; ".join(values[:6])))
    return pairs or [("записи", short(body, 200))]


def _host_search(session: requests.Session, domain: str, timeout: int) -> list[tuple[str, str]]:
    resp = session.get("https://api.hackertarget.com/hostsearch/", params={"q": domain}, timeout=timeout)
    if resp.status_code != 200:
        raise ValueError(f"HTTP {resp.status_code}")
    body = resp.text.strip()
    if "error" in body.lower() or not body:
        raise ValueError(short(body or "поддомены не найдены"))
    rows: list[tuple[str, str]] = []
    for line in body.splitlines()[:25]:
        if "," in line:
            host, _, ip = line.partition(",")
            rows.append((host.strip() or "—", ip.strip() or "—"))
        elif line.strip():
            rows.append((line.strip(), "—"))
    if not rows:
        raise ValueError("поддомены не найдены")
    return rows


def _http_headers(session: requests.Session, domain: str, timeout: int) -> list[tuple[str, str]]:
    resp = session.get("https://api.hackertarget.com/httpheaders/", params={"q": domain}, timeout=timeout)
    if resp.status_code != 200:
        raise ValueError(f"HTTP {resp.status_code}")
    body = resp.text.strip()
    if "error" in body.lower() or not body:
        raise ValueError(short(body or "пустой ответ"))
    pairs: list[tuple[str, str]] = []
    for line in body.splitlines()[:18]:
        if ":" in line:
            key, _, value = line.partition(":")
            pairs.append((key.strip(), value.strip()))
        elif line:
            pairs.append(("статус", line.strip()))
    return pairs


SCAMALYTICS_URL = "https://scamalytics.com/ip/{ip}"
HACKERTARGET_REVERSEIP_URL = "https://api.hackertarget.com/reverseiplookup/"


def parse_scamalytics_html(html: str) -> list[tuple[str, str]]:
    """Разбирает открытую страницу Scamalytics: fraud score и признаки риска."""
    m = re.search(r"Fraud Score:\s*(\d+)", html)
    if not m:
        raise ValueError("не удалось разобрать страницу")
    pairs: list[tuple[str, str]] = [("fraud score", m.group(1))]
    m = re.search(r"(Low|Medium|High|Very High)\s+Risk", html)
    if m:
        pairs.append(("уровень риска", m.group(1).lower()))
    factors = re.findall(
        r'<th[^>]*>([^<]{2,60})</th>\s*<td[^>]*>\s*<div[^>]*class="risk[^"]*"[^>]*>([^<]{1,30})</div>',
        html,
    )
    flagged = [
        f"{_clean_tag_text(name)}: {status.strip()}"
        for name, status in factors
        if status.strip().lower() not in ("no", "low")
    ]
    if flagged:
        pairs.append(("факторы риска", "; ".join(flagged[:6])))
    return pairs


def _ip_scamalytics(session: requests.Session, ip: str, timeout: int) -> list[tuple[str, str]]:
    """Fraud score и признаки VPN/proxy по IP (публичная страница Scamalytics)."""
    resp = session.get(SCAMALYTICS_URL.format(ip=ip), timeout=timeout)
    if resp.status_code == 404:
        raise ValueError("IP не найден в Scamalytics")
    if resp.status_code >= 400:
        raise ValueError(f"HTTP {resp.status_code}")
    return parse_scamalytics_html(resp.text)


def _ip_reverse_domains(session: requests.Session, ip: str, timeout: int) -> list[tuple[str, str]]:
    """Домены-соседи по IP (hackertarget reverseiplookup, без ключа)."""
    resp = session.get(HACKERTARGET_REVERSEIP_URL, params={"q": ip}, timeout=timeout)
    text = resp.text.strip()
    if resp.status_code >= 400 or text.lower().startswith("error"):
        raise ValueError(short(text, 140) or f"HTTP {resp.status_code}")
    hosts = [line.strip() for line in text.splitlines() if line.strip()]
    if not hosts:
        raise ValueError("соседей не найдено")
    pairs: list[tuple[str, str]] = [("всего доменов", str(len(hosts)))]
    pairs.extend((f"домен {index}", host) for index, host in enumerate(hosts[:15], 1))
    if len(hosts) > 15:
        pairs.append(("примечание", f"показаны первые 15 из {len(hosts)}"))
    return pairs

def lookup_ip(ip: str, proxy: str | None = None, timeout: int = 12) -> IpReport:
    """Полный отчёт по IP; недоступные источники фиксируются внутри секций."""
    report = IpReport(ip=ip)
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        report.warnings.append(f"'{ip}' не похоже на IP-адрес — результаты будут пустыми")
        return report
    if address.is_private or address.is_loopback or address.is_reserved:
        report.warnings.append(
            f"{ip} — частный/зарезервированный адрес, публичные whois- и гео-данные отсутствуют"
        )
        report.add("Адрес", [("тип", f"частный IPv{address.version}")])
        return report

    tasks: dict[str, Any] = {
        "Гео · ip-api.com": lambda session: _geo_ipapi(session, ip, timeout),
        "Гео · ipwho.is": lambda session: _geo_ipwhois(session, ip, timeout),
        "Гео · ip.sb": lambda session: _geo_ipsb(session, ip, timeout),
        "Гео · freeipapi.com": lambda session: _geo_freeipapi(session, ip, timeout),
        "Сеть · ipinfo.io": lambda session: _geo_ipinfo(session, ip, timeout),
        "Whois · RIPEstat": lambda session: _whois_pairs(session, ip, timeout),
        "Whois · RDAP": lambda session: _rdap_ip(session, ip, timeout),
        "BGP · RIPEstat": lambda session: _prefix_overview(session, ip, timeout),
        "Abuse-контакты · RIPEstat": lambda session: _abuse_contacts(session, ip, timeout),
        "Безопасность · Tor": lambda session: _tor_exit(session, ip, timeout),
        "DNS · локальный PTR": lambda session: _ptr(ip),
        "DNS · hackertarget": lambda session: _reverse_dns_ht(session, ip, timeout),
        "Безопасность · Scamalytics": lambda session: _ip_scamalytics(session, ip, timeout),
        "Соседи по IP · hackertarget": lambda session: _ip_reverse_domains(session, ip, timeout),
    }

    def run(name: str, fn: Any) -> tuple[str, list[tuple[str, str]] | None, str | None]:
        try:
            session = make_session(proxy)
            return name, fn(session), None
        except requests.RequestException as exc:
            return name, None, f"недоступен ({exc.__class__.__name__})"
        except Exception as exc:
            return name, None, short(f"{exc.__class__.__name__}: {exc}", 120)

    with ThreadPoolExecutor(max_workers=max(1, len(tasks)), thread_name_prefix="iposint") as pool:
        futures = {name: pool.submit(run, name, fn) for name, fn in tasks.items()}
        for name in tasks:
            result_name, pairs, error = futures[name].result()
            if pairs:
                report.add(name, pairs)
            elif error:
                report.add_error(result_name, error)
    return report


FIELD_TITLES: dict[str, str] = {
    "email": "Email",
    "username": "Логин",
    "login": "Логин",
    "password": "Пароль",
    "hashed_password": "Хеш пароля",
    "phone": "Телефон",
    "tel": "Телефон",
    "name": "Имя",
    "first_name": "Имя",
    "last_name": "Фамилия",
    "address": "Адрес",
    "ip": "IP",
    "ip_address": "IP",
    "lastip": "IP (последний)",
    "hash": "Хеш",
    "salt": "Соль",
    "domain": "Домен",
    "database_name": "База",
    "vin": "VIN",
    "uid": "UID",
    "data_classes": "Утечённые данные",
    "pwn_count": "Скомпрометировано записей",
    "exposure_count": "Попаданий в слитые базы",
    "verified": "Верифицировано",
    "collected": "Дата сбора",
    "created": "Создан",
    "updated": "Обновлён",
    "verdict": "Вывод",
}

SENSITIVE_FIELDS = ("password", "hashed_password", "hash", "salt")

STATUS_LABELS = {
    "ok": ("НАЙДЕНО", "green"),
    "empty": ("ПУСТО", "yellow"),
    "error": ("ОШИБКА", "red"),
    "skipped": ("ПРОПУСК", "dim"),
}


def _parse_count(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    try:
        return int(str(value).replace(",", "").replace(" ", "").strip())
    except (TypeError, ValueError):
        return 0


_STATS_CACHE: tuple[float, list[str]] | None = None
_STATS_TTL = 1800.0


def _fetch_provider_stats(proxy: str | None, timeout: int) -> list[str]:
    session = make_session(proxy)
    parts: list[str] = []
    try:
        resp = session.get(f"{HIBP_DEFAULT_BASE}/breaches", timeout=timeout)
        if resp.status_code == 200:
            breaches = resp.json()
            if isinstance(breaches, list):
                records = sum(
                    _parse_count(item.get("PwnCount")) for item in breaches if isinstance(item, dict)
                )
                parts.append(
                    f"каталог HIBP: {len(breaches)} "
                    f"{_plural(len(breaches), ('утечка', 'утечки', 'утечек'))} · "
                    + f"{records:,}".replace(",", " ")
                    + f" {_plural(records, ('запись', 'записи', 'записей'))}"
                )
    except (requests.RequestException, ValueError):
        pass
    try:
        resp = session.get(f"{XPOSEDORNOT_DEFAULT_BASE}/breach-stats", timeout=timeout)
        if resp.status_code == 200:
            exposed = _parse_count(resp.json().get("exposed_records"))
            if exposed:
                parts.append(
                    "XposedOrNot: "
                    + f"{exposed:,}".replace(",", " ")
                    + f" {_plural(exposed, ('запись', 'записи', 'записей'))}"
                )
    except (requests.RequestException, ValueError, AttributeError):
        pass
    return parts


def provider_stats_line(proxy: str | None = None, timeout: int = 12) -> str | None:
    """Строка статистики баз для баннера; кэшируется на 30 минут."""
    global _STATS_CACHE
    now = time.monotonic()
    cache = _STATS_CACHE
    if cache is None or now - cache[0] >= _STATS_TTL:
        try:
            parts = _fetch_provider_stats(proxy, timeout)
        except Exception:
            parts = []
        _STATS_CACHE = (now, parts)
    else:
        parts = cache[1]
    return "Базы: " + " · ".join(parts) if parts else None


def print_banner(
    console: Console,
    proxy: str | None = None,
    palette: str = "gold",
) -> None:
    """Баннер со статистикой бесплатных баз; вне терминала ANSI-коды отключаются."""
    stream = getattr(console, "file", sys.stdout)
    isatty = bool(getattr(stream, "isatty", lambda: False)())
    no_color = bool(getattr(console, "no_color", False)) or not isatty
    stats_line = provider_stats_line(proxy=proxy)
    console.file.write(banner(no_color=no_color, stats_line=stats_line, palette=palette) + "\n")
    console.print()


def humanize_field(key: str) -> str:
    return FIELD_TITLES.get(key.lower(), key)


def mask_value(key: str, value: str) -> str:
    if key.lower() in SENSITIVE_FIELDS:
        if len(value) <= 4:
            return "•" * len(value)
        return value[:2] + "•" * (len(value) - 4) + value[-2:]
    return value


def format_record_fields(record: LeakRecord, mask: bool) -> str:
    parts: list[str] = []
    for key, value in record.fields.items():
        if not value:
            continue
        shown = mask_value(key, str(value)) if mask else str(value)
        parts.append(f"{humanize_field(key)}: {shown}")
    return "\n".join(parts) if parts else "—"


def print_search_results(
    console: Console,
    qtype: str,
    query_display: str,
    results: Sequence[ProviderResult],
    mask: bool = False,
    elapsed: float | None = None,
) -> None:
    title = Text(f"{QTYPE_TITLES.get(qtype, qtype)} · запрос: ", style=THEME["title"])
    title.append(query_display, style=GOLD_LIGHT)
    console.rule(title, style=THEME["border"])
    console.print()

    visible = [result for result in results if result.status != "skipped"]
    if not visible:
        console.print(
            "Ни один из выбранных провайдеров не поддерживает этот тип запроса.",
            style="yellow",
        )
        return

    for result in visible:
        label, color = STATUS_LABELS.get(result.status, ("?", "white"))
        header = Text(f"{result.provider} ", style="bold")
        header.append(f"[{label}]", style=color)
        meta_bits = [str(value) for value in result.meta.values() if value]
        if meta_bits:
            header.append(f"  ({'; '.join(meta_bits)})", style="dim")
        console.print(header)
        if result.message:
            style = color if result.status in ("error", "skipped") else "dim"
            console.print(f"  {result.message}", style=style, markup=False)
        if result.status in ("error", "skipped", "empty"):
            console.print()
            continue

        table = Table(
            show_header=True,
            header_style=THEME["header"],
            border_style=THEME["border"],
            expand=True,
            pad_edge=False,
        )
        table.add_column("Источник / база", style=THEME["key"], width=32, no_wrap=False)
        table.add_column("Дата утечки", width=14)
        table.add_column("Найденные данные", ratio=2)
        for record in result.records:
            table.add_row(
                _cell(record.source),
                _cell(record.breach_date or "—"),
                _cell(format_record_fields(record, mask)),
            )
        console.print(table)
        console.print()

    combined = combine_records(visible)
    if combined:
        combined_table = Table(
            title=(
                f"Совмещённые записи слитых баз · {len(combined)} "
                f"{_plural(len(combined), ('уникальный источник', 'уникальных источника', 'уникальных источников'))}"
            ),
            title_style=THEME["title"],
            show_header=True,
            header_style=THEME["header"],
            border_style=THEME["border"],
            expand=True,
            pad_edge=False,
        )
        combined_table.add_column("Источник / база", style=THEME["key"], width=30, no_wrap=False)
        combined_table.add_column("Дата утечки", width=13)
        combined_table.add_column("Провайдеры", width=30, no_wrap=False)
        combined_table.add_column("Найденные данные", ratio=2)
        for entry in combined:
            fields_view = "\n".join(
                f"{humanize_field(key)}: {mask_value(key, value) if mask else value}"
                for key, value in entry["fields"].items()
                if value
            ) or "—"
            combined_table.add_row(
                _cell(entry["source"]),
                _cell(entry["date"] or "—"),
                _cell(", ".join(entry["providers"])),
                _cell(fields_view),
            )
        console.print(combined_table)
        console.print()

    _print_summary(console, visible, elapsed=elapsed)


def _plural(count: int, forms: tuple[str, str, str]) -> str:
    mod10, mod100 = count % 10, count % 100
    if mod10 == 1 and mod100 != 11:
        return forms[0]
    if 2 <= mod10 <= 4 and not (12 <= mod100 <= 14):
        return forms[1]
    return forms[2]


def _print_summary(console: Console, results: Sequence[ProviderResult], elapsed: float | None = None) -> None:
    lines: list[Text] = []
    found = 0
    for result in results:
        _, color = STATUS_LABELS.get(result.status, ("?", "white"))
        if result.status == "ok":
            found += len(result.records)
            lines.append(Text(
                f"{result.provider}: найдено {len(result.records)} "
                f"{_plural(len(result.records), ('запись', 'записи', 'записей'))}",
                style=color,
            ))
        elif result.status == "empty":
            lines.append(Text(f"{result.provider}: ничего не найдено", style=color))
        elif result.status == "error":
            lines.append(Text(f"{result.provider}: ошибка — {result.message}", style=color))
        else:
            lines.append(Text(f"{result.provider}: пропущен (тип не поддерживается)", style=color))
    style = "green" if found else ("yellow" if any(item.status in ("ok", "empty") for item in results) else "red")
    title = f"Итого: {found} {_plural(found, ('запись', 'записи', 'записей'))}"
    if elapsed is not None:
        title += f" · {elapsed:.2f} с"
    body = Text()
    for index, line in enumerate(lines):
        if index:
            body.append("\n")
        body.append_text(line)
    console.print(Panel(body if lines else "нет провайдеров", title=title, border_style=style))


def print_breaches(
    console: Console,
    breaches: Sequence[dict],
    shown: int,
    total_filtered: int,
) -> None:
    table = Table(
        title=f"Каталог утечек HaveIBeenPwned — показано {shown} из {total_filtered}",
        title_style=THEME["title"],
        show_header=True,
        header_style=THEME["header"],
        border_style=THEME["border"],
        expand=True,
        pad_edge=False,
    )
    table.add_column("Дата", width=12)
    table.add_column("Название", style=THEME["key"], width=26, no_wrap=False)
    table.add_column("Домен", width=24, no_wrap=False)
    table.add_column("Записей", justify="right", width=14)
    table.add_column("Утечённые данные", ratio=2)
    table.add_column("Стат.", width=6)

    for breach in breaches:
        classes = breach.get("DataClasses") or []
        shown_classes = ", ".join(str(item) for item in classes[:4])
        if len(classes) > 4:
            shown_classes += f" (+{len(classes) - 4})"
        marks: list[str] = []
        if breach.get("IsVerified"):
            marks.append("V")
        if breach.get("IsSpamList"):
            marks.append("S")
        if breach.get("IsSensitive"):
            marks.append("!")
        if breach.get("IsMalware"):
            marks.append("M")
        status = ",".join(marks) if marks else "—"
        pwn_count = int(breach.get("PwnCount") or 0)
        table.add_row(
            _cell(breach.get("BreachDate") or "—"),
            _cell(breach.get("Title") or breach.get("Name") or "—"),
            _cell(breach.get("Domain") or "—"),
            _cell(f"{pwn_count:,}".replace(",", " ")),
            _cell(shown_classes or "—"),
            _cell(status),
        )

    console.print(table)
    console.print(
        "[dim]Стат.: V — верифицирована, S — спам-лист, ! — чувствительная, M — вредоносная. "
        "Источник: haveibeenpwned.com/api/v3/breaches (бесплатно, ключ не требуется).[/dim]"
    )


def print_providers(console: Console, rows: Sequence[dict]) -> None:
    table = Table(
        title="Провайдеры · Золотая Орда",
        title_style=THEME["title"],
        show_header=True,
        header_style=THEME["header"],
        border_style=THEME["border"],
        expand=True,
        pad_edge=False,
    )
    table.add_column("Имя", style=THEME["key"], width=18, no_wrap=True)
    table.add_column("Сервис", width=22, no_wrap=False)
    table.add_column("Типы поиска", width=28, no_wrap=False)
    table.add_column("Описание", ratio=2, no_wrap=False)

    for row in rows:
        table.add_row(
            _cell(row["name"]),
            _cell(row["display"]),
            _cell(row["types"]),
            _cell(row["description"]),
        )

    console.print(table)
    console.print(
        "[dim]Все источники бесплатные и работают без API-ключей. "
        "OSINT-модули (email, телефон, логин, IP, домен) выполняются вместе с поиском автоматически.[/dim]"
    )


def print_phone_osint(console: Console, info: PhoneGeoInfo) -> None:
    title = Text("OSINT · телефон · ", style=THEME["title"])
    title.append(info.number, style=GOLD_LIGHT)
    console.rule(title, style=THEME["border"])
    console.print()

    coords = f"{info.latitude}, {info.longitude}" if info.latitude and info.longitude else None
    operator = " — ".join(filter(None, [info.operator, info.operator_brand])) or None
    rows = [
        ("Страна", f"{info.country} ({info.country_full})" if info.country and info.country_full else info.country),
        ("Код страны / MCC", f"{info.country_telcod} / {info.mcc}" if info.country_telcod else info.mcc),
        ("Регион", info.region),
        ("Округ", info.okrug),
        ("Район", info.rajon),
        ("Город", f"{info.city} ({info.telcod})" if info.city and info.telcod else info.city),
        ("Оператор", operator),
        ("Диапазон оператора", info.operator_range),
        ("Тип номера", "мобильный" if info.is_mobile else ("городской" if info.is_mobile is False else None)),
        ("Почтовый индекс", info.post),
        ("Координаты", coords),
        ("Часовой пояс", info.timezone),
        ("Язык", info.language),
        ("Локация", info.location),
        ("Вики", info.wiki),
        ("Лимит htmlweb (осталось запросов)", str(info.limit) if info.limit is not None else None),
    ]
    pairs = [(key, value) for key, value in rows if value]

    table = Table(
        show_header=True,
        header_style=THEME["header"],
        border_style=THEME["border"],
        expand=True,
        pad_edge=False,
    )
    table.add_column("Параметр", style=THEME["key"], width=32, no_wrap=False)
    table.add_column("Значение", ratio=2, no_wrap=False)
    for key, value in pairs:
        table.add_row(_cell(key), _cell(value))
    console.print(table)

    if info.latitude and info.longitude:
        console.print(
            f"[dim]Карта: https://www.google.com/maps/place/{info.latitude}+{info.longitude}[/dim]"
        )
    if info.limit is not None:
        console.print("[dim]Источник: htmlweb.ru (бесплатный тариф, без ключа).[/dim]")
    console.print()

    console.print(f"[{THEME['title']}]Проверьте эти ссылки (мессенджеры и соцсети):[/]")
    for index, (label, url) in enumerate(phone_quick_links(info.number)):
        console.print(f"  [{GOLD_LIGHT}]{index:>2}[/] [{GOLD}][link={url}]{url}[/link][/] [dim]— {label}[/]")
    console.print()


_PRESENCE_LABELS = {
    "ok": ("", "white"),
    "unavailable": ("недоступен", "dim"),
    "error": ("ошибка", "red"),
}


def _registered_mark(check: Any) -> str:
    registered = getattr(check, "registered", None)
    if registered is None and hasattr(check, "exists"):
        registered = check.exists
    if check.status == "ok":
        if registered is True:
            return "[green]есть аккаунт[/]"
        if registered is False:
            return "[yellow]не найден[/]"
        return "[dim]инфо[/]"
    label, color = _PRESENCE_LABELS.get(check.status, ("?", "white"))
    return f"[{color}]{label}[/]"


def print_email_presence(console: Console, email: str, checks: Sequence[PresenceCheck]) -> None:
    title = Text("OSINT · email · ", style=THEME["title"])
    title.append(email, style=GOLD_LIGHT)
    console.rule(title, style=THEME["border"])
    console.print()
    table = Table(
        title="Проверка регистрации на сервисах (методика holehe, бесплатно)",
        title_style=THEME["title"],
        show_header=True,
        header_style=THEME["header"],
        border_style=THEME["border"],
        expand=True,
        pad_edge=False,
    )
    table.add_column("Сервис", style=THEME["key"], width=14, no_wrap=True)
    table.add_column("Аккаунт", width=14)
    table.add_column("Примечание", ratio=2, no_wrap=False)
    for check in checks:
        note = check.note or "—"
        if check.details:
            extra = "; ".join(f"{key}: {value}" for key, value in check.details.items() if value)
            if extra:
                note = f"{note}; {extra}"
        table.add_row(_cell(check.service), _registered_mark(check), _cell(note))
    console.print(table)
    console.print(
        "[dim]«есть аккаунт» = сервис подтверждает регистрацию этого email. "
        "Проверки бесплатны и не требуют ключей; закрытые API отмечены как недоступные.[/dim]"
    )
    console.print()


def print_username_profiles(console: Console, username: str, checks: Sequence[ProfileCheck]) -> None:
    title = Text("OSINT · логин · ", style=THEME["title"])
    title.append(username, style=GOLD_LIGHT)
    console.rule(title, style=THEME["border"])
    console.print()
    table = Table(
        title="Поиск публичных профилей по логину",
        title_style=THEME["title"],
        show_header=True,
        header_style=THEME["header"],
        border_style=THEME["border"],
        expand=True,
        pad_edge=False,
    )
    table.add_column("Сайт", style=THEME["key"], width=14, no_wrap=True)
    table.add_column("Аккаунт", width=14)
    table.add_column("Профиль", width=46, no_wrap=False)
    table.add_column("Примечание", ratio=1, no_wrap=False)
    for check in checks:
        url = check.url or "—"
        table.add_row(
            _cell(check.site),
            _registered_mark(check),
            f"[link={url}]{url}[/link]" if check.url else "—",
            _cell(check.note or "—"),
        )
    console.print(table)
    console.print()


def print_ip_osint(console: Console, report: IpReport, kind: str = "IP") -> None:
    title = Text(f"OSINT · {kind} · ", style=THEME["title"])
    title.append(report.ip, style=GOLD_LIGHT)
    console.rule(title, style=THEME["border"])
    console.print()
    for warning in report.warnings:
        console.print(f"Внимание: {warning}", style="yellow", markup=False)
    console.print()
    for name, pairs in report.sections:
        table = Table(
            title=name,
            title_style=THEME["title"],
            show_header=True,
            header_style=THEME["header"],
            border_style=THEME["border"],
            expand=True,
            pad_edge=False,
        )
        table.add_column("Параметр", style=THEME["key"], width=32, no_wrap=False)
        table.add_column("Значение", ratio=2, no_wrap=False)
        for key, value in pairs:
            table.add_row(_cell(key), _cell(value))
        console.print(table)
        console.print()
    if not report.sections:
        console.print("Данных не получено — проверьте сеть или адрес.", style="yellow")


PROVIDER_CHOICES = ", ".join(cls.name for cls in PROVIDER_CLASSES)

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="leaksearch",
        description=(
            "OSINT по публичным источникам без API-ключей: утечки (LeakCheck public, "
            "XposedOrNot, Pwned Passwords, psbdmp.ws, EmailRep), гео/оператор по номеру, "
            "проверка регистрации email на сервисах, профили по логину на 29 сайтах, "
            "соцсети TikTok/VK/OK (карточки + удалённые фото из веб-архива), отчёт по "
            "IP и домену (RDAP, DNS, BGP, Tor, поддомены, CT, Spamhaus DBL, Wayback). "
            "Только законное использование: OSINT-исследования, авторизованные аудиты, "
            "проверка собственных данных."
        ),
        epilog="Все функции — в интерактивном меню: python leaksearch.py",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"Золотая Орда (leaksearch) {__version__}")

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", metavar="PATH", help="путь к INI-файлу конфигурации")
    common.add_argument(
        "--providers", metavar="LIST",
        help=f"использовать только эти провайдеры через запятую: {PROVIDER_CHOICES}",
    )
    common.add_argument("--timeout", type=int, metavar="SEC", help="таймаут HTTP-запроса (по умолчанию 30)")
    common.add_argument(
        "--limit", type=int, metavar="N",
        help="лимит записей на провайдера (0 — показывать все, по умолчанию 0)",
    )
    common.add_argument("--mask", action="store_true", help="скрыть пароли/хеши в выводе и JSON-отчёте")
    common.add_argument(
        "--json", dest="json_path", metavar="PATH", default=None,
        help="сохранить JSON-отчёт в файл ('-' — в stdout)",
    )
    common.add_argument("--no-color", action="store_true", help="отключить цвета")
    common.add_argument("--no-banner", action="store_true", help="не печатать баннер")
    common.add_argument("--debug", action="store_true", help="показывать сырые ответы API")

    sub = parser.add_subparsers(dest="command")

    p_email = sub.add_parser("email", parents=[common], help="поиск email в утечках + проверка сервисов")
    p_email.add_argument("query", nargs="+", metavar="EMAIL", help="email-адреса (можно несколько)")
    p_email.add_argument(
        "--no-osint", action="store_true",
        help="не проверять регистрацию email на сервисах (mail.ru, duolingo, gravatar…)",
    )
    p_email.set_defaults(qtype="email")

    p_phone = sub.add_parser(
        "phone", parents=[common],
        help="поиск телефона в утечках + гео/оператор, валидация, спам-жалобы",
    )
    p_phone.add_argument("query", nargs="+", metavar="PHONE", help="телефоны: +79161234567, 89161234567")
    p_phone.add_argument(
        "--no-geo", action="store_true",
        help="не запрашивать гео/оператора по номеру (htmlweb.ru)",
    )
    p_phone.set_defaults(qtype="phone")

    p_user = sub.add_parser("username", parents=[common], help="поиск логина в утечках + профили на сайтах")
    p_user.add_argument("query", nargs="+", metavar="NAME", help="логины/никнеймы")
    p_user.add_argument(
        "--no-osint", action="store_true",
        help="не проверять профили на сайтах (github, gitlab, telegram…)",
    )
    p_user.set_defaults(qtype="username")

    p_pass = sub.add_parser("password", parents=[common], help="проверка пароля по слитым паролям")
    p_pass.add_argument(
        "query", nargs="*", metavar="PASSWORD",
        help="пароль; '-' — прочитать из stdin; пусто — скрытый ввод (getpass)",
    )
    p_pass.set_defaults(qtype="password")

    p_breaches = sub.add_parser(
        "breaches", parents=[common],
        help="каталог известных утечек HIBP (бесплатно, ключ не нужен)",
    )
    p_breaches.add_argument("--domain", metavar="D", help="утечки одного домена, например mail.ru")
    p_breaches.add_argument(
        "--ru", action="store_true",
        help="только утечки российских сервисов (.ru, .su, .рф)",
    )
    p_breaches.add_argument("--search", metavar="S", help="подстрока в названии/описании утечки")

    p_ip = sub.add_parser(
        "ip", parents=[common],
        help="OSINT по IP: гео, RDAP, BGP/ASN, whois, abuse, Tor, PTR",
    )
    p_ip.add_argument("query", nargs="+", metavar="IP", help="IPv4/IPv6-адреса (можно несколько)")

    p_domain = sub.add_parser(
        "domain", parents=[common],
        help="OSINT по домену: RDAP, DNS, поддомены, HTTP-заголовки",
    )
    p_domain.add_argument("query", nargs="+", metavar="DOMAIN", help="домены (можно несколько)")

    p_mac = sub.add_parser(
        "mac", parents=[common],
        help="производитель устройства по MAC/OUI (MacVendors + MacLookup)",
    )
    p_mac.add_argument("query", nargs="+", metavar="MAC", help="MAC-адреса или префиксы (00:1A:2B)")

    p_vin = sub.add_parser(
        "vin", parents=[common],
        help="декодирование VIN (база NHTSA, США)",
    )
    p_vin.add_argument("query", nargs="+", metavar="VIN", help="VIN-номера (17 символов)")

    p_ssl = sub.add_parser(
        "ssl", parents=[common],
        help="SSL-сертификат домена (SSL Labs)",
    )
    p_ssl.add_argument("query", nargs="+", metavar="DOMAIN", help="домены")

    p_org = sub.add_parser(
        "org", parents=[common],
        help="организации и ИП по ИНН/ОГРН/названию (ЕГРЮЛ/ЕГРИП ФНС)",
    )
    p_org.add_argument("query", nargs="+", metavar="QUERY", help="ИНН, ОГРН или название компании")

    p_bin = sub.add_parser(
        "bin", parents=[common],
        help="банк-эмитент по первым 6 цифрам карты (BinList + HandyAPI)",
    )
    p_bin.add_argument("query", nargs="+", metavar="BIN", help="BIN (6 цифр) или номер карты")

    p_dadata = sub.add_parser(
        "dadata", parents=[common],
        help="DaData: party, address, phone, passport, vehicle, email, bank",
    )
    p_dadata.add_argument(
        "dtype",
        choices=list(DADATA_TYPES),
        metavar="TYPE",
        help="тип: " + ", ".join(DADATA_TYPES),
    )
    p_dadata.add_argument("query", nargs="+", metavar="QUERY", help="запрос (ИНН/адрес/телефон/серия+номер/VIN/email/БИК)")

    p_kpro = sub.add_parser(
        "kpro", parents=[common],
        help="KontragentPro: карточка, финансы ГИР БО, события, листинг, аккаунт",
    )
    p_kpro.add_argument("dtype", choices=list(KPRO_TYPES), metavar="TYPE", help="тип: " + ", ".join(KPRO_TYPES))
    p_kpro.add_argument("inn", nargs="*", metavar="INN", help="ИНН юрлица (10 цифр); не нужен для list/account")
    p_kpro.add_argument("--region-code", help="фильтр листинга: код региона")
    p_kpro.add_argument("--okved", help="фильтр листинга: ОКВЭД")
    p_kpro.add_argument("--status", help="фильтр листинга: статус (active/liquidated/...)")
    p_kpro.add_argument("--offset", type=int, default=0, help="смещение листинга")

    p_soc = sub.add_parser(
        "soc", parents=[common],
        help="соцсети: TikTok/VK/OK — карточки профилей и удалённые фото из веб-архива",
    )
    p_soc.add_argument("query", nargs="+", metavar="LOGIN", help="логины/никнеймы (можно несколько)")

    sub.add_parser("providers", parents=[common], help="список бесплатных источников")
    sub.add_parser("menu", parents=[common], help="интерактивное меню (запускается и без команды)")
    sub.add_parser("selftest", parents=[common], help="офлайн-проверка внутренних функций")
    return parser


def _make_console(args: argparse.Namespace, to_stderr: bool = False) -> Console:
    width = None if sys.stdout.isatty() else 120
    file = sys.stderr if to_stderr else None
    return Console(no_color=args.no_color, highlight=False, emoji=False, width=width, file=file)


def _norm_timeout(value: Any, default: int) -> int:
    try:
        result = int(value)
    except (TypeError, ValueError):
        result = default
    return max(1, min(result, 300))


def _norm_limit(value: Any, default: int) -> int:
    try:
        result = int(value)
    except (TypeError, ValueError):
        result = default
    return max(0, min(result, 100000))


def _resolve_providers(args: argparse.Namespace, cfg: Config) -> list[BaseProvider]:
    """Возвращает провайдеров; все источники бесплатные и работают без ключей."""
    only = resolve_provider_names(args.providers)
    return build_providers(
        cfg,
        timeout=_norm_timeout(args.timeout, cfg.timeout),
        limit=_norm_limit(args.limit, cfg.limit),
        debug=args.debug,
        only=only,
        proxy=cfg.proxy,
    )


def _validate_input(qtype: str, query: str) -> list[str]:
    """Мягкая валидация ввода: возвращает предупреждения, поиск не блокирует."""
    warnings: list[str] = []
    if qtype == "email":
        if len(query) > 254:
            warnings.append("email длиннее 254 символов")
        elif not _EMAIL_RE.match(query):
            warnings.append(f"'{query}' не похоже на email-адрес — запрос всё равно будет отправлен")
    if qtype == "phone":
        digits = len(re.sub(r"\D", "", query))
        if digits < 10:
            warnings.append(f"в '{query}' меньше 10 цифр — результат может быть неточным")
        elif digits > 15:
            warnings.append("больше 15 цифр — проверьте номер")
    if qtype == "username":
        if len(query) < 2:
            warnings.append("слишком короткий запрос")
        elif len(query) > 64:
            warnings.append("очень длинный логин")
        elif not re.fullmatch(r"[A-Za-z0-9._-]+", query):
            warnings.append("в логине есть необычные символы — часть сайтов может не найти профиль")
    if qtype == "password" and len(query) < 4:
        warnings.append("очень короткий пароль — проверка малополезна")
    return warnings


def _build_report(
    qtype: str,
    query_display: str,
    results: Sequence[ProviderResult],
    elapsed: float,
    osint: dict | None = None,
    mask: bool = False,
    combined: list[dict] | None = None,
) -> dict:
    """Структура JSON-отчёта; чувствительные поля маскируются вместе с --mask."""
    return {
        "type": qtype,
        "query": query_display,
        "elapsed_seconds": round(elapsed, 2),
        "combined": [
            {
                "source": entry["source"],
                "breach_date": entry["date"] or None,
                "providers": list(entry["providers"]),
                "fields": {
                    key: (mask_value(key, value) if mask else value)
                    for key, value in entry["fields"].items()
                },
            }
            for entry in (combined or [])
        ],
        "results": [
            {
                "provider": result.provider,
                "status": result.status,
                "message": result.message,
                "meta": {str(key): str(value) for key, value in result.meta.items()},
                "records": [
                    {
                        "source": record.source,
                        "breach_date": record.breach_date,
                        "fields": {
                            key: (mask_value(key, str(value)) if mask else str(value))
                            for key, value in record.fields.items()
                        },
                    }
                    for record in result.records
                ],
            }
            for result in results
        ],
        "osint": osint,
    }


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _write_json_file(args: argparse.Namespace, payload: dict) -> None:
    if args.json_path == "-":
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    path = Path(args.json_path).expanduser()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as exc:
        print(f"Ошибка записи JSON-отчёта: {exc}", file=sys.stderr)
        return
    print(f"JSON-отчёт сохранён: {path}")


def _write_json_report(args: argparse.Namespace, reports: Sequence[dict]) -> None:
    payload = {
        "tool": "zolotaya-orda",
        "version": __version__,
        "generated_at": _now(),
        "queries": list(reports),
    }
    _write_json_file(args, payload)


def _run_osint(
    args: argparse.Namespace,
    cfg: Config,
    console: Console,
    qtype: str,
    query: str,
    candidates: Sequence[str] | None = None,
) -> dict | None:
    """Бесплатные OSINT-блоки, встроенные в поиск; ошибка источника не прерывает поиск."""
    timeout = _norm_timeout(args.timeout, cfg.timeout)
    try:
        if qtype == "phone" and not getattr(args, "no_geo", False):
            number = candidates[0] if candidates else query
            base_url = str(cfg.provider_cfg("htmlweb").get("base_url") or "") or None
            info = lookup_phone(number, proxy=cfg.proxy, timeout=timeout, base_url=base_url)
            print_phone_osint(console, info)
            deep = deep_phone_lookup(number, proxy=cfg.proxy, timeout=timeout)
            print_source_sections(console, deep, kind="телефон · проверка номера", target=number)
            return {
                "phone_geo": info.to_dict(),
                "phone_deep": [
                    {"source": name, "data": dict(pairs)} for name, pairs in deep
                ],
            }
        if qtype == "email" and not getattr(args, "no_osint", False):
            checks = check_email_presence(query, proxy=cfg.proxy, timeout=timeout)
            print_email_presence(console, query, checks)
            return {"presence": [check.to_dict() for check in checks]}
        if qtype == "username" and not getattr(args, "no_osint", False):
            checks = check_username_profiles(query, proxy=cfg.proxy, timeout=timeout)
            print_username_profiles(console, query, checks)
            return {"profiles": [check.to_dict() for check in checks]}
    except OsintError as exc:
        console.print(f"OSINT: {exc}", style="yellow", markup=False)
    return None


def cmd_search(args: argparse.Namespace, cfg: Config, console: Console, show_banner: bool = True) -> int:
    qtype = args.qtype
    argv_password = False

    if qtype == "password":
        if args.query and args.query[0] == "-":
            queries = [line.strip() for line in sys.stdin if line.strip()]
        elif args.query:
            queries = list(args.query)
            argv_password = True
        else:
            prompt = "Введите пароль для проверки (ввод скрыт): "
            if sys.stdin.isatty():
                prompt = gold(prompt)
            try:
                queries = [getpass.getpass(prompt)]
            except EOFError:
                console.print("Пароль не введён — отмена.", style="yellow")
                return 2
    else:
        queries = list(args.query)

    providers = _resolve_providers(args, cfg)
    if show_banner and not getattr(args, "no_banner", False):
        print_banner(console, proxy=cfg.proxy)

    if argv_password:
        console.print(
            "Внимание: пароль передан аргументом командной строки — он виден в истории shell "
            "и списке процессов. Лучше вводить его скрыто или подавать через stdin ('-').",
            style="yellow",
        )

    if not providers:
        console.print(
            "Нет доступных провайдеров — проверьте сеть или снимите фильтр --providers.",
            style="red",
            markup=False,
        )
        return 2
    console.print()

    found_any = False
    responded_any = False
    reports: list[dict] = []

    for query in queries:
        if not query:
            console.print("Пустой запрос — пропускаю.", style="yellow")
            continue
        for warning in _validate_input(qtype, query):
            console.print(f"Внимание: {warning}", style="yellow", markup=False)

        started = time.monotonic()
        candidates: list[str] | None = None
        if qtype == "phone":
            candidates = normalize_phone(query)
            if not re.search(r"\d", query):
                console.print("В запросе нет цифр — пропускаю.", style="red")
                continue
            if len(candidates) > 1:
                console.print(f"Варианты запроса: {', '.join(candidates)}", style="dim", markup=False)
            results: list[ProviderResult] = []
            for candidate in candidates:
                results.extend(run_search(providers, qtype, candidate))
            results = dedupe_results(results)
            query_display = query
        else:
            results = run_search(providers, qtype, query)
            query_display = "•" * min(len(query), 10) if qtype == "password" else query

        elapsed = time.monotonic() - started
        print_search_results(console, qtype, query_display, results, mask=args.mask, elapsed=elapsed)
        osint_data = _run_osint(args, cfg, console, qtype, query, candidates=candidates)
        reports.append(
            _build_report(
                qtype,
                query_display,
                results,
                elapsed,
                osint=osint_data,
                mask=args.mask,
                combined=combine_records(results),
            )
        )
        for result in results:
            if result.status == "ok" and result.records:
                found_any = True
            if result.status in ("ok", "empty"):
                responded_any = True

    if args.json_path:
        _write_json_report(args, reports)

    if found_any:
        return 0
    if responded_any:
        return 1
    return 2


def cmd_ip(args: argparse.Namespace, cfg: Config, console: Console, show_banner: bool = True) -> int:
    """OSINT по IP: гео, RDAP, BGP/ASN, whois, abuse, Tor, PTR."""
    if show_banner and not getattr(args, "no_banner", False):
        print_banner(console, proxy=cfg.proxy)
    timeout = _norm_timeout(args.timeout, cfg.timeout)
    reports: list[dict] = []
    for ip_query in args.query:
        report = lookup_ip(ip_query, proxy=cfg.proxy, timeout=timeout)
        print_ip_osint(console, report)
        reports.append(report.to_dict())
    if args.json_path:
        _write_json_file(
            args,
            {"tool": "zolotaya-orda", "version": __version__, "generated_at": _now(), "ips": reports},
        )
    return 0


def cmd_domain(args: argparse.Namespace, cfg: Config, console: Console, show_banner: bool = True) -> int:
    """OSINT по домену: RDAP, DNS, поддомены, HTTP-заголовки."""
    if show_banner and not getattr(args, "no_banner", False):
        print_banner(console, proxy=cfg.proxy)
    timeout = _norm_timeout(args.timeout, cfg.timeout)
    reports: list[dict] = []
    for domain_query in args.query:
        report = lookup_domain(domain_query, proxy=cfg.proxy, timeout=timeout)
        print_ip_osint(console, report, kind="домен")
        reports.append(report.to_dict())
    if args.json_path:
        _write_json_file(
            args,
            {"tool": "zolotaya-orda", "version": __version__, "generated_at": _now(), "domains": reports},
        )
    return 0


MACVENDORS_URL = "https://api.macvendors.com"
MACLOOKUP_URL = "https://api.maclookup.app/v2/macs"
NHTSA_URL = "https://vpic.nhtsa.dot.gov/api/vehicles/DecodeVin"
SSLLABS_URL = "https://api.ssllabs.com/api/v3/analyze"

_VIN_RE = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$", re.IGNORECASE)

_VIN_LABELS = {
    "Make": "Марка",
    "Model": "Модель",
    "Model Year": "Год модели",
    "Series": "Серия",
    "Trim": "Комплектация",
    "Body Class": "Класс кузова",
    "Vehicle Type": "Тип ТС",
    "Plant Country": "Страна сборки",
    "Engine Number of Cylinders": "Цилиндров",
    "Displacement (L)": "Объём (л)",
    "Fuel Type - Primary": "Топливо",
}


def _clean_mac(raw: str) -> str:
    """Оставляет из MAC первые 6 hex-символов (префикс OUI)."""
    return re.sub(r"[^0-9A-Fa-f]", "", raw).upper()[:6]


def _run_sections(
    tasks: dict[str, Any],
    proxy: str | None,
) -> list[tuple[str, list[tuple[str, str]]]]:
    """Параллельно собирает секции отчёта; сбой источника не прерывает остальные."""

    def run(name: str, fn: Any) -> tuple[str, list[tuple[str, str]] | None, str | None]:
        try:
            session = make_session(proxy)
            return name, fn(session), None
        except requests.RequestException as exc:
            return name, None, f"недоступен ({exc.__class__.__name__})"
        except Exception as exc:
            return name, None, short(f"{exc.__class__.__name__}: {exc}", 140)

    sections: list[tuple[str, list[tuple[str, str]]]] = []
    errors: list[tuple[str, str]] = []
    with ThreadPoolExecutor(max_workers=max(1, len(tasks)), thread_name_prefix="src") as pool:
        futures = {name: pool.submit(run, name, fn) for name, fn in tasks.items()}
        for name in tasks:
            result_name, pairs, error = futures[name].result()
            if pairs:
                sections.append((result_name, pairs))
            elif error:
                errors.append((result_name, error))
    if errors:
        sections.append(("Недоступные источники", errors))
    return sections


def _mac_vendors(session: requests.Session, prefix: str, timeout: int) -> list[tuple[str, str]]:
    resp = session.get(f"{MACVENDORS_URL}/{prefix}", timeout=timeout)
    if resp.status_code == 404:
        raise ValueError("производитель не найден")
    if resp.status_code == 429:
        raise ValueError("лимит MacVendors: не чаще 1 запроса в секунду")
    if resp.status_code >= 400:
        raise ValueError(f"HTTP {resp.status_code}")
    vendor = resp.text.strip()
    if not vendor:
        raise ValueError("пустой ответ")
    return [("производитель", vendor)]


def _mac_lookup(session: requests.Session, prefix: str, timeout: int) -> list[tuple[str, str]]:
    resp = session.get(f"{MACLOOKUP_URL}/{prefix}", timeout=timeout)
    if resp.status_code >= 400:
        raise ValueError(f"HTTP {resp.status_code}")
    data = resp.json()
    if not isinstance(data, dict) or not data.get("found"):
        raise ValueError("префикс не найден")
    rows: list[tuple[str, str | None]] = [
        ("префикс", data.get("macPrefix")),
        ("производитель", data.get("company")),
        ("адрес", data.get("address")),
        ("страна", data.get("country")),
    ]
    pairs = [(key, str(value)) for key, value in rows if value not in (None, "")]
    if not pairs:
        raise ValueError("пустой ответ")
    return pairs


def _vin_nhtsa(session: requests.Session, vin: str, timeout: int) -> list[tuple[str, str]]:
    resp = session.get(
        f"{NHTSA_URL}/{quote(vin, safe='')}",
        params={"format": "json"},
        timeout=timeout,
    )
    if resp.status_code >= 400:
        raise ValueError(f"HTTP {resp.status_code}")
    data = resp.json()
    results = data.get("Results") or []
    values: dict[str, str] = {}
    for item in results:
        if isinstance(item, dict):
            label = str(item.get("Variable") or "").strip()
            value = str(item.get("Value") or "").strip()
            if label and value:
                values[label] = value
    if not values:
        raise ValueError("данных нет")
    pairs: list[tuple[str, str]] = []
    for label, russian in _VIN_LABELS.items():
        if label in values:
            pairs.append((russian, values.pop(label)))
    for label, value in list(values.items())[:14]:
        pairs.append((label, value))
    return pairs


def _ssl_ssllabs(session: requests.Session, domain: str, timeout: int) -> list[tuple[str, str]]:
    resp = session.get(
        SSLLABS_URL,
        params={"host": domain, "all": "done", "fromCache": "on"},
        timeout=timeout,
    )
    if resp.status_code >= 400:
        raise ValueError(f"HTTP {resp.status_code}")
    data = resp.json()
    status = str(data.get("status") or "")
    if status == "ERROR":
        raise ValueError(short(str(data.get("statusMessage") or "ошибка SSL Labs"), 140))
    if status != "READY":
        raise ValueError(f"анализ в очереди (статус {status}) — повторите через пару минут")
    endpoints = [item for item in (data.get("endpoints") or []) if isinstance(item, dict)]
    if not endpoints:
        raise ValueError("SSL Labs не вернул endpoints")
    first = endpoints[0]
    cert = (first.get("details") or {}).get("cert") or {}
    rows: list[tuple[str, str | None]] = [
        ("IP", first.get("ipAddress")),
        ("оценка", first.get("grade")),
        ("эмитент", cert.get("issuerSubject")),
        ("владелец", cert.get("subject")),
    ]
    for key, label in (("notBefore", "выдан"), ("notAfter", "истекает")):
        value = cert.get(key)
        if value:
            shown = str(value)
            try:
                stamp = int(value)
                if stamp > 10**12:
                    stamp //= 1000
                shown = datetime.fromtimestamp(stamp, tz=timezone.utc).strftime("%Y-%m-%d")
            except (TypeError, ValueError, OverflowError, OSError):
                pass
            rows.append((label, shown))
    if first.get("statusMessage"):
        rows.append(("статус endpoint", str(first.get("statusMessage"))))
    pairs = [(key, str(value)) for key, value in rows if value not in (None, "", "None")]
    if not pairs:
        raise ValueError("пустой ответ")
    return pairs


def cmd_mac(args: argparse.Namespace, cfg: Config, console: Console, show_banner: bool = True) -> int:
    """Производитель устройства по MAC/OUI: MacVendors + MacLookup."""
    if show_banner and not getattr(args, "no_banner", False):
        print_banner(console)
    timeout = _norm_timeout(args.timeout, cfg.timeout)
    reports: list[dict] = []
    for raw in args.query:
        prefix = _clean_mac(raw)
        if len(prefix) < 6:
            sections = [("Внимание", [("аргумент", f"'{raw}' не похож на MAC — нужно минимум 6 hex-символов")])]
        else:
            sections = _run_sections(
                {
                    "MacVendors": lambda session: _mac_vendors(session, prefix, timeout),
                    "MacLookup": lambda session: _mac_lookup(session, prefix, timeout),
                },
                cfg.proxy,
            )
        print_source_sections(console, sections, kind="MAC", target=raw)
        reports.append({"target": raw, "sections": [{"source": name, "data": dict(pairs)} for name, pairs in sections]})
    if args.json_path:
        _write_json_file(
            args,
            {"tool": "zolotaya-orda", "version": __version__, "generated_at": _now(), "macs": reports},
        )
    return 0


_VIN_TRANSLIT = {
    "A": 1, "B": 2, "C": 3, "D": 4, "E": 5, "F": 6, "G": 7, "H": 8,
    "J": 1, "K": 2, "L": 3, "M": 4, "N": 5, "P": 7, "R": 9, "S": 2,
    "T": 3, "U": 4, "V": 5, "W": 6, "X": 7, "Y": 8, "Z": 9,
}
_VIN_WEIGHTS = (8, 7, 6, 5, 4, 3, 2, 10, 0, 9, 8, 7, 6, 5, 4, 3, 2)
_VIN_YEAR_CHARS = "ABCDEFGHJKLMNPRSTVWXY123456789"
_VIN_WMI_COUNTRY = {
    "1": "США", "2": "Канада", "3": "Мексика", "4": "США", "5": "США",
    "6": "Австралия", "7": "не используется", "8": "не используется",
    "9": "Бразилия", "J": "Япония", "K": "Южная Корея", "L": "Китай",
    "M": "Индия", "N": "Турция", "P": "Филиппины", "R": "Тайвань/ОАЭ",
    "S": "Великобритания", "T": "Швейцария/Чехия", "V": "Франция",
    "W": "Германия", "X": "Россия", "Y": "Швеция/Финляндия", "Z": "Италия",
}


def _vin_year(vin: str) -> int | None:
    """Год выпуска по 10-й позиции VIN (30-летний цикл)."""
    char = vin[9].upper()
    if char not in _VIN_YEAR_CHARS:
        return None
    index = _VIN_YEAR_CHARS.index(char)
    current = datetime.now().year + 1
    for base in (2010, 1980, 1950):
        year = base + index
        if year <= current:
            return year
    return None


def _vin_check_digit(vin: str) -> str | None:
    """Контрольная цифра ISO 3779 по 9-й позиции; None — если расчёт невозможен."""
    total = 0
    for position, char in enumerate(vin):
        if char.isdigit():
            value = int(char)
        elif char.upper() in _VIN_TRANSLIT:
            value = _VIN_TRANSLIT[char.upper()]
        else:
            return None
        total += value * _VIN_WEIGHTS[position]
    remainder = total % 11
    return "X" if remainder == 10 else str(remainder)


def _vin_local_pairs(vin: str) -> list[tuple[str, str]]:
    """Локальный разбор VIN: WMI-страна, год, контрольная цифра (без сети)."""
    vin = vin.upper()
    pairs: list[tuple[str, str]] = [
        ("страна (WMI)", _VIN_WMI_COUNTRY.get(vin[0], f"неизвестный код '{vin[0]}'"))
    ]
    year = _vin_year(vin)
    pairs.append(("год выпуска (поз. 10)", str(year) if year else "не удалось определить"))
    digit = _vin_check_digit(vin)
    if digit is None:
        pairs.append(("контрольная цифра", "расчёт невозможен"))
    elif digit == vin[8]:
        pairs.append(("контрольная цифра", "верна"))
    else:
        pairs.append(("контрольная цифра", f"не совпадает (ожидается {digit}; возможен европейский стандарт)"))
    return pairs

def cmd_vin(args: argparse.Namespace, cfg: Config, console: Console, show_banner: bool = True) -> int:
    """Декодирование VIN: база NHTSA + локальный анализ (WMI, год, контрольная цифра)."""
    if show_banner and not getattr(args, "no_banner", False):
        print_banner(console)
    timeout = _norm_timeout(args.timeout, cfg.timeout)
    reports: list[dict] = []
    for raw in args.query:
        if _VIN_RE.match(raw.strip()):
            sections = _run_sections(
                {"NHTSA (США)": lambda session: _vin_nhtsa(session, raw.strip().upper(), timeout)},
                cfg.proxy,
            )
            sections.insert(0, ("Локальный анализ", _vin_local_pairs(raw.strip().upper())))
        else:
            sections = [("Внимание", [("аргумент", f"'{raw}' не похож на VIN — нужно 17 символов без I, O, Q")])]
        print_source_sections(console, sections, kind="VIN", target=raw)
        reports.append({"target": raw, "sections": [{"source": name, "data": dict(pairs)} for name, pairs in sections]})
    if args.json_path:
        _write_json_file(
            args,
            {"tool": "zolotaya-orda", "version": __version__, "generated_at": _now(), "vins": reports},
        )
    return 0


_CERT_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}


def _parse_cert_date(value: str) -> datetime | None:
    """Дата сертификата 'Dec 13 12:00:00 2026' → datetime (независимо от локали)."""
    m = re.match(r"([A-Za-z]{3})\s+(\d{1,2})\s+(\d{1,2}):(\d{2}):(\d{2})\s+(\d{4})", value)
    if not m:
        return None
    month = _CERT_MONTHS.get(m.group(1).lower())
    if not month:
        return None
    return datetime(int(m.group(6)), month, int(m.group(2)), int(m.group(3)), int(m.group(4)), int(m.group(5)))


def _cert_name(name: Any) -> str | None:
    """Субъект/эмитент сертификата → строка 'commonName=..., organizationName=...'."""
    if not name:
        return None
    parts: list[str] = []
    for group in name:
        for key, value in group:
            parts.append(f"{key}={value}")
    return ", ".join(parts) or None


def _parse_pem_cert(pem: str) -> dict[str, Any]:
    """Разбор PEM-сертификата средствами Python; временный файл живёт в TemporaryDirectory."""
    decode = getattr(getattr(ssl, "_ssl", None), "_test_decode_cert", None)
    if decode is None:
        raise ValueError("разбор сертификата недоступен в этой сборке Python")
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "cert.pem")
        with open(path, "w", encoding="utf-8", errors="ignore") as handle:
            handle.write(pem)
        return decode(path)


def _ssl_local(domain: str, timeout: int) -> list[tuple[str, str]]:
    """Локальный TLS-осмотр: сертификат прямо с сервера, без SSL Labs."""
    pem = ssl.get_server_certificate((domain, 443), timeout=max(2, timeout))
    info = _parse_pem_cert(pem)
    rows: list[tuple[str, str | None]] = [
        ("владелец", _cert_name(info.get("subject"))),
        ("эмитент", _cert_name(info.get("issuer"))),
    ]
    for key, title in (("notBefore", "выдан"), ("notAfter", "истекает")):
        value = str(info.get(key) or "")
        if not value:
            continue
        shown = value
        stamp = _parse_cert_date(value.replace(" GMT", ""))
        if stamp:
            shown = stamp.strftime("%Y-%m-%d %H:%M")
            if key == "notAfter":
                days = (stamp - datetime.now()).days
                shown += f" (осталось {days} дн.)" if days >= 0 else " (истёк)"
        rows.append((title, shown))
    san = info.get("subjectAltName") or []
    dns_names = [str(value) for kind, value in san if kind == "DNS"][:8]
    if dns_names:
        rows.append(("SAN (первые 8)", ", ".join(dns_names)))
    pairs = [(key, str(value)) for key, value in rows if value not in (None, "", "None")]
    if not pairs:
        raise ValueError("пустой сертификат")
    return pairs

def cmd_ssl(args: argparse.Namespace, cfg: Config, console: Console, show_banner: bool = True) -> int:
    """SSL-сертификат домена: SSL Labs + локальный TLS-осмотр."""
    if show_banner and not getattr(args, "no_banner", False):
        print_banner(console)
    timeout = _norm_timeout(args.timeout, cfg.timeout)
    reports: list[dict] = []
    for raw in args.query:
        domain = raw.strip().lower()
        if not DOMAIN_RE.match(domain):
            sections = [("Внимание", [("аргумент", f"'{raw}' не похож на домен")])]
        else:
            sections = _run_sections(
                {"SSL Labs": lambda session: _ssl_ssllabs(session, domain, timeout)},
                cfg.proxy,
            )
            try:
                sections.insert(0, ("Локальный TLS", _ssl_local(domain, timeout)))
            except Exception as exc:
                sections.append(
                    ("Локальный TLS · недоступно", [("причина", short(f"{exc.__class__.__name__}: {exc}", 140))])
                )
        print_source_sections(console, sections, kind="SSL", target=raw)
        reports.append({"target": raw, "sections": [{"source": name, "data": dict(pairs)} for name, pairs in sections]})
    if args.json_path:
        _write_json_file(
            args,
            {"tool": "zolotaya-orda", "version": __version__, "generated_at": _now(), "ssl_checks": reports},
        )
    return 0



TIKTOK_URL = "https://www.tiktok.com/@{u}"
VK_PROFILE_URL = "https://vk.com/{u}"
OK_PROFILE_URL = "https://ok.ru/{u}"
WAYBACK_CDX_URL = "https://web.archive.org/cdx/search/cdx"
WAYBACK_AVAIL_URL = "https://archive.org/wayback/available"
ARCHIVE_TODAY_URL = "https://archive.ph/newest/{url}"

ARCHIVE_PHOTO_RE = re.compile(
    r"https?://[^\s\"'<>]{0,300}?(?:userapi\.com|vk\.com|mycdn\.me|ok\.ru)[^\s\"'<>]{0,300}?\.(?:jpg|jpeg|png|webp)",
    re.IGNORECASE,
)

EMAIL_DOMAINS_HINT = (
    "gmail.com", "yandex.ru", "mail.ru", "inbox.ru", "bk.ru", "list.ru",
    "internet.ru", "outlook.com", "icloud.com", "proton.me",
)


def _og_content(html: str, prop: str) -> str | None:
    """Значение og/meta-тега; учитывает оба порядка атрибутов."""
    for pattern in (
        r'<meta[^>]+(?:property|name)="' + re.escape(prop) + r'"[^>]*content="([^"]*)"',
        r'<meta[^>]+content="([^"]*)"[^>]*(?:property|name)="' + re.escape(prop) + r'"',
    ):
        m = re.search(pattern, html, re.IGNORECASE)
        if m:
            return _html_unescape(m.group(1)).strip() or None
    return None


def _clean_tag_text(raw: str) -> str:
    """Текст из HTML-фрагмента: без тегов, сущностей и лишних пробелов."""
    value = re.sub(r"<[^>]+>", " ", raw)
    value = re.sub(r"\s+", " ", _html_unescape(value)).strip()
    return value


def _extract_tiktok_user(blob: dict) -> tuple[dict, dict]:
    """Достаёт user/stats из rehydration-блока или SIGI_STATE."""
    scope = blob.get("__DEFAULT_SCOPE__") or {}
    info = (scope.get("webapp.user-detail") or {}).get("userInfo") or {}
    if isinstance(info, dict) and info.get("user"):
        return info.get("user") or {}, info.get("stats") or {}
    module = blob.get("UserModule") or {}
    users = module.get("users") or {}
    if users:
        user = next(iter(users.values()))
        stats = (module.get("stats") or {}).get(str(user.get("uniqueId")), {})
        return user or {}, stats or {}
    return {}, {}


def parse_tiktok_html(html: str, url: str, status_code: int = 200) -> list[tuple[str, str]]:
    """Разбирает страницу TikTok из rehydration-JSON; заглушка/отсутствие → ValueError."""
    if status_code == 404:
        raise ValueError("профиль не найден")
    blob = None
    m = re.search(r'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>([\s\S]+?)</script>', html)
    if m:
        try:
            blob = json.loads(m.group(1))
        except ValueError:
            blob = None
    if not isinstance(blob, dict):
        m = re.search(r'<script id="SIGI_STATE"[^>]*>([\s\S]+?)</script>', html)
        if m:
            try:
                blob = json.loads(m.group(1))
            except ValueError:
                blob = None
    if not isinstance(blob, dict):
        raise ValueError("страница-заглушка (бот-защита TikTok)")
    user, stats = _extract_tiktok_user(blob)
    if not user:
        if "Couldn't find this account" in html:
            raise ValueError("профиль не найден")
        raise ValueError("профиль не найден или страница-заглушка")
    rows: list[tuple[str, str | None]] = [
        ("имя", user.get("nickname")),
        ("@ник", user.get("uniqueId")),
        ("био", user.get("signature")),
        ("верифицирован", _ru_flag(user.get("verified"))),
        ("закрытый аккаунт", _ru_flag(user.get("privateAccount"))),
        ("регион", user.get("region")),
        ("подписчики", _fmt_num(stats.get("followerCount"))),
        ("подписки", _fmt_num(stats.get("followingCount"))),
        ("лайки", _fmt_num(stats.get("heartCount"))),
        ("видео", _fmt_num(stats.get("videoCount"))),
        ("аватар", user.get("avatarLarger") or user.get("avatarMedium")),
        ("ссылка", url),
    ]
    biolink = user.get("bioLink") or {}
    if isinstance(biolink, dict) and biolink.get("url"):
        rows.append(("ссылка из био", str(biolink["url"])))
    pairs = [(key, str(value)) for key, value in rows if value not in (None, "", "None")]
    if not pairs:
        raise ValueError("пустой профиль")
    return pairs


def _soc_tiktok(session: requests.Session, username: str, timeout: int) -> list[tuple[str, str]]:
    """Живая карточка TikTok по логину."""
    url = TIKTOK_URL.format(u=quote(username, safe=""))
    resp = session.get(url, timeout=timeout)
    return parse_tiktok_html(resp.text, url, resp.status_code)


def _vk_counts(html: str) -> list[tuple[str, str]]:
    """Счётчики табов VK: подписчики, друзья, фото, видео, записи."""
    counts: list[tuple[str, str]] = []
    for label, title in (
        ("Подписчики", "подписчики"),
        ("Друзья", "друзья"),
        ("Фотографии", "фото"),
        ("Видеозаписи", "видео"),
        ("Записи", "записи"),
    ):
        m = re.search(re.escape(label) + r"[\s\S]{0,240}?<span[^>]*>([\d\s\u00a0]{1,12})</span>", html)
        if m:
            value = m.group(1).replace("\u00a0", " ").strip()
            if value:
                counts.append((title, value))
    m = re.search(r'id="fans_fan_count_block"[^>]*data-count="(\d+)"', html)
    if m and all(title != "подписчики" for title, _ in counts):
        counts.append(("подписчики", _fmt_num(m.group(1)) or m.group(1)))
    return counts


def _vk_info_rows(html: str) -> list[tuple[str, str]]:
    """Открытый блок 'Информация' VK: город, работа, образование и прочее."""
    rows: list[tuple[str, str]] = []
    for m in re.finditer(
        r'class="label[^"]*">([^<]{1,80})</div>\s*<div class="(?:labeled|info_cont)[^"]*"[^>]*>([\s\S]{0,200}?)</div>',
        html,
    ):
        label = _html_unescape(m.group(1)).strip().rstrip(":").lower()
        value = _clean_tag_text(m.group(2))
        if label and value and len(value) <= 200:
            rows.append((label, value))
    return rows


def parse_vk_html(html: str, url: str, status_code: int = 200) -> list[tuple[str, str]]:
    """Разбирает открытую страницу VK: имя, статус, ID, онлайн, счётчики, информация."""
    if status_code == 404 or "Такой страницы нет" in html or "Sorry, this page is unavailable" in html:
        raise ValueError("профиль не найден")
    og_url = _og_content(html, "og:url") or url
    pid = None
    m = re.search(r'"profile_id"\s*:\s*(\d+)', html) or re.search(r"/id(\d{4,})", og_url)
    if m:
        pid = "id" + m.group(1)
    online = None
    m = re.search(r'pp_last_activity_text[^>]*>([^<]{1,80})<', html)
    if m:
        online = _html_unescape(m.group(1)).strip()
    elif ">online<" in html or '"online":1' in html:
        online = "сейчас онлайн"
    closed = (
        "да"
        if ("profile_closed" in html or "Закрытый профиль" in html or "Это закрытый профиль" in html)
        else None
    )
    rows: list[tuple[str, str | None]] = [
        ("имя", _og_content(html, "og:title")),
        ("статус", _og_content(html, "og:description")),
        ("id профиля", pid),
        ("аватар", _og_content(html, "og:image")),
        ("онлайн", online),
        ("закрытый профиль", closed),
        ("ссылка", url),
    ]
    rows.extend(_vk_counts(html))
    info_rows = _vk_info_rows(html)
    rows.extend(info_rows[:10])
    pairs = [(key, str(value)) for key, value in rows if value not in (None, "", "None")]
    if len(pairs) < 2:
        if not _og_content(html, "og:title"):
            raise ValueError("VK вернул страницу-заглушку (бот-защита) — открытые данные недоступны")
        raise ValueError("не удалось разобрать страницу профиля")
    return pairs


def _soc_vk(session: requests.Session, username: str, timeout: int) -> list[tuple[str, str]]:
    """Живая карточка VK по логину."""
    url = VK_PROFILE_URL.format(u=quote(username, safe=""))
    resp = session.get(url, timeout=timeout)
    return parse_vk_html(resp.text, url, resp.status_code)


def parse_ok_html(html: str, url: str, status_code: int = 200) -> list[tuple[str, str]]:
    """Разбирает открытую страницу OK: имя, статус, возраст/город, друзья."""
    if status_code == 404 or "Страница не найдена" in html or "Page not found" in html:
        raise ValueError("профиль не найден")
    rows: list[tuple[str, str | None]] = [
        ("имя", _og_content(html, "og:title")),
        ("статус", _og_content(html, "og:description")),
        ("аватар", _og_content(html, "og:image")),
        ("ссылка", url),
    ]
    m = re.search(r'"userId":"(\d{4,})"', html) or re.search(r"/profile/(\d{4,})", html)
    if m:
        rows.append(("id профиля", m.group(1)))
    m = re.search(
        r"(\d{1,3})\s+(год(?:а|ов)?|лет)[\s,<>/][^0-9]{0,60}?([\u0400-\u04FF][\u0400-\u04FF\w\s-]{1,50})",
        html,
    )
    if m:
        rows.append(("возраст и город", f"{m.group(1)} {m.group(2)}, {_clean_tag_text(m.group(3))[:40]}"))
    for label, title in (("Друзья", "друзья"), ("Подписчики", "подписчики")):
        m = re.search(re.escape(label) + r"[\s\S]{0,200}?nav-side_i-count[^>]*>([\d\s\u00a0]{1,12})<", html)
        if m:
            value = m.group(1).replace("\u00a0", " ").strip()
            if value:
                rows.append((title, value))
    rows.append(("онлайн", "сейчас онлайн" if ("Сейчас онлайн" in html or "online_now" in html) else None))
    pairs = [(key, str(value)) for key, value in rows if value not in (None, "", "None")]
    if len(pairs) < 2:
        raise ValueError("не удалось разобрать страницу профиля")
    return pairs


def _soc_ok(session: requests.Session, username: str, timeout: int) -> list[tuple[str, str]]:
    """Живая карточка OK по логину."""
    url = OK_PROFILE_URL.format(u=quote(username, safe=""))
    resp = session.get(url, timeout=timeout)
    return parse_ok_html(resp.text, url, resp.status_code)


def _ts_to_date(ts: str) -> str:
    """Wayback-штамп '20230101120000' → '2023-01-01'."""
    digits = re.sub(r"\D", "", str(ts))
    if len(digits) >= 8:
        return f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
    return str(ts)


def _wayback_cdx_snapshots(
    session: requests.Session,
    target_url: str,
    timeout: int,
    limit: int = 8,
) -> list[dict]:
    """Снапшоты страницы в Wayback (timestamp/original); пусто — если архива нет."""
    resp = session.get(
        WAYBACK_CDX_URL,
        params={
            "url": target_url,
            "output": "json",
            "fl": "timestamp,original",
            "collapse": "timestamp:4",
            "limit": str(limit),
        },
        timeout=max(timeout, 25),
    )
    if resp.status_code in (404, 403):
        return []
    if resp.status_code >= 400:
        raise ValueError(f"HTTP {resp.status_code}")
    try:
        rows = resp.json()
    except ValueError as exc:
        raise ValueError("некорректный JSON CDX") from exc
    if not isinstance(rows, list) or len(rows) < 2:
        return []
    header = [str(item) for item in rows[0]]
    return [dict(zip(header, row)) for row in rows[1:] if isinstance(row, list)]


def _wayback_first_snapshot(session: requests.Session, target_url: str, timeout: int) -> str | None:
    """Самый первый снапшот URL в Wayback или None."""
    try:
        resp = session.get(
            WAYBACK_CDX_URL,
            params={"url": target_url, "output": "json", "fl": "timestamp", "limit": "1"},
            timeout=max(timeout, 25),
        )
    except requests.RequestException:
        return None
    if resp.status_code >= 400:
        return None
    try:
        rows = resp.json()
    except ValueError:
        return None
    if isinstance(rows, list) and len(rows) > 1 and rows[1]:
        return _ts_to_date(str(rows[1][0]))
    return None


def _archive_photos_from_page(html: str) -> list[str]:
    """Фото-URL CDN VK/OK из HTML (в том числе из архивных копий страниц)."""
    seen: set[str] = set()
    out: list[str] = []
    for url in ARCHIVE_PHOTO_RE.findall(html):
        clean = _html_unescape(url).replace("&amp;", "&")
        if clean not in seen:
            seen.add(clean)
            out.append(clean)
    return out


def _probe_photos(session: requests.Session, urls: Sequence[str], timeout: int, max_alive: int = 12) -> list[str]:
    """HEAD/GET-проверка фото-URL: какие ещё живы на CDN; порядок сохраняется."""

    def probe(url: str) -> str | None:
        try:
            resp = session.head(url, timeout=min(timeout, 10), allow_redirects=True)
            if resp.status_code < 400:
                return url
            resp = session.get(url, timeout=min(timeout, 10), stream=True)
            resp.close()
            return url if resp.status_code < 400 else None
        except requests.RequestException:
            return None

    alive: list[str] = []
    with ThreadPoolExecutor(max_workers=min(6, max(1, len(urls))), thread_name_prefix="photo") as pool:
        for result in pool.map(probe, urls):
            if result:
                alive.append(result)
                if len(alive) >= max_alive:
                    break
    return alive


def _soc_archive_photos(
    session: requests.Session,
    username: str,
    target_url: str,
    photo_note: str,
    timeout: int,
) -> list[tuple[str, str]]:
    """Удалённые фото профиля: снапшоты Wayback → URL фото → живые ссылки на CDN."""
    pairs: list[tuple[str, str]] = []
    try:
        snaps = _wayback_cdx_snapshots(session, target_url, timeout)
        pairs.append(("снапшотов в архиве", str(len(snaps))))
    except ValueError as exc:
        snaps = []
        pairs.append(("снапшотов в архиве", f"архив недоступен ({exc})"))
    urls: list[str] = []
    oldest_html = ""
    for snap in snaps[:6]:
        ts = str(snap.get("timestamp") or "")
        original = str(snap.get("original") or target_url)
        link = f"https://web.archive.org/web/{ts}id_/{original}"
        try:
            resp = session.get(link, timeout=max(timeout, 25))
        except requests.RequestException:
            continue
        if resp.status_code >= 400:
            continue
        urls.extend(_archive_photos_from_page(resp.text))
        if not oldest_html:
            oldest_html = resp.text
    if not urls:
        try:
            resp = session.get(ARCHIVE_TODAY_URL.format(url=target_url), timeout=max(timeout, 25))
            if resp.status_code < 400:
                urls = _archive_photos_from_page(resp.text)
                oldest_html = resp.text
        except requests.RequestException:
            pass
    alive = _probe_photos(session, list(dict.fromkeys(urls)), timeout)
    if alive:
        pairs.append((photo_note, f"найдено {len(alive)}"))
        for index, url in enumerate(alive[:8], 1):
            pairs.append((f"фото {index}", url))
        if len(alive) > 8:
            pairs.append(("примечание", f"показаны первые 8 из {len(alive)}"))
    else:
        pairs.append((photo_note, "живых ссылок не нашлось (архив пуст или CDN уже стёр фото)"))
    title = _og_content(oldest_html, "og:title")
    desc = _og_content(oldest_html, "og:description")
    if title:
        pairs.append(("имя в старом снапшоте", title))
    if desc:
        pairs.append(("старый статус", desc[:160]))
    return pairs


def _vk_archive_photos(session: requests.Session, username: str, timeout: int) -> list[tuple[str, str]]:
    """Удалённые фото VK: снимки профиля из архива → живые ссылки на CDN."""
    return _soc_archive_photos(
        session,
        username,
        f"https://vk.com/{quote(username, safe='')}",
        "фото на CDN VK",
        timeout,
    )


def _ok_archive_photos(session: requests.Session, username: str, timeout: int) -> list[tuple[str, str]]:
    """Удалённые фото OK: снимки профиля из архива → живые ссылки на CDN."""
    return _soc_archive_photos(
        session,
        username,
        f"https://ok.ru/{quote(username, safe='')}",
        "фото на CDN OK",
        timeout,
    )


def email_candidates(username: str) -> list[tuple[str, str]]:
    """Вероятные email на популярных доменах (локальная эвристика, без сети)."""
    clean = re.sub(r"[^0-9A-Za-z._-]", "", username.strip().lower())
    if not clean:
        return [("подсказка", "в логине нет символов для email")]
    return [
        (f"вариант {index}", f"{clean}@{domain}")
        for index, domain in enumerate(EMAIL_DOMAINS_HINT, 1)
    ]


def dig_links(username: str) -> list[tuple[str, str]]:
    """Ссылки для ручного копания по логину."""
    q = quote(username, safe="")
    return [
        ("TikTok", f"https://www.tiktok.com/@{q}"),
        ("VK", f"https://vk.com/{q}"),
        ("OK", f"https://ok.ru/{q}"),
        ("Google", f"https://www.google.com/search?q=%22{q}%22"),
        ("Яндекс", f"https://yandex.ru/search/?text=%22{q}%22"),
        ("DuckDuckGo", f"https://duckduckgo.com/?q=%22{q}%22"),
    ]


def cmd_soc(args: argparse.Namespace, cfg: Config, console: Console, show_banner: bool = True) -> int:
    """ОСИНТ по соцсетям: TikTok/VK/OK — карточки и удалённые фото из веб-архива."""
    if show_banner and not getattr(args, "no_banner", False):
        print_banner(console)
    timeout = _norm_timeout(args.timeout, cfg.timeout)
    reports: list[dict] = []
    for raw in args.query:
        username = raw.strip().lstrip("@")
        sections = _run_sections(
            {
                "TikTok": lambda session: _soc_tiktok(session, username, timeout),
                "VK": lambda session: _soc_vk(session, username, timeout),
                "OK": lambda session: _soc_ok(session, username, timeout),
                "VK · удалённые фото (архив)": lambda session: _vk_archive_photos(session, username, timeout),
                "OK · удалённые фото (архив)": lambda session: _ok_archive_photos(session, username, timeout),
            },
            cfg.proxy,
        )
        sections.append(("Email-кандидаты", email_candidates(username)))
        sections.append(("Ссылки для копания", dig_links(username)))
        print_source_sections(console, sections, kind="Соцсети", target=raw)
        reports.append(
            {"target": raw, "sections": [{"source": name, "data": dict(pairs)} for name, pairs in sections]}
        )
    if args.json_path:
        _write_json_file(
            args,
            {"tool": "zolotaya-orda", "version": __version__, "generated_at": _now(), "socs": reports},
        )
    return 0

EGRUL_URL = "https://egrul.nalog.ru"


def _egrul_search(session: requests.Session, query: str, timeout: int) -> list[dict]:
    """Двухшаговый поиск по ЕГРЮЛ/ЕГРИП: токен → выдача."""
    resp = session.post(f"{EGRUL_URL}/", data={"query": query}, timeout=timeout)
    if resp.status_code >= 400:
        raise ValueError(f"HTTP {resp.status_code}")
    try:
        token = resp.json().get("t")
    except ValueError as exc:
        raise ValueError("шаг 1: некорректный JSON") from exc
    if not token:
        raise ValueError("не получен токен поиска")
    resp2 = session.get(f"{EGRUL_URL}/search-result/{token}", timeout=timeout)
    if resp2.status_code >= 400:
        raise ValueError(f"HTTP {resp2.status_code} на выдаче")
    try:
        data = resp2.json()
    except ValueError as exc:
        raise ValueError("шаг 2: некорректный JSON") from exc
    rows = [row for row in (data.get("rows") or []) if isinstance(row, dict)]
    if not rows:
        raise ValueError("по запросу ничего не найдено")
    return rows


def _org_pairs(row: dict) -> list[tuple[str, str]]:
    kind = "юрлицо" if row.get("k") == "ul" else ("ИП" if row.get("k") == "ip" else "неизвестно")
    short_name = row.get("c")
    rows: list[tuple[str, str | None]] = [
        ("тип", kind),
        ("название", row.get("n") or short_name),
        ("сокращённое", short_name if row.get("n") and short_name and row.get("n") != short_name else None),
        ("ИНН", row.get("i")),
        ("ОГРН", row.get("o")),
        ("КПП", row.get("p") if row.get("k") == "ul" else None),
        ("дата регистрации", row.get("r")),
        ("руководитель", row.get("g")),
        ("адрес", row.get("a")),
    ]
    return [(key, str(value)) for key, value in rows if value not in (None, "")]


RANSOMWARE_LIVE_URL = "https://api.ransomware.live/v2/searchvictims/{kw}"


def _org_ransomware(session: requests.Session, keyword: str, timeout: int) -> list[tuple[str, str]]:
    """Проверка названия компании в списках жертв шифровальщиков ransomware.live."""
    resp = session.get(
        RANSOMWARE_LIVE_URL.format(kw=quote(keyword, safe="")),
        timeout=max(timeout, 20),
    )
    if resp.status_code == 404:
        raise ValueError("в списках жертв не числится")
    if resp.status_code >= 400:
        raise ValueError(f"HTTP {resp.status_code}")
    data = resp.json()
    rows = data if isinstance(data, list) else (data.get("victims") or data.get("data") or [])
    rows = [row for row in rows if isinstance(row, dict)]
    if not rows:
        raise ValueError("в списках жертв не числится")
    pairs: list[tuple[str, str]] = [("совпадений", str(len(rows)))]
    for index, row in enumerate(rows[:5], 1):
        name = str(row.get("post_title") or row.get("victim") or row.get("name") or "?")[:80]
        group = str(row.get("group_name") or row.get("group") or "?")
        discovered = str(row.get("discovered") or row.get("published") or "")[:10]
        pairs.append((f"запись {index}", f"{name} · группировка {group} · {discovered}"))
    return pairs

def cmd_org(args: argparse.Namespace, cfg: Config, console: Console, show_banner: bool = True) -> int:
    """Организации и ИП по ИНН/ОГРН/названию: ЕГРЮЛ/ЕГРИП ФНС + ransomware.live."""
    if show_banner and not getattr(args, "no_banner", False):
        print_banner(console)
    timeout = _norm_timeout(args.timeout, cfg.timeout)
    reports: list[dict] = []
    for raw in args.query:
        try:
            session = make_session(cfg.proxy)
            rows = _egrul_search(session, raw.strip(), timeout)
        except requests.RequestException as exc:
            rows = []
            sections = [("Ошибка", [("ЕГРЮЛ", f"недоступен ({exc.__class__.__name__})")])]
        except Exception as exc:
            rows = []
            sections = [("Ошибка", [("ЕГРЮЛ", short(str(exc), 160))])]
        if rows:
            sections = []
            for index, row in enumerate(rows[:5], 1):
                pairs = _org_pairs(row)
                name = next((value for key, value in pairs if key == "название"), raw)
                sections.append((f"ЕГРЮЛ · результат {index} · {name}", pairs))
            if len(rows) > 5:
                sections.append(("Внимание", [("найдено", f"{len(rows)} записей — показаны первые 5")]))
        ransom_kw = raw.strip()
        if rows:
            ransom_kw = next((value for key, value in _org_pairs(rows[0]) if key == "название"), ransom_kw)
        try:
            session = make_session(cfg.proxy)
            sections.append(("Ransomware.live · жертвы", _org_ransomware(session, ransom_kw, timeout)))
        except requests.RequestException as exc:
            sections.append(("Ransomware.live · недоступно", [("жертвы", exc.__class__.__name__)]))
        except Exception as exc:
            sections.append(("Ransomware.live · недоступно", [("жертвы", short(str(exc), 120))]))
        if re.fullmatch(r"\d{10}", raw.strip()):
            session = make_session(cfg.proxy)
            ktimeout = max(timeout, 45)
            try:
                sections.append(("KontragentPro · карточка", _kpro_card_pairs(_kpro_get(session, f"/companies/{raw.strip()}", None, ktimeout))))
            except requests.RequestException as exc:
                sections.append(("KontragentPro · недоступно", [("карточка", exc.__class__.__name__)]))
            except Exception as exc:
                sections.append(("KontragentPro · недоступно", [("карточка", short(str(exc), 120))]))
            try:
                sections.append(("KontragentPro · финансы (ГИР БО)", _kpro_financials_pairs(_kpro_get(session, f"/companies/{raw.strip()}/financials", None, ktimeout), 5)))
            except requests.RequestException as exc:
                sections.append(("KontragentPro · недоступно", [("финансы", exc.__class__.__name__)]))
            except Exception as exc:
                sections.append(("KontragentPro · недоступно", [("финансы", short(str(exc), 120))]))
            try:
                sections.append(("KontragentPro · события", _kpro_timeline_pairs(_kpro_get(session, f"/companies/{raw.strip()}/timeline", None, timeout), 5)))
            except requests.RequestException as exc:
                sections.append(("KontragentPro · недоступно", [("события", exc.__class__.__name__)]))
            except Exception as exc:
                sections.append(("KontragentPro · недоступно", [("события", short(str(exc), 120))]))
        print_source_sections(console, sections, kind="организация", target=raw)
        reports.append({"target": raw, "sections": [{"source": name, "data": dict(pairs)} for name, pairs in sections]})
    if args.json_path:
        _write_json_file(
            args,
            {"tool": "zolotaya-orda", "version": __version__, "generated_at": _now(), "orgs": reports},
        )
    return 0


BINLIST_URL = "https://lookup.binlist.net"
HANDYAPI_URL = "https://data.handyapi.com/bin"


_BRAND_LENGTHS: dict[str, tuple[int, ...]] = {
    "Visa": (13, 16, 19),
    "Mastercard": (16,),
    "American Express": (15,),
    "МИР": (16, 18, 19),
    "UnionPay": (16, 17, 18, 19),
    "JCB": (16, 17, 18, 19),
    "Discover": (16, 17, 18, 19),
    "Diners Club": (14, 15, 16, 19),
}


def _luhn_ok(number: str) -> bool:
    """Проверка номера карты алгоритмом Луна."""
    digits = [int(char) for char in number if char.isdigit()]
    if len(digits) < 2:
        return False
    total = 0
    for index, digit in enumerate(reversed(digits)):
        if index % 2 == 1:
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
    return total % 10 == 0


def _card_brand(bin6: str) -> str | None:
    """Платёжная система по диапазону BIN."""
    if bin6.startswith("4"):
        return "Visa"
    if bin6[:2] in ("34", "37"):
        return "American Express"
    if len(bin6) >= 4 and 2221 <= int(bin6[:4]) <= 2720:
        return "Mastercard"
    if len(bin6) >= 2 and 51 <= int(bin6[:2]) <= 55:
        return "Mastercard"
    if len(bin6) >= 4 and 2200 <= int(bin6[:4]) <= 2204:
        return "МИР"
    if bin6.startswith("62"):
        return "UnionPay"
    if len(bin6) >= 4 and 3528 <= int(bin6[:4]) <= 3589:
        return "JCB"
    if bin6.startswith("6011") or bin6.startswith("65") or (len(bin6) >= 3 and 644 <= int(bin6[:3]) <= 649):
        return "Discover"
    if bin6[:2] in ("36", "38") or (len(bin6) >= 3 and 300 <= int(bin6[:3]) <= 305):
        return "Diners Club"
    return None


def _bin_local_pairs(digits: str) -> list[tuple[str, str]]:
    """Локальный разбор карты: платёжная система, длина, Luhn, CVC."""
    bin6 = digits[:6]
    brand = _card_brand(bin6)
    pairs: list[tuple[str, str]] = []
    if brand:
        pairs.append(("платёжная система", brand))
        lengths = _BRAND_LENGTHS.get(brand, ())
        pairs.append(("длина CVC", "4 цифры (Amex)" if brand == "American Express" else "3 цифры"))
        if len(digits) in lengths:
            pairs.append(("длина номера", "корректна для системы"))
        elif len(digits) >= 12:
            pairs.append(("длина номера", f"нестандартная для {brand} ({', '.join(map(str, lengths))})"))
        else:
            pairs.append(("длина номера", f"для {brand} обычно {', '.join(map(str, lengths))} цифр"))
    if len(digits) >= 12:
        pairs.append(("проверка Luhn", "пройдена" if _luhn_ok(digits) else "не пройдена — номер недействителен"))
    else:
        pairs.append(("проверка Luhn", "нужен полный номер карты"))
    if not pairs:
        pairs.append(("примечание", "система по диапазону не определена"))
    return pairs

def _clean_bin(raw: str) -> str:
    """Первые 6 цифр номера карты (BIN)."""
    digits = re.sub(r"\D", "", raw)
    return digits[:6] if len(digits) >= 6 else ""


def _bin_binlist(session: requests.Session, bin6: str, timeout: int) -> list[tuple[str, str]]:
    resp = session.get(f"{BINLIST_URL}/{bin6}", timeout=timeout)
    if resp.status_code == 429:
        raise ValueError("лимит BinList: 5 запросов в час")
    if resp.status_code == 404:
        raise ValueError("BIN не найден")
    if resp.status_code >= 400:
        raise ValueError(f"HTTP {resp.status_code}")
    data = resp.json()
    bank = data.get("bank") or {}
    country = data.get("country") or {}
    rows: list[tuple[str, str | None]] = [
        ("платёжная система", data.get("scheme")),
        ("тип карты", data.get("type")),
        ("бренд", data.get("brand")),
        ("банк", bank.get("name")),
        ("банк · город", bank.get("city")),
        ("банк · телефон", bank.get("phone")),
        ("страна", country.get("name")),
        ("код страны", country.get("alpha2")),
        ("валюта", country.get("currency")),
    ]
    pairs = [(key, str(value)) for key, value in rows if value not in (None, "")]
    if not pairs:
        raise ValueError("пустой ответ")
    return pairs


def _bin_handyapi(session: requests.Session, bin6: str, timeout: int) -> list[tuple[str, str]]:
    resp = session.get(f"{HANDYAPI_URL}/{bin6}", timeout=timeout)
    if resp.status_code >= 400:
        raise ValueError(f"HTTP {resp.status_code}")
    data = resp.json()
    if str(data.get("Status") or "").upper() not in ("SUCCESS", "OK"):
        raise ValueError("BIN не найден")
    country = data.get("Country") or {}
    rows: list[tuple[str, str | None]] = [
        ("платёжная система", data.get("Scheme")),
        ("тип карты", data.get("Type")),
        ("уровень карты", data.get("CardTier") or data.get("Level")),
        ("банк-эмитент", data.get("Issuer")),
        ("страна", country.get("Name")),
        ("код страны", country.get("A2")),
        ("континент", country.get("Cont")),
        ("проверка Luhn", "пройдена" if data.get("Luhn") else "не пройдена"),
    ]
    pairs = [(key, str(value)) for key, value in rows if value not in (None, "")]
    if not pairs:
        raise ValueError("пустой ответ")
    return pairs


def cmd_bin(args: argparse.Namespace, cfg: Config, console: Console, show_banner: bool = True) -> int:
    """Банк-эмитент по BIN карты: BinList + HandyAPI + локальный анализ (Luhn, система)."""
    if show_banner and not getattr(args, "no_banner", False):
        print_banner(console)
    timeout = _norm_timeout(args.timeout, cfg.timeout)
    reports: list[dict] = []
    for raw in args.query:
        bin6 = _clean_bin(raw)
        if not bin6:
            sections = [("Внимание", [("аргумент", f"'{raw}' не похож на BIN — нужно минимум 6 цифр")])]
        else:
            sections = _run_sections(
                {
                    "BinList": lambda session: _bin_binlist(session, bin6, timeout),
                    "HandyAPI": lambda session: _bin_handyapi(session, bin6, timeout),
                },
                cfg.proxy,
            )
            sections.insert(0, ("Локальный анализ", _bin_local_pairs(re.sub(r"\D", "", raw))))
        print_source_sections(console, sections, kind="BIN", target=raw)
        reports.append({"target": raw, "sections": [{"source": name, "data": dict(pairs)} for name, pairs in sections]})
    if args.json_path:
        _write_json_file(
            args,
            {"tool": "zolotaya-orda", "version": __version__, "generated_at": _now(), "bins": reports},
        )
    return 0


DADATA_URL = "https://dadata.ru/api/v2"
DADATA_CLEAN_URL = "https://cleaner.dadata.ru/api/v1"

DADATA_TYPES = {
    "party": "компания по ИНН/ОГРН/названию",
    "address": "нормализация адреса",
    "phone": "оператор и регион по телефону",
    "passport": "валидность паспорта РФ",
    "vehicle": "автомобиль по VIN или ГРЗ",
    "email": "валидация email",
    "bank": "банк по БИК",
}

_DADATA_STATUS = {
    "ACTIVE": "действующая",
    "LIQUIDATING": "ликвидируется",
    "LIQUIDATED": "ликвидирована",
    "REORGANIZING": "реорганизуется",
    "BANKRUPT": "банкрот",
}

_DADATA_EMAIL_QC = {0: "корректен", 1: "неполный", 2: "опечатка в домене", 3: "неверный"}


def _dadata_headers() -> dict[str, str]:
    return {"Authorization": f"Token {DADATA_API_KEY}", "X-Secret": DADATA_SECRET}


def _dadata_clean(session: requests.Session, clean_type: str, payload: str | list[str], timeout: int) -> dict:
    """Стандартизация DaData (cleaner.dadata.ru): тело — массив строк, ответ — массив записей."""
    if isinstance(payload, str):
        payload = [payload]
    resp = session.post(
        f"{DADATA_CLEAN_URL}/clean/{clean_type}",
        json=[str(item) for item in payload],
        headers=_dadata_headers(),
        timeout=timeout,
    )
    if resp.status_code >= 400:
        raise ValueError(f"HTTP {resp.status_code}: {short(resp.text, 120)}")
    data = resp.json()
    if not isinstance(data, list) or not data:
        raise ValueError("пустой ответ")
    return data[0]


def _dadata_suggestions(session: requests.Session, suggest_type: str, payload: dict, timeout: int) -> list[dict]:
    resp = session.post(
        f"{DADATA_URL}/{suggest_type}",
        json=payload,
        headers=_dadata_headers(),
        timeout=timeout,
    )
    if resp.status_code >= 400:
        raise ValueError(f"HTTP {resp.status_code}: {short(resp.text, 120)}")
    data = resp.json()
    suggestions = [item for item in (data.get("suggestions") or []) if isinstance(item, dict)]
    if not suggestions:
        raise ValueError("ничего не найдено")
    return suggestions


def _dadata_ms_date(value: Any) -> str | None:
    """Эпоха DaData в миллисекундах (МСК) → 'YYYY-MM-DD'."""
    if isinstance(value, (int, float)) and value > 0:
        moment = datetime.fromtimestamp(value / 1000, tz=timezone.utc)
        return moment.astimezone(timezone(timedelta(hours=3))).strftime("%Y-%m-%d")
    return str(value) if value not in (None, "") else None


def _dadata_flat(value: Any) -> str | None:
    if isinstance(value, dict):
        found = value.get("name") or value.get("value")
        return str(found) if found else None
    return str(value) if value not in (None, "") else None


def _dadata_party_pairs(suggestion: dict) -> list[tuple[str, str]]:
    data = suggestion.get("data") or suggestion
    name_block = data.get("name") or {}
    state = data.get("state") or {}
    management = data.get("management") or {}
    status = _DADATA_STATUS.get(str(state.get("status")), state.get("status"))
    rows: list[tuple[str, str | None]] = [
        ("название", _dadata_flat(name_block.get("full_with_opf")) or _dadata_flat(name_block.get("short_with_opf"))),
        ("ИНН", data.get("inn")),
        ("КПП", data.get("kpp")),
        ("ОГРН", data.get("ogrn")),
        ("статус", str(status) if status else None),
        ("дата регистрации", _dadata_ms_date(state.get("registration_date"))),
        ("руководитель", f"{management.get('post')}: {management.get('name')}" if management.get("name") else None),
        ("основной ОКВЭД", _dadata_flat(data.get("okved"))),
        ("адрес", _dadata_flat((data.get("address") or {}).get("value"))),
    ]
    pairs = [(key, str(value)) for key, value in rows if value not in (None, "")]
    if not pairs:
        raise ValueError("пустая запись")
    return pairs


def _dadata_address_pairs(data: dict) -> list[tuple[str, str]]:
    if not data or not (data.get("result") or data.get("value")):
        raise ValueError("адрес не распознан")
    coords = f"{data.get('geo_lat')}, {data.get('geo_lon')}" if data.get("geo_lat") else None
    rows: list[tuple[str, str | None]] = [
        ("адрес одной строкой", data.get("result") or data.get("value")),
        ("страна", data.get("country")),
        ("округ", data.get("federal_district")),
        ("регион", data.get("region_with_type") or data.get("region")),
        ("район", data.get("area_with_type") or data.get("area")),
        ("город", data.get("city_with_type") or data.get("city")),
        ("улица", data.get("street_with_type") or data.get("street")),
        ("дом", data.get("house")),
        ("квартира", data.get("flat")),
        ("индекс", data.get("postal_code")),
        ("координаты", coords),
        ("ФИАС", data.get("fias_id")),
    ]
    pairs = [(key, str(value)) for key, value in rows if value not in (None, "")]
    if not pairs:
        raise ValueError("пустая запись")
    return pairs


def _dadata_phone_pairs(data: dict) -> list[tuple[str, str]]:
    if not data or not data.get("phone"):
        raise ValueError("номер не распознан")
    rows: list[tuple[str, str | None]] = [
        ("номер", data.get("phone")),
        ("страна", data.get("country")),
        ("оператор", data.get("provider") or data.get("operator")),
        ("тип", data.get("type")),
        ("регион", data.get("region")),
        ("город", data.get("city")),
        ("часовой пояс", data.get("timezone")),
    ]
    pairs = [(key, str(value)) for key, value in rows if value not in (None, "")]
    if not pairs:
        raise ValueError("пустая запись")
    return pairs


_DADATA_PASSPORT_QC = {0: "действителен", 10: "НЕДЕЙСТВИТЕЛЕН (список ФМС)", 3: "статус неизвестен"}


def _dadata_passport_pairs(data: dict) -> list[tuple[str, str]]:
    if not data or (not data.get("series") and not data.get("number")):
        raise ValueError("паспорт не распознан")
    qc = data.get("qc")
    status = _DADATA_PASSPORT_QC.get(qc, f"код qc={qc}" if qc is not None else None)
    rows: list[tuple[str, str | None]] = [
        ("серия", data.get("series")),
        ("номер", data.get("number")),
        ("статус", status),
    ]
    pairs = [(key, str(value)) for key, value in rows if value not in (None, "")]
    if not pairs:
        raise ValueError("пустая запись")
    return pairs


def _dadata_vehicle_pairs(data: dict) -> list[tuple[str, str]]:
    if not data or not (data.get("result") or data.get("model") or data.get("vin") or data.get("grz")):
        raise ValueError("автомобиль не распознан")
    rows: list[tuple[str, str | None]] = [
        ("автомобиль", data.get("result")),
        ("марка", _dadata_flat(data.get("brand"))),
        ("модель", _dadata_flat(data.get("model"))),
        ("год", data.get("year")),
        ("тип", data.get("type")),
        ("топливо", _dadata_flat(data.get("fuel_type"))),
        ("объём двигателя", data.get("engine_volume")),
        ("VIN", data.get("vin")),
        ("ГРЗ", data.get("grz")),
        ("кузов", data.get("body_number")),
    ]
    pairs = [(key, str(value)) for key, value in rows if value not in (None, "")]
    if not pairs:
        raise ValueError("пустая запись")
    return pairs


def _dadata_email_pairs(data: dict) -> list[tuple[str, str]]:
    if not data or not data.get("email"):
        raise ValueError("email не распознан")
    rows: list[tuple[str, str | None]] = [
        ("email", data.get("email")),
        ("локальная часть", data.get("local")),
        ("домен", data.get("domain")),
        ("тип", data.get("type")),
        ("валидность", _DADATA_EMAIL_QC.get(data.get("qc"))),
    ]
    pairs = [(key, str(value)) for key, value in rows if value not in (None, "")]
    if not pairs:
        raise ValueError("пустая запись")
    return pairs


def _dadata_bank_pairs(suggestion: dict) -> list[tuple[str, str]]:
    data = suggestion.get("data") or suggestion
    name_block = data.get("name") or {}
    state = data.get("state") or {}
    status = _DADATA_STATUS.get(str(state.get("status")), state.get("status"))
    rows: list[tuple[str, str | None]] = [
        ("название", _dadata_flat(name_block.get("payment")) or _dadata_flat(name_block.get("short")) or _dadata_flat(name_block.get("full"))),
        ("БИК", data.get("bic")),
        ("корр. счёт", data.get("correspondent_account")),
        ("рег. номер", data.get("registration_number")),
        ("статус", str(status) if status else None),
        ("адрес", _dadata_flat((data.get("address") or {}).get("value"))),
    ]
    pairs = [(key, str(value)) for key, value in rows if value not in (None, "")]
    if not pairs:
        raise ValueError("пустая запись")
    return pairs


def _split_passport(raw: str) -> tuple[str, str]:
    """Серия и номер паспорта: '4509 123456' или '4509123456'."""
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 10:
        return digits[:4], digits[4:]
    parts = raw.strip().split()
    if len(parts) >= 2:
        return re.sub(r"\D", "", parts[0]), re.sub(r"\D", "", parts[1])
    raise ValueError("нужны серия и номер: '4509 123456' или '4509123456'")


def cmd_dadata(args: argparse.Namespace, cfg: Config, console: Console, show_banner: bool = True) -> int:
    """Пробив через DaData: компании, адреса, телефоны, паспорта, авто, email, банки."""
    if show_banner and not getattr(args, "no_banner", False):
        print_banner(console)
    timeout = _norm_timeout(args.timeout, cfg.timeout)
    dtype = args.dtype
    queries = list(args.query)
    if dtype == "passport" and len(queries) == 2:
        queries = [f"{queries[0]} {queries[1]}"]
    reports: list[dict] = []
    for raw in queries:
        try:
            session = make_session(cfg.proxy)
            if dtype == "party":
                endpoint = "findById/party" if re.fullmatch(r"[0-9]{10,15}", raw.strip()) else "suggest/party"
                payload = {"query": raw.strip(), "count": 5}
                suggestions = _dadata_suggestions(session, endpoint, payload, timeout)
                sections = []
                for index, suggestion in enumerate(suggestions[:5], 1):
                    pairs = _dadata_party_pairs(suggestion)
                    name = next((value for key, value in pairs if key == "название"), raw)
                    sections.append((f"DaData · результат {index} · {name}", pairs))
            elif dtype == "bank":
                pairs = _dadata_bank_pairs(_dadata_suggestions(session, "findById/bank", {"query": raw.strip()}, timeout)[0])
                sections = [("DaData · банк", pairs)]
            else:
                builders = {
                    "address": _dadata_address_pairs,
                    "phone": _dadata_phone_pairs,
                    "vehicle": _dadata_vehicle_pairs,
                    "email": _dadata_email_pairs,
                }
                if dtype == "passport":
                    series, number = _split_passport(raw)
                    pairs = _dadata_passport_pairs(_dadata_clean(session, "passport", f"{series} {number}", timeout))
                else:
                    pairs = builders[dtype](_dadata_clean(session, dtype, raw, timeout))
                sections = [(f"DaData · {DADATA_TYPES[dtype]}", pairs)]
        except requests.RequestException as exc:
            sections = [("Ошибка", [("DaData", f"недоступен ({exc.__class__.__name__})")])]
        except Exception as exc:
            sections = [("Ошибка", [("DaData", short(str(exc), 160))])]
        print_source_sections(console, sections, kind=f"DaData · {dtype}", target=raw)
        reports.append({"type": dtype, "target": raw, "sections": [{"source": name, "data": dict(pairs)} for name, pairs in sections]})
    if args.json_path:
        _write_json_file(
            args,
            {"tool": "zolotaya-orda", "version": __version__, "generated_at": _now(), "dadata": reports},
        )
    return 0


KPRO_URL = "https://kontragentpro.ru/api/v2"

KPRO_TYPES = {
    "card": "карточка компании",
    "financials": "финансы (ГИР БО)",
    "timeline": "события компании",
    "list": "листинг компаний",
    "account": "аккаунт и квота",
}

_KPRO_STATUS = {
    "active": "действующая",
    "liquidating": "ликвидируется",
    "liquidated": "ликвидирована",
    "reorganizing": "реорганизуется",
    "bankrupt": "банкрот",
}


def _kpro_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {KPRO_API_KEY}", "Accept": "application/json"}


def _kpro_get(session: requests.Session, path: str, params: dict | None, timeout: int) -> dict:
    """GET к KontragentPro с Bearer-ключом и понятными ошибками."""
    resp = session.get(f"{KPRO_URL}{path}", params=params or None, headers=_kpro_headers(), timeout=timeout)
    if resp.status_code == 401:
        raise ValueError("ключ KontragentPro не принят")
    if resp.status_code == 429:
        raise ValueError("лимит KontragentPro исчерпан (100 запросов в сутки)")
    if resp.status_code == 404:
        raise ValueError("не найдено")
    if resp.status_code >= 400:
        raise ValueError(f"HTTP {resp.status_code}: {short(resp.text, 120)}")
    return resp.json()


def _kpro_num(value: Any) -> str | None:
    """Число с разделителями тысяч; None для пустых значений."""
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return f"{value:,.0f}".replace(",", " ")
    return str(value)


def _kpro_bool(value: Any) -> str:
    return "да" if value else "нет"


def _kpro_card_pairs(data: dict) -> list[tuple[str, str]]:
    """Карточка юрлица: реквизиты, финансы, риски, контакты."""
    if not data or not data.get("inn"):
        raise ValueError("карточка не получена")
    name_block = data.get("name") or {}
    director = data.get("director") or {}
    statements = data.get("statements") or {}
    risk = data.get("risk") or {}
    contacts = data.get("contacts") or {}
    subsidies = data.get("subsidies") or {}
    contracts = ((data.get("state_contracts") or {}).get("as_supplier")) or {}
    licenses = data.get("licenses") or {}
    fssp_active = ((data.get("fssp") or {}).get("active")) or {}
    fssp_completed = ((data.get("fssp") or {}).get("completed")) or {}
    completeness = data.get("completeness") or {}
    status = _KPRO_STATUS.get(str(data.get("status")), data.get("status"))
    okved = data.get("okved")
    inspections = risk.get("inspections_count")
    inspections_text = f"{_kpro_num(inspections)} (последняя {risk.get('last_inspection')})" if inspections else None

    def money(field: str) -> str | None:
        value = statements.get(field)
        if value is None:
            return None
        units = statements.get("units") or ""
        return f"{_kpro_num(value)} {units}".strip()

    rows: list[tuple[str, str | None]] = [
        ("название", name_block.get("short")),
        ("полное название", name_block.get("full")),
        ("ИНН", data.get("inn")),
        ("ОГРН", data.get("ogrn")),
        ("статус", status),
        ("дата регистрации", data.get("registration_date")),
        ("дата прекращения", data.get("termination_date")),
        ("регион", data.get("region")),
        ("адрес", data.get("address")),
        ("основной ОКВЭД", f"{okved} — {data.get('okved_name')}" if okved else data.get("okved_name")),
        ("руководитель", f"{director.get('position')}: {director.get('fio')}" if director.get("fio") else None),
        ("отчётный год", str(statements.get("year")) if statements.get("year") else None),
        ("выручка", money("revenue")),
        ("чистая прибыль", money("net_profit")),
        ("активы", money("assets")),
        ("собственный капитал", money("equity")),
        ("периоды отчётности", statements.get("years_available")),
        ("банкротство", _kpro_bool(risk.get("is_bankrupt"))),
        ("иноагент", _kpro_bool(risk.get("is_foreign_agent"))),
        ("террорист", _kpro_bool(risk.get("is_terrorist"))),
        ("санкции", _kpro_bool(risk.get("is_sanctioned"))),
        ("проверки", inspections_text),
        ("товарные знаки", _kpro_num(data.get("trademarks_count"))),
        ("связи", _kpro_num(data.get("connections_count"))),
        ("субсидии", f"{subsidies.get('count')} на {_kpro_num(subsidies.get('amount'))} ₽" if subsidies.get("count") else None),
        ("госконтракты (поставщик)", f"{contracts.get('count')} на {_kpro_num(contracts.get('amount'))} ₽" if contracts.get("count") else None),
        ("лицензии", f"{licenses.get('active')} действующих из {licenses.get('count')}" if licenses.get("count") else None),
        ("ФССП · производства", f"{fssp_active.get('count')} на {_kpro_num(fssp_active.get('remaining'))} ₽" if fssp_active.get("count") else None),
        ("ФССП · завершённые", str(fssp_completed.get("count")) if fssp_completed.get("count") else None),
        ("телефон", contacts.get("phone")),
        ("email", contacts.get("email")),
        ("ИИ-скоринг", f"{data.get('ai_score')} / 100" if data.get("ai_score") is not None else None),
        ("полнота данных", f"{int(round(completeness.get('score') * 100))}%" if completeness.get("score") is not None else None),
    ]
    pairs = [(key, str(value)) for key, value in rows if value not in (None, "")]
    if not pairs:
        raise ValueError("пустая карточка")
    return pairs


def _kpro_financials_pairs(data: dict, years_limit: int = 5) -> list[tuple[str, str]]:
    """Финансовая динамика ГИР БО: сводка, коэффициенты, последние годы."""
    readable = data.get("readable") or {}
    years_rows = readable.get("years") or []
    if not years_rows and not data.get("summary"):
        raise ValueError("финансовые данные не найдены")
    summary = data.get("summary") or {}
    human_summary = readable.get("summary") or {}
    ratios = summary.get("ratios") or {}
    attribution = data.get("attribution") or {}

    def delta(field: str) -> str | None:
        value = summary.get(field)
        return f"{value:+.1f}% к прошлому году" if value is not None else None

    rows: list[tuple[str, str | None]] = [
        ("последний период", str(summary.get("latest_period")) if summary.get("latest_period") else None),
        ("выручка", human_summary.get("revenue")),
        ("изменение выручки", delta("revenue_delta_pct")),
        ("чистая прибыль", human_summary.get("net_profit")),
        ("изменение прибыли", delta("net_profit_delta_pct")),
        ("активы", human_summary.get("assets")),
        ("собственный капитал", human_summary.get("equity")),
        ("текущая ликвидность", ratios.get("current_ratio")),
        ("быстрая ликвидность", ratios.get("quick_ratio")),
        ("автономия", ratios.get("autonomy")),
        ("долг / капитал", ratios.get("debt_to_equity")),
        ("ROE", ratios.get("roe")),
        ("ROS", ratios.get("ros")),
        ("оборачиваемость активов", ratios.get("asset_turnover")),
    ]
    pairs = [(key, str(value)) for key, value in rows if value not in (None, "")]
    for row in years_rows[:years_limit]:
        pairs.append((f"финансы {row.get('period')}", f"выручка {row.get('revenue')}, прибыль {row.get('net_profit')}"))
    if len(years_rows) > years_limit:
        span = attribution.get("span")
        pairs.append(("история", f"{len(years_rows)} лет" + (f" ({span})" if span else "")))
    if not pairs:
        raise ValueError("пустой отчёт")
    return pairs


def _kpro_timeline_pairs(data: dict, limit: int = 10) -> list[tuple[str, str]]:
    """Лента событий: проверки, суды, изменения, товарные знаки."""
    events = data.get("events") or []
    if not events:
        raise ValueError("события не найдены")
    pairs: list[tuple[str, str]] = []
    for event in events[:limit]:
        title = event.get("title") or event.get("kind")
        source = event.get("source")
        pairs.append((str(event.get("date")), f"{title} · {source}" if source else str(title)))
    if len(events) > limit:
        pairs.append(("всего", f"{len(events)} событий — показаны первые {limit}"))
    return pairs


def _kpro_list_pairs(data: dict, limit: int = 10) -> list[tuple[str, str]]:
    """Листинг юрлиц по фильтрам: финансы, ССЧ, налоги, флаги риска."""
    items = data.get("items") or []
    if not items:
        raise ValueError("ничего не найдено")
    pairs: list[tuple[str, str]] = []
    for item in items[:limit]:
        flags = [label for key, label in (
            ("is_sanctioned", "санкции"),
            ("is_foreign_agent", "иноагент"),
            ("is_terrorist", "террорист"),
            ("is_bankrupt", "банкрот"),
        ) if item.get(key)]
        parts = [item.get("name"), f"регион {item.get('region_code')}"]
        revenue = _kpro_num(item.get("revenue"))
        if revenue:
            parts.append(f"выручка {revenue}")
        if item.get("taxes_paid") is not None:
            parts.append(f"налоги {_kpro_num(item.get('taxes_paid'))}")
        if item.get("employees") is not None:
            parts.append(f"ССЧ {item.get('employees')}")
        if flags:
            parts.append(", ".join(flags))
        pairs.append((str(item.get("inn")), " · ".join(str(part) for part in parts if part)))
    if data.get("has_more"):
        pairs.append(("страница", f"offset {data.get('offset')} — есть ещё (has_more=true)"))
    return pairs


def _kpro_account_pairs(data: dict) -> list[tuple[str, str]]:
    """План, баланс и квота ключа KontragentPro."""
    usage = data.get("usage_today") or {}
    rows: list[tuple[str, str | None]] = [
        ("план", data.get("plan")),
        ("баланс", f"{_kpro_num(data.get('balance'))} {data.get('currency') or ''}".strip()),
        ("лимит запросов", f"{data.get('rate_limit_per_min')}/мин" if data.get("rate_limit_per_min") else None),
        ("бесплатно в сутки", str(data.get("free_daily_limit")) if data.get("free_daily_limit") else None),
        ("использовано сегодня", f"{usage.get('calls')} запросов, {_kpro_num(usage.get('spent'))} ₽" if usage.get("calls") is not None else None),
    ]
    pairs = [(key, str(value)) for key, value in rows if value not in (None, "")]
    if not pairs:
        raise ValueError("пустой ответ")
    return pairs


def cmd_kpro(args: argparse.Namespace, cfg: Config, console: Console, show_banner: bool = True) -> int:
    """KontragentPro: карточка, финансы ГИР БО, события, листинг, аккаунт."""
    if show_banner and not getattr(args, "no_banner", False):
        print_banner(console)
    timeout = _norm_timeout(args.timeout, cfg.timeout)
    dtype = args.dtype
    reports: list[dict] = []
    if dtype in ("card", "financials", "timeline"):
        if not args.inn:
            console.print("Укажите ИНН юрлица (10 цифр), например: kpro card 7736050003", style="yellow")
            return 2
        ktimeout = max(timeout, 45) if dtype in ("card", "financials") else timeout
        for raw in args.inn:
            inn = re.sub(r"\D", "", raw)
            try:
                if len(inn) != 10:
                    raise ValueError("нужен 10-значный ИНН юрлица")
                session = make_session(cfg.proxy)
                if dtype == "card":
                    pairs = _kpro_card_pairs(_kpro_get(session, f"/companies/{inn}", None, ktimeout))
                elif dtype == "financials":
                    pairs = _kpro_financials_pairs(_kpro_get(session, f"/companies/{inn}/financials", None, ktimeout), args.limit or 5)
                else:
                    pairs = _kpro_timeline_pairs(_kpro_get(session, f"/companies/{inn}/timeline", None, ktimeout), args.limit or 10)
                sections = [(f"KontragentPro · {KPRO_TYPES[dtype]}", pairs)]
            except requests.RequestException as exc:
                sections = [("Ошибка", [("KontragentPro", f"недоступен ({exc.__class__.__name__})")])]
            except Exception as exc:
                sections = [("Ошибка", [("KontragentPro", short(str(exc), 160))])]
            print_source_sections(console, sections, kind="KontragentPro", target=raw)
            reports.append({"type": dtype, "target": raw, "sections": [{"source": name, "data": dict(pairs)} for name, pairs in sections]})
    elif dtype == "list":
        params: dict[str, Any] = {"limit": args.limit if args.limit else 10, "offset": args.offset}
        if args.region_code:
            params["region_code"] = args.region_code
        if args.okved:
            params["okved"] = args.okved
        if args.status:
            params["status"] = args.status
        try:
            session = make_session(cfg.proxy)
            pairs = _kpro_list_pairs(_kpro_get(session, "/companies", params, timeout), args.limit or 10)
            sections = [("KontragentPro · листинг компаний", pairs)]
        except requests.RequestException as exc:
            sections = [("Ошибка", [("KontragentPro", f"недоступен ({exc.__class__.__name__})")])]
        except Exception as exc:
            sections = [("Ошибка", [("KontragentPro", short(str(exc), 160))])]
        print_source_sections(console, sections, kind="KontragentPro", target=f"листинг {params['limit']}")
        reports.append({"type": "list", "target": "list", "sections": [{"source": name, "data": dict(pairs)} for name, pairs in sections]})
    else:
        try:
            session = make_session(cfg.proxy)
            pairs = _kpro_account_pairs(_kpro_get(session, "/account", None, timeout))
            sections = [("KontragentPro · аккаунт и квота", pairs)]
        except requests.RequestException as exc:
            sections = [("Ошибка", [("KontragentPro", f"недоступен ({exc.__class__.__name__})")])]
        except Exception as exc:
            sections = [("Ошибка", [("KontragentPro", short(str(exc), 160))])]
        print_source_sections(console, sections, kind="KontragentPro", target="аккаунт")
        reports.append({"type": "account", "target": "account", "sections": [{"source": name, "data": dict(pairs)} for name, pairs in sections]})
    if args.json_path:
        _write_json_file(
            args,
            {"tool": "zolotaya-orda", "version": __version__, "generated_at": _now(), "kpro": reports},
        )
    return 0


def cmd_breaches(args: argparse.Namespace, cfg: Config, console: Console, show_banner: bool = True) -> int:
    if show_banner and not getattr(args, "no_banner", False):
        print_banner(console, proxy=cfg.proxy)
    try:
        breaches = fetch_all_breaches(
            cfg.provider_cfg("hibp"),
            timeout=_norm_timeout(args.timeout, cfg.timeout),
            domain=args.domain,
            debug=args.debug,
            proxy=cfg.proxy,
        )
    except (ProviderError, requests.RequestException) as exc:
        console.print(f"Ошибка получения каталога утечек: {exc}", style="red", markup=False)
        return 2

    total = len(breaches)
    if args.ru:
        ru_suffixes = (".ru", ".su", ".рф", ".rf", ".by", ".kz")
        breaches = [
            breach for breach in breaches
            if str(breach.get("Domain") or "").lower().endswith(ru_suffixes)
        ]
    if args.search:
        needle = args.search.lower()
        breaches = [
            breach for breach in breaches
            if needle in str(breach.get("Name") or "").lower()
            or needle in str(breach.get("Title") or "").lower()
            or needle in str(breach.get("Description") or "").lower()
        ]

    breaches.sort(
        key=lambda breach: (str(breach.get("BreachDate") or ""), int(breach.get("PwnCount") or 0)),
        reverse=True,
    )
    total_filtered = len(breaches)
    limit = _norm_limit(args.limit, 30)
    shown = breaches[:limit]

    if not shown:
        console.print("По заданным фильтрам ничего не найдено.", style="yellow")
        return 1

    print_breaches(console, shown, len(shown), total_filtered)
    if total_filtered > len(shown):
        console.print(
            f"Усечено фильтром --limit={limit}: всего подходит {total_filtered} "
            f"утечек (в каталоге {total}).",
            style="dim",
            markup=False,
        )
    if args.json_path:
        _write_json_file(
            args,
            {
                "tool": "zolotaya-orda",
                "version": __version__,
                "generated_at": _now(),
                "breaches": shown,
                "total": total_filtered,
            },
        )
    return 0


def cmd_providers(args: argparse.Namespace, cfg: Config, console: Console, show_banner: bool = True) -> int:
    if show_banner and not getattr(args, "no_banner", False):
        print_banner(console, proxy=cfg.proxy)
    rows: list[dict] = []
    for cls in PROVIDER_CLASSES:
        rows.append({
            "name": cls.name,
            "display": cls.display_name,
            "types": ", ".join(cls.supported_types) or "—",
            "description": cls.description,
        })
    print_providers(console, rows)
    if args.json_path:
        _write_json_file(
            args,
            {
                "tool": "zolotaya-orda",
                "version": __version__,
                "generated_at": _now(),
                "providers": rows,
            },
        )
    return 0


def cmd_selftest(args: argparse.Namespace, cfg: Config, console: Console, show_banner: bool = True) -> int:
    """Офлайн-проверка внутренних функций без сети."""
    if show_banner and not getattr(args, "no_banner", False):
        print_banner(console, proxy=cfg.proxy)
    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, bool(ok), detail))

    check(
        "normalize_phone: +7 916 123-45-67",
        normalize_phone("+7 916 123-45-67") == ["+79161234567", "79161234567"],
    )
    check(
        "normalize_phone: 8 916 123-45-67",
        normalize_phone("8 916 123-45-67") == ["+79161234567", "79161234567"],
    )
    check(
        "normalize_phone: 9161234567",
        normalize_phone("9161234567") == ["+79161234567", "79161234567"],
    )
    check("mask_value: пароль", mask_value("password", "secret") == "se••et")
    masked_report = _build_report(
        "email",
        "a@b.cc",
        [ProviderResult("p", "ok", [LeakRecord("p", "src", None, {"password": "secret"})])],
        0.1,
        mask=True,
    )
    check(
        "JSON: маскировка чувствительных полей",
        masked_report["results"][0]["records"][0]["fields"]["password"] == "se••et",
    )
    record = LeakRecord("x", "src", "2020-01-01", {"a": "1"})
    merged = dedupe_results([
        ProviderResult("x", "ok", [record]),
        ProviderResult("x", "ok", [record]),
    ])
    check("dedupe_results: дубли", len(merged) == 1 and len(merged[0].records) == 1)
    check(
        "resolve_provider_names: алиасы",
        resolve_provider_names("xon, lcfree") == ["xposedornot", "leakcheck-public"],
    )
    try:
        resolve_provider_names("no-such-provider")
        check("resolve_provider_names: неизвестный", False)
    except ProviderError:
        check("resolve_provider_names: неизвестный", True)
    namespace = build_parser().parse_args(["email", "a@b.cc"])
    check("парсер: email", namespace.command == "email" and namespace.qtype == "email")
    check("Config: значения по умолчанию", cfg.timeout >= 1 and cfg.limit >= 0)
    _cr = combine_records([
        ProviderResult(
            provider="a", status="ok",
            records=[LeakRecord(provider="a", source="Deezer.com", breach_date="2019-09", fields={"x": "1"})],
        ),
        ProviderResult(
            provider="b", status="ok",
            records=[LeakRecord(provider="b", source="deezer.com", fields={"y": "2"})],
        ),
    ])
    check(
        "combine_records: слияние по источнику",
        len(_cr) == 1 and _cr[0]["providers"] == ["a", "b"] and _cr[0]["fields"]["y"] == "2",
    )
    check("_parse_count: строки с запятыми", _parse_count("12,875,990,402") == 12875990402)
    check("неоновый градиент", len(_ramp_rgb(NEON_STOPS, 9)) == 9)
    _local = dict(_phone_local_analysis("79161234567") or [])
    if HAVE_PHONENUMBERS:
        check("phonenumbers: E.164", _local.get("E.164") == "+79161234567")
    else:
        check("phonenumbers: подсказка об установке", str(_local.get("статус", "")).startswith("библиотека"))
    check("_phone_digits: 8 → 7", _phone_digits("8 (916) 123-45-67") == "79161234567")
    check("MAC: нормализация", _clean_mac("00:1a:2b") == "001A2B")
    check("VIN: валидация", _VIN_RE.match("WAUZZZ8V9AA123456") is not None and _VIN_RE.match("WAUZZZ8V9AA12345I") is None)
    _org_row = _org_pairs({"k": "ul", "n": "ПАО ТЕСТ", "c": "ТЕСТ", "i": "7707083893", "o": "1027700132195"})
    check("ЕГРЮЛ: разбор строки", dict(_org_row).get("ИНН") == "7707083893" and dict(_org_row).get("тип") == "юрлицо")
    check("BIN: нормализация", _clean_bin("4147 20") == "414720" and _clean_bin("abc") == "")
    _phone_dd = dict(_dadata_phone_pairs({"phone": "+7 916 123-45-67", "operator": "МТС", "region": "Москва"}))
    check("DaData: разбор телефона", _phone_dd.get("оператор") == "МТС")
    check("DaData: паспорт", dict(_dadata_passport_pairs({"series": "4509", "number": "123456", "qc": 0})).get("статус") == "действителен")
    _kpro_card = dict(_kpro_card_pairs({"inn": "7736050003", "ogrn": "1027700070518", "name": {"short": "ПАО \"ГАЗПРОМ\"", "full": None}, "status": "active", "risk": {"is_sanctioned": True, "inspections_count": 1450, "last_inspection": "2026-12-16"}, "statements": {"year": 2025, "revenue": 5846351786.0, "units": "тыс. руб."}, "completeness": {"score": 0.75}}))
    check("KPro: карточка", _kpro_card.get("статус") == "действующая" and _kpro_card.get("санкции") == "да")
    check("KPro: числа", _kpro_num(1234567) == "1 234 567" and _kpro_num(None) is None)
    _kpro_fin = dict(_kpro_financials_pairs({"summary": {}, "readable": {"years": [{"period": 2025, "revenue": "5,8 трлн ₽", "net_profit": "11,3 млрд ₽"}]}}))
    check("KPro: финансы", _kpro_fin.get("финансы 2025") == "выручка 5,8 трлн ₽, прибыль 11,3 млрд ₽")
    check("Меню: 18 пунктов, сетка 3×6, выход в конце", len(MENU_ITEMS) == 18 and MENU_ITEMS[-1][0] == "0" and MENU_ITEMS[0][0] == "1")
    check("Переливание: фаза сдвигает градиент", fade("ABCDEFGHIJ", steps=10, phase=0) != fade("ABCDEFGHIJ", steps=10, phase=3))
    check("Переливание: баннер с фазой той же высоты", banner(phase=5) != banner() and banner(phase=5).count("\n") == banner().count("\n"))
    _shimmer_buf = io.StringIO()
    _saved_no_color = globals()["_MENU_NO_COLOR"]
    globals()["_MENU_NO_COLOR"] = True
    try:
        _menu_shimmer(Console(file=_shimmer_buf, width=120), type("Args", (), {"config": None})())
    finally:
        globals()["_MENU_NO_COLOR"] = _saved_no_color
    check("Переливание: no-color отключает анимацию", _shimmer_buf.getvalue() == "")
    _center_pad = " " * max(0, (200 - ART_WIDTH) // 2)
    _center_line = next(line for line in banner(width=200).splitlines() if line.strip())
    check("Баннер: арт центрируется по ширине", _center_line.startswith(_center_pad))
    check("Провайдеры: все бесплатные", all(cls.free for cls in PROVIDER_CLASSES))
    check("Провайдеры: без ключей", all(not cls.requires for cls in PROVIDER_CLASSES))
    check("Сайты профилей: 29", len(SITE_NAMES) == 29)
    check("Email-проверки: 8", len(CHECK_NAMES) == 8 and "wordpress" in CHECK_NAMES)
    check("Провайдеры: больше 5", len(PROVIDER_CLASSES) >= 6 and all(cls.free for cls in PROVIDER_CLASSES))
    check("Провайдеры: без ключей", all(not cls.requires for cls in PROVIDER_CLASSES))
    check("resolve_provider_names: новые алиасы", resolve_provider_names("pastebin, erep") == ["psbdmp", "emailrep"])
    check("Стойкость: слабый пароль", "слабый" in password_strength_fields("123456")["оценка"])
    check("Стойкость: сильный пароль", "сильный" in password_strength_fields("Kr9!mL2@vTq8#Zp")["оценка"])
    check("Luhn: валидный номер", _luhn_ok("4111111111111111"))
    check("Luhn: ошибка в номере", not _luhn_ok("4111111111111112"))
    check("BIN: бренды", _card_brand("411720") == "Visa" and _card_brand("220000") == "МИР" and _card_brand("378200") == "American Express")
    check("BIN: локальный разбор", any(key == "проверка Luhn" for key, _ in _bin_local_pairs("4111111111111111")))
    check("VIN: контрольная цифра", _vin_check_digit("1M8GDM9AXKP042788") == "X" and _vin_check_digit("WAUZZZ8V9AA123456") == "6")
    check("VIN: год и WMI", _vin_year("1M8GDM9AXKP042788") == 2019 and dict(_vin_local_pairs("WBA5A5C59ED512345")).get("страна (WMI)") == "Германия")
    check("Эпоха → дата", _epoch_to_date(1700000000000) == "2023-11-14")
    check("Число с разрядами", _fmt_num(1234567) == "1 234 567")
    check("Дата сертификата", _parse_cert_date("Dec 13 12:00:00 2026").year == 2026)
    _psb = parse_psbdmp_payload({"count": 2, "data": [{"id": "abc123", "date": 1700000000000}, {"id": "def456"}]}, "p")
    check("psbdmp: разбор ответа", len(_psb) == 2 and dict(_psb[0].fields).get("дата") == "2023-11-14")
    _er = parse_emailrep_payload({"reputation": "high", "leaked": True, "suspicious": False, "references": 42, "data": {"credentials_leaked": True}}, "e")
    check("emailrep: разбор ответа", dict(_er[0].fields).get("утечки") == "email есть в утечках")
    _crt = parse_crtsh_payload([{"name_value": "a.example.com", "issuer_name": "C=US, O=Let's Encrypt, CN=R3", "not_after": "2026-12-31"}], "example.com")
    check("crt.sh: разбор", dict(_crt).get("поддоменов найдено") == "1" and "Let's Encrypt" in dict(_crt).get("эмитенты", ""))
    _dbl = dict(_spamhaus_status(["127.0.1.4"]))
    check("Spamhaus: код фишинга", _dbl.get("статус") == "числится в DBL" and any("фишинг" in value for key, value in _dbl.items() if key.startswith("запись")))
    check("Spamhaus: чистый домен", dict(_spamhaus_status([])).get("статус") == "не числится в DBL")
    check("Spamhaus: отклонён запрос", dict(_spamhaus_status(["127.255.255.252"])).get("статус") == "запрос отклонён Spamhaus (публичный резольвер)")
    _scam = parse_scamalytics_html('<div>Fraud Score: 25</div> <span>High Risk</span> <table><tr><th>Proxy</th><td><div class="risk yes">Yes</div></td></tr><tr><th>Web Server</th><td><div class="risk no">No</div></td></tr></table>')
    check("Scamalytics: разбор", dict(_scam).get("fraud score") == "25" and "Proxy: Yes" in dict(_scam).get("факторы риска", ""))
    check("Wayback: штамп даты", _ts_to_date("20230101120000") == "2023-01-01")
    _tt_blob = {"__DEFAULT_SCOPE__": {"webapp.user-detail": {"userInfo": {"user": {"nickname": "Иван", "uniqueId": "ivan", "verified": True}, "stats": {"followerCount": 123456}}}}}
    _tt = parse_tiktok_html('<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">' + json.dumps(_tt_blob) + "</script>", "https://www.tiktok.com/@ivan")
    check("TikTok: разбор карточки", dict(_tt).get("имя") == "Иван" and dict(_tt).get("подписчики") == "123 456")
    try:
        parse_tiktok_html("<html>captcha</html>", "https://www.tiktok.com/@ivan")
        check("TikTok: страница-заглушка", False)
    except ValueError:
        check("TikTok: страница-заглушка", True)
    _VK_FIXTURE = (
        "<html><head>"
        '<meta property="og:title" content="Иван Петров">'
        '<meta property="og:url" content="https://vk.com/id12345">'
        "</head><body>"
        '<a class="ui_tab">Подписчики</a><span class="ui_tab_count">45 265</span>'
        '<div class="label fl_l">Город:</div><div class="labeled fl_l">Москва</div>'
        "</body></html>"
    )
    _vk = parse_vk_html(_VK_FIXTURE, "https://vk.com/ivan")
    check("VK: разбор карточки", dict(_vk).get("имя") == "Иван Петров" and dict(_vk).get("подписчики") == "45 265" and dict(_vk).get("город") == "Москва")
    _OK_FIXTURE = (
        '<html><head><meta property="og:title" content="Иван Петров"></head><body>'
        '<a href="/duvan/friends">Друзья</a><span class="nav-side_i-count">342</span>'
        "42 года, Москва"
        "</body></html>"
    )
    _ok = parse_ok_html(_OK_FIXTURE, "https://ok.ru/duvan")
    check("OK: разбор карточки", dict(_ok).get("имя") == "Иван Петров" and dict(_ok).get("друзья") == "342")
    check("OK: возраст и город", dict(_ok).get("возраст и город") == "42 года, Москва")
    _photos = _archive_photos_from_page('<img src="https://sun1-1.userapi.com/photo.jpg"><img src="https://i.mycdn.me/image.jpg">')
    check("Архив: извлечение фото", len(_photos) == 2 and _photos[0] == "https://sun1-1.userapi.com/photo.jpg")
    check("Email-кандидаты", email_candidates("ivan.petrov")[0] == ("вариант 1", "ivan.petrov@gmail.com"))
    check("Ссылки для копания", any("google.com/search" in value for _, value in dig_links("ivan")))
    check("SITES: согласованность", set(SITE_NAMES) == set(SITES.keys()))
    check("CHECKS: согласованность", set(CHECK_NAMES) == set(CHECKS.keys()))
    check("_ru_flag", _ru_flag(True) == "да" and _ru_flag(False) == "нет" and _ru_flag(None) is None)
    try:
        parse_vk_html("Такой страницы нет на сайте", "https://vk.com/x")
        check("VK: профиль не найден", False)
    except ValueError:
        check("VK: профиль не найден", True)
    check("Пароль: пустой ввод", password_strength_fields("")["длина"] == "0")

    table = Table(
        title="Самопроверка · Золотая Орда",
        title_style=THEME["title"],
        show_header=True,
        header_style=THEME["header"],
        border_style=THEME["border"],
        expand=True,
        pad_edge=False,
    )
    table.add_column("Проверка", style=THEME["key"], ratio=2)
    table.add_column("Результат", width=12)
    table.add_column("Детали", ratio=2)
    for name, ok, detail in checks:
        table.add_row(_cell(name), "[green]OK[/]" if ok else "[red]FAIL[/]", _cell(detail))
    console.print(table)
    failed = [name for name, ok, _ in checks if not ok]
    if failed:
        console.print(f"Провалено проверок: {len(failed)}", style="red")
        return 1
    console.print(f"Все проверки пройдены ({len(checks)}).", style="green")
    return 0


MENU_ITEMS = [
    ("1", "Email", "утечки + проверка регистрации на сервисах"),
    ("2", "Телефон", "утечки + гео/оператор/спам + ссылки"),
    ("3", "Логин", "утечки + профили на 29 сайтах"),
    ("4", "Пароль", "Pwned + локальная оценка стойкости"),
    ("5", "IP", "гео, RDAP, BGP, Tor, соседи, fraud score"),
    ("6", "Домен", "RDAP, DNS, поддомены, CT, DBL, архив"),
    ("7", "Утечки", "каталог HIBP с фильтрами"),
    ("8", "Провайдеры", "список бесплатных источников"),
    ("9", "Настройки", "параметры сессии"),
    ("10", "MAC", "производитель по MAC/OUI"),
    ("11", "VIN", "декод VIN (NHTSA) + локальный анализ"),
    ("12", "SSL", "сертификат домена (SSL Labs + локальный TLS)"),
    ("13", "ЕГРЮЛ", "организации по ИНН/ОГРН/названию"),
    ("14", "BIN", "банк-эмитент + Luhn/платёжная система"),
    ("15", "DaData", "пробив: компании, адреса, телефоны"),
    ("16", "Контрагент", "KontragentPro: карточка, финансы, события"),
    ("17", "Соцсети", "TikTok/VK/OK: карточки, удалённые фото"),
    ("0", "Выход", ""),
]

_SESSION_KEYS = (
    "config", "providers", "timeout", "limit", "mask", "json_path",
    "no_color", "debug", "no_banner",
)

_MENU_NO_COLOR = False


def _menu_gold(text: str) -> str:
    return text if _MENU_NO_COLOR else gold(text)


def _menu_gold_dim(text: str) -> str:
    return text if _MENU_NO_COLOR else gold_dim(text)


def _menu_args(parser: argparse.ArgumentParser, base: argparse.Namespace, argv: list[str]) -> argparse.Namespace:
    namespace = parser.parse_args(argv)
    for key in _SESSION_KEYS:
        setattr(namespace, key, getattr(base, key))
    return namespace


def _menu_clear(args: argparse.Namespace) -> None:
    if sys.stdin.isatty() and sys.stdout.isatty() and not getattr(args, "no_color", False):
        os.system("cls" if os.name == "nt" else "clear")


def _menu_shimmer(console: Console, args: argparse.Namespace, frames: int = 10, delay: float = 0.06) -> None:
    """Короткое переливание баннера: цветовая волна прокручивается кадрами на месте."""
    stream = getattr(console, "file", sys.stdout)
    if _MENU_NO_COLOR or not bool(getattr(stream, "isatty", lambda: False)()):
        return
    if os.name == "nt":
        os.system("")
    width = max(40, shutil.get_terminal_size((120, 24)).columns)
    if width < ART_WIDTH + 2:
        return
    stats_line = provider_stats_line(proxy=getattr(getattr(args, "config", None), "proxy", None))
    lines_count = banner(stats_line=stats_line).count("\n") + 1
    cursor_up = f"\033[{lines_count}A"
    stream.write("\033[?25l")
    try:
        for frame in range(1, frames + 1):
            stream.write("\r" + cursor_up + banner(stats_line=stats_line, phase=frame * 120) + "\n")
            stream.flush()
            time.sleep(delay)
    finally:
        stream.write("\033[?25h")
        stream.flush()

def _menu_draw(console: Console, args: argparse.Namespace) -> None:
    """Компактная сетка меню: 3 колонки × 6 строк, номера читаются слева направо."""
    _menu_clear(args)
    print_banner(
        console,
        proxy=getattr(getattr(args, "config", None), "proxy", None),
        palette="gold",
    )
    _menu_shimmer(console, args)
    cols_count = 3
    rows_count = (len(MENU_ITEMS) + cols_count - 1) // cols_count
    padded = list(MENU_ITEMS) + [("", "", "")] * (cols_count * rows_count - len(MENU_ITEMS))
    grid = Table.grid(padding=(0, 1))
    grid.add_column(min_width=28)
    grid.add_column(justify="center", width=3)
    grid.add_column(min_width=28)
    grid.add_column(justify="center", width=3)
    grid.add_column(min_width=28)
    for row_index in range(rows_count):
        cells: list[Text] = []
        for col_index in range(cols_count):
            number, label, _ = padded[row_index * cols_count + col_index]
            if col_index:
                cells.append(Text("│", style="#DAA520"))
            style = "#B8860B" if number == "0" else ("bold #FFD700" if number else "")
            cells.append(Text(f"{number}. {label}" if number else "", style=style))
        grid.add_row(*cells)
    console.print(Align(
        Panel(
            grid,
            border_style="#B8860B",
            box=box.SQUARE,
            padding=(0, 6),
        ),
        align="center",
    ))
    console.print()


def _menu_input(console: Console, prompt: str) -> list[str]:
    raw = input(_menu_gold(prompt)).strip()
    return [part for part in raw.split() if part]


def _menu_search_item(
    parser: argparse.ArgumentParser,
    base: argparse.Namespace,
    cfg: Config,
    console: Console,
    command: str,
    prompt: str,
) -> None:
    queries = _menu_input(console, prompt)
    if not queries:
        console.print("Пустой запрос — отмена.", style="yellow")
        return
    cmd_search(_menu_args(parser, base, [command, *queries]), cfg, console, show_banner=False)


def _menu_phone_item(
    parser: argparse.ArgumentParser,
    base: argparse.Namespace,
    cfg: Config,
    console: Console,
) -> None:
    raw = input(_menu_gold("Введите телефон +7/8/10 цифр (можно несколько через пробел): ")).strip()
    if not raw:
        console.print("Пустой запрос — отмена.", style="yellow")
        return
    parts = raw.split()
    if len(parts) > 1 and all(sum(char.isdigit() for char in part) >= 10 for part in parts):
        queries = parts
    else:
        queries = [raw]
    cmd_search(_menu_args(parser, base, ["phone", *queries]), cfg, console, show_banner=False)


def _menu_breaches_item(
    parser: argparse.ArgumentParser,
    base: argparse.Namespace,
    cfg: Config,
    console: Console,
) -> None:
    console.print(f"[{GOLD_LIGHT}]Каталог утечек HIBP[/] — любой фильтр можно пропустить (Enter).")
    domain = input(_menu_gold("  Домен (например mail.ru; Enter — все): ")).strip()
    ru = input(_menu_gold("  Только российские утечки (.ru/.su/.рф)? [y/N]: ")).strip().lower()
    needle = input(_menu_gold("  Подстрока в названии/описании (Enter — нет): ")).strip()
    argv = ["breaches"]
    if domain:
        argv += ["--domain", domain]
    if ru in ("y", "yes", "д", "да", "1"):
        argv.append("--ru")
    if needle:
        argv += ["--search", needle]
    cmd_breaches(_menu_args(parser, base, argv), cfg, console, show_banner=False)


def _menu_settings_grid(base: argparse.Namespace) -> Table:
    rows = [
        ("1", "mask — скрывать пароли/хеши", "вкл" if base.mask else "выкл"),
        ("2", "json-отчёт", getattr(base, "json_path", None) or "не сохраняется"),
        ("3", "провайдеры", ", ".join(base.providers.split(",")) if base.providers else "все доступные"),
        ("4", "лимит записей на провайдера (0 — все)", "все" if base.limit == 0 else (str(base.limit) if base.limit else "по умолчанию")),
        ("5", "таймаут HTTP", f"{base.timeout} с" if base.timeout else "по умолчанию"),
        ("6", "debug — сырые ответы API", "вкл" if base.debug else "выкл"),
        ("0", "назад в главное меню", ""),
    ]
    grid = Table.grid(padding=(0, 2))
    grid.add_column(min_width=6)
    grid.add_column(min_width=34)
    grid.add_column()
    for number, label, value in rows:
        grid.add_row(
            Text(f" [{number}]", style=f"bold {GOLD}"),
            Text(label, style=GOLD_SOFT),
            Text(value, style=GOLD_LIGHT) if value else "",
        )
    return grid


def _menu_settings(
    parser: argparse.ArgumentParser,
    base: argparse.Namespace,
    cfg: Config,
    console: Console,
) -> None:
    console.print()
    while True:
        console.print(Panel(
            _menu_settings_grid(base),
            title=f"[bold {GOLD}]НАСТРОЙКИ СЕССИИ[/]",
            border_style=GOLD_DEEP,
            box=box.HEAVY,
            padding=(0, 4),
        ))
        raw = input(_menu_gold("Настройки [0-6]: ")).strip()
        if raw in ("", "0", "q", "назад", "back"):
            return
        if raw == "1":
            base.mask = not base.mask
            console.print(f"[{GOLD_LIGHT}]mask[/]: {'вкл' if base.mask else 'выкл'}")
        elif raw == "2":
            path = input(_menu_gold("  Путь JSON-отчёта (Enter — выкл): ")).strip()
            base.json_path = path or None
            console.print(f"json: {path or 'не сохраняется'}", style=GOLD_LIGHT, markup=False)
        elif raw == "3":
            value = input(_menu_gold(f"  Провайдеры через запятую ({PROVIDER_CHOICES}; Enter — все): ")).strip()
            base.providers = value or None
            console.print(f"провайдеры: {value or 'все доступные'}", style=GOLD_LIGHT, markup=False)
        elif raw == "4":
            value = input(_menu_gold("  Лимит записей (Enter — по умолчанию): ")).strip()
            base.limit = int(value) if value.isdigit() else None
            console.print(f"[{GOLD_LIGHT}]лимит[/]: {value or 'по умолчанию'}")
        elif raw == "5":
            value = input(_menu_gold("  Таймаут, секунд (Enter — по умолчанию): ")).strip()
            base.timeout = int(value) if value.isdigit() else None
            console.print(f"[{GOLD_LIGHT}]таймаут[/]: {value or 'по умолчанию'}")
        elif raw == "6":
            base.debug = not base.debug
            console.print(f"[{GOLD_LIGHT}]debug[/]: {'вкл' if base.debug else 'выкл'}")
        else:
            console.print(f"Не понял пункт '{raw}' — введите число 0-6.", style="yellow", markup=False)
        console.print()


def _menu_pause(console: Console) -> None:
    input(_menu_gold_dim("\nНажмите Enter, чтобы вернуться в меню... "))
    console.print()


def _menu_kpro_grid() -> Table:
    rows = [
        ("1", "карточка компании по ИНН"),
        ("2", "финансы компании ГИР БО"),
        ("3", "события компании (проверки, суды)"),
        ("4", "листинг компаний (регион, лимит)"),
        ("5", "аккаунт и квота ключа"),
        ("0", "назад в главное меню"),
    ]
    grid = Table.grid(padding=(0, 2))
    grid.add_column(min_width=6)
    grid.add_column()
    for number, label in rows:
        grid.add_row(Text(f" [{number}]", style=f"bold {GOLD}"), Text(label, style=GOLD_SOFT))
    return grid


def _menu_kpro(parser: argparse.ArgumentParser, base: argparse.Namespace, cfg: Config, console: Console) -> None:
    """Подменю KontragentPro: карточка, финансы, события, листинг, аккаунт."""
    console.print()
    while True:
        console.print(Panel(
            _menu_kpro_grid(),
            title=f"[bold {GOLD}]KONTRAGENTPRO[/]",
            border_style=GOLD_DEEP,
            box=box.HEAVY,
            padding=(0, 4),
        ))
        raw = input(_menu_gold("Выберите тип [1-5, 0 — назад]: ")).strip()
        if raw in ("0", "q", ""):
            return
        if raw in ("1", "2", "3"):
            kind = {"1": "card", "2": "financials", "3": "timeline"}[raw]
            queries = _menu_input(console, "Введите ИНН юрлица (10 цифр, можно несколько): ")
            if queries:
                cmd_kpro(_menu_args(parser, base, ["kpro", kind, *queries]), cfg, console, show_banner=False)
            else:
                console.print("Пустой запрос — отмена.", style="yellow")
        elif raw == "4":
            tokens = _menu_input(console, "Введите код региона и лимит (например: 77 5; Enter — все регионы): ")
            argv = ["kpro", "list"]
            if tokens:
                argv += ["--region-code", tokens[0]]
                if len(tokens) > 1 and tokens[1].isdigit():
                    argv += ["--limit", tokens[1]]
            cmd_kpro(_menu_args(parser, base, argv), cfg, console, show_banner=False)
        elif raw == "5":
            cmd_kpro(_menu_args(parser, base, ["kpro", "account"]), cfg, console, show_banner=False)
        else:
            console.print(f"Не понял пункт '{raw}' — введите число 1-5.", style="yellow", markup=False)


def run_menu(args: argparse.Namespace, cfg: Config, console: Console) -> int:
    """Интерактивный режим: баннер, нумерованное меню, пауза после действия."""
    parser = build_parser()
    global _MENU_NO_COLOR
    _MENU_NO_COLOR = bool(getattr(args, "no_color", False))
    while True:
        _menu_draw(console, args)
        try:
            raw = input(_menu_gold("Введите номер команды >>> "))
        except (KeyboardInterrupt, EOFError):
            console.print(f"\n{_menu_gold('Выход.')}")
            return 0

        choice = raw.strip().lower()
        if choice in ("0", "q", "quit", "exit", "выход"):
            console.print(_menu_gold("Выход."))
            return 0

        try:
            if choice == "1":
                _menu_search_item(parser, args, cfg, console, "email", "Введите email (можно несколько через пробел): ")
            elif choice == "2":
                _menu_phone_item(parser, args, cfg, console)
            elif choice == "3":
                _menu_search_item(parser, args, cfg, console, "username", "Введите логин (можно несколько через пробел): ")
            elif choice == "4":
                cmd_search(_menu_args(parser, args, ["password"]), cfg, console, show_banner=False)
            elif choice == "5":
                queries = _menu_input(console, "Введите IP (IPv4/IPv6, можно несколько): ")
                if queries:
                    cmd_ip(_menu_args(parser, args, ["ip", *queries]), cfg, console, show_banner=False)
                else:
                    console.print("Пустой запрос — отмена.", style="yellow")
            elif choice == "6":
                queries = _menu_input(console, "Введите домен (например example.com): ")
                if queries:
                    cmd_domain(_menu_args(parser, args, ["domain", *queries]), cfg, console, show_banner=False)
                else:
                    console.print("Пустой запрос — отмена.", style="yellow")
            elif choice == "7":
                _menu_breaches_item(parser, args, cfg, console)
            elif choice == "8":
                cmd_providers(_menu_args(parser, args, ["providers"]), cfg, console, show_banner=False)
            elif choice == "9":
                _menu_settings(parser, args, cfg, console)
                continue
            elif choice == "10":
                queries = _menu_input(console, "Введите MAC-адрес или префикс (можно несколько): ")
                if queries:
                    cmd_mac(_menu_args(parser, args, ["mac", *queries]), cfg, console, show_banner=False)
                else:
                    console.print("Пустой запрос — отмена.", style="yellow")
            elif choice == "11":
                queries = _menu_input(console, "Введите VIN (17 символов): ")
                if queries:
                    cmd_vin(_menu_args(parser, args, ["vin", *queries]), cfg, console, show_banner=False)
                else:
                    console.print("Пустой запрос — отмена.", style="yellow")
            elif choice == "12":
                queries = _menu_input(console, "Введите домен для проверки SSL: ")
                if queries:
                    cmd_ssl(_menu_args(parser, args, ["ssl", *queries]), cfg, console, show_banner=False)
                else:
                    console.print("Пустой запрос — отмена.", style="yellow")
            elif choice == "13":
                queries = _menu_input(console, "Введите ИНН, ОГРН или название компании: ")
                if queries:
                    cmd_org(_menu_args(parser, args, ["org", *queries]), cfg, console, show_banner=False)
                else:
                    console.print("Пустой запрос — отмена.", style="yellow")
            elif choice == "14":
                queries = _menu_input(console, "Введите BIN (6 цифр) или номер карты: ")
                if queries:
                    cmd_bin(_menu_args(parser, args, ["bin", *queries]), cfg, console, show_banner=False)
                else:
                    console.print("Пустой запрос — отмена.", style="yellow")
            elif choice == "15":
                queries = _menu_input(console, "Введите тип (party/address/phone/passport/vehicle/email/bank) и запрос: ")
                if len(queries) >= 2 and queries[0] in DADATA_TYPES:
                    cmd_dadata(_menu_args(parser, args, ["dadata", *queries]), cfg, console, show_banner=False)
                else:
                    console.print("Формат: тип и запрос, например: party 7707083893", style="yellow")
            elif choice == "16":
                _menu_kpro(parser, args, cfg, console)
            elif choice == "17":
                queries = _menu_input(console, "Введите логин (можно несколько через пробел): ")
                if queries:
                    cmd_soc(_menu_args(parser, args, ["soc", *queries]), cfg, console, show_banner=False)
                else:
                    console.print("Пустой запрос — отмена.", style="yellow")
            else:
                console.print(f"Не понял пункт '{raw}' — введите число 0-17.", style="yellow", markup=False)
                continue
            _menu_pause(console)
        except KeyboardInterrupt:
            console.print("\nПрервано пользователем — возврат в меню.", style="yellow")
        except EOFError:
            console.print(f"\n{_menu_gold('Выход.')}")
            return 0
        except SystemExit:
            console.print("Некорректные параметры пункта — отмена.", style="yellow")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_known_args(argv)[0]
    if args.command != "selftest":
        extra = list(argv) if argv is not None else sys.argv[1:]
        args = build_parser().parse_known_args(["menu", *extra])[0]

    console = _make_console(args, to_stderr=(args.json_path == "-"))
    try:
        cfg = Config(args.config)
    except (FileNotFoundError, configparser.Error, OSError) as exc:
        print(f"Ошибка конфигурации: {exc}", file=sys.stderr)
        return 2

    try:
        if args.command == "selftest":
            return cmd_selftest(args, cfg, console)
        return run_menu(args, cfg, console)
    except (ProviderError, ValueError) as exc:
        console.print(f"Ошибка: {exc}", style="red", markup=False)
        return 2
    except KeyboardInterrupt:
        console.print("\nПрервано пользователем.", style="yellow")
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
