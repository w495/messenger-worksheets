"""Проверить экземпляры сервиса и описать их systemd-службы без ввода-вывода.

Один экземпляр обслуживает ровно один чат. Его имя определяет файлы
конфигурации и состояния, а режим — маршрут обычных ответов. Разрешение
приглашений, чтение токенов, запись файлов и запуск служб выполняет
развёртывающий код после проверки этой модели.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
import uuid


MAX_REGISTRY_BYTES = 1024 * 1024
MAX_RETIRED = 4096
NAME_PATTERN = re.compile(r"[a-z][a-z0-9-]{0,31}\Z", re.ASCII)
MODES = frozenset({"api", "codex"})
RESERVED_NAMES = frozenset({"bot", "local-user"})
API_WORKER = "worksheet-worker.service"
CODEX_WORKER = "worksheet-worker-sandbox-admin.service"
SKILLS_ROOT = "/var/lib/messenger-worksheets-skills"


def _name(value: object) -> str:
    """Проверить имя экземпляра до использования в имени unit или каталога.

    Допускает до 32 строчных ASCII-символов, цифры и дефис; первый символ
    должен быть буквой. Имена существующих отдельных bot/local-user служб
    зарезервированы. Некорректное значение вызывает ``ValueError`` без
    копирования исходного ввода в сообщение ошибки.
    """
    if (not isinstance(value, str) or not NAME_PATTERN.fullmatch(value)
            or value in RESERVED_NAMES):
        raise ValueError("invalid or reserved instance name")
    return value


def _mode(value: object) -> str:
    """Принять один из двух явных режимов, не выводя неизвестное значение.

    ``api`` использует API-worker для обычных ответов и Codex для задач;
    ``codex`` передаёт Codex все запросы. Иные типы и строки отклоняются.
    """
    if not isinstance(value, str) or value not in MODES:
        raise ValueError("invalid instance mode")
    return value


def _chat_id(value: object) -> str:
    """Принять канонический групповой chat ID формата ``0/0/<UUID>``.

    Идентификатор проверяется по компонентам, без сетевого разрешения.
    Не допускаются дополнительные сегменты, uppercase, сокращённая запись
    UUID или объекты иных типов. Ошибка не раскрывает проверяемое значение.
    """
    if not isinstance(value, str) or not value.startswith("0/0/"):
        raise ValueError("invalid instance chat identifier")
    try:
        canonical = str(uuid.UUID(value[4:]))
    except (ValueError, AttributeError) as error:
        raise ValueError("invalid instance chat identifier") from error
    if canonical != value[4:]:
        raise ValueError("invalid instance chat identifier")
    return value


@dataclass(frozen=True)
class InstanceSpec:
    """Содержать проверенные имя, режим и приглашение одного экземпляра."""

    name: str
    mode: str
    invite: str

    def __post_init__(self) -> None:
        """Проверить также прямое создание объекта, минуя JSON-нормализатор.

        Приглашение остаётся непрозрачной строкой для последующего
        разрешения: оно не становится частью systemd unit или registry.
        Пустые строки, CR/LF и значения длиннее 4096 символов запрещены.
        Пробелы по краям не обрезаются, чтобы сохранить заданный источник.
        """
        _name(self.name)
        _mode(self.mode)
        if (not isinstance(self.invite, str) or not self.invite.strip()
                or len(self.invite) > 4096 or "\r" in self.invite or "\n" in self.invite):
            raise ValueError("invalid instance invite")

    @property
    def unit_name(self) -> str:
        """Вернуть имя отдельной gateway-службы без смены production-путей."""
        return f"worksheet-gateway-{self.name}.service"

    @property
    def env_name(self) -> str:
        """Вернуть basename окружения; имя экземпляра не задаёт путь извне."""
        return f"gateway-{self.name}.env"

    @property
    def state_name(self) -> str:
        """Вернуть StateDirectory, сохраняемый при переключении режима."""
        return f"messenger-worksheets-gateway-{self.name}"


def parse_instances(config: dict) -> tuple[InstanceSpec, ...]:
    """Проверить непустой набор экземпляров и прежние короткие записи.

    Поле ``instances`` — словарь имён и объектов только с ``mode`` и
    ``invite``. Новому имени нужен явный режим. Для совместимости запись
    ``api`` без режима означает ``api/api``, а ``local_user`` без режима —
    ``sandbox-admin/codex``. Остальная конфигурация принадлежит вызывающему
    коду и здесь не изменяется.

    Возвращает неизменяемые спецификации в порядке входного словаря.
    Совпадение имён после нормализации, неизвестные поля и неверные типы
    вызывают ``ValueError`` до любых сетевых запросов или записи файлов.
    """
    if not isinstance(config, dict):
        raise ValueError("invalid instance configuration")
    entries = config.get("instances")
    if not isinstance(entries, dict) or not entries:
        raise ValueError("instance configuration must contain at least one instance")
    result, names = [], set()
    for configured_name, fields in entries.items():
        if (not isinstance(fields, dict) or "invite" not in fields
                or not fields.keys() <= {"mode", "invite"}):
            raise ValueError("invalid instance fields")
        name, mode = configured_name, fields.get("mode")
        if "mode" not in fields:
            if configured_name == "api":
                name, mode = "api", "api"
            elif configured_name == "local_user":
                name, mode = "sandbox-admin", "codex"
            else:
                raise ValueError("instance mode is required")
        spec = InstanceSpec(name, mode, fields["invite"])
        if spec.name in names:
            raise ValueError("duplicate normalized instance name")
        names.add(spec.name)
        result.append(spec)
    return tuple(result)


def render_gateway_unit(spec: InstanceSpec) -> str:
    """Построить обычный systemd unit по фиксированному безопасному шаблону.

    В текст подставляется только проверенное имя экземпляра. Приглашение,
    chat ID, токены и произвольные значения конфигурации сюда не попадают.
    Режим выбирает фиксированный набор worker-зависимостей; настройки
    изоляции совпадают с прежними gateway-службами. Для ``api`` и
    ``sandbox-admin`` сохраняются прежние EnvironmentFile и StateDirectory.
    """
    if not isinstance(spec, InstanceSpec):
        raise ValueError("invalid instance specification")
    _name(spec.name)
    _mode(spec.mode)
    workers = (API_WORKER, CODEX_WORKER) if spec.mode == "api" else (CODEX_WORKER,)
    dependencies = "network-online.target " + " ".join(workers)
    conflict = "Conflicts=worksheet-gateway-local-user.service\n" if spec.name == "sandbox-admin" else ""
    return (
        "[Unit]\n"
        f"Description=Messenger Worksheets Gateway ({spec.name})\n"
        f"After={dependencies}\n"
        f"Wants={dependencies}\n"
        f"{conflict}"
        "\n[Service]\n"
        "Type=simple\n"
        "User=worksheet-gateway\n"
        "Group=worksheet-gateway\n"
        "WorkingDirectory=/opt/messenger-worksheets/app\n"
        "Environment=PYTHONPATH=/opt/messenger-worksheets/app\n"
        f"Environment=HOME=/var/lib/{spec.state_name}\n"
        "Environment=PATH=/usr/local/bin:/usr/bin:/bin\n"
        "Environment=LANG=C.UTF-8\n"
        f"EnvironmentFile=/etc/messenger-worksheets/{spec.env_name}\n"
        "ExecStart=/opt/messenger-worksheets/venv/bin/python -m messenger_worksheets.cloud_gateway\n"
        "Restart=on-failure\n"
        "RestartSec=10s\n"
        "TimeoutStopSec=20s\n"
        "UMask=0077\n"
        f"StateDirectory={spec.state_name}\n"
        "StateDirectoryMode=0700\n"
        "NoNewPrivileges=yes\n"
        "PrivateDevices=yes\n"
        "PrivateTmp=yes\n"
        "ProtectControlGroups=yes\n"
        "ProtectHome=yes\n"
        "ProtectKernelLogs=yes\n"
        "ProtectKernelModules=yes\n"
        "ProtectKernelTunables=yes\n"
        "ProtectSystem=strict\n"
        f"ReadWritePaths={SKILLS_ROOT}\n"
        "LockPersonality=yes\n"
        "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6\n"
        "RestrictRealtime=yes\n"
        "SystemCallArchitectures=native\n"
        "\n[Install]\n"
        "WantedBy=multi-user.target\n"
    )


def validate_registry(value: object) -> dict:
    """Проверить реестр установленных и выведенных из работы экземпляров.

    Принимает ровно ``version``, ``instances`` и ``retired``. Записи текущих
    экземпляров содержат только имя, режим и канонический chat ID; одинаковые
    чаты или имена запрещены. Список ``retired`` содержит уникальные безопасные
    имена, не пересекается с текущими и ограничен 4096 элементами.

    Возвращает независимую копию, не исправляя недоверенные данные молча.
    Пути к файлам, имена команд и приглашения в схеме не предусмотрены.
    """
    if (not isinstance(value, dict) or value.keys() != {"version", "instances", "retired"}
            or type(value["version"]) is not int or value["version"] != 1):
        raise ValueError("invalid instance registry")
    entries, retired = value["instances"], value["retired"]
    if not isinstance(entries, list) or not entries:
        raise ValueError("invalid registry instance count")
    if not isinstance(retired, list) or len(retired) > MAX_RETIRED:
        raise ValueError("invalid registry retired list")
    names, chats, normalized = set(), set(), []
    for row in entries:
        if not isinstance(row, dict) or row.keys() != {"name", "mode", "chat_id"}:
            raise ValueError("invalid registry instance fields")
        name, mode, chat = _name(row["name"]), _mode(row["mode"]), _chat_id(row["chat_id"])
        if name in names or chat in chats:
            raise ValueError("duplicate registry instance or chat")
        names.add(name)
        chats.add(chat)
        normalized.append({"name": name, "mode": mode, "chat_id": chat})
    retired_names = []
    seen = set()
    for entry in retired:
        name = _name(entry)
        if name in names or name in seen:
            raise ValueError("duplicate or active retired instance")
        seen.add(name)
        retired_names.append(name)
    return {"version": 1, "instances": normalized, "retired": retired_names}


def serialize_registry(value: object) -> str:
    """Подготовить реестр к записи в пределах лимита его безопасного чтения.

    Проверяет схему и размер итогового UTF-8 JSON, включая завершающий
    перевод строки. Число экземпляров отдельно не ограничивает. При
    превышении одного МиБ вызывает ``ValueError`` до записи deployment;
    файловую систему не читает и не изменяет.
    """
    text = json.dumps(validate_registry(value), ensure_ascii=False, indent=2) + "\n"
    if len(text.encode("utf-8")) > MAX_REGISTRY_BYTES:
        raise ValueError("instance registry exceeds size limit")
    return text


def build_registry(
    specs: tuple[InstanceSpec, ...], resolved: dict[str, str], previous: dict | None = None,
) -> dict:
    """Связать проверенные спецификации с разрешёнными чатами и прежним реестром.

    ``resolved`` обязан содержать ровно имена текущих экземпляров: результат
    неполного разрешения или лишний адрес не принимается. Реестр сохраняет
    прежние retired-имена и добавляет имена удалённых экземпляров, исключая
    вновь используемые. Повторный chat ID отклоняется до записи deployment.
    Исходные объекты не изменяются; данные приглашений не копируются.
    """
    if (not isinstance(specs, (tuple, list)) or not specs
            or not all(isinstance(spec, InstanceSpec) for spec in specs)
            or not isinstance(resolved, dict)):
        raise ValueError("invalid resolved instance configuration")
    names = {spec.name for spec in specs}
    if len(names) != len(specs) or set(resolved) != names:
        raise ValueError("incomplete or duplicate resolved instance configuration")
    old = validate_registry(previous) if previous is not None else None
    retired = set(old["retired"]) | {row["name"] for row in old["instances"]} if old else set()
    result = {
        "version": 1,
        "instances": [{"name": spec.name, "mode": spec.mode, "chat_id": resolved[spec.name]} for spec in specs],
        "retired": sorted(retired - names),
    }
    return validate_registry(result)


def workers_for_registry(registry: dict) -> tuple[str, ...]:
    """Вернуть фиксированные worker-службы, необходимые текущим режимам.

    Codex-worker нужен любому экземпляру для файловых задач. API-worker
    добавляется только при наличии режима ``api``. Порядок стабилен и
    совпадает с прежними зависимостями production-служб.
    """
    checked = validate_registry(registry)
    if any(row["mode"] == "api" for row in checked["instances"]):
        return API_WORKER, CODEX_WORKER
    return (CODEX_WORKER,)
