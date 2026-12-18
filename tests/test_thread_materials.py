"""Проверить постоянные исходники и полный журнал треда без живых API."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from messenger_codex.bridge import ArtifactDeliveryRetry, Bridge, Messenger
from messenger_worksheets.thread_context import ThreadContextStore


class ArchivingBridge(Bridge):
    """Включить архивирование в общем мосте для офлайн-сценариев."""

    uses_thread_context = True


class MaterialDownloadClient:
    def __init__(self, content):
        """Запомнить искусственные bytes файлов и журнал preview/confirm."""
        self.content = content
        self.calls = []

    def download_media(self, file_id, *, target, max_bytes, confirm_fingerprint=None):
        """Имитировать двухфазное скачивание исключительно в тестовый каталог."""
        self.calls.append((file_id, max_bytes, confirm_fingerprint))
        if confirm_fingerprint is None:
            return {"fingerprint": "fixture-preview"}
        if confirm_fingerprint != "fixture-preview":
            raise ValueError("bad_fixture_fingerprint")
        with Path(target).open("xb") as stream:
            stream.write(self.content[file_id])
        return {"outcome": "confirmed"}


class ThreadMaterialsTest(unittest.TestCase):
    def setUp(self):
        """Создать независимые gateway, SQLite и тестовый Messenger."""
        self.directory = self.enterContext(tempfile.TemporaryDirectory())
        self.base = Path(self.directory)
        self.database = sqlite3.connect(":memory:")
        self.addCleanup(self.database.close)
        self.messenger = Mock(spec=Messenger)
        self.messenger.chat = "0/0/00000000-0000-0000-0000-000000000000"
        self.messenger.identity = {"guid": "service"}
        self.messenger.send.return_value = 777
        self.messenger.context_messages.return_value = []
        self.bridge = ArchivingBridge(self.database, self.messenger, self.base / "gateway")
        self.bridge._task = Mock(return_value=("Подготовлено", ()))
        self.bridge._draft = Mock(return_value=("Ответ", "fixture-session"))

    def test_downloader_preserves_documents_images_and_order(self):
        """Скачать документ и обе формы галереи с порядком и исходными именами."""
        messenger = object.__new__(Messenger)
        messenger.client = MaterialDownloadClient({"first": b"jpg", "second": b"png", "pdf": b"%PDF-1.7"})
        paths = messenger.download_attachments([
            {"type": "gallery", "file_id": "first", "name": "first.jpg", "size": 3},
            {"kind": "gallery_item", "Image": {"FileInfo": {"Id2": "second", "Name": "second.png", "Size": 3}}},
            {"type": "document", "file_id": "pdf", "name": "источник.pdf", "size": 0},
        ], self.base)
        self.assertEqual([path.name for path in paths], ["001-first.jpg", "002-second.png", "003-источник.pdf"])
        self.assertEqual([path.read_bytes() for path in paths], [b"jpg", b"png", b"%PDF-1.7"])
        self.assertEqual(len(messenger.client.calls), 6)
        self.assertTrue(all(path.stat().st_mode & 0o777 == 0o600 for path in paths))

    def test_downloader_rejects_traversal_unknown_media_and_missing_id(self):
        """Не превращать неверные метаданные или опасное имя в тихо пропущенный файл."""
        messenger = object.__new__(Messenger)
        messenger.client = MaterialDownloadClient({"file": b"data"})
        for item in (
            {"type": "document", "file_id": "file", "name": "../outside.pdf"},
            {"type": "document", "file_id": "file", "name": "x\\outside.pdf"},
            {"type": "document", "file_id": "file", "name": "bad\nname.pdf"},
            {"type": "unknown", "file_id": "file", "name": "source.pdf"},
            {"type": "document", "name": "source.pdf"},
        ):
            with self.subTest(item=item), self.assertRaises(ValueError):
                messenger.download_attachments([item], self.base)
        self.assertEqual(messenger.client.calls, [])

    def test_downloader_does_not_trust_declared_file_size(self):
        """Отклонить фактически большой файл при ложном маленьком Size."""
        messenger = object.__new__(Messenger)
        client = Mock()
        def fake_download(file_id, *, target, max_bytes, confirm_fingerprint=None):
            """Создать разреженный oversized-файл без расхода памяти теста."""
            if confirm_fingerprint is None:
                return {"fingerprint": "fixture-preview"}
            with Path(target).open("xb") as stream:
                stream.truncate(max_bytes + 1)
            return {"outcome": "confirmed"}
        client.download_media.side_effect = fake_download
        messenger.client = client
        with self.assertRaisesRegex(ValueError, "file_invalid"):
            messenger.download_attachments([
                {"type": "document", "file_id": "file", "name": "source.pdf", "size": 1},
            ], self.base)

    def test_full_archive_survives_bounded_retention_and_source_removal(self):
        """Сохранить больше двадцати полных текстов и больше тридцати двух файлов."""
        store = self.bridge._context_store()
        for stamp in range(100, 145):
            store.remember(100, stamp, "user", f"Запрос {stamp}\n" + "Ж" * 10000)
            source = self.base / f"source-{stamp}.txt"
            source.write_text(f"Исходник {stamp}")
            store.remember_files(100, stamp, (source,))
            source.unlink()
        bounded = store.snapshot(100, 150)
        full = store.archive_snapshot(100, 150)
        self.assertLessEqual(len(bounded["messages"]), 21)
        self.assertLessEqual(len(bounded["files"]), 32)
        rows = [json.loads(line) for line in full["transcript"].splitlines()]
        self.assertEqual(len(rows), 45)
        self.assertTrue(all(len(item["text"]) > 10000 for item in rows))
        self.assertEqual(len(full["files"]), 45)
        self.assertTrue(all(Path(item["path"]).is_file() for item in full["files"]))

    def test_archive_quota_refuses_new_file_without_evicting_original(self):
        """Отклонить переполнение явно, сохранив первый исходник и его checksum."""
        store = self.bridge._context_store()
        store.ARCHIVE_BYTES = 4
        first = self.base / "first.txt"
        first.write_bytes(b"1234")
        store.archive_files(100, 100, (first,))
        second = self.base / "second.txt"
        second.write_bytes(b"5")
        with self.assertRaisesRegex(ValueError, "capacity exceeded"):
            store.archive_files(100, 101, (second,))
        files = store.archive_snapshot(100, 102)["files"]
        self.assertEqual(len(files), 1)
        self.assertEqual(Path(files[0]["path"]).read_bytes(), b"1234")

    def test_archive_text_quota_counts_real_jsonl_and_preserves_old_records(self):
        """Учесть JSON-экранирование и поля при квоте полного журнала."""
        store = self.bridge._context_store()
        store.remember(100, 100, "user", "Первый запрос")
        original = store.archive_snapshot(100, 100)["transcript"]
        store.ARCHIVE_TEXT_BYTES = len(original.encode("utf-8")) + 50
        with self.assertRaisesRegex(ValueError, "capacity exceeded"):
            store.remember(100, 101, "user", '"' * 40)
        self.assertEqual(store.archive_snapshot(100, 200)["transcript"], original)

    def test_archive_file_count_quota_is_explicit(self):
        """Не вытеснять первый исходник при достижении предела числа файлов."""
        store = self.bridge._context_store()
        store.ARCHIVE_FILES = 1
        first = self.base / "first"
        first.write_bytes(b"first")
        store.archive_files(100, 100, (first,))
        second = self.base / "second"
        second.write_bytes(b"second")
        with self.assertRaisesRegex(ValueError, "capacity exceeded"):
            store.archive_files(100, 101, (second,))
        self.assertEqual(len(store.archive_snapshot(100, 200)["files"]), 1)

    def test_archive_rejects_symlinks_hardlinks_and_modified_materials(self):
        """Отклонить ссылки и изменение копии, сохранив внешние исходники."""
        store = self.bridge._context_store()
        source = self.base / "source"
        source.write_bytes(b"source")
        symbolic = self.base / "symbolic"
        symbolic.symlink_to(source)
        with self.assertRaises((ValueError, OSError)):
            store.archive_files(100, 100, (symbolic,))
        hard = self.base / "hard"
        os.link(source, hard)
        with self.assertRaises(ValueError):
            store.archive_files(100, 100, (hard,))
        hard.unlink()
        store.archive_files(100, 100, (source,))
        copy = Path(store.archive_snapshot(100, 100)["files"][0]["path"])
        copy.write_bytes(b"tamper")
        with self.assertRaisesRegex(ValueError, "integrity check"):
            store.archive_snapshot(100, 200)
        self.assertEqual(source.read_bytes(), b"source")

    def test_archive_deduplicates_content_and_reset_does_not_restore_it(self):
        """Хранить повторные bytes один раз и очистить старую эпоху при reset."""
        store = self.bridge._context_store()
        source = self.base / "same.png"
        source.write_bytes(b"same")
        store.archive_files(100, 100, (source,))
        store.archive_files(100, 101, (source,))
        store.remember(100, 100, "user", "Первый запрос")
        self.assertEqual(len(store.archive_snapshot(100, 102)["files"]), 1)
        archived_path = Path(store.archive_snapshot(100, 102)["files"][0]["path"])
        store.reset(100, 150)
        store.archive_files(100, 120, (source,))
        self.assertFalse(archived_path.exists())
        self.assertEqual(store.archive_snapshot(100, 200), {"transcript": "", "files": []})
        self.assertTrue(store.archive_initialized(100))

    def test_initialized_old_context_backfills_original_and_current_document(self):
        """Мигрировать прежний initialized-тред, сохранив корневое JPG и новый PDF."""
        store = self.bridge._context_store()
        store.mark_initialized(100)
        self.assertFalse(store.archive_initialized(100))
        actual = object.__new__(Messenger)
        actual.client = MaterialDownloadClient({"root": b"ROOT_IMAGE", "pdf": b"CURRENT_DOCUMENT"})
        self.messenger.download_attachments.side_effect = actual.download_attachments
        self.messenger.context_messages.return_value = [(100, {
            "author_guid": "human", "text": "Исходный запрос",
            "media": [{"type": "gallery", "file_id": "root", "name": "source.jpg"}],
        })]
        prepared = self.bridge._prepare_thread_context(100, 200, {
            "text": "Посмотри документ", "media": [{"type": "document", "file_id": "pdf", "name": "source.pdf"}],
        })
        archive = prepared["_thread_context"]["archive"]
        self.assertEqual({item["original_name"] for item in archive["files"]}, {"001-source.jpg", "001-source.pdf"})
        self.assertEqual({Path(item["path"]).read_bytes() for item in archive["files"]}, {b"ROOT_IMAGE", b"CURRENT_DOCUMENT"})
        self.assertTrue(store.archive_initialized(100))
        self.assertTrue(prepared["_thread_context"]["task"])
        self.messenger.context_messages.reset_mock()
        self.bridge._prepare_thread_context(100, 300, {"text": "Продолжи"})
        self.messenger.context_messages.assert_not_called()
        self.assertEqual(self.messenger.download_attachments.call_count, 2)

    def test_assistant_headings_comments_and_media_survive_bootstrap(self):
        """Сохранить заголовки и код ответа assistant вместе с его PDF-вложением."""
        actual = object.__new__(Messenger)
        actual.client = MaterialDownloadClient({"answer": b"PREVIOUS_PDF"})
        self.messenger.download_attachments.side_effect = actual.download_attachments
        self.messenger.context_messages.return_value = [
            (100, {"author_guid": "human", "text": "Исходный запрос"}),
            (150, {"author_guid": "service", "text": "# Previous answer", "media": [
                {"type": "document", "file_id": "answer", "name": "answer.pdf"},
            ]}),
            (151, {"author_guid": "service", "text": "// пояснение к коду"}),
            (152, {"author_guid": "human", "text": "# Только для людей"}),
        ]
        prepared = self.bridge._prepare_thread_context(100, 200, {"text": "Продолжи"})
        archive = prepared["_thread_context"]["archive"]
        rows = [json.loads(line) for line in archive["transcript"].splitlines()]
        self.assertIn({"stamp": 150, "role": "assistant", "text": "# Previous answer"}, rows)
        self.assertIn({"stamp": 151, "role": "assistant", "text": "// пояснение к коду"}, rows)
        self.assertFalse(any(row["stamp"] == 152 for row in rows))
        self.assertEqual(len(archive["files"]), 1)
        self.assertEqual(Path(archive["files"][0]["path"]).read_bytes(), b"PREVIOUS_PDF")

    def test_unavailable_current_material_is_terminal_before_model(self):
        """Подтвердить запрос до скачивания и завершить ошибкой, не вызывая модель."""
        def fail_download(media, directory):
            """Имитировать недоступный PDF после видимого подтверждения запроса."""
            self.messenger.react.assert_called_with(0, 100, "👀")
            self.assertTrue(self.messenger.send.called)
            raise OSError("private diagnostic must not leak")
        self.messenger.download_attachments.side_effect = fail_download
        with patch.dict(os.environ, {"WORKSHEET_ALLOW_TASKS_FROM_ANY_PARTICIPANT": "true"}):
            self.bridge._respond(0, 100, "", {
                "text": "Посмотри PDF", "media": [{"type": "document", "file_id": "missing", "name": "source.pdf"}],
            }, None)
        self.bridge._task.assert_not_called()
        self.bridge._draft.assert_not_called()
        self.messenger.react.assert_called_with(0, 100, "💔", replace=True)
        answer = self.messenger.send.call_args.args[1]
        self.assertIn("Не удалось скачать или сохранить вложения", answer)
        self.assertNotIn("private diagnostic", answer)
        self.assertEqual(self.database.execute("SELECT failed FROM replies").fetchone()[0], 1)

    def test_delivery_retry_does_not_download_or_run_model_again(self):
        """Повтор доставки готового ответа не читает историю и исходники заново."""
        actual = object.__new__(Messenger)
        actual.client = MaterialDownloadClient({"root": b"ROOT"})
        self.messenger.download_attachments.side_effect = actual.download_attachments
        self.bridge._send_artifacts = Mock(side_effect=[ArtifactDeliveryRetry("document_send_failed", 1), 0])
        message = {"text": "/task Создай файл", "media": [{"type": "document", "file_id": "root", "name": "source.pdf"}]}
        with patch.dict(os.environ, {"WORKSHEET_ALLOW_TASKS_FROM_ANY_PARTICIPANT": "true"}):
            with self.assertRaises(ArtifactDeliveryRetry):
                self.bridge._respond(0, 100, "", message, None)
            self.bridge._respond(0, 100, "", message, None)
        self.bridge._task.assert_called_once()
        self.messenger.download_attachments.assert_called_once()

    def test_old_missing_material_retries_are_bounded(self):
        """Остановить скачивания старого недоступного файла после трёх попыток."""
        self.messenger.context_messages.return_value = [(100, {"text": "Исходник", "author_guid": "human", "media": [{"type": "document", "file_id": "missing", "name": "source.pdf"}]})]
        self.messenger.download_attachments.side_effect = OSError("fixture download failure")
        for stamp in (200, 300, 400, 500, 600):
            prepared = self.bridge._prepare_thread_context(100, stamp, {"text": "Продолжи"})
        self.messenger.download_attachments.assert_called()
        self.assertEqual(self.messenger.download_attachments.call_count, 3)
        self.assertEqual(self.messenger.context_messages.call_count, 1)
        self.assertEqual(prepared["_thread_context"]["material_errors"], [{"stamp": 100, "code": "material_download_failed", "attempts": 3}])

    def test_history_pagination_keeps_more_than_forty_messages(self):
        """Дочитать две страницы истории и исходный запрос без старого лимита40."""
        messenger = object.__new__(Messenger)
        messenger.chat = self.messenger.chat
        messenger.thread_chat_id = lambda chat, parent: f"{chat}/{parent}"
        messenger.client = Mock()
        messenger.client._message_info.return_value = {"text": "root"}
        messenger.render = lambda raw: {"text": str(raw["ServerMessageInfo"]["Timestamp"])}
        messenger.client.fanout.side_effect = [
            {"Chats": [{"ChatId": messenger.feed(100), "Messages": [{"ServerMessageInfo": {"Timestamp": stamp}} for stamp in range(299, 199, -1)]}]},
            {"Chats": [{"ChatId": messenger.feed(100), "Messages": [{"ServerMessageInfo": {"Timestamp": stamp}} for stamp in range(199, 100, -1)]}]},
        ]
        messages = messenger.context_messages(100, 300)
        self.assertEqual(len(messages), 200)
        self.assertEqual(messages[0], (100, {"text": "root"}))
        self.assertEqual(messenger.client.fanout.call_args_list[1].args[1]["MaxTimestamp"], 200)


if __name__ == "__main__":
    unittest.main()
