"""Частный реестр навыков Messenger с неизменяемыми версиями и подтверждениями."""

from __future__ import annotations

import base64
from contextlib import contextmanager
import errno
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import struct
import time
import unicodedata
import uuid
import zipfile
import zlib


MAX_BYTES = 8 * 1024 * 1024
MAX_FILES = 64
MAX_ACTIVE = 8
MAX_SKILL_BYTES = 32 * 1024
MAX_REGISTRY_BYTES = 512 * 1024 * 1024
MAX_REGISTRY_PACKAGES = 4096
CONFIRM_TTL_SECONDS = 300
_SCOPES = ("thread", "chat", "installation")
_DIRECTORIES = {"scripts", "references", "assets", "agents"}
_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z")
_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS packages (version TEXT PRIMARY KEY, name TEXT NOT NULL, "
    "description TEXT NOT NULL, bundle BLOB NOT NULL, size INTEGER NOT NULL, files INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS catalog (scope TEXT NOT NULL, chat TEXT NOT NULL, "
    "thread INTEGER NOT NULL, name TEXT NOT NULL, version TEXT NOT NULL REFERENCES packages(version), "
    "PRIMARY KEY(scope,chat,thread,name))",
    "CREATE TABLE IF NOT EXISTS bindings (chat TEXT NOT NULL, thread INTEGER NOT NULL, "
    "name TEXT NOT NULL, version TEXT NOT NULL REFERENCES packages(version), scope TEXT NOT NULL, "
    "PRIMARY KEY(chat,thread,name))",
    "CREATE TABLE IF NOT EXISTS receipts (chat TEXT NOT NULL, thread INTEGER NOT NULL, "
    "operation TEXT NOT NULL, kind TEXT NOT NULL, fingerprint TEXT NOT NULL, result TEXT NOT NULL, "
    "PRIMARY KEY(chat,thread,operation))",
    "CREATE TABLE IF NOT EXISTS confirmations (token TEXT PRIMARY KEY, code TEXT UNIQUE NOT NULL, "
    "chat TEXT NOT NULL, thread INTEGER NOT NULL, author TEXT NOT NULL, name TEXT NOT NULL, "
    "version TEXT NOT NULL REFERENCES packages(version), source TEXT NOT NULL, target TEXT NOT NULL, "
    "expires_at INTEGER NOT NULL, used INTEGER NOT NULL DEFAULT 0)",
)


class SkillError(ValueError):
    """Безопасная ошибка реестра со стабильным машиночитаемым кодом."""

    def __init__(self, code: str, message: str = "Операция с навыком отклонена."):
        """Сохраняет код без добавления путей, содержимого пакета или внутренних ошибок."""
        super().__init__(message)
        self.code = code


def _fail(code: str, message: str) -> None:
    """Прерывает обработку предсказуемой ошибкой, пригодной для показа пользователю."""
    raise SkillError(code, message)


def _guid(value: str, code: str) -> str:
    """Принимает только UUID в каноническом нижнем регистре."""
    if not isinstance(value, str) or len(value) != 36:
        _fail(code, "Требуется канонический UUID.")
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError):
        _fail(code, "Требуется канонический UUID.")
    if str(parsed) != value:
        _fail(code, "Требуется канонический UUID.")
    return value


def _thread(value: int) -> int:
    """Проверяет положительный идентификатор треда в диапазоне SQLite INTEGER."""
    if type(value) is not int or not 0 < value <= 2**63 - 1:
        _fail("INVALID_THREAD", "Некорректный идентификатор треда.")
    return value


def _operation(value: str) -> str:
    """Ограничивает размер квитанции и запрещает пустые и управляющие значения."""
    if (not isinstance(value, str) or not 1 <= len(value) <= 256
            or any(ord(char) < 33 or ord(char) == 127 for char in value)):
        _fail("INVALID_OPERATION", "Некорректный идентификатор операции.")
    return value


def _name(value: str) -> str:
    """Проверяет короткое имя навыка без разделителей пути и неоднозначных символов."""
    if not isinstance(value, str) or len(value) > 63 or not _NAME.fullmatch(value):
        _fail("INVALID_NAME", "Некорректное имя навыка.")
    return value


def _reference(value: str) -> tuple[str | None, str]:
    """Разбирает имя либо явную ссылку thread/chat/installation без раскрытия пути."""
    if not isinstance(value, str) or len(value) > 80:
        _fail("INVALID_REFERENCE", "Некорректная ссылка на навык.")
    parts = value.split("/")
    if len(parts) == 1:
        return None, _name(parts[0])
    if len(parts) == 2 and parts[0] in _SCOPES:
        return parts[0], _name(parts[1])
    _fail("INVALID_REFERENCE", "Некорректная ссылка на навык.")


def _json(value: object) -> str:
    """Кодирует служебные данные детерминированно, без зависимости от порядка словаря."""
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def _fingerprint(value: object) -> str:
    """Связывает квитанцию с точными входными аргументами операции."""
    return hashlib.sha256(_json(value).encode("ascii")).hexdigest()


def _scalar(value: str) -> str:
    """Читает простую YAML-строку и отвергает теги, якоря, коллекции и нестроковые типы."""
    value = value.strip()
    if not value:
        _fail("UNSUPPORTED_YAML", "В метаданных ожидается строковое значение.")
    if value.startswith('"'):
        try:
            result, end = json.JSONDecoder().raw_decode(value)
        except (ValueError, json.JSONDecodeError):
            _fail("UNSUPPORTED_YAML", "Неподдерживаемая строка YAML.")
        if not isinstance(result, str) or (value[end:].strip() and not value[end:].lstrip().startswith("#")):
            _fail("UNSUPPORTED_YAML", "Неподдерживаемая строка YAML.")
        return result
    if value.startswith("'"):
        match = re.fullmatch(r"'((?:[^']|'')*)'\s*(?:#.*)?", value)
        if not match:
            _fail("UNSUPPORTED_YAML", "Неподдерживаемая строка YAML.")
        return match.group(1).replace("''", "'")
    value = re.split(r"\s+#", value, maxsplit=1)[0].rstrip()
    if (not value or value[0] in "[]{}&*!|>@`%#?,:-" or re.search(r":(?:\s|$)", value)
            or value.lower() in {"true", "false", "yes", "no", "on", "off", "null", "~"}
            or re.fullmatch(r"[-+]?\d+(?:\.\d+)?", value)):
        _fail("UNSUPPORTED_YAML", "В метаданных поддерживаются только простые строки YAML.")
    return value


def _metadata(data: bytes) -> tuple[str, str]:
    """Извлекает name и description из ограниченного и однозначного YAML-frontmatter."""
    if len(data) > MAX_SKILL_BYTES:
        _fail("BUNDLE_TOO_LARGE", "SKILL.md превышает допустимый размер.")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        _fail("INVALID_METADATA", "SKILL.md должен быть текстом UTF-8.")
    if "\x00" in text:
        _fail("INVALID_METADATA", "SKILL.md содержит недопустимые символы.")
    lines = text.splitlines()
    if not lines or lines[0] != "---":
        _fail("INVALID_METADATA", "В SKILL.md требуется YAML-frontmatter.")
    try:
        end = lines.index("---", 1)
    except ValueError:
        _fail("INVALID_METADATA", "YAML-frontmatter не завершен.")
    header = lines[1:end]
    values = {}
    index = 0
    while index < len(header):
        line = header[index]
        index += 1
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if "\t" in line:
            _fail("UNSUPPORTED_YAML", "Табуляция в YAML не поддерживается.")
        match = re.fullmatch(r"(name|description):[ ]*(.*)", line)
        if not match or match.group(1) in values:
            _fail("UNSUPPORTED_YAML", "Поддерживаются уникальные поля name и description.")
        key, raw = match.groups()
        folded_marker = re.fullmatch(r">([-+]?)(?: +#.*)?", raw)
        if folded_marker:
            if key != "description":
                _fail("UNSUPPORTED_YAML", "Имя навыка должно быть одной строкой.")
            block = []
            while index < len(header) and (not header[index].strip() or header[index].startswith(" ")):
                block.append(header[index])
                index += 1
            nonempty = [item for item in block if item.strip()]
            if not nonempty or any("\t" in item for item in block):
                _fail("UNSUPPORTED_YAML", "Пустая или неоднозначная многострочная строка YAML.")
            indent = len(nonempty[0]) - len(nonempty[0].lstrip(" "))
            if any(len(item) - len(item.lstrip(" ")) != indent for item in nonempty):
                _fail("UNSUPPORTED_YAML", "Неоднозначные отступы многострочной строки YAML.")
            folded = ""
            previous_blank = False
            for item in block:
                if not item.strip():
                    folded += "\n"
                    previous_blank = True
                else:
                    if folded and not previous_blank:
                        folded += " "
                    folded += item[indent:]
                    previous_blank = False
            modifier = folded_marker.group(1)
            values[key] = (folded.rstrip("\n") if modifier == "-" else
                           folded + "\n" if modifier == "+" else folded.rstrip("\n") + "\n")
        else:
            values[key] = _scalar(raw)
    if set(values) != {"name", "description"}:
        _fail("INVALID_METADATA", "В SKILL.md обязательны name и description.")
    name = _name(values["name"])
    description = values["description"]
    if (not description.strip() or len(description) > 4096
            or any(ord(char) < 32 and char not in "\n\r" for char in description)):
        _fail("INVALID_METADATA", "Некорректное описание навыка.")
    try:
        description.encode("utf-8")
    except UnicodeEncodeError:
        _fail("INVALID_METADATA", "Описание должно содержать корректный текст Unicode.")
    return name, description


def _path(value: str, directory: bool) -> str:
    """Проверяет канонический относительный POSIX-путь внутри разрешенных каталогов."""
    if not isinstance(value, str) or not value:
        _fail("UNSAFE_PATH", "Недопустимый путь в пакете навыка.")
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError:
        _fail("UNSAFE_PATH", "Путь должен содержать корректный текст Unicode.")
    if len(encoded) > 240:
        _fail("UNSAFE_PATH", "Недопустимый путь в пакете навыка.")
    if (unicodedata.normalize("NFC", value) != value or "\\" in value or ":" in value
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        _fail("UNSAFE_PATH", "Недопустимый путь в пакете навыка.")
    clean = value[:-1] if directory and value.endswith("/") else value
    parts = clean.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        _fail("UNSAFE_PATH", "Недопустимый путь в пакете навыка.")
    if clean == "SKILL.md" and not directory:
        return clean
    if parts[0] not in _DIRECTORIES or (len(parts) == 1 and not directory):
        _fail("UNSAFE_PATH", "Пакет содержит файл вне разрешенной структуры.")
    return clean


def skill_metadata(data: bytes) -> tuple[str, str]:
    """Проверяет ограниченный SKILL.md и возвращает безопасные имя и описание для runtime."""
    if not isinstance(data, bytes):
        _fail("INVALID_METADATA", "SKILL.md должен быть текстом UTF-8 в байтах.")
    return _metadata(data)


def _canonical_bundle(files: dict[str, bytes]) -> bytes:
    """Создает одинаковые ZIP-байты для одинаковых отсортированных путей и содержимого."""
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_STORED) as archive:
        for path, content in sorted(files.items()):
            info = zipfile.ZipInfo(path, date_time=(1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | 0o600) << 16
            archive.writestr(info, content)
    return output.getvalue()


def _read_bundle(data: bytes) -> dict:
    """Полностью проверяет ограниченный ZIP и создает детерминированный неизменяемый пакет."""
    if not isinstance(data, bytes):
        _fail("INVALID_BUNDLE", "Пакет навыка должен быть ZIP-архивом.")
    if len(data) > MAX_BYTES + 128 * 1024:
        _fail("BUNDLE_TOO_LARGE", "Пакет навыка превышает допустимый размер.")
    end = data.rfind(b"PK\x05\x06", max(0, len(data) - 65557))
    if end < 0 or end + 22 > len(data):
        _fail("INVALID_BUNDLE", "Некорректный ZIP-архив.")
    fields = struct.unpack_from("<4s4H2LH", data, end)
    if (fields[1] or fields[2] or fields[3] != fields[4] or fields[4] > 128
            or fields[5] > 128 * 1024 or fields[6] + fields[5] != end
            or end + 22 + fields[7] != len(data)):
        _fail("INVALID_BUNDLE", "Неподдерживаемая или слишком большая структура ZIP.")
    files = {}
    all_paths = {}
    explicit = set()
    total = 0
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            infos = archive.infolist()
            if len(infos) != fields[4] or len(infos) > 128:
                _fail("INVALID_BUNDLE", "Некорректный каталог ZIP.")
            for info in infos:
                if info.orig_filename != info.filename:
                    _fail("UNSAFE_PATH", "Недопустимый путь в пакете навыка.")
                directory = info.is_dir()
                path = _path(info.filename, directory)
                mode = stat.S_IFMT(info.external_attr >> 16)
                if (mode not in {0, stat.S_IFREG, stat.S_IFDIR}
                        or (mode == stat.S_IFDIR and not directory)
                        or (mode == stat.S_IFREG and directory)):
                    _fail("UNSAFE_PATH", "Ссылки и специальные файлы в пакете запрещены.")
                extra = info.extra
                while extra:
                    if len(extra) < 4:
                        _fail("INVALID_BUNDLE", "Некорректные дополнительные поля ZIP.")
                    field, length = struct.unpack_from("<HH", extra)
                    if len(extra) < length + 4 or field in {0x0001, 0x000D, 0x756E, 0x7075}:
                        _fail("INVALID_BUNDLE", "Неподдерживаемые дополнительные поля ZIP.")
                    extra = extra[length + 4:]
                if path in explicit:
                    _fail("UNSAFE_PATH", "Повторяющиеся пути в пакете запрещены.")
                explicit.add(path)
                pieces = path.split("/")
                for position in range(1, len(pieces) + 1):
                    prefix = "/".join(pieces[:position])
                    key = prefix.casefold()
                    is_directory = position < len(pieces) or directory
                    existing = all_paths.get(key)
                    if existing and existing != (prefix, is_directory):
                        _fail("UNSAFE_PATH", "Неоднозначные пути в пакете запрещены.")
                    all_paths[key] = (prefix, is_directory)
                if info.flag_bits & 1 or info.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}:
                    _fail("INVALID_BUNDLE", "Шифрованный или неподдерживаемый ZIP запрещен.")
                if directory:
                    if info.file_size:
                        _fail("INVALID_BUNDLE", "Каталог ZIP содержит данные.")
                    continue
                if len(files) >= MAX_FILES:
                    _fail("TOO_MANY_FILES", "В пакете допускается не более 64 файлов.")
                if info.file_size < 0 or info.file_size > MAX_BYTES - total:
                    _fail("BUNDLE_TOO_LARGE", "Распакованный пакет превышает 8 MiB.")
                if path == "SKILL.md" and info.file_size > MAX_SKILL_BYTES:
                    _fail("BUNDLE_TOO_LARGE", "SKILL.md превышает допустимый размер.")
                with archive.open(info) as source:
                    content = source.read(min(MAX_BYTES - total, info.file_size) + 1)
                if len(content) != info.file_size:
                    _fail("INVALID_BUNDLE", "Размер файла ZIP не соответствует каталогу.")
                files[path] = content
                total += len(content)
    except SkillError:
        raise
    except (OSError, ValueError, RuntimeError, EOFError, zipfile.BadZipFile, NotImplementedError, zlib.error):
        _fail("INVALID_BUNDLE", "Некорректный ZIP-архив.")
    if "SKILL.md" not in files:
        _fail("INVALID_METADATA", "В корне пакета требуется SKILL.md.")
    name, description = _metadata(files["SKILL.md"])
    bundle = _canonical_bundle(files)
    return {"name": name, "description": description, "version": hashlib.sha256(bundle).hexdigest(),
            "bundle": bundle, "size": total, "files": files}


def decode_packet(packet: dict) -> dict[str, bytes]:
    """Проверяет wire-пакет, его канонический digest и возвращает безопасные файлы в памяти."""
    if not isinstance(packet, dict) or set(packet) != {"name", "version", "scope", "files"}:
        _fail("INVALID_PACKET", "Некорректный пакет навыка для worker.")
    name = _name(packet["name"])
    version = packet["version"]
    if (not isinstance(version, str) or not re.fullmatch(r"[0-9a-f]{64}", version)
            or not isinstance(packet["scope"], str) or packet["scope"] not in _SCOPES
            or not isinstance(packet["files"], list) or not 1 <= len(packet["files"]) <= MAX_FILES):
        _fail("INVALID_PACKET", "Некорректные метаданные пакета навыка.")
    files = {}
    total = 0
    previous = None
    for item in packet["files"]:
        if not isinstance(item, dict) or set(item) != {"path", "data"}:
            _fail("INVALID_PACKET", "Некорректная запись файла навыка.")
        path, encoded = item["path"], item["data"]
        if not isinstance(path, str) or not isinstance(encoded, str):
            _fail("INVALID_PACKET", "Некорректный путь или содержимое файла навыка.")
        _path(path, False)
        if (previous is not None and path <= previous) or len(encoded) > ((MAX_BYTES + 2) // 3) * 4:
            _fail("INVALID_PACKET", "Пути должны быть уникальны и отсортированы; размер файлов ограничен.")
        previous = path
        try:
            content = base64.b64decode(encoded.encode("ascii"), validate=True)
        except (ValueError, UnicodeEncodeError):
            _fail("INVALID_PACKET", "Некорректная кодировка base64 файла навыка.")
        if base64.b64encode(content).decode("ascii") != encoded:
            _fail("INVALID_PACKET", "Требуется каноническая кодировка base64.")
        total += len(content)
        if total > MAX_BYTES:
            _fail("BUNDLE_TOO_LARGE", "Суммарный размер пакета навыка превышает 8 MiB.")
        files[path] = content
    package = _read_bundle(_canonical_bundle(files))
    if package["name"] != name or package["version"] != version:
        _fail("VERSION_MISMATCH", "Содержимое навыка не соответствует имени или версии.")
    return files


def validate_packet(packet: dict) -> dict:
    """Возвращает независимую проверенную wire-копию навыка с подтвержденным digest."""
    files = decode_packet(packet)
    return {"name": packet["name"], "version": packet["version"], "scope": packet["scope"],
            "files": [{"path": path, "data": base64.b64encode(content).decode("ascii")}
                      for path, content in sorted(files.items())]}


class SkillStore:
    """Общий частный реестр, изолирующий чаты, треды, активацию и квитанции."""

    def __init__(self, root: Path, chat_id: str):
        """Открывает служебный каталог и проверяет канонический идентификатор чата."""
        if not isinstance(chat_id, str) or not chat_id.startswith("0/0/"):
            _fail("INVALID_CHAT", "Некорректный идентификатор чата.")
        self.chat_id = "0/0/" + _guid(chat_id[4:], "INVALID_CHAT")
        try:
            self.root = Path(root)
        except (TypeError, ValueError):
            _fail("UNSAFE_STORAGE", "Некорректный служебный каталог реестра.")
        if not self.root.is_absolute() or ".." in self.root.parts or len(str(self.root)) > 4096:
            _fail("UNSAFE_STORAGE", "Требуется безопасный абсолютный каталог реестра.")
        with self._transaction():
            pass

    def _open_root(self) -> int:
        """Проходит каждый компонент каталога через O_NOFOLLOW и возвращает частный dirfd."""
        descriptor = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
        try:
            for part in self.root.parts[1:]:
                try:
                    following = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                        dir_fd=descriptor)
                except FileNotFoundError:
                    try:
                        os.mkdir(part, mode=0o700, dir_fd=descriptor)
                    except FileExistsError:
                        pass
                    following = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                        dir_fd=descriptor)
                os.close(descriptor)
                descriptor = following
            details = os.fstat(descriptor)
            if details.st_uid != os.geteuid() or details.st_mode & 0o077:
                _fail("UNSAFE_STORAGE", "Каталог реестра должен быть частным и принадлежать сервису.")
            return descriptor
        except OSError as error:
            os.close(descriptor)
            if error.errno in {errno.ELOOP, errno.ENOTDIR}:
                _fail("UNSAFE_STORAGE", "Символические ссылки в пути реестра запрещены.")
            raise
        except BaseException:
            os.close(descriptor)
            raise

    def _private_file(self, root: int, name: str) -> int:
        """Открывает только частный обычный файл сервиса без ссылок и hardlink."""
        try:
            descriptor = os.open(name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                                 0o600, dir_fd=root)
        except OSError as error:
            if error.errno == errno.ELOOP:
                _fail("UNSAFE_STORAGE", "Символические ссылки в реестре запрещены.")
            raise
        details = os.fstat(descriptor)
        if (not stat.S_ISREG(details.st_mode) or details.st_nlink != 1
                or details.st_uid != os.geteuid() or details.st_mode & 0o077):
            os.close(descriptor)
            _fail("UNSAFE_STORAGE", "Файлы реестра должны быть частными обычными файлами без ссылок.")
        return descriptor

    def _audit(self, root: int) -> None:
        """Проверяет служебные файлы до открытия SQLite и восстановления журнала."""
        for name in os.listdir(root):
            if name not in {"registry.sqlite3", "registry.sqlite3-journal", "registry.lock"}:
                _fail("UNSAFE_STORAGE", "В каталоге реестра обнаружен посторонний объект.")
            descriptor = self._private_file(root, name)
            os.close(descriptor)

    @contextmanager
    def _transaction(self):
        """Сериализует процессы flock и атомарно фиксирует данные вместе с квитанцией."""
        root = lock = None
        connection = None
        try:
            root = self._open_root()
            lock = self._private_file(root, "registry.lock")
            fcntl.flock(lock, fcntl.LOCK_EX)
            self._audit(root)
            descriptor = self._private_file(root, "registry.sqlite3")
            os.close(descriptor)
            connection = sqlite3.connect(f"/proc/self/fd/{root}/registry.sqlite3", timeout=30,
                                         isolation_level=None)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA trusted_schema=OFF")
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA journal_mode=DELETE")
            connection.execute("PRAGMA synchronous=FULL")
            connection.execute("PRAGMA temp_store=MEMORY")
            connection.execute("BEGIN IMMEDIATE")
            for statement in _SCHEMA:
                connection.execute(statement)
            yield connection
            connection.execute("COMMIT")
            os.fsync(root)
        except SkillError:
            if connection is not None and connection.in_transaction:
                connection.rollback()
            raise
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, json.JSONDecodeError):
            if connection is not None and connection.in_transaction:
                connection.rollback()
            _fail("STORAGE_ERROR", "Реестр навыков временно недоступен.")
        finally:
            if connection is not None:
                connection.close()
            if lock is not None:
                os.close(lock)
            if root is not None:
                os.close(root)

    def _receipt(self, connection, thread: int, operation: str, kind: str, inputs: object):
        """Возвращает только совпадающую квитанцию текущего чата и треда."""
        row = connection.execute("SELECT kind,fingerprint,result FROM receipts "
                                 "WHERE chat=? AND thread=? AND operation=?",
                                 (self.chat_id, thread, operation)).fetchone()
        if row is None:
            return None
        if row["kind"] != kind or row["fingerprint"] != _fingerprint(inputs):
            _fail("OPERATION_CONFLICT", "Идентификатор операции уже связан с другим действием.")
        return json.loads(row["result"])

    def _remember(self, connection, thread: int, operation: str, kind: str,
                  inputs: object, result: object) -> None:
        """Сохраняет результат в той же транзакции, что и изменение реестра."""
        connection.execute("INSERT INTO receipts VALUES (?,?,?,?,?,?)",
                           (self.chat_id, thread, operation, kind, _fingerprint(inputs), _json(result)))

    def _location(self, scope: str, thread: int) -> tuple[str, int]:
        """Выбирает ключ каталога без передачи контекста другого чата или треда."""
        return ("", 0) if scope == "installation" else (self.chat_id, thread if scope == "thread" else 0)

    def _entry(self, connection, version: str, scope: str, thread: int, enabled=None) -> dict:
        """Собирает безопасные метаданные конкретной неизменяемой версии."""
        row = connection.execute("SELECT name,description,files FROM packages WHERE version=?",
                                 (version,)).fetchone()
        if row is None:
            _fail("STORAGE_ERROR", "Версия навыка недоступна.")
        if enabled is None:
            enabled = connection.execute("SELECT 1 FROM bindings WHERE chat=? AND thread=? "
                                         "AND name=? AND version=? AND scope=?",
                                         (self.chat_id, thread, row["name"], version, scope)).fetchone() is not None
        return {"name": row["name"], "version": version, "scope": scope,
                "description": row["description"], "files": row["files"],
                "has_resources": row["files"] > 1, "enabled": bool(enabled),
                "reference": scope + "/" + row["name"]}

    def _resolve(self, connection, reference: str, thread: int) -> dict:
        """Находит ближайший каталог либо ровно заданную область видимости."""
        explicit, name = _reference(reference)
        for scope in (explicit,) if explicit else _SCOPES:
            chat, selected_thread = self._location(scope, thread)
            row = connection.execute("SELECT version FROM catalog WHERE scope=? AND chat=? "
                                     "AND thread=? AND name=?", (scope, chat, selected_thread, name)).fetchone()
            if row is not None:
                return self._entry(connection, row["version"], scope, thread)
        _fail("NOT_FOUND", "Навык не найден в доступных каталогах.")

    def _retain_package(self, connection, package: dict) -> None:
        """Сохраняет новую версию, соблюдая общую квоту всех чатов и областей.

        Вызывается только внутри транзакции под flock: проверка суммы реальных
        канонических ZIP-байтов и числа digest атомарна относительно вставки.
        Известный digest не расходует квоту повторно. При превышении выдается
        STORAGE_FULL до изменений пакетов, каталога и квитанции; история не удаляется.
        """
        existing = connection.execute("SELECT 1 FROM packages WHERE version=?",
                                      (package["version"],)).fetchone()
        if existing is not None:
            return
        usage = connection.execute("SELECT COUNT(*),COALESCE(SUM(length(bundle)),0) FROM packages").fetchone()
        if usage[0] + 1 > MAX_REGISTRY_PACKAGES or usage[1] + len(package["bundle"]) > MAX_REGISTRY_BYTES:
            _fail("STORAGE_FULL", "Общая квота хранилища навыков исчерпана.")
        connection.execute("INSERT INTO packages VALUES (?,?,?,?,?,?)",
                           (package["version"], package["name"], package["description"],
                            package["bundle"], package["size"], len(package["files"])))

    def import_bundle(self, data: bytes, *, thread: int, author: str, operation: str,
                      expected_name: str | None = None) -> dict:
        """Проверяет ZIP data и регистрирует его только в указанном положительном thread.

        author должен быть удостоверенным UUID; expected_name связывает имя генерации.
        operation закрепляет исходный ответ, поэтому повтор не откатывает новый каталог.
        Возвращает метаданные версии; активацию и общие каталоги не меняет. Новый digest
        проверяется по общей квоте до записи; опасный ZIP и STORAGE_FULL не меняют состояние.
        """
        thread, operation = _thread(thread), _operation(operation)
        author = _guid(author, "INVALID_AUTHOR")
        package = _read_bundle(data)
        if expected_name is not None and _name(expected_name) != package["name"]:
            _fail("INVALID_NAME", "Имя пакета не совпадает с запрошенным именем навыка.")
        inputs = [package["version"], author, expected_name]
        with self._transaction() as connection:
            existing = self._receipt(connection, thread, operation, "import", inputs)
            if existing is not None:
                return existing
            self._retain_package(connection, package)
            connection.execute("INSERT INTO catalog VALUES ('thread',?,?,?,?) "
                               "ON CONFLICT(scope,chat,thread,name) DO UPDATE SET version=excluded.version",
                               (self.chat_id, thread, package["name"], package["version"]))
            result = self._entry(connection, package["version"], "thread", thread)
            self._remember(connection, thread, operation, "import", inputs, result)
            return result

    def list_entries(self, thread: int) -> list[dict]:
        """Возвращает три видимых каталога, сохраняя различимые одинаковые имена."""
        thread = _thread(thread)
        with self._transaction() as connection:
            result = []
            for scope in _SCOPES:
                chat, selected_thread = self._location(scope, thread)
                rows = connection.execute("SELECT version FROM catalog WHERE scope=? AND chat=? "
                                          "AND thread=? ORDER BY name", (scope, chat, selected_thread)).fetchall()
                result.extend(self._entry(connection, row["version"], scope, thread) for row in rows)
            return result

    def get(self, reference: str, thread: int) -> dict:
        """Возвращает метаданные видимого навыка по явной либо ближайшей ссылке."""
        thread = _thread(thread)
        _reference(reference)
        with self._transaction() as connection:
            return self._resolve(connection, reference, thread)

    def bundle(self, reference: str, thread: int) -> bytes:
        """Отдает копию проверенного ZIP, не предоставляя worker доступ к каталогу реестра."""
        thread = _thread(thread)
        _reference(reference)
        with self._transaction() as connection:
            entry = self._resolve(connection, reference, thread)
            return bytes(connection.execute("SELECT bundle FROM packages WHERE version=?",
                                            (entry["version"],)).fetchone()[0])

    def read_bundle(self, reference: str, *, thread: int, operation: str) -> tuple[dict, bytes]:
        """Атомарно закрепить метаданные и ZIP для команды show, test или export.

        Квитанция сохраняет точную версию до внешней доставки. Обновление
        общего каталога другим gateway не меняет ни подпись архива, ни его
        содержимое при повторе той же команды после сетевого сбоя/restart.
        Возвращает независимые entry и bytes; проверяет целостность ZIP.
        """
        thread, operation = _thread(thread), _operation(operation)
        _reference(reference)
        with self._transaction() as connection:
            entry = self._receipt(connection, thread, operation, "read", [reference])
            if entry is None:
                entry = self._resolve(connection, reference, thread)
                self._remember(connection, thread, operation, "read", [reference], entry)
            row = connection.execute("SELECT bundle FROM packages WHERE version=?", (entry["version"],)).fetchone()
            if row is None:
                _fail("STORAGE_ERROR", "Закрепленная версия навыка недоступна.")
            data = bytes(row["bundle"])
            package = _read_bundle(data)
            if package["version"] != entry["version"] or package["name"] != entry["name"]:
                _fail("STORAGE_ERROR", "Целостность закрепленной версии нарушена.")
            return entry, data

    def request_publish(self, reference: str, target: str, *, thread: int,
                        author: str, operation: str) -> dict:
        """Запрашивает публикацию видимой reference в target chat либо installation.

        thread и удостоверенный UUID author связывают подтверждение с исходным контекстом.
        Возвращает token, code, срок, имя, точную версию, источник и цель без публикации.
        operation сохраняет тот же запрос при повторе доставки, даже после обновления имени.
        Подтверждение действует пять минут; включение навыка в любых тредах не производится.
        """
        thread, operation = _thread(thread), _operation(operation)
        author = _guid(author, "INVALID_AUTHOR")
        _reference(reference)
        if not isinstance(target, str) or target not in {"chat", "installation"}:
            _fail("INVALID_TARGET", "Публикация возможна в чат или установку.")
        inputs = [reference, target, author]
        with self._transaction() as connection:
            existing = self._receipt(connection, thread, operation, "request_publish", inputs)
            if existing is not None:
                return existing
            entry = self._resolve(connection, reference, thread)
            result = {"token": secrets.token_urlsafe(24), "code": secrets.token_hex(6),
                      "expires_at": int(time.time()) + CONFIRM_TTL_SECONDS,
                      "name": entry["name"], "version": entry["version"],
                      "source": entry["scope"], "target": target}
            connection.execute("INSERT INTO confirmations VALUES (?,?,?,?,?,?,?,?,?,?,0)",
                               (result["token"], result["code"], self.chat_id, thread, author,
                                entry["name"], entry["version"], entry["scope"], target, result["expires_at"]))
            self._remember(connection, thread, operation, "request_publish", inputs, result)
            return result

    def confirm(self, token: str, *, thread: int, author: str, operation: str) -> dict:
        """Публикует закрепленную версию по token либо короткому коду подтверждения.

        Проверяет исходные чат, thread, UUID author, срок и однократность подтверждения.
        operation атомарно сохраняет метаданные результата вместе с обновлением каталога;
        повтор с той же квитанцией возвращает их даже после истечения срока подтверждения.
        Меняет только заявленный каталог, сохраняет историю и не включает навык в тредах.
        """
        thread, operation = _thread(thread), _operation(operation)
        author = _guid(author, "INVALID_AUTHOR")
        if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{12,64}", token):
            _fail("INVALID_TOKEN", "Некорректный код подтверждения.")
        inputs = [token, author]
        with self._transaction() as connection:
            existing = self._receipt(connection, thread, operation, "confirm", inputs)
            if existing is not None:
                return existing
            row = connection.execute("SELECT * FROM confirmations WHERE token=? OR code=?",
                                     (token, token)).fetchone()
            if row is None:
                _fail("INVALID_TOKEN", "Подтверждение не найдено.")
            if row["chat"] != self.chat_id or row["thread"] != thread or row["author"] != author:
                _fail("CONFIRMATION_FORBIDDEN", "Подтверждение принадлежит другому контексту или автору.")
            if row["used"]:
                _fail("CONFIRMATION_USED", "Подтверждение уже использовано.")
            if row["expires_at"] <= time.time():
                _fail("CONFIRMATION_EXPIRED", "Срок подтверждения истек.")
            chat, selected_thread = self._location(row["target"], thread)
            connection.execute("INSERT INTO catalog VALUES (?,?,?,?,?) "
                               "ON CONFLICT(scope,chat,thread,name) DO UPDATE SET version=excluded.version",
                               (row["target"], chat, selected_thread, row["name"], row["version"]))
            connection.execute("UPDATE confirmations SET used=1 WHERE token=?", (row["token"],))
            result = self._entry(connection, row["version"], row["target"], thread)
            self._remember(connection, thread, operation, "confirm", inputs, result)
            return result

    def enable(self, reference: str, *, thread: int, operation: str) -> dict:
        """Включает видимую reference только в указанном положительном thread.

        Закрепляет текущий digest и область, поэтому обновление каталога не меняет активацию.
        Возвращает метаданные с enabled=True; в треде допускается восемь различных имен.
        operation закрепляет исходный ответ: повтор не включает навык заново после disable.
        Остальные треды, каталоги и ранее созданные снимки хода остаются прежними.
        """
        thread, operation = _thread(thread), _operation(operation)
        _reference(reference)
        inputs = [reference]
        with self._transaction() as connection:
            existing = self._receipt(connection, thread, operation, "enable", inputs)
            if existing is not None:
                return existing
            entry = self._resolve(connection, reference, thread)
            count = connection.execute("SELECT COUNT(*) FROM bindings WHERE chat=? AND thread=? AND name!=?",
                                       (self.chat_id, thread, entry["name"])).fetchone()[0]
            if count >= MAX_ACTIVE:
                _fail("ACTIVE_LIMIT", "В треде допускается не более восьми активных навыков.")
            connection.execute("INSERT INTO bindings VALUES (?,?,?,?,?) "
                               "ON CONFLICT(chat,thread,name) DO UPDATE SET version=excluded.version,scope=excluded.scope",
                               (self.chat_id, thread, entry["name"], entry["version"], entry["scope"]))
            entry["enabled"] = True
            self._remember(connection, thread, operation, "enable", inputs, entry)
            return entry

    def disable(self, reference: str, *, thread: int, operation: str) -> dict:
        """Снимает активацию reference только в указанном положительном thread.

        Явная область должна соответствовать снимаемой привязке; иначе читается каталог.
        Возвращает метаданные с enabled=False, сохраняя пакеты, каталоги и снимки хода.
        operation закрепляет этот ответ, поэтому повтор не снимает более новую активацию.
        Неизвестная ссылка отклоняется; активации остальных чатов и тредов не изменяются.
        """
        thread, operation = _thread(thread), _operation(operation)
        scope, name = _reference(reference)
        inputs = [reference]
        with self._transaction() as connection:
            existing = self._receipt(connection, thread, operation, "disable", inputs)
            if existing is not None:
                return existing
            row = connection.execute("SELECT version,scope FROM bindings WHERE chat=? AND thread=? AND name=?",
                                     (self.chat_id, thread, name)).fetchone()
            if row is not None and (scope is None or row["scope"] == scope):
                result = self._entry(connection, row["version"], row["scope"], thread, enabled=False)
                connection.execute("DELETE FROM bindings WHERE chat=? AND thread=? AND name=?",
                                   (self.chat_id, thread, name))
            else:
                result = self._resolve(connection, reference, thread)
                result["enabled"] = False
            self._remember(connection, thread, operation, "disable", inputs, result)
            return result

    def active(self, thread: int) -> list[dict]:
        """Возвращает закрепленные версии треда независимо от обновлений общих каталогов."""
        thread = _thread(thread)
        with self._transaction() as connection:
            rows = connection.execute("SELECT version,scope FROM bindings WHERE chat=? AND thread=? ORDER BY name",
                                      (self.chat_id, thread)).fetchall()
            return [self._entry(connection, row["version"], row["scope"], thread, enabled=True) for row in rows]

    def snapshot(self, *, thread: int, operation: str) -> list[dict]:
        """Закрепляет активные версии thread для хода, обозначенного operation.

        Первый вызов сохраняет digest под общей транзакцией: максимум восемь навыков
        и 8 MiB распакованных файлов. Возвращает отсортированные wire-пакеты с base64.
        Повтор той же квитанции восстанавливает прежние байты, включая пустой снимок,
        несмотря на обновления или disable; пакеты и активация при чтении не изменяются.
        """
        thread, operation = _thread(thread), _operation(operation)
        with self._transaction() as connection:
            pins = self._receipt(connection, thread, operation, "snapshot", [])
            if pins is None:
                rows = connection.execute("SELECT b.name,b.version,b.scope,p.size FROM bindings b "
                                          "JOIN packages p ON p.version=b.version WHERE b.chat=? AND b.thread=? "
                                          "ORDER BY b.name", (self.chat_id, thread)).fetchall()
                if len(rows) > MAX_ACTIVE:
                    _fail("ACTIVE_LIMIT", "Слишком много активных навыков.")
                if sum(row["size"] for row in rows) > MAX_BYTES:
                    _fail("SNAPSHOT_TOO_LARGE", "Суммарный размер навыков хода превышает 8 MiB.")
                pins = [{"name": row["name"], "version": row["version"], "scope": row["scope"]} for row in rows]
                self._remember(connection, thread, operation, "snapshot", [], pins)
            packets = []
            for pin in pins:
                row = connection.execute("SELECT bundle FROM packages WHERE version=?", (pin["version"],)).fetchone()
                if row is None:
                    _fail("STORAGE_ERROR", "Закрепленная версия навыка недоступна.")
                package = _read_bundle(bytes(row[0]))
                if package["version"] != pin["version"] or package["name"] != pin["name"]:
                    _fail("STORAGE_ERROR", "Целостность закрепленной версии нарушена.")
                packets.append({**pin, "files": [{"path": path, "data": base64.b64encode(content).decode("ascii")}
                                                 for path, content in sorted(package["files"].items())]})
            return packets
