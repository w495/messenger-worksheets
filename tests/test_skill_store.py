"""Проверки изоляции, безопасного ZIP, публикации и квитанций реестра навыков."""

import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import multiprocessing
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
import threading
import unittest
from unittest.mock import patch
import warnings
import zipfile

from messenger_worksheets.skill_store import (CONFIRM_TTL_SECONDS, SkillError, SkillStore,
                                              decode_packet, skill_metadata, validate_packet)


CHAT = "0/0/11111111-1111-4111-8111-111111111111"
OTHER_CHAT = "0/0/22222222-2222-4222-8222-222222222222"
AUTHOR = "33333333-3333-4333-8333-333333333333"
OTHER_AUTHOR = "44444444-4444-4444-8444-444444444444"


def make_bundle(name="example", body="Первая версия", files=None, metadata=None):
    """Создает небольшой ZIP для проверки публичного интерфейса реестра."""
    output = io.BytesIO()
    if metadata is None:
        metadata = f"---\nname: {name}\ndescription: Пример навыка\n---\n{body}\n"
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("SKILL.md", metadata.encode("utf-8"))
        for path, content in (files or {}).items():
            archive.writestr(path, content)
    return output.getvalue()


def process_gateway(root, bundle, barrier, output):
    """Имитирует независимый gateway с теми же квитанциями и общей SQLite."""
    try:
        store = SkillStore(Path(root), CHAT)
        barrier.wait(timeout=10)
        imported = store.import_bundle(bundle, thread=1, author=AUTHOR, operation="process-import")
        enabled = store.enable("example", thread=1, operation="process-enable")
        snapshot = store.snapshot(thread=1, operation="process-turn")
        output.put((imported["version"], enabled["version"], snapshot[0]["version"]))
    except Exception as error:
        output.put(("error", type(error).__name__, getattr(error, "code", "unknown")))


def crash_gateway(root, bundle):
    """Обрывает процесс после записи версии, но до сохранения квитанции и COMMIT."""
    store = SkillStore(Path(root), CHAT)

    def interrupt_before_receipt(*args, **kwargs):
        """Имитирует внезапное завершение gateway внутри открытой транзакции."""
        os._exit(17)

    store._remember = interrupt_before_receipt
    store.import_bundle(bundle, thread=1, author=AUTHOR, operation="crashed-import")


def quota_process_gateway(root, bundle, operation, barrier, output):
    """Проверяет выделение последней общей квоты независимым процессом gateway.

    После барьера импортирует уникальную версию и передает только digest либо код
    безопасной ошибки. Лимиты наследуются через fork, а все проверки и вставка
    выполняются штатным интерфейсом реестра без ручной записи в его SQLite.
    """
    try:
        store = SkillStore(Path(root), CHAT)
        barrier.wait(timeout=10)
        imported = store.import_bundle(bundle, thread=1, author=AUTHOR, operation=operation)
        output.put(("ok", imported["version"]))
    except SkillError as error:
        output.put(("error", error.code))
    except Exception as error:
        output.put(("unexpected", type(error).__name__))


class SkillStoreTests(unittest.TestCase):
    """Проверяет публичный контракт в частном временном каталоге."""

    def setUp(self):
        """Создает отдельный реестр без контакта с пользовательскими данными."""
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "registry"
        self.store = SkillStore(self.root, CHAT)
        self.sequence = 0

    def operation(self):
        """Возвращает уникальную квитанцию для очередного действия теста."""
        self.sequence += 1
        return f"test-{self.sequence}"

    def import_skill(self, name="example", body="Первая версия", thread=1, **options):
        """Импортирует тестовый пакет в выбранный тред с корректным автором."""
        return self.store.import_bundle(make_bundle(name, body, **options), thread=thread,
                                        author=AUTHOR, operation=self.operation())

    def publish(self, reference="example", target="chat", thread=1):
        """Явно запрашивает и подтверждает публикацию тестовой версии."""
        request = self.store.request_publish(reference, target, thread=thread,
                                             author=AUTHOR, operation=self.operation())
        return self.store.confirm(request["token"], thread=thread,
                                  author=AUTHOR, operation=self.operation())

    def assert_code(self, code, function, *args, **kwargs):
        """Сверяет стабильный код отказа без зависимости от текста ошибки."""
        with self.assertRaises(SkillError) as caught:
            function(*args, **kwargs)
        self.assertEqual(code, caught.exception.code)
        return caught.exception

    def test_import_only_thread_and_deterministic_content_address(self):
        """Импорт виден только треду, не активируется и имеет воспроизводимый digest."""
        imported = self.import_skill(files={"references/readme.txt": b"data", "scripts/check.py": b"pass\n"})
        self.assertEqual("thread", imported["scope"])
        self.assertFalse(imported["enabled"])
        self.assertTrue(imported["has_resources"])
        self.assertEqual(3, imported["files"])
        self.assertEqual([], self.store.active(1))
        self.assertEqual([], self.store.list_entries(2))
        other = SkillStore(self.root, OTHER_CHAT)
        self.assertEqual([], other.list_entries(1))
        bundle = self.store.bundle("example", 1)
        self.assertEqual(imported["version"], hashlib.sha256(bundle).hexdigest())
        self.assertEqual(bundle, self.store.bundle("thread/example", 1))
        replay = self.store.import_bundle(bundle, thread=1, author=AUTHOR, operation=self.operation())
        self.assertEqual(imported["version"], replay["version"])

    def test_three_scopes_precedence_and_no_automatic_enable(self):
        """Три области выбираются явно, ближайшая имеет приоритет, активация остается локальной."""
        installation_version = self.import_skill(body="Установка")["version"]
        self.publish(target="installation")
        chat_version = self.import_skill(body="Чат")["version"]
        self.publish(target="chat")
        thread_version = self.import_skill(body="Тред")["version"]
        entries = self.store.list_entries(1)
        self.assertEqual(["thread", "chat", "installation"], [entry["scope"] for entry in entries])
        self.assertEqual(thread_version, self.store.get("example", 1)["version"])
        self.assertEqual(chat_version, self.store.get("chat/example", 1)["version"])
        self.assertEqual(installation_version, self.store.get("installation/example", 1)["version"])
        self.assertEqual(chat_version, self.store.get("example", 2)["version"])
        other = SkillStore(self.root, OTHER_CHAT)
        self.assertEqual(installation_version, other.get("example", 1)["version"])
        self.assert_code("NOT_FOUND", other.get, "chat/example", 1)
        self.assert_code("NOT_FOUND", self.store.get, "thread/example", 2)
        self.assertEqual([], self.store.active(2))
        self.assertEqual([], other.active(1))
        self.assertEqual([], self.store.active(1))

    def test_enable_pins_version_across_promotion_and_update(self):
        """Обновление общего каталога не меняет ранее включенную версию другого треда."""
        first = self.import_skill()["version"]
        self.publish()
        self.store.enable("chat/example", thread=2, operation=self.operation())
        second = self.import_skill(body="Обновление")["version"]
        self.publish()
        self.assertEqual(second, self.store.get("chat/example", 2)["version"])
        self.assertEqual(first, self.store.active(2)[0]["version"])
        self.store.enable("chat/example", thread=2, operation=self.operation())
        self.assertEqual(second, self.store.active(2)[0]["version"])
        self.assertEqual([], self.store.active(1))

    def test_snapshot_replay_preserves_files_after_update_and_disable(self):
        """Квитанция хода сохраняет точные файлы после обновлений и отключения навыка."""
        first = self.import_skill(files={"assets/data.txt": b"original"})
        self.store.enable("example", thread=1, operation=self.operation())
        packet = self.store.snapshot(thread=1, operation="turn-original")
        self.assertEqual({"name", "version", "scope", "files"}, set(packet[0]))
        self.assertEqual(["SKILL.md", "assets/data.txt"], [file["path"] for file in packet[0]["files"]])
        self.assertEqual(b"original", base64.b64decode(packet[0]["files"][1]["data"]))
        self.import_skill(body="Новая версия", files={"assets/data.txt": b"changed"})
        self.store.enable("example", thread=1, operation=self.operation())
        changed = self.store.snapshot(thread=1, operation="turn-changed")
        self.assertNotEqual(first["version"], changed[0]["version"])
        self.store.disable("example", thread=1, operation=self.operation())
        self.assertEqual([], self.store.active(1))
        self.assertEqual(packet, self.store.snapshot(thread=1, operation="turn-original"))
        self.assertEqual(changed, SkillStore(self.root, CHAT).snapshot(thread=1, operation="turn-changed"))
        self.assertEqual([], self.store.snapshot(thread=1, operation="turn-empty"))
        self.store.enable("example", thread=1, operation=self.operation())
        self.assertEqual([], self.store.snapshot(thread=1, operation="turn-empty"))

    def test_worker_packet_validation_checks_digest_and_safe_content(self):
        """Worker проверяет digest, пути, base64 и метаданные до материализации навыка."""
        self.import_skill(files={"assets/data.txt": b"original"})
        self.store.enable("example", thread=1, operation=self.operation())
        packet = self.store.snapshot(thread=1, operation=self.operation())[0]
        self.assertEqual(packet, validate_packet(packet))
        self.assertEqual(b"original", decode_packet(packet)["assets/data.txt"])
        self.assertEqual(("example", "Пример навыка"), skill_metadata(decode_packet(packet)["SKILL.md"]))
        self.assert_code("INVALID_METADATA", skill_metadata, "not bytes")
        wrong = {**packet, "version": "0" * 64}
        self.assert_code("VERSION_MISMATCH", validate_packet, wrong)
        wrong = {**packet, "name": "another-name"}
        self.assert_code("VERSION_MISMATCH", decode_packet, wrong)
        wrong = {**packet, "files": [*packet["files"], packet["files"][0]]}
        self.assert_code("INVALID_PACKET", decode_packet, wrong)
        wrong = {**packet, "files": [{"path": "../escaped", "data": ""}]}
        self.assert_code("UNSAFE_PATH", decode_packet, wrong)
        wrong = {**packet, "files": [{"path": "SKILL.md", "data": "not base64"}]}
        self.assert_code("INVALID_PACKET", decode_packet, wrong)
        wrong = {**packet, "files": [{"path": "SKILL.md", "data": "YR=="}]}
        self.assert_code("INVALID_PACKET", decode_packet, wrong)
        wrong = {**packet, "untrusted": "extra"}
        self.assert_code("INVALID_PACKET", decode_packet, wrong)
        wrong = {**packet, "files": [{"path": "references/\ud800", "data": ""}]}
        self.assert_code("UNSAFE_PATH", decode_packet, wrong)

    def test_import_receipt_does_not_restore_superseded_catalog(self):
        """Повтор импорта возвращает исходный ответ, сохраняя более свежую версию каталога."""
        data = make_bundle()
        first = self.store.import_bundle(data, thread=1, author=AUTHOR, operation="import-once")
        latest = self.import_skill(body="Обновление")
        self.assertEqual(first, self.store.import_bundle(data, thread=1, author=AUTHOR, operation="import-once"))
        self.assertEqual(latest["version"], self.store.get("example", 1)["version"])
        self.assert_code("OPERATION_CONFLICT", self.store.import_bundle, make_bundle(body="Другой"),
                         thread=1, author=AUTHOR, operation="import-once")
        self.assert_code("OPERATION_CONFLICT", self.store.enable, "example", thread=1, operation="import-once")

    def test_receipts_never_cross_chat_or_thread(self):
        """Одинаковые квитанции разных контекстов не раскрывают и не воспроизводят чужие данные."""
        self.store.import_bundle(make_bundle("first"), thread=1, author=AUTHOR, operation="shared-id")
        second = self.store.import_bundle(make_bundle("second"), thread=2, author=AUTHOR, operation="shared-id")
        other = SkillStore(self.root, OTHER_CHAT)
        third = other.import_bundle(make_bundle("third"), thread=1, author=AUTHOR, operation="shared-id")
        self.assertEqual("second", second["name"])
        self.assertEqual("third", third["name"])
        self.assertEqual(["first"], [item["name"] for item in self.store.list_entries(1)])
        self.assertEqual(["second"], [item["name"] for item in self.store.list_entries(2)])
        self.assertEqual(["third"], [item["name"] for item in other.list_entries(1)])

    def test_confirmation_is_exact_bound_expiring_and_single_use(self):
        """Подтверждение связано с автором, чатом, тредом, версией и сроком действия."""
        first = self.import_skill()["version"]
        with patch("messenger_worksheets.skill_store.time.time", return_value=1000):
            request = self.store.request_publish("example", "chat", thread=1, author=AUTHOR, operation="ask")
        self.assertEqual(1000 + CONFIRM_TTL_SECONDS, request["expires_at"])
        self.assertEqual(("example", first, "thread", "chat"),
                         tuple(request[key] for key in ("name", "version", "source", "target")))
        self.assertEqual(request, self.store.request_publish("example", "chat", thread=1,
                                                            author=AUTHOR, operation="ask"))
        self.import_skill(body="Изменено после запроса")
        self.assert_code("CONFIRMATION_FORBIDDEN", self.store.confirm, request["token"],
                         thread=1, author=OTHER_AUTHOR, operation=self.operation())
        self.assert_code("CONFIRMATION_FORBIDDEN", self.store.confirm, request["token"],
                         thread=2, author=AUTHOR, operation=self.operation())
        other = SkillStore(self.root, OTHER_CHAT)
        self.assert_code("CONFIRMATION_FORBIDDEN", other.confirm, request["token"],
                         thread=1, author=AUTHOR, operation="wrong-chat")
        with patch("messenger_worksheets.skill_store.time.time", return_value=1001):
            confirmed = self.store.confirm(request["code"], thread=1, author=AUTHOR, operation="confirm-once")
        self.assertEqual(first, confirmed["version"])
        self.assertEqual("chat", confirmed["scope"])
        self.assertEqual(first, self.store.get("chat/example", 1)["version"])
        self.assertEqual(confirmed, self.store.confirm(request["code"], thread=1, author=AUTHOR,
                                                     operation="confirm-once"))
        self.assert_code("CONFIRMATION_USED", self.store.confirm, request["token"], thread=1,
                         author=AUTHOR, operation=self.operation())
        expiring = self.store.request_publish("example", "installation", thread=1,
                                              author=AUTHOR, operation=self.operation())
        with patch("messenger_worksheets.skill_store.time.time", return_value=expiring["expires_at"]):
            self.assert_code("CONFIRMATION_EXPIRED", self.store.confirm, expiring["token"], thread=1,
                             author=AUTHOR, operation=self.operation())
        self.assert_code("NOT_FOUND", other.get, "example", 1)

    def test_confirmation_rejects_invalid_authors_and_targets(self):
        """Публикация не принимает произвольный текст вместо удостоверенного UUID автора."""
        self.import_skill()
        for author in (None, "", "operator", AUTHOR.upper(), "0/0/" + AUTHOR):
            if author == AUTHOR:
                continue
            self.assert_code("INVALID_AUTHOR", self.store.request_publish, "example", "chat",
                             thread=1, author=author, operation=self.operation())
        self.assert_code("INVALID_TARGET", self.store.request_publish, "example", "thread", thread=1,
                         author=AUTHOR, operation=self.operation())

    def test_expected_name_rejection_is_atomic(self):
        """Пакет генератора с чужим именем отклоняется до изменений и сохранения квитанции."""
        self.assert_code("INVALID_NAME", self.store.import_bundle, make_bundle("wrong"), thread=1,
                         author=AUTHOR, operation="create-exact", expected_name="wanted")
        self.assertEqual([], self.store.list_entries(1))
        imported = self.store.import_bundle(make_bundle("wanted"), thread=1, author=AUTHOR,
                                            operation="create-exact", expected_name="wanted")
        self.assertEqual("wanted", imported["name"])

    def test_invalid_archive_never_partially_registers(self):
        """Опасный файл после корректного SKILL.md не оставляет ни версии, ни квитанции."""
        self.assert_code("UNSAFE_PATH", self.store.import_bundle,
                         make_bundle(files={"references/ok.txt": b"ok", "../escaped.txt": b"bad"}),
                         thread=1, author=AUTHOR, operation="atomic-import")
        self.assertEqual([], self.store.list_entries(1))
        with sqlite3.connect(self.root / "registry.sqlite3") as connection:
            self.assertEqual(0, connection.execute("SELECT COUNT(*) FROM packages").fetchone()[0])
            self.assertEqual(0, connection.execute("SELECT COUNT(*) FROM receipts").fetchone()[0])
        result = self.store.import_bundle(make_bundle(), thread=1, author=AUTHOR, operation="atomic-import")
        self.assertEqual("example", result["name"])
        self.assertFalse((Path(self.temporary.name) / "escaped.txt").exists())

    def test_paths_links_case_and_duplicate_files_are_rejected(self):
        """ZIP не допускает traversal, ссылки, специальные файлы и неоднозначные имена."""
        for path in ("/absolute", "references/../escape", "references//file", "references/./file",
                     "references\\file", "C:/escape", "outside.txt"):
            with self.subTest(path=path):
                data = make_bundle(files={path: b"bad"})
                with self.assertRaises(SkillError):
                    self.store.import_bundle(data, thread=1, author=AUTHOR, operation=self.operation())
        null_path = make_bundle(files={"references/a0b": b"bad"}).replace(b"references/a0b", b"references/a\x00b")
        self.assert_code("UNSAFE_PATH", self.store.import_bundle, null_path,
                         thread=1, author=AUTHOR, operation=self.operation())
        for mode in (stat.S_IFLNK, stat.S_IFIFO, stat.S_IFSOCK):
            data = io.BytesIO(make_bundle())
            with zipfile.ZipFile(data, "a") as archive:
                info = zipfile.ZipInfo("scripts/link")
                info.create_system = 3
                info.external_attr = (mode | 0o600) << 16
                archive.writestr(info, b"target")
            self.assert_code("UNSAFE_PATH", self.store.import_bundle, data.getvalue(), thread=1,
                             author=AUTHOR, operation=self.operation())
        self.assert_code("UNSAFE_PATH", self.store.import_bundle,
                         make_bundle(files={"references/A.txt": b"a", "references/a.txt": b"b"}),
                         thread=1, author=AUTHOR, operation=self.operation())
        duplicate = io.BytesIO(make_bundle())
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            with zipfile.ZipFile(duplicate, "a") as archive:
                archive.writestr("SKILL.md", b"duplicate")
        self.assert_code("UNSAFE_PATH", self.store.import_bundle, duplicate.getvalue(), thread=1,
                         author=AUTHOR, operation=self.operation())
        self.assertEqual([], self.store.list_entries(1))

    def test_bounded_bundles_and_skill_document(self):
        """Ограничения проверяются до распаковки слишком большого или многочисленного содержимого."""
        self.assert_code("BUNDLE_TOO_LARGE", self.store.import_bundle,
                         make_bundle(files={"assets/large": b"a" * (8 * 1024 * 1024)}),
                         thread=1, author=AUTHOR, operation=self.operation())
        self.assert_code("BUNDLE_TOO_LARGE", self.store.import_bundle, make_bundle(body="a" * (32 * 1024)),
                         thread=1, author=AUTHOR, operation=self.operation())
        files = {f"references/file-{number}": b"a" for number in range(64)}
        self.assert_code("TOO_MANY_FILES", self.store.import_bundle, make_bundle(files=files),
                         thread=1, author=AUTHOR, operation=self.operation())
        self.assert_code("INVALID_BUNDLE", self.store.import_bundle, b"not a zip", thread=1,
                         author=AUTHOR, operation=self.operation())

    def test_registry_byte_quota_counts_canonical_zip_and_retains_history(self):
        """Общая квота учитывает сохраненный ZIP_STORED, отклоняя новый digest атомарно.

        Сжатый вход намного меньше сохраняемого пакета. Отказ не меняет каталог,
        привязку, снимок или квитанции; после увеличения тестового лимита тот же
        operation успешно записывается, а ранее закрепленная версия сохраняется.
        """
        original = make_bundle(body="A" * 8192)
        first = self.store.import_bundle(original, thread=1, author=AUTHOR, operation="quota-byte-seed")
        retained = len(self.store.bundle("example", 1))
        self.assertGreater(retained, len(original))
        self.store.enable("example", thread=1, operation="quota-byte-enable")
        snapshot = self.store.snapshot(thread=1, operation="quota-byte-turn")
        updated = make_bundle(body="B" * 8192)
        limit = retained + len(updated)
        with patch("messenger_worksheets.skill_store.MAX_REGISTRY_BYTES", limit):
            self.assert_code("STORAGE_FULL", self.store.import_bundle, updated,
                             thread=1, author=AUTHOR, operation="quota-byte-update")
        self.assertEqual(first["version"], self.store.get("example", 1)["version"])
        self.assertEqual(first["version"], self.store.active(1)[0]["version"])
        self.assertEqual(snapshot, self.store.snapshot(thread=1, operation="quota-byte-turn"))
        with sqlite3.connect(self.root / "registry.sqlite3") as connection:
            self.assertEqual((1, retained), connection.execute(
                "SELECT COUNT(*),SUM(length(bundle)) FROM packages").fetchone())
            self.assertEqual(0, connection.execute(
                "SELECT COUNT(*) FROM receipts WHERE operation='quota-byte-update'").fetchone()[0])
        with patch("messenger_worksheets.skill_store.MAX_REGISTRY_BYTES", 2 * retained):
            second = self.store.import_bundle(updated, thread=1, author=AUTHOR, operation="quota-byte-update")
        self.assertNotEqual(first["version"], second["version"])
        self.assertEqual(snapshot, self.store.snapshot(thread=1, operation="quota-byte-turn"))
        self.assertEqual(first["version"], self.store.active(1)[0]["version"])
        with sqlite3.connect(self.root / "registry.sqlite3") as connection:
            self.assertEqual((2, 2 * retained), connection.execute(
                "SELECT COUNT(*),SUM(length(bundle)) FROM packages").fetchone())

    def test_full_registry_reuses_existing_digest_across_chats_without_new_charge(self):
        """Известная версия доступна для повторного импорта даже при полностью занятой квоте.

        Общие лимиты проверяются для всех чатов и областей, но один digest хранится
        один раз. Новый контекст может создать каталог и квитанцию существующей версии;
        другая версия при этом не получает ни пакета, ни записи каталога, ни квитанции.
        """
        data = make_bundle()
        first = self.store.import_bundle(data, thread=1, author=AUTHOR, operation="quota-existing")
        retained = len(self.store.bundle("example", 1))
        other = SkillStore(self.root, OTHER_CHAT)
        with patch("messenger_worksheets.skill_store.MAX_REGISTRY_BYTES", retained), \
                patch("messenger_worksheets.skill_store.MAX_REGISTRY_PACKAGES", 1):
            repeated = self.store.import_bundle(data, thread=1, author=AUTHOR, operation="quota-existing")
            thread_copy = self.store.import_bundle(data, thread=2, author=AUTHOR, operation="quota-other-thread")
            chat_copy = other.import_bundle(data, thread=1, author=AUTHOR, operation="quota-other-chat")
            self.assertEqual(first, repeated)
            self.assertEqual(first["version"], thread_copy["version"])
            self.assertEqual(first["version"], chat_copy["version"])
            self.assert_code("STORAGE_FULL", other.import_bundle, make_bundle("another-skill"),
                             thread=1, author=AUTHOR, operation="quota-new-name")
        self.assertEqual(["example"], [entry["name"] for entry in other.list_entries(1)])
        with sqlite3.connect(self.root / "registry.sqlite3") as connection:
            self.assertEqual((1, retained), connection.execute(
                "SELECT COUNT(*),SUM(length(bundle)) FROM packages").fetchone())
            self.assertEqual(3, connection.execute("SELECT COUNT(*) FROM receipts").fetchone()[0])
            self.assertEqual(0, connection.execute(
                "SELECT COUNT(*) FROM receipts WHERE operation='quota-new-name'").fetchone()[0])

    def test_two_threads_compete_for_last_registry_package_slot(self):
        """Два потока не могут одновременно занять последний слот общего числа версий.

        Барьер направляет разные digest в конкурирующие импорты при одном свободном
        слоте. Ровно одна транзакция завершается, вторая получает STORAGE_FULL;
        проигравшая не оставляет ни пакета, ни каталога, ни квитанции.
        """
        self.import_skill(name="seed")
        barrier = threading.Barrier(2)

        def candidate(index):
            """Отправляет независимую версию после общего барьера и возвращает итог импорта."""
            barrier.wait(timeout=10)
            try:
                result = self.store.import_bundle(make_bundle(f"candidate-{index}"), thread=1,
                                                  author=AUTHOR, operation=f"quota-thread-{index}")
                return "ok", result["name"]
            except SkillError as error:
                return "error", error.code

        with patch("messenger_worksheets.skill_store.MAX_REGISTRY_PACKAGES", 2):
            with ThreadPoolExecutor(max_workers=2) as executor:
                futures = [executor.submit(candidate, index) for index in range(2)]
                results = [future.result(timeout=15) for future in futures]
        self.assertEqual(1, sum(result[0] == "ok" for result in results))
        self.assertEqual([("error", "STORAGE_FULL")], [result for result in results if result[0] != "ok"])
        self.assertEqual(2, len(self.store.list_entries(1)))
        with sqlite3.connect(self.root / "registry.sqlite3") as connection:
            self.assertEqual(2, connection.execute("SELECT COUNT(*) FROM packages").fetchone()[0])
            self.assertEqual(2, connection.execute("SELECT COUNT(*) FROM receipts").fetchone()[0])

    def test_two_processes_compete_for_last_registry_byte_slot(self):
        """Два процесса gateway атомарно делят последний остаток общей квоты байтов.

        Канонические пакеты имеют равный размер, а места остается ровно для одного.
        После конкуренции сохранены только исходная и одна новая версии; сумма BLOB
        равна лимиту, проигравшая транзакция возвращает STORAGE_FULL без квитанции.
        """
        self.import_skill(body="A" * 8192)
        retained = len(self.store.bundle("example", 1))
        context = multiprocessing.get_context("fork")
        barrier = context.Barrier(2)
        output = context.Queue()
        processes = [context.Process(target=quota_process_gateway,
                                     args=(str(self.root), make_bundle(body=body * 8192),
                                           f"quota-process-{index}", barrier, output))
                     for index, body in enumerate(("B", "C"))]
        try:
            with patch("messenger_worksheets.skill_store.MAX_REGISTRY_BYTES", 2 * retained):
                for process in processes:
                    process.start()
                results = [output.get(timeout=20) for _ in processes]
                for process in processes:
                    process.join(timeout=10)
                    self.assertEqual(0, process.exitcode)
        finally:
            for process in processes:
                if process.is_alive():
                    process.terminate()
                    process.join(timeout=5)
            output.close()
        self.assertEqual(1, sum(result[0] == "ok" for result in results))
        self.assertEqual([("error", "STORAGE_FULL")], [result for result in results if result[0] != "ok"])
        with sqlite3.connect(self.root / "registry.sqlite3") as connection:
            self.assertEqual((2, 2 * retained), connection.execute(
                "SELECT COUNT(*),SUM(length(bundle)) FROM packages").fetchone())
            self.assertEqual(2, connection.execute("SELECT COUNT(*) FROM receipts").fetchone()[0])

    def test_straightforward_yaml_and_folded_description(self):
        """Обычные кавычки и folded description читаются без внешнего YAML-парсера."""
        metadata = "---\nname: 'example'\ndescription: >-\n  Первая строка\n  продолжение\n\n  Второй абзац\n---\nТело\n"
        entry = self.import_skill(metadata=metadata)
        self.assertEqual("Первая строка продолжение\nВторой абзац", entry["description"])
        metadata = '---\nname: "example"\ndescription: "Строка: с # символом"\n---\n'
        entry = self.import_skill(metadata=metadata)
        self.assertEqual("Строка: с # символом", entry["description"])
        for header in ("name: example\nname: repeated\ndescription: text",
                       "name: example\ndescription: &anchor text",
                       "name: example\ndescription: [one, two]",
                       "name: example\ndescription: text\nmetadata: nested",
                       "name: example\ndescription: true",
                       "name: example\ndescription: text: nested"):
            self.assert_code("UNSUPPORTED_YAML", self.store.import_bundle,
                             make_bundle(metadata=f"---\n{header}\n---\n"),
                             thread=1, author=AUTHOR, operation=self.operation())

    def test_active_count_and_snapshot_total_byte_budgets(self):
        """Число включенных навыков и общий размер хода ограничены отдельно."""
        for number in range(8):
            self.import_skill(name=f"skill-{number}")
            self.store.enable(f"skill-{number}", thread=1, operation=self.operation())
        self.import_skill(name="ninth")
        self.assert_code("ACTIVE_LIMIT", self.store.enable, "ninth", thread=1, operation=self.operation())
        self.assertEqual(8, len(self.store.snapshot(thread=1, operation=self.operation())))
        self.import_skill(name="large-one", thread=2, files={"assets/data": b"a" * (4 * 1024 * 1024)})
        self.import_skill(name="large-two", thread=2, files={"assets/data": b"b" * (4 * 1024 * 1024)})
        self.store.enable("large-one", thread=2, operation=self.operation())
        self.store.enable("large-two", thread=2, operation=self.operation())
        self.assert_code("SNAPSHOT_TOO_LARGE", self.store.snapshot, thread=2, operation="large-turn")
        self.store.disable("large-two", thread=2, operation=self.operation())
        self.assertEqual(1, len(self.store.snapshot(thread=2, operation="large-turn")))

    def test_disable_and_enable_replay_do_not_repeat_state_changes(self):
        """Повтор доставки enable/disable возвращает прежний ответ без нового переключения."""
        self.import_skill()
        enabled = self.store.enable("example", thread=1, operation="enable-once")
        disabled = self.store.disable("example", thread=1, operation="disable-once")
        self.assertEqual(enabled, self.store.enable("example", thread=1, operation="enable-once"))
        self.assertEqual([], self.store.active(1))
        self.store.enable("example", thread=1, operation=self.operation())
        self.assertEqual(disabled, self.store.disable("example", thread=1, operation="disable-once"))
        self.assertEqual(1, len(self.store.active(1)))

    def test_storage_rejects_symlink_ancestors_hardlinks_and_special_files(self):
        """Реестр не открывается через symlink и не использует hardlink или FIFO как служебный файл."""
        parent = Path(self.temporary.name)
        alias = parent / "alias"
        alias.symlink_to(self.root, target_is_directory=True)
        self.assert_code("UNSAFE_STORAGE", SkillStore, alias / "child", CHAT)
        hardlink = parent / "database-copy"
        os.link(self.root / "registry.sqlite3", hardlink)
        self.assert_code("UNSAFE_STORAGE", self.store.list_entries, 1)
        hardlink.unlink()
        lock = self.root / "registry.lock"
        lock.unlink()
        os.mkfifo(lock, mode=0o600)
        self.assert_code("UNSAFE_STORAGE", self.store.list_entries, 1)
        lock.unlink()
        lock.symlink_to(self.root / "registry.sqlite3")
        self.assert_code("UNSAFE_STORAGE", self.store.list_entries, 1)
        lock.unlink()
        self.assertEqual([], self.store.list_entries(1))
        os.chmod(self.root, 0o755)
        self.assert_code("UNSAFE_STORAGE", self.store.list_entries, 1)
        os.chmod(self.root, 0o700)
        for path in self.root.iterdir():
            self.assertEqual(0, path.stat().st_mode & 0o077)

    def test_inputs_are_bounded_and_errors_do_not_echo_paths(self):
        """Некорректный контекст и небезопасные ссылки отклоняются короткими безопасными ошибками."""
        for chat in ("0/0/invalid", "0/0/" + AUTHOR.upper(), "other", None):
            if chat == "0/0/" + AUTHOR:
                continue
            self.assert_code("INVALID_CHAT", SkillStore, self.root, chat)
        for thread in (True, 0, -1, "1", 2**64):
            self.assert_code("INVALID_THREAD", self.store.list_entries, thread)
        self.assert_code("INVALID_OPERATION", self.store.snapshot, thread=1, operation="a" * 257)
        self.assert_code("INVALID_OPERATION", self.store.snapshot, thread=1, operation="two words")
        error = self.assert_code("INVALID_REFERENCE", self.store.get, "../../private-secret", 1)
        self.assertNotIn("private-secret", str(error))
        self.assert_code("NOT_FOUND", self.store.get, "missing", 1)
        self.assert_code("INVALID_TOKEN", self.store.confirm, "x" * 10000,
                         thread=1, author=AUTHOR, operation=self.operation())

    def test_multiple_gateways_share_atomic_receipts(self):
        """Два независимых процесса используют одну версию, привязку и квитанцию без гонок."""
        context = multiprocessing.get_context("fork")
        barrier = context.Barrier(2)
        output = context.Queue()
        processes = [context.Process(target=process_gateway, args=(str(self.root), make_bundle(), barrier, output))
                     for _ in range(2)]
        for process in processes:
            process.start()
        try:
            results = [output.get(timeout=20) for _ in processes]
            for process in processes:
                process.join(timeout=10)
                self.assertEqual(0, process.exitcode)
        finally:
            for process in processes:
                if process.is_alive():
                    process.terminate()
                    process.join(timeout=5)
            output.close()
        self.assertEqual(results[0], results[1])
        self.assertNotEqual("error", results[0][0])
        self.assertEqual(1, len(self.store.active(1)))
        with sqlite3.connect(self.root / "registry.sqlite3") as connection:
            self.assertEqual(1, connection.execute("SELECT COUNT(*) FROM packages").fetchone()[0])
            self.assertEqual(3, connection.execute("SELECT COUNT(*) FROM receipts").fetchone()[0])

    def test_threads_in_one_process_also_serialize(self):
        """Отдельные потоки gateway согласуют одну квитанцию с помощью flock."""
        bundle = make_bundle()
        with ThreadPoolExecutor(max_workers=4) as executor:
            futures = [executor.submit(self.store.import_bundle, bundle, thread=1,
                                       author=AUTHOR, operation="threaded-import") for _ in range(8)]
            results = [future.result(timeout=10) for future in futures]
        self.assertTrue(all(result == results[0] for result in results))
        self.assertEqual(1, len(self.store.list_entries(1)))

    def test_process_crash_rolls_back_package_and_receipt_together(self):
        """Восстановление SQLite откатывает прерванный импорт и разрешает безопасный повтор."""
        bundle = make_bundle()
        process = multiprocessing.get_context("fork").Process(target=crash_gateway,
                                                              args=(str(self.root), bundle))
        process.start()
        process.join(timeout=10)
        try:
            self.assertEqual(17, process.exitcode)
        finally:
            if process.is_alive():
                process.terminate()
                process.join(timeout=5)
        recovered = SkillStore(self.root, CHAT)
        self.assertEqual([], recovered.list_entries(1))
        result = recovered.import_bundle(bundle, thread=1, author=AUTHOR, operation="crashed-import")
        self.assertEqual(result, recovered.import_bundle(bundle, thread=1, author=AUTHOR,
                                                        operation="crashed-import"))
        with sqlite3.connect(self.root / "registry.sqlite3") as connection:
            self.assertEqual(1, connection.execute("SELECT COUNT(*) FROM packages").fetchone()[0])
            self.assertEqual(1, connection.execute("SELECT COUNT(*) FROM receipts").fetchone()[0])


if __name__ == "__main__":
    unittest.main()
