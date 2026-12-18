"""Постоянные рабочие каталоги тредов и проверяемые копии их материалов."""

from __future__ import annotations

import base64
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
from typing import Iterator
import uuid
from zoneinfo import ZoneInfo


MAX_SYNC_FILES = 32
MAX_SYNC_BYTES = 50 * 1024 * 1024
MAX_TRANSCRIPT_BYTES = 16 * 1024 * 1024
MAX_MATERIAL_BYTES = 2 * 1024 * 1024 * 1024
MAX_MANIFEST_BYTES = 16 * 1024 * 1024
MAX_MATERIAL_FILES = 16_384
SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}\Z", re.ASCII)
DIGEST = re.compile(r"[a-f0-9]{64}\Z", re.ASCII)


class WorkspaceQuotaError(ValueError):
    """Квота материалов достигнута; существующие материалы не удаляются."""


def timestamp_name(timestamp: int) -> str:
    """Преобразовать микросекунды Messenger в имя папки по московскому времени.

    Формат содержит девять цифр дробной части секунды. Источник точен до
    микросекунд, поэтому последние три цифры всегда нулевые. Неверный тип,
    неположительная метка и выход за диапазон календаря вызывают ValueError.
    """
    if type(timestamp) is not int or timestamp <= 0:
        raise ValueError("invalid thread timestamp")
    seconds, fraction = divmod(timestamp, 1_000_000)
    try:
        date = datetime.fromtimestamp(seconds, ZoneInfo("Europe/Moscow"))
    except (ValueError, OverflowError, OSError) as error:
        raise ValueError("thread timestamp is outside calendar range") from error
    prefix = f"{date.year:04d}-{date.month:02d}-{date.day:02d}_{date.hour:02d}-{date.minute:02d}-{date.second:02d}"
    return prefix + f"-{fraction:06d}000"


@dataclass(frozen=True)
class ThreadScope:
    """Проверенные координаты треда без произвольного пути файловой системы."""

    chat_id: str
    root_ts: int
    reset_after: int = 0

    def __post_init__(self) -> None:
        """Проверить также прямое создание объекта, минуя JSON-декодер.

        Канонический UUID чата отделяет материалы разных чатов; root_ts
        задаёт имя исходного треда, reset_after — отдельное поколение после
        сброса. Булевы значения не считаются целыми временными метками.
        """
        if not isinstance(self.chat_id, str) or not self.chat_id.startswith("0/0/"):
            raise ValueError("invalid workspace chat")
        try:
            canonical = str(uuid.UUID(self.chat_id[4:]))
        except (ValueError, AttributeError) as error:
            raise ValueError("invalid workspace chat") from error
        if canonical != self.chat_id[4:]:
            raise ValueError("invalid workspace chat")
        timestamp_name(self.root_ts)
        if type(self.reset_after) is not int or self.reset_after < 0:
            raise ValueError("invalid workspace reset timestamp")
        if self.reset_after:
            timestamp_name(self.reset_after)

    @classmethod
    def decode(cls, value: object) -> ThreadScope:
        """Декодировать ровно три data-only поля области треда.

        Лишние и пропущенные поля отклоняются. Декодер не открывает файлы,
        не принимает пути и не пытается угадать отсутствующие координаты.
        """
        if not isinstance(value, dict) or value.keys() != {"chat_id", "root_ts", "reset_after"}:
            raise ValueError("invalid workspace scope")
        return cls(value["chat_id"], value["root_ts"], value["reset_after"])

    def encode(self) -> dict:
        """Вернуть новый JSON-совместимый словарь подтверждённых координат."""
        return {"chat_id": self.chat_id, "root_ts": self.root_ts, "reset_after": self.reset_after}


def _directory(path: Path) -> int:
    """Открыть или создать абсолютный каталог, не следуя симлинкам компонентов.

    Возвращает файловый дескриптор, который обязан закрыть вызывающий код.
    Существующие предки не меняют права; новые компоненты получают 0700.
    Все переходы выполняются относительно уже проверенного дескриптора.
    """
    if ".." in path.parts:
        raise ValueError("workspace parent traversal is forbidden")
    descriptor = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for component in path.absolute().parts[1:]:
            try:
                os.mkdir(component, 0o700, dir_fd=descriptor)
            except FileExistsError:
                pass
            child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _read(directory: int, name: str, maximum: int) -> bytes:
    """Прочитать неизменившийся обычный односсылочный файл в заданном лимите.

    Симлинки и специальные файлы не открываются с блокирующим ожиданием.
    Сравнение inode, размера и времён до/после чтения обнаруживает подмену
    содержимого. Имя является внутренним basename, а не пользовательским путём.
    """
    descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > maximum:
            raise ValueError("unsafe workspace file")
        chunks, total = [], 0
        while True:
            chunk = os.read(descriptor, min(1024 * 1024, maximum - total + 1))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > maximum:
                raise ValueError("workspace file exceeds limit")
        after = os.fstat(descriptor)
        identity = lambda entry: (entry.st_dev, entry.st_ino, entry.st_size, entry.st_mtime_ns, entry.st_ctime_ns, entry.st_nlink)
        if identity(before) != identity(after) or total != before.st_size:
            raise ValueError("workspace file changed while reading")
        return b"".join(chunks)
    finally:
        os.close(descriptor)


def _atomic(directory: int, name: str, data: bytes) -> None:
    """Атомарно заменить внутренний metadata-файл через собственный temp 0600.

    Перед заменой существующий объект обязан быть обычным односсылочным
    файлом. Rename выполняется в том же проверенном каталоге; даже при гонке
    ссылка не разыменовывается. Незавершённый временный файл удаляется.
    """
    try:
        existing = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(existing.st_mode) or existing.st_nlink != 1:
            raise ValueError("unsafe workspace metadata")
    temporary = ".tmp-" + secrets.token_hex(16)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(descriptor, view):]
        os.fsync(descriptor)
        os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        os.close(descriptor)
        try:
            os.unlink(temporary, dir_fd=directory)
        except FileNotFoundError:
            pass


def _valid_name(name: object) -> str:
    """Принять безопасный ASCII basename материала без компонентов пути."""
    if not isinstance(name, str) or not SAFE_NAME.fullmatch(name):
        raise ValueError("invalid workspace material name")
    return name


def _original_name(value: object) -> str:
    """Проверить отображаемое исходное имя, не превращая его в путь.

    Допускает Unicode до 1024 байт UTF-8. Управляющие символы, пустая строка
    и переводы строк отклоняются, чтобы индекс оставался однозначным.
    """
    if (not isinstance(value, str) or not value or len(value.encode("utf-8")) > 1024
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise ValueError("invalid original material name")
    return value


def _transcript(value: str) -> bytes:
    """Проверить полный JSONL-журнал как данные ограниченного размера.

    Каждая строка содержит роль user/assistant и текст; допустимы stamp
    в микросекундах и булев task. Системные роли и неизвестные поля запрещены.
    Оригинальные строки сохраняются без исполнения или подстановки в код.
    """
    if not isinstance(value, str):
        raise ValueError("invalid workspace transcript")
    encoded = value.encode("utf-8")
    if len(encoded) > MAX_TRANSCRIPT_BYTES:
        raise WorkspaceQuotaError("workspace transcript quota exceeded")
    for line in value.splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if (not isinstance(row, dict) or not {"role", "text"} <= row.keys()
                or not row.keys() <= {"role", "text", "stamp", "task"}
                or not isinstance(row["role"], str) or row["role"] not in {"user", "assistant"}
                or not isinstance(row["text"], str)
                or ("stamp" in row and (type(row["stamp"]) is not int or row["stamp"] <= 0))
                or ("task" in row and type(row["task"]) is not bool)):
            raise ValueError("invalid workspace transcript entry")
    return encoded


def workspace_path(state_dir: Path, scope: ThreadScope) -> Path:
    """Вычислить тот же абсолютный cwd для исполнения и его служебной подписи.

    Путь состоит только из настроенного state_dir, UUID чата и проверенных
    временных меток. После reset возвращает папку нового поколения. Ничего
    не создаёт и не читает: наличие папки и отсутствие симлинков проверяет
    ThreadWorkspace при фактической подготовке. Неверный scope или ``..``
    вызывают ValueError; произвольный путь из сообщения не принимается.
    """
    if not isinstance(scope, ThreadScope):
        raise ValueError("invalid workspace scope")
    state = Path(state_dir).absolute()
    if ".." in state.parts:
        raise ValueError("workspace parent traversal is forbidden")
    root = state / "threads" / scope.chat_id[4:] / timestamp_name(scope.root_ts)
    if scope.reset_after:
        root = root / "resets" / timestamp_name(scope.reset_after)
    return root


class ThreadWorkspace:
    """Хранить рабочие файлы треда между ходами, без автоматического удаления."""

    def __init__(self, state_dir: Path, scope: ThreadScope):
        """Создать папку исходного треда и отделить поколение после reset.

        Путь выводится только из проверенных chat UUID и временных меток.
        Каталоги создаются с 0700; симлинки в любом компоненте блокируют
        инициализацию. Нормальное завершение не удаляет каталоги или файлы.
        """
        if not isinstance(scope, ThreadScope):
            raise ValueError("invalid workspace scope")
        self.state_dir = Path(state_dir).absolute()
        self.scope = scope
        if ".." in self.state_dir.parts:
            raise ValueError("workspace parent traversal is forbidden")
        root = workspace_path(self.state_dir, scope)
        self.root = root
        self.input = root / "input"
        self.history = self.input / "history"
        self.locks = self.state_dir / ".thread-locks"
        for path in (self.root, self.input, self.history, self.locks):
            descriptor = _directory(path)
            try:
                os.fchmod(descriptor, 0o700)
            finally:
                os.close(descriptor)

    @contextmanager
    def locked(self) -> Iterator[ThreadWorkspace]:
        """Взять неблокирующую межпроцессную блокировку исходного треда.

        Поколения reset используют один lock. Занятый тред вызывает
        BlockingIOError вместо неограниченного ожидания. Дескриптор закрывается
        при успехе и исключении; lock лежит вне рабочей папки модели.
        """
        scope_key = f"{self.scope.chat_id}/{self.scope.root_ts}".encode("ascii")
        name = hashlib.sha256(scope_key).hexdigest() + ".lock"
        directory = _directory(self.locks)
        descriptor = None
        try:
            descriptor = os.open(name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=directory)
            metadata = os.fstat(descriptor)
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                raise ValueError("unsafe workspace lock")
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield self
        finally:
            if descriptor is not None:
                os.close(descriptor)
            os.close(directory)

    def _manifest(self, directory: int) -> dict[str, dict]:
        """Прочитать и проверить индекс материалов, не доверяя его полям.

        Отсутствующий индекс означает новый каталог. Повреждение JSON,
        неизвестные поля и некорректные типы приводят к явной ошибке.
        """
        try:
            value = json.loads(_read(directory, "materials.json", MAX_MANIFEST_BYTES))
        except FileNotFoundError:
            return {}
        if not isinstance(value, dict) or value.keys() != {"files"} or not isinstance(value["files"], list):
            raise ValueError("invalid workspace manifest")
        if len(value["files"]) > MAX_MATERIAL_FILES:
            raise WorkspaceQuotaError("workspace material count exceeded")
        result = {}
        for row in value["files"]:
            if (not isinstance(row, dict) or row.keys() != {"name", "original_name", "digest", "size"}
                    or not isinstance(row["digest"], str) or not DIGEST.fullmatch(row["digest"])
                    or type(row["size"]) is not int or not 0 <= row["size"] <= MAX_SYNC_BYTES):
                raise ValueError("invalid workspace manifest entry")
            name = _valid_name(row["name"])
            _original_name(row["original_name"])
            if name in result:
                raise ValueError("duplicate workspace manifest entry")
            result[name] = dict(row)
        if sum(row["size"] for row in result.values()) > MAX_MATERIAL_BYTES:
            raise WorkspaceQuotaError("workspace material quota exceeded")
        return result

    def _verified_inventory(self, manifest: dict[str, dict], history: int) -> dict:
        """Проверить bytes каждого известного материала и вернуть только хеши.

        Метод не читает содержимое транскрипта и не выдаёт локальных путей.
        Недостающий, изменённый или подменённый файл вызывает ошибку.
        """
        result = []
        for name, row in sorted(manifest.items()):
            data = _read(history, name, MAX_SYNC_BYTES)
            if len(data) != row["size"] or hashlib.sha256(data).hexdigest() != row["digest"]:
                raise ValueError("workspace material integrity mismatch")
            result.append({"name": name, "digest": row["digest"]})
        return {"files": result}

    def inventory(self) -> dict:
        """Вернуть проверенные имена/хеши для инкрементальной синхронизации.

        Вызывающий код держит locked(), если операция должна быть согласована
        с записью или работой модели. Файлы только читаются с NOFOLLOW.
        """
        directory = _directory(self.input)
        history = None
        try:
            history = _directory(self.history)
            return self._verified_inventory(self._manifest(directory), history)
        finally:
            if history is not None:
                os.close(history)
            os.close(directory)

    def sync(self, files: list[dict], transcript: str | None = None) -> dict:
        """Сохранить ограниченную порцию неизменяемых файлов и полный журнал.

        Порция содержит до 32 файлов и 50 МиБ bytes. Существующее имя можно
        повторить только с теми же bytes и исходным именем. Общая квота 2 ГиБ
        проверяется до записи, старые файлы не вытесняются. Журнал и manifest
        заменяются атомарно; вызывающий код обязан держать locked().

        Ошибка не удаляет прежние материалы. Созданные данным вызовом копии
        убираются до публикации manifest; после его записи остаются доступными.
        """
        if not isinstance(files, list) or len(files) > MAX_SYNC_FILES:
            raise ValueError("invalid workspace sync file list")
        transcript_bytes = _transcript(transcript) if transcript is not None else None
        incoming, remaining = {}, MAX_SYNC_BYTES
        for row in files:
            if (not isinstance(row, dict) or row.keys() != {"name", "original_name", "data", "digest"}
                    or not isinstance(row["digest"], str) or not DIGEST.fullmatch(row["digest"])
                    or not isinstance(row["data"], str)
                    or len(row["data"]) > 4 * ((remaining + 2) // 3)):
                raise ValueError("invalid workspace sync file")
            name = _valid_name(row["name"])
            original = _original_name(row["original_name"])
            if name in incoming:
                raise ValueError("duplicate workspace sync file")
            data = base64.b64decode(row["data"], validate=True)
            if len(data) > remaining or hashlib.sha256(data).hexdigest() != row["digest"]:
                raise ValueError("workspace sync checksum or size mismatch")
            remaining -= len(data)
            incoming[name] = (data, original, row["digest"])
        directory = _directory(self.input)
        history = None
        created = []
        committed = False
        try:
            history = _directory(self.history)
            manifest = self._manifest(directory)
            self._verified_inventory(manifest, history)
            updated = dict(manifest)
            for name, (data, original, digest) in incoming.items():
                row = {"name": name, "original_name": original, "digest": digest, "size": len(data)}
                if name in manifest and row != manifest[name]:
                    raise ValueError("conflicting workspace material")
                updated[name] = row
            if len(updated) > MAX_MATERIAL_FILES or sum(row["size"] for row in updated.values()) > MAX_MATERIAL_BYTES:
                raise WorkspaceQuotaError("workspace material quota exceeded")
            manifest_bytes = json.dumps({"files": list(updated.values())}, ensure_ascii=False).encode("utf-8")
            if len(manifest_bytes) > MAX_MANIFEST_BYTES:
                raise WorkspaceQuotaError("workspace manifest quota exceeded")
            for name, (data, _, _) in incoming.items():
                if name in manifest:
                    continue
                try:
                    existing = _read(history, name, MAX_SYNC_BYTES)
                except FileNotFoundError:
                    descriptor = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=history)
                    created.append(name)
                    try:
                        view = memoryview(data)
                        while view:
                            view = view[os.write(descriptor, view):]
                        os.fsync(descriptor)
                    finally:
                        os.close(descriptor)
                else:
                    if existing != data:
                        raise ValueError("conflicting unindexed workspace material")
            _atomic(directory, "materials.json", manifest_bytes)
            committed = True
            if transcript_bytes is not None:
                _atomic(directory, "conversation.jsonl", transcript_bytes)
            return {"files": [{"name": name, "digest": row["digest"]} for name, row in sorted(updated.items())]}
        finally:
            if history is not None:
                if not committed:
                    for name in created:
                        os.unlink(name, dir_fd=history)
                os.close(history)
            os.close(directory)

    def turn(self, job_id: str) -> tuple[Path, Path]:
        """Создать отдельные input/out хода, сохранив общий cwd треда.

        job_id — канонический UUID шлюза. Повтор того же ID возвращает те же
        каталоги; другой ход не перезаписывает out предшествующего. Каталоги
        не очищаются при ошибке, отмене или закрытии объекта workspace.
        """
        if not isinstance(job_id, str) or str(uuid.UUID(job_id)) != job_id:
            raise ValueError("invalid workspace turn identifier")
        turn = self.root / "turns" / job_id
        inbound, output = turn / "input", turn / "out"
        for path in (inbound, output):
            descriptor = _directory(path)
            try:
                os.fchmod(descriptor, 0o700)
            finally:
                os.close(descriptor)
        return inbound, output
