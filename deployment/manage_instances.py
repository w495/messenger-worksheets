#!/usr/bin/env python3
"""Управлять только экземплярами, перечисленными в защищённом реестре."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import stat
import subprocess
import sys

from messenger_worksheets.instance_config import validate_registry, workers_for_registry


CONFIG_DIRECTORY = Path("/etc/messenger-worksheets")
REGISTRY = CONFIG_DIRECTORY / "instances.json"
UNIT_DIRECTORY = Path("/etc/systemd/system")
APP_DIRECTORY = Path("/opt/messenger-worksheets/app")
ADMIN_DIRECTORY = Path("/opt/messenger-worksheets/admin")
SYSTEMCTL = "/usr/bin/systemctl"
SYSTEMD_ANALYZE = "/usr/bin/systemd-analyze"
MAX_REGISTRY_BYTES = 1024 * 1024
OPERATIONS = ("status", "start", "stop", "restart", "enable", "check", "verify", "legacy-layout")


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    """Отклонить повторяющиеся JSON-ключи вместо молчаливого выбора последнего.

    Содержимое ключа или значения в ошибку не переносится. Проверка нужна
    для однозначного прочтения одного опубликованного реестра.
    """
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate instance registry key")
        result[key] = value
    return result


def _parent_directory(path: Path) -> int:
    """Открыть родителя реестра без следования симлинкам по всем компонентам.

    Путь фиксирован приложением; относительные пути и ``..`` запрещены.
    Возвращаемый дескриптор обязан закрыть вызывающий код. Каталоги и файлы
    этот метод не создаёт и их права не меняет.
    """
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("invalid instance registry path")
    descriptor = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for component in path.parent.parts[1:]:
            child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _file_identity(metadata) -> tuple:
    """Выбрать свойства файла для проверки изменения во время чтения.

    Владелец и права проверяются отдельно до чтения. Размер, inode и времена
    обнаруживают замену или изменение опубликованной конфигурации.
    """
    return (metadata.st_dev, metadata.st_ino, metadata.st_mode,
            metadata.st_nlink, metadata.st_size, metadata.st_mtime_ns, metadata.st_ctime_ns)


def read_registry(path: Path | None = None) -> dict:
    """Прочитать ограниченный root-owned JSON-реестр и проверить всю схему.

    Допускается обычный односсылочный файл до одного МиБ, принадлежащий
    root и недоступный для записи группе и остальным. Симлинки во всех
    компонентах запрещены; специальные файлы не открываются с ожиданием.
    Состояние до и после чтения сверяется с объектом под исходным именем.

    Параметр ``path`` предназначен для программного переиспользования и
    тестов; CLI не позволяет передать произвольный путь. Функция ничего
    не записывает и не возвращает содержимое файлов окружения.
    """
    selected = REGISTRY if path is None else Path(path)
    parent = _parent_directory(selected)
    descriptor = None
    try:
        descriptor = os.open(selected.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        before = os.fstat(descriptor)
        if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_uid != 0
                or before.st_mode & 0o022 or not 0 < before.st_size <= MAX_REGISTRY_BYTES):
            raise ValueError("unsafe instance registry")
        chunks, total = [], 0
        while True:
            chunk = os.read(descriptor, min(64 * 1024, MAX_REGISTRY_BYTES - total + 1))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > MAX_REGISTRY_BYTES:
                raise ValueError("instance registry exceeds size limit")
        after = os.fstat(descriptor)
        current = os.stat(selected.name, dir_fd=parent, follow_symlinks=False)
        if (_file_identity(before) != _file_identity(after)
                or _file_identity(after) != _file_identity(current) or total != before.st_size):
            raise ValueError("instance registry changed while reading")
        value = json.loads(b"".join(chunks), object_pairs_hook=_unique_object)
        return validate_registry(value)
    finally:
        if descriptor is not None:
            os.close(descriptor)
        os.close(parent)


def command_environment(*, python: bool = False) -> dict[str, str]:
    """Создать минимальное окружение системной или Python-проверки.

    Окружение оператора, токены и переменные загрузки библиотек не
    наследуются. Для проверочного Python-скрипта добавляется только
    фиксированный каталог установленного приложения.
    """
    environment = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8", "SYSTEMD_COLORS": "0"}
    if python:
        environment["PYTHONPATH"] = str(APP_DIRECTORY)
    return environment


def systemctl(*arguments: str, check: bool = True) -> subprocess.CompletedProcess:
    """Запустить фиксированный systemctl со структурированными аргументами.

    Shell не используется; вызывающие функции строят имена только из
    проверенного реестра и констант. Таймаут ограничивает зависание
    административной команды. Ошибка передаётся до публичного обработчика.
    """
    return subprocess.run([SYSTEMCTL, *arguments], check=check, timeout=120,
                          env=command_environment())


def current_units(registry: dict) -> tuple[str, ...]:
    """Вернуть отдельный gateway-unit для каждого подтверждённого экземпляра."""
    return tuple(f"worksheet-gateway-{row['name']}.service" for row in registry["instances"])


def retired_units(registry: dict) -> tuple[str, ...]:
    """Вернуть прежние управляемые и несовместимые bootstrap-службы.

    Общий старый gateway и зарезервированный local-user больше не должны
    читать те же чаты после перехода к именованным экземплярам. Их данные
    не удаляются; эти имена нельзя назначить новому экземпляру.
    """
    units = [f"worksheet-gateway-{name}.service" for name in registry["retired"]]
    units.extend(("worksheet-gateway.service", "worksheet-gateway-local-user.service"))
    return tuple(dict.fromkeys(units))


def disable_retired(registry: dict) -> None:
    """Остановить и отключить только прежние перечисленные gateway-службы.

    Отсутствующий unit допустим, если systemd явно подтверждает not-found.
    Иная ошибка не игнорируется: новый экземпляр нельзя считать активным,
    пока прежний polling-процесс может продолжать работу.
    """
    for unit in retired_units(registry):
        result = systemctl("disable", "--now", unit, check=False)
        if result.returncode:
            state = subprocess.run(
                [SYSTEMCTL, "show", unit, "-p", "LoadState", "--value"], check=True,
                capture_output=True, text=True, timeout=20, env=command_environment(),
            )
            if state.stdout.strip() != "not-found":
                raise subprocess.CalledProcessError(result.returncode, [SYSTEMCTL, "disable", "--now", unit])


def manage(operation: str, registry: dict) -> None:
    """Выполнить одну ограниченную операцию над проверенным набором экземпляров.

    Новые команды не принимают пользовательские unit или пути. Удалённые
    из конфигурации gateways отключаются без удаления env, SQLite и файлов.
    ``restart`` сначала прекращает polling, затем перезапускает общие нужные
    workers и возвращает gateways. При ошибке делается попытка вернуть их,
    но исходная ошибка не скрывается.
    """
    if operation not in OPERATIONS:
        raise ValueError("unsupported instance operation")
    registry = validate_registry(registry)
    if operation == "legacy-layout":
        layout = {(row["name"], row["mode"]) for row in registry["instances"]}
        if layout != {("api", "api"), ("sandbox-admin", "codex")}:
            raise ValueError("legacy operations require the original instance layout")
        return
    gateways = current_units(registry)
    workers = workers_for_registry(registry)
    if operation == "status":
        for row in registry["instances"]:
            print(f"instance={row['name']} mode={row['mode']} unit=worksheet-gateway-{row['name']}.service", flush=True)
        units = tuple(dict.fromkeys((*workers, *gateways, *retired_units(registry))))
        systemctl("show", *units, "-p", "Id", "-p", "LoadState", "-p", "ActiveState",
                  "-p", "SubState", "-p", "UnitFileState", "-p", "NRestarts", "--no-pager")
    elif operation == "stop":
        systemctl("stop", *gateways)
        disable_retired(registry)
    elif operation == "start":
        disable_retired(registry)
        systemctl("start", *workers)
        systemctl("start", *gateways)
    elif operation == "restart":
        retired_stopped = False
        try:
            systemctl("stop", *gateways)
            disable_retired(registry)
            retired_stopped = True
            systemctl("restart", *workers)
            systemctl("start", *gateways)
        except (OSError, subprocess.SubprocessError):
            if retired_stopped:
                try:
                    restored = systemctl("start", *gateways, check=False)
                    if restored.returncode:
                        print("instance_gateway_restore_failed", file=sys.stderr)
                except (OSError, subprocess.SubprocessError):
                    print("instance_gateway_restore_failed", file=sys.stderr)
            raise
    elif operation == "enable":
        disable_retired(registry)
        if "worksheet-worker.service" not in workers:
            systemctl("disable", "worksheet-worker.service")
        systemctl("enable", *workers, *gateways)
    elif operation == "check":
        for row in registry["instances"]:
            subprocess.run(
                [sys.executable, str(ADMIN_DIRECTORY / "check_messenger.py"),
                 "--environment-file", str(CONFIG_DIRECTORY / f"gateway-{row['name']}.env"),
                 "--backend", "cleanroom", "--expected-chat-id", row["chat_id"],
                 "--expected-instance-mode", row["mode"]],
                check=True, timeout=120, env=command_environment(python=True),
            )
    elif operation == "verify":
        subprocess.run(
            [SYSTEMD_ANALYZE, "verify", *(str(UNIT_DIRECTORY / unit) for unit in (*gateways, *workers))],
            check=True, timeout=120, env=command_environment(),
        )


def main() -> int:
    """Проверить root, прочитать фиксированный реестр и выполнить выбранную операцию.

    CLI не принимает пути, имена экземпляров или дополнительные аргументы.
    Сырые исключения и значения конфигурации не печатаются: ошибка содержит
    только название проверенной операции и класс причины. Ненулевой код
    возврата не позволяет helper объявить административное действие успешным.
    """
    if os.geteuid() != 0:
        print("Run the instance manager with sudo.", file=sys.stderr)
        return 64
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=OPERATIONS)
    arguments = parser.parse_args()
    try:
        manage(arguments.operation, read_registry())
    except (ValueError, TypeError, OSError, subprocess.SubprocessError) as error:
        print(f"instance_manager_failed operation={arguments.operation} category={type(error).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
