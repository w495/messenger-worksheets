#!/usr/bin/env python3
"""Настроить независимые экземпляры: один чат и явный режим на каждый."""

from __future__ import annotations

import argparse
import hmac
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import stat
from tempfile import NamedTemporaryFile
import tomllib
import uuid

from messenger_worksheets.instance_config import (
    MAX_REGISTRY_BYTES, SKILLS_ROOT, InstanceSpec, build_registry, parse_instances,
    render_gateway_unit, serialize_registry, validate_registry,
)


ETC = Path("/etc/messenger-worksheets")
UNIT_DIRECTORY = Path("/etc/systemd/system")
EFFORTS = {"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"}


def read_env(path: Path) -> dict[str, str]:
    """Прочитать env как данные без shell-интерпретации.

    Параметры:
        path: Root-owned конфигурация существующего instance.

    Результат:
        Словарь всех строк ``KEY=VALUE`` для последующей контролируемой записи.

    Инварианты безопасности:
        Значения не печатаются и не исполняются.
    """
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1 or metadata.st_size > 1024 * 1024:
            raise ValueError("invalid environment file")
        payload = stream.read(1024 * 1024 + 1)
    if len(payload) > 1024 * 1024:
        raise ValueError("environment file exceeds size limit")
    values: dict[str, str] = {}
    for line in payload.decode("utf-8").splitlines():
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if separator:
            values[key] = value
    return values


def read_token_file(path: Path, owner_name: str) -> str:
    """Безопасно прочитать небольшой OAuth-файл с проверкой владельца и mode.

    Параметры:
        path: Абсолютный путь к regular-файлу без symlink.
        owner_name: Единственный допустимый непривилегированный владелец.

    Результат:
        Непустой OAuth без пробельных символов.

    Исключения:
        Отклоняет неверный путь, тип, размер, владельца, права или содержимое.

    Инварианты безопасности:
        Принимается только root либо заданный owner и отсутствуют group/other bits.
    """
    if not path.is_absolute() or path.is_symlink():
        raise ValueError("token_file must be an absolute regular file, not a symlink")
    metadata = path.stat()
    if not stat.S_ISREG(metadata.st_mode) or not 0 < metadata.st_size <= 4096:
        raise ValueError("token_file has an invalid type or size")
    allowed_owners = {0, pwd.getpwnam(owner_name).pw_uid}
    if metadata.st_uid not in allowed_owners or metadata.st_mode & 0o077:
        raise ValueError("token_file must be owned by root/operator and have mode 0600")
    token = path.read_text(encoding="utf-8").strip()
    if not token or any(char.isspace() for char in token):
        raise ValueError("token_file contains an invalid OAuth value")
    return token


def write_env(path: Path, values: dict[str, str]) -> None:
    """Атомарно записать root-owned env с mode 0600.

    Параметры:
        path: Целевой файл конфигурации.
        values: Проверенные ключи и значения без переводов строк.

    Исключения:
        Отклоняет пустой ключ и CR/LF-инъекцию в значениях.

    Побочные эффекты:
        Создаёт временный файл рядом с целью, меняет owner/mode и делает rename.

    Инварианты безопасности:
        Частично записанный env никогда не публикуется под целевым именем.
    """
    validate_environment(values)
    atomic_text(path, "".join(f"{key}={value}\n" for key, value in values.items()), 0o600)


def canonical_chat(value: object) -> str:
    """Проверить внешний chat id как канонический ``0/0/<UUID>``.

    Параметры:
        value: Недоверенное значение из invite response.

    Результат:
        Исходная строка после строгой UUID-проверки.

    Исключения:
        ``ValueError`` для любого иного формата.
    """
    if not isinstance(value, str) or not value.startswith("0/0/"):
        raise ValueError("invite did not resolve to a canonical group chat")
    if str(uuid.UUID(value[4:])) != value[4:]:
        raise ValueError("invite returned an invalid group chat identifier")
    return value


def chat_id_from_result(result: dict) -> str:
    """Извлечь канонический chat id из нормализованного invite result.

    Параметры:
        result: Ответ ``resolve_invite`` выбранного backend.

    Результат:
        Проверенный id найденного группового чата.

    Исключения:
        Отклоняет ненайденный invite, неизвестный shape и некорректный UUID.
    """
    if not isinstance(result, dict):
        raise ValueError("Messenger invite returned an invalid response")
    chat = result.get("chat")
    if not result.get("found") or not isinstance(chat, dict):
        raise ValueError("Messenger invite was not found")
    for key in ("chat_id", "ChatId", "id"):
        if key in chat:
            return canonical_chat(chat[key])
    raise ValueError("Messenger invite did not return chat_id")


def native_codex() -> str:
    """Найти единственный executable нативного Codex в установленном package.

    Результат:
        Абсолютный путь к исполняемому vendor binary.

    Исключения:
        ``RuntimeError`` при отсутствии либо неоднозначности кандидатов.

    Инварианты безопасности:
        Поиск ограничен фиксированным системным каталогом ``@openai/codex``.
    """
    package = Path("/usr/local/lib/node_modules/@openai/codex")
    candidates = sorted(package.glob("node_modules/@openai/codex-*/vendor/*/bin/codex"))
    executable = [path for path in candidates if path.is_file() and os.access(path, os.X_OK)]
    if len(executable) != 1:
        raise RuntimeError("expected exactly one native Codex binary")
    return str(executable[0])


def local_user_profile() -> tuple[str, str]:
    """Прочитать безопасную проекцию model/effort пользовательского Codex config.

    Результат:
        Пара ``(model, reasoning_effort)`` после allowlist-валидации.

    Исключения:
        Отклоняет неизвестный model id или effort вместо передачи свободного TOML.

    Инварианты безопасности:
        Из config не извлекаются provider credentials и произвольные команды.
    """
    config_path = Path("/home/w495/.codex/config.toml")
    config = tomllib.loads(config_path.read_text(encoding="utf-8"))
    model = config.get("model")
    effort = config.get("model_reasoning_effort")
    if not isinstance(model, str) or not model.startswith("gpt-") \
            or not all(char.isalnum() or char in "._-" for char in model):
        raise ValueError("local Codex config has an invalid model")
    if effort not in {"low", "medium", "high", "xhigh", "max", "ultra"}:
        raise ValueError("local Codex config has an invalid reasoning effort")
    return model, effort


def read_optional_env(path: Path) -> dict[str, str]:
    """Прочитать существующий профиль без предположения о выбранном режиме.

    Отсутствующий файл означает новый профиль. Ошибки доступа и повреждённый
    путь не превращаются в пустой конфиг. Значения не исполняются и не
    печатаются; метод нужен также для установки только одного Codex-чата.
    """
    try:
        return read_env(path)
    except FileNotFoundError:
        return {}


def read_registry(path: Path) -> dict | None:
    """Прочитать ограниченный реестр прежних экземпляров без сетевых вызовов.

    Реестр содержит только имена, режимы и chat ID. Симлинки, специальные
    файлы, чрезмерный размер и неизвестная схема приводят к отказу до записи
    нового deployment. Отсутствие файла означает первую установку.
    """
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(descriptor, "rb") as stream:
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1 or metadata.st_size > MAX_REGISTRY_BYTES:
            raise ValueError("invalid instance registry file")
        data = stream.read(MAX_REGISTRY_BYTES + 1)
    if len(data) > MAX_REGISTRY_BYTES:
        raise ValueError("instance registry exceeds size limit")
    return validate_registry(json.loads(data))


def validate_environment(values: dict[str, str]) -> None:
    """Проверить весь env до создания первого временного файла.

    Ключи ограничены синтаксисом переменных окружения, значения — строками
    без CR/LF. Ошибка не цитирует потенциальный секрет. Конфигурация остаётся
    данными: shell-подстановка и исполнение не выполняются.
    """
    for key, value in values.items():
        if (not isinstance(key, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]*", key)
                or not isinstance(value, str) or "\n" in value or "\r" in value):
            raise ValueError("invalid environment value")


def atomic_text(path: Path, text: str, mode: int) -> None:
    """Атомарно записать root-owned текст внутри фиксированного deployment-пути.

    Родительские каталоги не должны быть симлинками. Временный файл создаётся
    рядом с целью, получает заданный mode и root owner до rename. Симлинк
    самого целевого файла не разыменовывается; временная копия удаляется и
    при ошибке записи. Пользовательские имена предварительно проверяет
    InstanceSpec, произвольные пути из JSON сюда не передаются.
    """
    if any(ancestor.is_symlink() for ancestor in (path.parent, *path.parent.parents)):
        raise ValueError("deployment parent cannot be a symlink")
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            os.fchmod(stream.fileno(), mode)
            os.fchown(stream.fileno(), 0, 0)
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def write_unit(path: Path, text: str) -> None:
    """Установить один сгенерированный systemd unit с правами root:root 0644."""
    atomic_text(path, text, 0o644)


def write_registry(path: Path, registry: dict) -> None:
    """Опубликовать проверенный реестр последним, без секретов и приглашений.

    Файл имеет права root:root 0600. Пока env или units не записаны успешно,
    вызывающий код не выполняет этот шаг и прежний реестр остаётся на месте.
    """
    atomic_text(path, serialize_registry(registry), 0o600)


def transport_token(existing: dict[str, str], fallback: dict[str, str], used: list[str]) -> str:
    """Сохранить прежний корректный transport token либо создать новый.

    Worker-профиль имеет приоритет над совместимым старым gateway. Пустое
    отсутствующее значение заменяется криптостойким токеном; повреждённый
    или уже используемый другим профилем секрет вызывает явный отказ,
    а не незаметную ротацию. Секреты не включаются в ошибки.
    """
    token = existing.get("WORKSHEET_CODEX_TRANSPORT_TOKEN") or fallback.get("WORKSHEET_CODEX_TRANSPORT_TOKEN")
    if token is None or token == "":
        token = secrets.token_hex(32)
    if not isinstance(token, str) or len(token) < 32 or any(char.isspace() for char in token):
        raise ValueError("invalid existing transport token")
    if any(hmac.compare_digest(token, previous) for previous in used):
        raise ValueError("worker profiles must use distinct transport tokens")
    used.append(token)
    return token


def worker_profile(
    existing: dict[str, str], *, provider: str, token: str, binary: str,
    model: str, effort: str, port: str, directory: str,
) -> dict[str, str]:
    """Построить worker env, сохранив модель и effort существующего профиля.

    Provider, loopback-порт, TLS-пути и полученный transport token задаёт
    deployment. Операторские модель и уровень не возвращаются к дефолту
    при каждом обновлении. Прочие прежние поля сохраняются как данные;
    весь результат проверяется до записи.
    """
    values = dict(existing)
    values.pop("WORKSHEET_SKILLS_ROOT", None)
    values.setdefault("WORKSHEET_CODEX_MODEL", model)
    values.setdefault("WORKSHEET_CODEX_REASONING_EFFORT", effort)
    if (not isinstance(values["WORKSHEET_CODEX_MODEL"], str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", values["WORKSHEET_CODEX_MODEL"])
            or not isinstance(values["WORKSHEET_CODEX_REASONING_EFFORT"], str)
            or values["WORKSHEET_CODEX_REASONING_EFFORT"] not in EFFORTS):
        raise ValueError("invalid existing worker model or effort")
    values.update({
        "WORKSHEET_CODEX_PROVIDER": provider,
        "WORKSHEET_CODEX_BINARY": binary,
        "WORKSHEET_CODEX_TASK_TIMEOUT": "1800",
        "WORKSHEET_CODEX_CHAT_TIMEOUT": "1800",
        "WORKSHEET_CODEX_MAX_CONCURRENT_JOBS": "4",
        "WORKSHEET_CODEX_LISTEN": "127.0.0.1",
        "WORKSHEET_CODEX_PORT": port,
        "WORKSHEET_CODEX_TLS_CERT": str(ETC / directory / "server.crt"),
        "WORKSHEET_CODEX_TLS_KEY": str(ETC / directory / "server.key"),
        "WORKSHEET_CODEX_TRANSPORT_TOKEN": token,
    })
    if provider in {"sandbox_admin", "local_user"}:
        values.setdefault("WORKSHEET_ENABLE_IMAGE_GENERATION", "true")
    validate_environment(values)
    return values


def validate_bot(config: dict, specs: tuple[InstanceSpec, ...]) -> dict | None:
    """Проверить необязательный экспериментальный Team-бот до любых записей.

    Совместимый бот требует ровно api/api и sandbox-admin/codex. Его
    команды переключения обслуживают эти фиксированные службы; другие
    имена могли бы оставить второй polling-процесс того же чата.
    В обычной одиночной установке объект bot не нужен и токен не читается.
    """
    bot = config.get("bot")
    if bot is None:
        return None
    if (not isinstance(bot, dict) or not isinstance(bot.get("expected_name"), str)
            or not isinstance(bot.get("token_file"), str)
            or bot.get("auth_scheme", "OAuth") not in {"OAuth", "OAuthTeam"}
            or not isinstance(bot.get("base_url", ""), str)
            or (bot.get("organization_id") is not None
                and (type(bot["organization_id"]) is not int or bot["organization_id"] <= 0))):
        raise ValueError("invalid Team bot configuration")
    name = bot["expected_name"].strip()
    if not name or len(name) > 100 or any(ord(char) < 32 or ord(char) == 127 for char in name):
        raise ValueError("invalid Team bot display name")
    if len(specs) != 2 or sorted(spec.mode for spec in specs) != ["api", "codex"]:
        raise ValueError("Team bot requires one api and one codex instance")
    if {spec.name: spec.mode for spec in specs} != {"api": "api", "sandbox-admin": "codex"}:
        raise ValueError("Team bot requires the compatible api/sandbox-admin layout")
    return {**bot, "expected_name": name}


def build_plan(
    config: dict, resolved: dict[str, str], existing: dict[str, dict[str, str]], *,
    messenger_token: str, binary: str, native_profile: tuple[str, str],
    previous_registry: dict | None = None, bot_token: str | None = None,
) -> dict:
    """Собрать проверенный план env, units и registry без записи и сети.

    existing индексируется фиксированными basename профилей. Для нового
    режима Codex не требуется API key или второй чат. Переключение mode
    сохраняет имя экземпляра и StateDirectory; перепривязка того же имени
    к другому chat ID отклоняется, чтобы не смешать историю.

    Все конфигурационные ошибки, коллизии токенов, неверные источники и
    неполный экспериментальный bot обнаруживаются до первого write.
    """
    specs = parse_instances(config)
    expected_email = config.get("expected_email")
    if (not isinstance(expected_email, str) or "@" not in expected_email
            or len(expected_email) > 254 or any(char in expected_email for char in "\r\n")):
        raise ValueError("invalid expected Messenger email")
    if config.get("messenger_backend", "cleanroom") != "cleanroom":
        raise ValueError("messenger_backend must be cleanroom")
    if not isinstance(messenger_token, str) or not messenger_token or any(char.isspace() for char in messenger_token):
        raise ValueError("invalid Messenger OAuth")
    bot = validate_bot(config, specs)
    registry = build_registry(specs, resolved, previous_registry)
    # Размер проверяется до первой записи env/unit, чтобы созданный реестр
    # затем мог прочитать административный менеджер с тем же лимитом.
    serialize_registry(registry)
    previous_chats = {row["name"]: row["chat_id"] for row in previous_registry["instances"]} if previous_registry is not None else {}
    for spec in specs:
        old_chat = existing.get(spec.env_name, {}).get("WORKSHEET_MESSENGER_CHAT_ID") or previous_chats.get(spec.name)
        if old_chat is not None and old_chat != resolved[spec.name]:
            raise ValueError("existing instance is bound to another chat; use a new name")
    api_needed = any(spec.mode == "api" for spec in specs)
    api_existing = existing.get("worker.env", {})
    if api_needed:
        api_key = api_existing.get("WORKSHEET_CODEX_API_KEY")
        if not isinstance(api_key, str) or not api_key or any(char.isspace() for char in api_key):
            raise ValueError("api mode requires a configured OpenAI API key")
    envs, used = {}, []
    api_token = None
    if api_needed:
        api_token = transport_token(api_existing, existing.get("gateway.env", {}), used)
    elif api_existing.get("WORKSHEET_CODEX_TRANSPORT_TOKEN"):
        # Неиспользуемый API-профиль не переписывается, но новый native
        # профиль также не должен случайно получить его прежний секрет.
        transport_token(api_existing, {}, used)
    native_existing = existing.get("worker-sandbox-admin.env", {})
    native_token = transport_token(native_existing, existing.get("gateway-sandbox-admin.env", {}), used)
    native_model, native_effort = native_profile
    envs["worker-sandbox-admin.env"] = worker_profile(
        native_existing, provider="sandbox_admin", token=native_token, binary=binary,
        model=native_model, effort=native_effort, port="8445", directory="sandbox-admin",
    )
    if api_needed:
        envs["worker.env"] = worker_profile(
            api_existing, provider="responses_direct", token=api_token, binary=binary,
            model="gpt-5.3-codex", effort="high", port="8443", directory="worker",
        )
    common = {
        "WORKSHEET_SKILLS_ROOT": SKILLS_ROOT,
        "WORKSHEET_MESSENGER_BACKEND": "cleanroom",
        "WORKSHEET_MESSENGER_TOKEN": messenger_token,
        "WORKSHEET_MESSENGER_EMAIL": expected_email.strip().casefold(),
        "WORKSHEET_REPLY_IN_THREADS": "true",
        "WORKSHEET_ALLOW_TASKS_FROM_ANY_PARTICIPANT": "true",
        "WORKSHEET_CODEX_TASK_RPC_TIMEOUT": "1860",
        "WORKSHEET_CODEX_CHAT_RPC_TIMEOUT": "1860",
    }
    native_route = {
        "WORKSHEET_CODEX_WORKER_URL": "https://127.0.0.1:8445/v1/codex-worksheet-jobs",
        "WORKSHEET_CODEX_WORKER_CA": str(ETC / "ca-sandbox-admin.crt"),
        "WORKSHEET_CODEX_TRANSPORT_TOKEN": native_token,
    }
    for spec in specs:
        values = {
            **common, **native_route,
            "WORKSHEET_INSTANCE_NAME": spec.name,
            "WORKSHEET_INSTANCE_MODE": spec.mode,
            "WORKSHEET_MESSENGER_CHAT_ID": resolved[spec.name],
        }
        if spec.mode == "api":
            values.update({
                "WORKSHEET_CODEX_WORKER_URL": "https://127.0.0.1:8443/v1/codex-worksheet-jobs",
                "WORKSHEET_CODEX_WORKER_CA": str(ETC / "ca-api.crt"),
                "WORKSHEET_CODEX_TRANSPORT_TOKEN": api_token,
                "WORKSHEET_TASK_WORKER_URL": native_route["WORKSHEET_CODEX_WORKER_URL"],
                "WORKSHEET_TASK_WORKER_CA": native_route["WORKSHEET_CODEX_WORKER_CA"],
                "WORKSHEET_TASK_WORKER_TRANSPORT_TOKEN": native_token,
            })
        envs[spec.env_name] = values
    legacy_local = "local_user" in config["instances"]
    local_existing = existing.get("worker-local-user.env", {})
    if legacy_local or local_existing:
        local_token = transport_token(local_existing, existing.get("gateway-local-user.env", {}), used)
        envs["worker-local-user.env"] = worker_profile(
            local_existing, provider="local_user", token=local_token, binary=binary,
            model=native_model, effort=native_effort, port="8444", directory="local-user",
        )
        local_spec = next((spec for spec in specs if spec.name == "sandbox-admin"), None)
        if local_spec is not None:
            envs["gateway-local-user.env"] = {
                **common,
                "WORKSHEET_MESSENGER_CHAT_ID": resolved[local_spec.name],
                "WORKSHEET_CODEX_WORKER_URL": "https://127.0.0.1:8444/v1/codex-worksheet-jobs",
                "WORKSHEET_CODEX_WORKER_CA": str(ETC / "ca-local-user.crt"),
                "WORKSHEET_CODEX_TRANSPORT_TOKEN": local_token,
            }
    if bot is not None:
        if not bot_token or any(char.isspace() for char in bot_token):
            raise ValueError("Team bot requires a configured token")
        api_name = next(spec.name for spec in specs if spec.mode == "api")
        codex_name = next(spec.name for spec in specs if spec.mode == "codex")
        envs["gateway-bot.env"] = {
            "WORKSHEET_CODEX_TASK_RPC_TIMEOUT": "1860",
            "WORKSHEET_CODEX_CHAT_RPC_TIMEOUT": "1860",
            "WORKSHEET_BOT_TOKEN": bot_token,
            "WORKSHEET_BOT_AUTH_SCHEME": bot.get("auth_scheme", "OAuth"),
            "WORKSHEET_BOT_BASE_URL": bot.get("base_url", "https://botapi.messenger.yandex.net/bot/v1/"),
            "WORKSHEET_BOT_EXPECTED_NAME": bot["expected_name"],
            "WORKSHEET_BOT_API_CHAT_ID": resolved[api_name],
            "WORKSHEET_BOT_SANDBOX_CHAT_ID": resolved[codex_name],
            "WORKSHEET_BOT_API_WORKER_URL": "https://127.0.0.1:8443/v1/codex-worksheet-jobs",
            "WORKSHEET_BOT_API_WORKER_TOKEN": api_token,
            "WORKSHEET_BOT_API_WORKER_CA": str(ETC / "ca-api.crt"),
            "WORKSHEET_BOT_API_TASK_URL": native_route["WORKSHEET_CODEX_WORKER_URL"],
            "WORKSHEET_BOT_API_TASK_TOKEN": native_token,
            "WORKSHEET_BOT_API_TASK_CA": native_route["WORKSHEET_CODEX_WORKER_CA"],
            "WORKSHEET_BOT_SANDBOX_WORKER_URL": native_route["WORKSHEET_CODEX_WORKER_URL"],
            "WORKSHEET_BOT_SANDBOX_WORKER_TOKEN": native_token,
            "WORKSHEET_BOT_SANDBOX_WORKER_CA": native_route["WORKSHEET_CODEX_WORKER_CA"],
            "WORKSHEET_ALLOW_TASKS_FROM_ANY_PARTICIPANT": "true",
            "WORKSHEET_REPLY_IN_THREADS": "true",
            **({"WORKSHEET_BOT_EXPECTED_ORGANIZATION_ID": str(bot["organization_id"])}
               if bot.get("organization_id") is not None else {}),
        }
    for values in envs.values():
        validate_environment(values)
    units = {spec.unit_name: render_gateway_unit(spec) for spec in specs}
    return {"envs": envs, "units": units, "registry": registry}


def provision(config: dict) -> dict:
    """Проверить аккаунт и все чаты, затем опубликовать готовый deployment-план.

    До первой записи разрешаются все приглашения, проверяются прежний реестр,
    привязки имён к чатам, токены worker и необязательного бота. Env-файлы
    записываются с 0600, units — с 0644, реестр публикуется последним. Метод
    не запускает и не останавливает службы и не удаляет прежние данные.
    """
    specs = parse_instances(config)
    expected_email = config.get("expected_email")
    if not isinstance(expected_email, str) or "@" not in expected_email:
        raise ValueError("invalid expected Messenger email")
    if config.get("messenger_backend", "cleanroom") != "cleanroom":
        raise ValueError("messenger_backend must be cleanroom")
    bot = validate_bot(config, specs)
    filenames = {"gateway.env", "worker.env", "worker-sandbox-admin.env", "worker-local-user.env",
                 "gateway-api.env", "gateway-sandbox-admin.env", "gateway-local-user.env", *(spec.env_name for spec in specs)}
    existing = {name: read_optional_env(ETC / name) for name in sorted(filenames)}
    previous = read_registry(ETC / "instances.json")
    if previous is None:
        old_rows = []
        for name, mode in (("api", "api"), ("sandbox-admin", "codex")):
            old_chat = existing.get(f"gateway-{name}.env", {}).get("WORKSHEET_MESSENGER_CHAT_ID")
            if old_chat is not None:
                old_rows.append({"name": name, "mode": mode, "chat_id": canonical_chat(old_chat)})
        if old_rows:
            previous = validate_registry({"version": 1, "instances": old_rows, "retired": []})
    token_file = config.get("token_file")
    if token_file is not None:
        if not isinstance(token_file, str):
            raise ValueError("token_file must be a path string")
        messenger_token = read_token_file(Path(token_file), "w495")
    else:
        messenger_token = existing["gateway.env"].get("WORKSHEET_MESSENGER_TOKEN", "")
    bot_token = read_token_file(Path(bot["token_file"]), "w495") if bot is not None else None
    native_existing = existing["worker-sandbox-admin.env"]
    if native_existing.get("WORKSHEET_CODEX_MODEL") and native_existing.get("WORKSHEET_CODEX_REASONING_EFFORT"):
        native_profile = (native_existing["WORKSHEET_CODEX_MODEL"], native_existing["WORKSHEET_CODEX_REASONING_EFFORT"])
    else:
        native_profile = local_user_profile()
    binary = native_codex()
    from messenger_user_client import MessengerUserClient
    messenger = MessengerUserClient(
        messenger_token, account="personal", expected_email=expected_email,
        enforce_account_class=False, timeout=12,
    )
    messenger.identity()
    resolved = {spec.name: chat_id_from_result(messenger.resolve_invite(spec.invite)) for spec in specs}
    plan = build_plan(
        config, resolved, existing, messenger_token=messenger_token, binary=binary,
        native_profile=native_profile, previous_registry=previous, bot_token=bot_token,
    )
    for name, values in plan["envs"].items():
        write_env(ETC / name, values)
    for name, text in plan["units"].items():
        write_unit(UNIT_DIRECTORY / name, text)
    write_registry(ETC / "instances.json", plan["registry"])
    for row in plan["registry"]["instances"]:
        print(f"configured_instance={row['name']} mode={row['mode']} chat_id={row['chat_id']}")
    return plan


def main() -> None:
    """Установить один или несколько независимо настроенных экземпляров сервиса.

    Root-права проверяются до чтения конфигурации с путями к OAuth. Значения
    секретов не печатаются. Режимы и имена берутся только из проверенной
    модели экземпляров; одноимённые службы и история сохраняют прежние пути.
    """
    if os.geteuid() != 0:
        raise SystemExit("Run instance provisioning with sudo.")
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args()
    provision(json.loads(args.config.read_text(encoding="utf-8")))


if __name__ == "__main__":
    main()
