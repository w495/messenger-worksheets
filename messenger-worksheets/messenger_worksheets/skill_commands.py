"""Управление навыками трёх областей из одного треда Мессенджера."""

from __future__ import annotations

import os
from pathlib import Path
import re
import stat
from tempfile import TemporaryDirectory

from messenger_codex.bridge import CodexTurnError
from .skill_store import SkillError, SkillStore


SKILL_USAGE = (
    "/skills — доступные и подключённые навыки.\n"
    "/skill create ИМЯ ОПИСАНИЕ — создать навык треда через /task.\n"
    "/skill import — загрузить один ZIP во вложении.\n"
    "/skill show|test|enable|disable|export [thread/|chat/|installation/]ИМЯ.\n"
    "/skill publish ИМЯ chat|installation — подготовить публикацию.\n"
    "/skill confirm КОД — подтвердить точную версию и область."
)


class SkillCommandMixin:
    """Добавить управление пакетами без выдачи модели доступа к каталогу записи."""

    def _skills_store(self) -> SkillStore:
        """Открыть один реестр gateway; production-корень недоступен UID worker."""
        if not hasattr(self, "_skill_registry"):
            root = Path(os.environ.get("WORKSHEET_SKILLS_ROOT", str(self.workspace / "skills")))
            self._skill_registry = SkillStore(root, self.messenger.chat)
        return self._skill_registry

    def _skill_operation(self, parent: int, stamp: int, kind: str) -> str:
        """Получить стабильный ключ операции из исходного сообщения, а не его текста."""
        return f"{parent}:{stamp}:{kind}"

    def _respond(self, parent, stamp, prompt, message, session):
        """Преобразовать только явное создание навыка в обычную файловую задачу.

        Остальные команды сохраняют штатные receipts, polling и доставку.
        Создание не подключает новый навык автоматически и не публикует его.
        """
        from .chat_commands import parse_chat_command

        parsed = parse_chat_command(message.get("text") or "")
        if parsed and parsed[0] == "skill":
            parts = parsed[1].split(maxsplit=2)
            if (len(parts) == 3 and parts[0] == "create" and len(parts[1]) <= 63
                    and re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", parts[1])):
                name, description = parts[1:]
                text = (
                    f"/task Создай переносимый навык {name}. Требование пользователя: {description}\n"
                    "Верни в каталоге результатов только ZIP с именем " + name + ".zip. "
                    "В корне ZIP должен быть UTF-8 SKILL.md с YAML frontmatter name и description, "
                    "затем конкретные русские инструкции применения и проверки результата. "
                    "При необходимости добавь scripts/, references/, assets/. Никаких симлинков, "
                    "служебных скрытых файлов, credentials и каталогов верхнего уровня внутри ZIP. "
                    "Размер до 8 МиБ, до 64 файлов. Не копируй переписку и реальные вложения "
                    "в пакет без явного указания пользователя. Проверь ZIP перед ответом. "
                    "Используй контекст текущего треда для понимания способа работы."
                )
                message = {**message, "text": text, "_skill_create": name}
        return super()._respond(parent, stamp, prompt, message, session)

    def _prepare_skill_snapshot(self, parent: int, stamp: int, message: dict) -> None:
        """Закрепить пакеты до запуска, не читая SQLite из фонового RPC-потока.

        Команды enable и публикация во время работы относятся к следующим
        запросам. Старый незавершённый job не получает новые поля digest.
        При отсутствии настроенного реестра старые установки не меняются.
        """
        if "_skills" in message or message.get("_skill_error"):
            return
        if not (os.environ.get("WORKSHEET_SKILLS_ROOT") or hasattr(self, "_skill_registry")):
            return
        try:
            self._command_schema()
            self.db.execute("CREATE TABLE IF NOT EXISTS skill_request_markers (parent INTEGER,incoming INTEGER,legacy INTEGER,PRIMARY KEY(parent,incoming))")
            row = self.db.execute("SELECT legacy FROM skill_request_markers WHERE parent=? AND incoming=?", (parent, stamp)).fetchone()
            if row is None:
                legacy = bool(self.db.execute("SELECT 1 FROM chat_jobs WHERE parent=? AND incoming=?", (parent, stamp)).fetchone())
                with self.db:
                    self.db.execute("INSERT INTO skill_request_markers VALUES(?,?,?)", (parent, stamp, int(legacy)))
            else:
                legacy = bool(row[0])
            message["_skills"] = [] if legacy or message.get("_skill_create") else self._skills_store().snapshot(
                thread=parent or stamp, operation=self._skill_operation(parent, stamp, "snapshot"),
            )
        except Exception:
            # Раннее подтверждение выполняется вне обработчика ошибок модели.
            # Флаг переводит сбой реестра в штатный terminal error, а не retry.
            message["_skills"] = []
            message["_skill_error"] = True

    def _register_created_skill(self, parent: int, stamp: int, message: dict, draft: str, files: tuple[Path, ...]):
        """После успешного создания зарегистрировать только проверенный ZIP в области треда."""
        if message.get("_skill_create"):
            expected = message["_skill_create"] + ".zip"
            if len(files) != 1 or files[0].name != expected:
                raise CodexTurnError("skill_invalid_package")
            try:
                data = self._read_skill_archive(files[0])
                entry = self._skills_store().import_bundle(
                    data, thread=parent or stamp, author=message.get("author_guid", ""),
                    operation=self._skill_operation(parent, stamp, "create"),
                    expected_name=message["_skill_create"],
                )
            except (SkillError, OSError, ValueError):
                raise CodexTurnError("skill_invalid_package") from None
            draft += f"\n\nНавык треда зарегистрирован: {entry['name']}@{entry['version'][:12]}. Для подключения: /skill enable thread/{entry['name']}."
        return draft, files

    def _skill_command(self, parent: int, stamp: int, message: dict, command: str, arguments: str) -> str:
        """Выполнить ограниченную команду, не передавая пути или команды модели в реестр.

        Публикация требует отдельного подтверждения того же автора, треда,
        версии и области. Она не включает пакет у других участников.
        Ошибки не раскрывают внутренние пути, credentials или stderr.
        """
        thread = parent or stamp
        parts = arguments.split()
        operation = self._skill_operation(parent, stamp, "command")
        author = message.get("author_guid", "")
        try:
            store = self._skills_store()
            if command == "skills":
                if parts:
                    return SKILL_USAGE
                entries, active = store.list_entries(thread), store.active(thread)
                enabled = {(item["scope"], item["name"], item["version"]) for item in active}
                lines = ["Навыки: thread — этот тред; chat — этот чат; installation — общая библиотека."]
                available = {(item["scope"], item["name"], item["version"]) for item in entries}
                # Каталог показывает последние версии, binding может быть старее.
                # Закреплённая версия должна оставаться видимой до re-enable.
                entries += [item for item in active if (item["scope"], item["name"], item["version"]) not in available]
                from .chat_commands import catalog_display_text

                for item in entries:
                    marker = "подключён" if (item["scope"], item["name"], item["version"]) in enabled else "доступен"
                    description = " ".join(item["description"].split())
                    summary = catalog_display_text(description[:80]) + ("…" if len(description) > 80 else "")
                    lines.append(f"{item['scope']}/{item['name']}@{item['version'][:12]} — {marker}: {summary}")
                return "\n\n".join(lines) if entries else lines[0] + "\nПакетов пока нет.\n" + SKILL_USAGE
            if parts == ["import"]:
                with TemporaryDirectory(prefix="skill-import-") as temporary:
                    paths = self.messenger.download_attachments(message.get("media", []), Path(temporary))
                    if len(paths) != 1:
                        return "Прикрепите один ZIP-пакет навыка."
                    entry = store.import_bundle(self._read_skill_archive(paths[0]), thread=thread, author=author, operation=operation)
                return f"Навык импортирован в тред: {entry['name']}@{entry['version'][:12]}. Подключение: /skill enable thread/{entry['name']}."
            if len(parts) == 2 and parts[0] in {"show", "test", "enable", "disable", "export"}:
                action, reference = parts
                if action == "enable":
                    entry = store.enable(reference, thread=thread, operation=operation)
                    return f"Подключён {entry['scope']}/{entry['name']}@{entry['version'][:12]}. Следующие запросы используют эту версию."
                if action == "disable":
                    store.disable(reference, thread=thread, operation=operation)
                    return "Навык отключён для следующих запросов треда. Пакеты и история версий сохранены."
                entry, data = store.read_bundle(reference, thread=thread, operation=operation)
                if action == "export":
                    return self._export_skill(parent, stamp, data, entry)
                if action == "test":
                    return f"Пакет {entry['name']}@{entry['version'][:12]} читается и прошёл проверку структуры. Скрипты не исполнялись. Поведение проверяйте отдельной /task на выбранных тестовых материалах."
                import zipfile
                from io import BytesIO

                with zipfile.ZipFile(BytesIO(data)) as archive:
                    body = archive.read("SKILL.md").decode("utf-8")
                return f"{entry['scope']}/{entry['name']}@{entry['version']}\n\n{body}"
            if len(parts) == 3 and parts[0] == "publish" and parts[2] in {"chat", "installation"}:
                pending = store.request_publish(parts[1], parts[2], thread=thread, author=author, operation=operation)
                audience = "всем чатам этой установки" if pending["target"] == "installation" else "другим тредам этого чата"
                return (f"Публикация {pending['name']}@{pending['version'][:12]} в область {pending['target']}. "
                        f"Пакет станет доступен {audience}; их настройки не изменятся. Проверьте содержимое через show/export. "
                        f"Для подтверждения тем же автором в этом треде: /skill confirm {pending['code']}. Код действует 5 минут.")
            if len(parts) == 2 and parts[0] == "confirm":
                entry = store.confirm(parts[1], thread=thread, author=author, operation=operation)
                return f"Опубликован {entry['scope']}/{entry['name']}@{entry['version'][:12]}. Подключение в каждом треде выполняется отдельно."
            return SKILL_USAGE
        except SkillError as error:
            if error.code == "STORAGE_FULL":
                return "Общий реестр достиг лимита хранения версий. Новая версия не добавлена. Обратитесь к администратору установки; уже сохранённые пакеты доступны."
            return f"Команда навыка не выполнена ({error.code}). Проверьте имя, область, пакет или срок подтверждения."
        except Exception:
            return "Не удалось выполнить команду навыка. Данные не публикуются автоматически; повторите команду после проверки пакета."

    @staticmethod
    def _read_skill_archive(path: Path) -> bytes:
        """Прочитать ограниченный обычный архив без следования ссылке и повторного открытия.

        Проверка и чтение используют один descriptor, поэтому подмена пути
        между lstat и open не позволяет прочитать произвольный файл.
        Предел включает небольшой служебный каталог ZIP поверх 8 МиБ данных.
        """
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            limit = 8 * 1024 * 1024 + 128 * 1024
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
                raise ValueError("invalid skill archive")
            data = stream.read(limit + 1)
            if len(data) > limit:
                raise ValueError("skill archive budget exceeded")
            return data

    def _export_skill(self, parent: int, stamp: int, data: bytes, entry: dict) -> str:
        """Доставить архив со стабильными путём и receipt, не запуская модель."""
        directory = self.workspace / "skill-exports"
        directory.mkdir(mode=0o700, exist_ok=True)
        path = directory / f"{entry['name']}-{entry['version']}.zip"
        parent_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(parent_fd)
            if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
                raise ValueError("invalid export directory")
            try:
                descriptor = os.open(path.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent_fd)
            except FileExistsError:
                pass
            else:
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
            descriptor = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
            with os.fdopen(descriptor, "rb") as stream:
                info = os.fstat(stream.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600
                        or info.st_size != len(data) or stream.read(len(data) + 1) != data):
                    raise ValueError("invalid export cache")
        finally:
            os.close(parent_fd)
        payload = self._update_payload(parent, stamp, "skill-export")
        if payload is not None:
            self.messenger.send_file(self._delivery_parent(parent, stamp), path, payload, self.workspace.parent / "file-receipts")
            self._mark_update_sent(payload)
        return f"Архив навыка {entry['name']}@{entry['version'][:12]} отправлен."
