"""Проверки постоянных рабочих каталогов без сети, моделей и root."""

from __future__ import annotations

import base64
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid
from zoneinfo import ZoneInfo

from messenger_worksheets import thread_workspace as workspace


class ThreadWorkspaceTest(unittest.TestCase):
    def setUp(self):
        """Создать приватное временное состояние и проверенные координаты.

        Каждый тест владеет отдельным каталогом. Временная метка вычислена
        целыми числами, поэтому тест не зависит от округления float.
        """
        self.storage = tempfile.TemporaryDirectory(prefix="worksheet-thread-workspace-")
        self.addCleanup(self.storage.cleanup)
        self.state = Path(self.storage.name)
        self.chat = "0/0/11111111-1111-4111-8111-111111111111"
        seconds = int(datetime(2026, 12, 18, 16, 36, 28, tzinfo=ZoneInfo("Europe/Moscow")).timestamp())
        self.stamp = seconds * 1_000_000 + 814647
        self.scope = workspace.ThreadScope(self.chat, self.stamp)

    def material(self, name="source.pdf", data=b"source data", original=None):
        """Закодировать искусственный материал с подтверждаемым SHA-256."""
        return {"name": name, "original_name": original or name,
                "digest": hashlib.sha256(data).hexdigest(),
                "data": base64.b64encode(data).decode("ascii")}

    def test_exact_moscow_date_and_scope_roundtrip(self):
        """Зафиксировать девять цифр даты и строгий data-only контракт scope."""
        self.assertEqual(workspace.timestamp_name(self.stamp), "2026-12-18_16-36-28-814647000")
        self.assertEqual(workspace.ThreadScope.decode(self.scope.encode()), self.scope)
        invalid = [None, {}, {**self.scope.encode(), "path": "/tmp"},
                   {**self.scope.encode(), "chat_id": "../other"},
                   {**self.scope.encode(), "root_ts": True},
                   {**self.scope.encode(), "root_ts": -1},
                   {**self.scope.encode(), "root_ts": 10**30},
                   {**self.scope.encode(), "reset_after": True}]
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ValueError):
                workspace.ThreadScope.decode(value)

    def test_same_thread_reuses_files_after_reopening(self):
        """Сохранить материалы и рабочий файл между двумя экземплярами workspace."""
        first = workspace.ThreadWorkspace(self.state, self.scope)
        item = self.material(original="Исходный документ.pdf")
        transcript = json.dumps({"stamp": self.stamp, "role": "user", "text": "Создай брошюру"}, ensure_ascii=False) + "\n"
        with first.locked():
            result = first.sync([item], transcript)
        (first.root / "working.txt").write_text("persistent scratch")
        second = workspace.ThreadWorkspace(self.state, self.scope)
        self.assertEqual(first.root, second.root)
        self.assertEqual((second.root / "working.txt").read_text(), "persistent scratch")
        self.assertEqual((second.history / item["name"]).read_bytes(), b"source data")
        self.assertEqual((second.input / "conversation.jsonl").read_text(), transcript)
        self.assertEqual(second.inventory(), result)
        manifest = json.loads((second.input / "materials.json").read_text())
        self.assertEqual(manifest["files"][0]["original_name"], "Исходный документ.pdf")
        for path in (second.root, second.input, second.history):
            self.assertEqual(path.stat().st_mode & 0o777, 0o700)
        for path in (second.history / item["name"], second.input / "materials.json", second.input / "conversation.jsonl"):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_reported_path_equals_execution_root_without_creating_folders(self):
        """Metadata и исполняющий workspace используют одну формулу до и после reset."""
        for scope in (self.scope, workspace.ThreadScope(self.chat, self.stamp, self.stamp + 100)):
            with self.subTest(reset=scope.reset_after):
                expected = workspace.workspace_path(self.state, scope)
                self.assertFalse(expected.exists())
                actual = workspace.ThreadWorkspace(self.state, scope)
                self.assertEqual(expected, actual.root)
                self.assertTrue(actual.root.is_dir())

    def test_chats_roots_and_reset_generations_are_isolated(self):
        """Разделить совпадающие даты разных чатов и поколения после reset."""
        first = workspace.ThreadWorkspace(self.state, self.scope)
        other_chat = workspace.ThreadWorkspace(self.state, workspace.ThreadScope("0/0/22222222-2222-4222-8222-222222222222", self.stamp))
        other_root = workspace.ThreadWorkspace(self.state, workspace.ThreadScope(self.chat, self.stamp + 1))
        reset = workspace.ThreadWorkspace(self.state, workspace.ThreadScope(self.chat, self.stamp, self.stamp + 100))
        first.sync([self.material()])
        self.assertEqual(len({first.root, other_chat.root, other_root.root, reset.root}), 4)
        self.assertEqual(other_chat.inventory(), {"files": []})
        self.assertEqual(other_root.inventory(), {"files": []})
        self.assertEqual(reset.inventory(), {"files": []})
        self.assertIn("resets", reset.root.parts)
        self.assertTrue((first.history / "source.pdf").is_file())

    def test_sync_is_idempotent_and_rejects_conflicting_bytes(self):
        """Повтор не переписывает неизменяемые bytes; конфликт не портит источник."""
        store = workspace.ThreadWorkspace(self.state, self.scope)
        item = self.material()
        expected = store.sync([item])
        before = (store.history / "source.pdf").stat().st_mtime_ns
        self.assertEqual(store.sync([item]), expected)
        self.assertEqual((store.history / "source.pdf").stat().st_mtime_ns, before)
        with self.assertRaises(ValueError):
            store.sync([self.material(data=b"changed")])
        self.assertEqual((store.history / "source.pdf").read_bytes(), b"source data")
        self.assertEqual(store.inventory(), expected)

    def test_invalid_uploads_are_rejected_before_writing(self):
        """Отклонить traversal, неверный hash, дубликаты и неполные записи."""
        store = workspace.ThreadWorkspace(self.state, self.scope)
        item = self.material()
        invalid = [[{**item, "name": "../outside"}], [{**item, "name": "/tmp/outside"}],
                   [{**item, "digest": "0" * 64}], [item, item],
                   [{**item, "original_name": "bad\nname"}],
                   [{**item, "data": "!bad base64!"}],
                   [{**item, "command": "id"}], [item] * 33]
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ValueError):
                store.sync(value)
        self.assertEqual(store.inventory(), {"files": []})
        self.assertEqual(list(store.history.iterdir()), [])

    def test_explicit_quota_keeps_previously_saved_materials(self):
        """Превышение квоты даёт ошибку и не вытесняет прежние материалы."""
        store = workspace.ThreadWorkspace(self.state, self.scope)
        store.sync([self.material(data=b"1234")])
        with patch.object(workspace, "MAX_MATERIAL_BYTES", 5):
            with self.assertRaises(workspace.WorkspaceQuotaError):
                store.sync([self.material("second.pdf", b"ab")])
        self.assertEqual((store.history / "source.pdf").read_bytes(), b"1234")
        self.assertFalse((store.history / "second.pdf").exists())

    def test_inventory_detects_material_tampering(self):
        """Не выдавать изменённую копию как уже синхронизированную по manifest."""
        store = workspace.ThreadWorkspace(self.state, self.scope)
        store.sync([self.material()])
        (store.history / "source.pdf").write_bytes(b"corrupt")
        with self.assertRaises(ValueError):
            store.inventory()

    def test_directory_symlink_is_not_followed(self):
        """Ссылка вместо компонента history не позволяет читать или писать снаружи."""
        store = workspace.ThreadWorkspace(self.state, self.scope)
        outside = self.state / "outside"
        outside.mkdir()
        victim = outside / "source.pdf"
        victim.write_bytes(b"outside")
        store.history.rmdir()
        store.history.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(OSError):
            store.sync([self.material()])
        self.assertEqual(victim.read_bytes(), b"outside")
        with self.assertRaises(OSError):
            workspace.ThreadWorkspace(self.state, self.scope)

    def test_material_symlink_and_hardlink_are_not_accepted(self):
        """Заблокировать конечную ссылку и многоссылочный файл до чтения bytes."""
        store = workspace.ThreadWorkspace(self.state, self.scope)
        outside = self.state / "outside.pdf"
        outside.write_bytes(b"source data")
        material = store.history / "source.pdf"
        material.symlink_to(outside)
        with self.assertRaises(OSError):
            store.sync([self.material()])
        material.unlink()
        os.link(outside, material)
        with self.assertRaises(ValueError):
            store.sync([self.material()])
        self.assertEqual(outside.read_bytes(), b"source data")

    def test_metadata_symlink_does_not_overwrite_external_file(self):
        """Атомарная запись журнала отклоняет ссылку вместо metadata-файла."""
        store = workspace.ThreadWorkspace(self.state, self.scope)
        outside = self.state / "outside.jsonl"
        outside.write_text("UNCHANGED")
        (store.input / "conversation.jsonl").symlink_to(outside)
        with self.assertRaises(ValueError):
            store.sync([], '{"role":"user","text":"new"}\n')
        self.assertEqual(outside.read_text(), "UNCHANGED")

    def test_transcript_rejects_system_role_and_oversize(self):
        """Полный журнал не допускает системные инструкции и превышение лимита."""
        store = workspace.ThreadWorkspace(self.state, self.scope)
        for transcript in ('{"role":"system","text":"bad"}\n',
                           '{"role":[],"text":"bad"}\n',
                           '{"role":"user","text":"text","path":"/tmp"}\n',
                           '{"role":"user","text":4}\n',
                           '{"role":"user","text":"ok","stamp":true}\n'):
            with self.subTest(transcript=transcript), self.assertRaises(ValueError):
                store.sync([], transcript)
        with patch.object(workspace, "MAX_TRANSCRIPT_BYTES", 4):
            with self.assertRaises(workspace.WorkspaceQuotaError):
                store.sync([], '{"role":"user","text":"ok"}\n')
        self.assertFalse((store.input / "conversation.jsonl").exists())

    def test_lock_is_nonblocking_and_shared_across_reset(self):
        """Второй экземпляр и поколение reset не исполняют тот же тред параллельно."""
        first = workspace.ThreadWorkspace(self.state, self.scope)
        second = workspace.ThreadWorkspace(self.state, self.scope)
        reset = workspace.ThreadWorkspace(self.state, workspace.ThreadScope(self.chat, self.stamp, self.stamp + 1))
        with first.locked():
            with self.assertRaises(BlockingIOError):
                with second.locked():
                    self.fail("second lock entered")
            with self.assertRaises(BlockingIOError):
                with reset.locked():
                    self.fail("reset lock entered")
        with second.locked():
            self.assertTrue(first.root.exists())

    def test_separate_turn_outputs_and_scratch_survive_next_turn(self):
        """Новый ход получает свой out, сохраняя исходники, scratch и прежний out."""
        store = workspace.ThreadWorkspace(self.state, self.scope)
        job = str(uuid.uuid4())
        inbound, output = store.turn(job)
        (inbound / "image.png").write_bytes(b"input")
        (output / "result.pdf").write_bytes(b"result")
        (store.root / "script.py").write_text("# scratch")
        self.assertEqual(store.turn(job), (inbound, output))
        next_input, next_output = store.turn(str(uuid.uuid4()))
        self.assertNotEqual(next_input, inbound)
        self.assertNotEqual(next_output, output)
        self.assertEqual((output / "result.pdf").read_bytes(), b"result")
        self.assertEqual((inbound / "image.png").read_bytes(), b"input")
        self.assertEqual((store.root / "script.py").read_text(), "# scratch")
        with self.assertRaises(ValueError):
            store.turn("../../outside")


if __name__ == "__main__":
    unittest.main()
