"""Разбор и нормализация адреса цели мониторинга.

Тип проверки определяет формат поля ``url``:

* ``http`` — полный URL: ``https://example.com/health``;
* ``tcp``  — ``host:port``: ``1.2.3.4:22``, ``vps.example.com:443``, ``[2001:db8::1]:22``.
  Префикс ``tcp://`` допускается и отбрасывается при нормализации.

Модуль чистый (без БД и сети) — его используют схемы, сервисы и checker.
"""

from __future__ import annotations

import ipaddress
import re
from typing import Literal

from pydantic import HttpUrl, TypeAdapter, ValidationError

CheckType = Literal["http", "tcp"]
CHECK_TYPES: tuple[str, ...] = ("http", "tcp")

_HTTP_URL = TypeAdapter(HttpUrl)
# RFC 1123: метки из букв/цифр/дефиса, не начинаются и не заканчиваются дефисом
_HOST_LABEL = re.compile(r"^(?!-)[A-Za-z0-9-]{1,63}(?<!-)$")


def parse_host_port(value: str) -> tuple[str, int]:
    """Разобрать ``host:port`` → ``(host, port)``. Бросает ``ValueError`` с понятным текстом."""
    raw = value.strip()
    if raw.lower().startswith("tcp://"):
        raw = raw[6:]
    raw = raw.rstrip("/")
    if "://" in raw:
        raise ValueError("Для TCP укажите хост:порт без http://, например 1.2.3.4:22")
    if not raw:
        raise ValueError("Укажите адрес в формате host:port, например 1.2.3.4:22")

    if raw.startswith("["):  # IPv6: [2001:db8::1]:22
        end = raw.find("]")
        if end == -1 or not raw[end + 1 :].startswith(":"):
            raise ValueError("IPv6-адрес укажите в виде [2001:db8::1]:22")
        host, port_text = raw[1:end], raw[end + 2 :]
        try:
            ipaddress.IPv6Address(host)
        except ValueError as exc:
            raise ValueError(f"Некорректный IPv6-адрес: {host}") from exc
    else:
        if raw.count(":") != 1:
            raise ValueError("Укажите порт: host:port, например 1.2.3.4:22")
        host, port_text = raw.split(":")
        _validate_host(host)

    if not port_text.isdigit() or not 1 <= int(port_text) <= 65535:
        raise ValueError("Порт должен быть числом от 1 до 65535")
    return host, int(port_text)


def _validate_host(host: str) -> None:
    if not host:
        raise ValueError("Не указан хост")
    try:
        ipaddress.IPv4Address(host)
        return
    except ValueError:
        pass
    if re.fullmatch(r"[\d.]+", host):
        raise ValueError(f"Некорректный IPv4-адрес: {host}")
    if len(host) > 253 or not all(_HOST_LABEL.match(p) for p in host.rstrip(".").split(".")):
        raise ValueError(f"Некорректное имя хоста: {host}")


def format_host_port(host: str, port: int) -> str:
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def normalize_target(check_type: str, value: str) -> str:
    """Проверить адрес под тип проверки и вернуть нормализованную строку для БД."""
    if check_type == "tcp":
        host, port = parse_host_port(value)
        return format_host_port(host, port)
    if check_type == "http":
        try:
            return str(_HTTP_URL.validate_python(value.strip()))
        except ValidationError as exc:
            hint = ""
            if "://" not in value:
                hint = " (нужен http:// или https://; для проверки IP:порт выберите тип TCP)"
            raise ValueError(f"Некорректный URL{hint}") from exc
    raise ValueError(f"Неизвестный тип проверки: {check_type}")
