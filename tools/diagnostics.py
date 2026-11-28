"""Safe user errors: paths/errno and stack locations, never exception payloads."""
import json
import re
from pathlib import Path
import shlex
import traceback
from tools import layout


def build_failure(result):
    """Extract only a small public diagnostic vocabulary, never arbitrary logs.

    Raw Docker output may contain proxy credentials, build args or secrets.
    Keep the package, architecture and failure category without persisting it.
    """
    output = (result.stdout or "") + "\n" + (result.stderr or "")
    reasons = {"missing": "пакет отсутствует в архиве релиза",
               "download": "закреплённый APK недоступен для загрузки",
               "checksum": "SHA-256 APK не совпадает",
               "install": "apk отклонил подпись или зависимости пакетов"}
    matches = re.findall(r"(?:^|\n)(?:#\d+ [\d.]+ )?STOLAS_APK_ERROR "
                         r"(missing|download|checksum|install) (x86_64|aarch64) "
                         r"([a-zA-Z0-9][a-zA-Z0-9+_.~-]{0,180})(?:\r?\n|$)", output)
    if matches:
        reason, arch, package = matches[-1]
        message = f"{reasons[reason]}: {arch}/{package}"
        codes = re.findall(r"HTTP/\d(?:\.\d)? (4\d\d|5\d\d)\b", output)
        if reason == "download" and codes:
            message += " (HTTP " + codes[-1] + ")"
        return message
    # Common failures outside the APK step. Only fixed messages enter output.
    for needle, message in (
        ("no space left on device", "недостаточно места на диске"),
        ("certificate signed by unknown authority", "не удалось проверить TLS-сертификат"),
        ("TLS certificate", "ошибка проверки TLS-сертификата"),
        ("no such host", "ошибка DNS"),
        ("i/o timeout", "таймаут сети"),
        ("Cannot connect to the Docker daemon", "нет соединения с Docker daemon"),
        ("failed to resolve source metadata", "не удалось получить базовый образ"),
    ):
        if needle in output:
            return message
    return "причина не распознана; произвольный вывод Docker скрыт для защиты секретов"


def command(root, action="diagnose"):
    try:
        from tools import entrypoints
        record = entrypoints.read(root)
        if entrypoints.owned(root, record) and entrypoints.in_path(Path(record["path"]).parent):
            return shlex.quote(Path(record["path"]).name) + " " + action
    except (OSError, ValueError):
        pass
    return shlex.quote(str(Path(root).absolute() / "stolas")) + " " + action


def report(root, error):
    from tools.terminal import ui
    message = layout.os_error(error) if isinstance(error, OSError) else "Действие не завершено: " + type(error).__name__
    ui().result(message, "error")
    ui().line("Диагностика: " + command(root))
    if isinstance(error, PermissionError):
        ui().line("Проверьте владельца указанных управляемых файлов. Для root-owned установки используйте sudo с абсолютным путём к stolas.")
    else:
        from tools.deploy import atomic_json
        frames = [{"file": Path(frame.filename).name, "line": frame.lineno, "function": frame.name} for frame in traceback.extract_tb(error.__traceback__)]
        try:
            atomic_json(layout.bounded(root, ".stolas/state/error.json"), {"exception": type(error).__name__, "errno": getattr(error, "errno", None), "frames": frames})
        except (OSError, ValueError):
            pass


def permissions(facts):
    from tools.terminal import ui
    for row in facts.get("permissions", {}).get("paths", []):
        if not row["readable"] or not row["writable"] or row["owner_mismatch"]:
            ui().result("Права: " + row["path"] + "; uid=" + str(row.get("uid", "?")) + "; mode=" + row.get("mode", "?") + "; чтение=" + str(row["readable"]) + "; запись=" + str(row["writable"]), "warning")
