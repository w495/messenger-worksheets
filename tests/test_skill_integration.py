"""Проверки команд навыков и передачи пакетов модели без живой сети."""

import base64
from contextlib import redirect_stdout
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
import uuid
import zipfile

os.environ.setdefault("WORKSHEET_MESSENGER_CHAT_ID", "0/0/11111111-1111-4111-8111-111111111111")
os.environ.setdefault("WORKSHEET_MESSENGER_EMAIL", "user@example.test")

from messenger_codex.bridge import CodexTurnError
from messenger_worksheets import codex_rpc, codex_worker as worker
from messenger_worksheets.chat_commands import parse_chat_command
from messenger_worksheets.cloud_gateway import CloudBridge
from messenger_worksheets.skill_runtime import decode_skills, materialize_skills
from messenger_worksheets.skill_store import SkillStore


AUTHOR = "33333333-3333-4333-8333-333333333333"


def bundle(name="example", body="SKILL_UNIQUE_INSTRUCTION", resources=None):
    """Создать пакет с настоящими метаданными и произвольными тестовыми ресурсами."""
    result = BytesIO()
    with zipfile.ZipFile(result, "w") as archive:
        archive.writestr("SKILL.md", f"---\nname: {name}\ndescription: Тестовый навык\n---\n{body}\n")
        for path, data in (resources or {}).items():
            archive.writestr(path, data)
    return result.getvalue()


class SkillCommandsTest(unittest.TestCase):
    """Проверить реальный CloudBridge с SQLite и подменой только внешних границ."""

    def setUp(self):
        """Создать приватную установку, реестр, gateway и offline-транспорт."""
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(patch.dict(os.environ, {
            "WORKSHEET_SKILLS_ROOT": str(self.root / "registry"),
            "WORKSHEET_CODEX_WORKER_URL": "https://127.0.0.1:8443/v1/codex-worksheet-jobs",
            "WORKSHEET_ALLOW_TASKS_FROM_ANY_PARTICIPANT": "true",
            "WORKSHEET_REPLY_IN_THREADS": "true",
        }))
        self.workspace = self.root / "gateway"
        self.workspace.mkdir(mode=0o700)
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.messenger = Mock()
        self.messenger.chat = os.environ["WORKSHEET_MESSENGER_CHAT_ID"]
        self.messenger.identity = {"guid": str(uuid.uuid4())}
        self.messenger.send.return_value = 777
        self.messenger.download_images.return_value = []
        self.bridge = CloudBridge(self.db, self.messenger, self.workspace)
        self.bridge._worker_capabilities = Mock(return_value={"mode": "local_user", "model": "fixture", "reasoning_effort": "high"})
        self.bridge._prepare_thread_context = Mock(side_effect=lambda parent, stamp, message: {
            **message, "_thread_context": {"messages": [], "files": [], "task": False},
        })
        self.bridge._reset_thread_context = Mock()
        self.store = self.bridge._skills_store()
        self.sequence = 200

    def command(self, text, *, author=AUTHOR, parent=100, stamp=None):
        """Передать команду через публичный обработчик с аутентифицированным автором."""
        self.sequence += 1
        stamp = stamp or self.sequence
        self.bridge._respond(parent, stamp, "ignored", {"text": text, "author_guid": author, "ts": stamp}, None)
        return "\n".join(call.args[1] for call in self.messenger.send.call_args_list)

    def import_skill(self, *, name="example", body="SKILL_UNIQUE_INSTRUCTION", resources=None):
        """Импортировать архив через команду и настоящий файловый путь скачивания."""
        archive = self.root / (name + ".zip")
        archive.write_bytes(bundle(name, body, resources))
        self.messenger.download_attachments.return_value = [archive]
        return self.command("/skill import")

    def test_import_publish_confirm_visibility_and_explicit_enable(self):
        """Импорт не включает навык; публикация требует отдельного подтверждения автора."""
        self.assertIn("импортирован", self.import_skill())
        self.assertEqual(self.store.active(100), [])
        self.command("/skill publish example chat")
        preview = self.db.execute("SELECT result FROM chat_commands WHERE incoming=?", (self.sequence,)).fetchone()[0]
        code = preview.split("/skill confirm ")[1].split(".")[0]
        self.assertEqual(self.store.list_entries(101), [])
        self.command("/skill confirm " + code, author=str(uuid.uuid4()))
        self.assertEqual(self.store.list_entries(101), [])
        self.command("/skill confirm " + code)
        self.assertEqual(self.store.list_entries(101)[0]["scope"], "chat")
        self.assertEqual(self.store.active(101), [])
        self.command("/skill enable chat/example", parent=101)
        self.assertEqual(self.store.active(101)[0]["scope"], "chat")

    def test_command_receipt_and_reset_preserve_bindings(self):
        """Повтор команды не меняет новое состояние; reset не удаляет библиотеку и binding."""
        self.import_skill()
        self.command("/skill enable example", stamp=310)
        self.command("/skill disable example", stamp=311)
        self.command("/skill enable example", stamp=310)
        self.assertEqual(self.store.active(100), [])
        self.command("/skill enable example", stamp=312)
        self.command("/reset", stamp=313)
        self.assertEqual(len(self.store.active(100)), 1)
        self.assertEqual(len(self.store.list_entries(100)), 1)

    def test_listing_shows_old_active_version_after_head_update(self):
        """Список не скрывает фактически используемую версию после обновления пакета."""
        self.import_skill()
        old = self.store.get("example", 100)["version"]
        self.command("/skill enable example")
        self.import_skill(body="NEW_INSTRUCTION")
        self.messenger.send.reset_mock()
        text = self.command("/skills")
        self.assertIn(old[:12] + " — подключён", text)
        self.assertIn(self.store.get("example", 100)["version"][:12] + " — доступен", text)

    def test_profile_hook_pins_snapshot_across_changes_and_restart(self):
        """Профиль CloudBridge реально закрепляет байты до RPC и повторяет их после restart."""
        self.import_skill()
        self.command("/skill enable example")
        first = {"text": "question"}
        self.bridge._prepare_response_profile(100, 400, first)
        self.assertEqual(len(first["_skills"]), 1)
        self.command("/skill disable example")
        self.bridge._skill_registry = SkillStore(self.root / "registry", self.messenger.chat)
        second = {"text": "question"}
        self.bridge._prepare_response_profile(100, 400, second)
        self.assertEqual(first["_skills"], second["_skills"])
        third = {"text": "next"}
        self.bridge._prepare_response_profile(100, 401, third)
        self.assertEqual(third["_skills"], [])

    def test_legacy_job_does_not_change_rpc_payload_when_skills_enabled(self):
        """Старый UUID без marker не получает новые поля и не ломает worker digest."""
        self.import_skill()
        self.command("/skill enable example")
        self.bridge._begin_job(100, 450, str(uuid.uuid4()), False)
        message = {"text": "retry"}
        self.bridge._prepare_response_profile(100, 450, message)
        self.assertEqual(message["_skills"], [])

    def test_registry_failure_has_terminal_reply_instead_of_poll_loop(self):
        """Ошибка реестра попадает в штатный error-ответ и не вызывает модель повторно."""
        self.store.snapshot = Mock(side_effect=OSError("PRIVATE_PATH"))
        self.bridge._draft = Mock()
        self.bridge._send_reply_text = Mock(side_effect=[RuntimeError("delivery unavailable"), None])
        with self.assertRaises(RuntimeError):
            self.command("question", stamp=500)
        self.command("question", stamp=500)
        self.bridge._draft.assert_not_called()
        failed = self.db.execute("SELECT failed FROM replies WHERE incoming=500").fetchone()[0]
        draft = self.bridge._send_reply_text.call_args.args[3]
        self.assertTrue(failed)
        self.assertIn("навык", draft.lower())
        self.assertNotIn("PRIVATE_PATH", draft)

    def test_export_receipt_pins_version_before_delivery_result_is_saved(self):
        """После аварии между отправкой ZIP и текстом receipt повтор остаётся на прежней версии."""
        self.import_skill()
        old = self.store.get("example", 100)["version"]
        message = {"author_guid": AUTHOR}
        # Прямой вызов моделирует crash до сохранения chat_commands.result.
        first = self.bridge._skill_command(100, 505, message, "skill", "export example")
        self.import_skill(body="NEW_CONTENT")
        second = self.bridge._skill_command(100, 505, message, "skill", "export example")
        self.assertIn(old[:12], first)
        self.assertEqual(second, first)
        self.assertEqual(self.messenger.send_file.call_count, 1)

    def test_read_command_keeps_metadata_and_bytes_together_across_catalog_update(self):
        """Head, изменённый другим gateway, не смешивает старую подпись с новым SKILL.md."""
        self.import_skill()
        old = self.store.get("example", 100)["version"]
        original = self.store.read_bundle

        def update_after_read(*args, **kwargs):
            """Сдвинуть каталог после атомарного чтения, до построения сообщения show."""
            entry, data = original(*args, **kwargs)
            other = SkillStore(self.root / "registry", self.messenger.chat)
            other.import_bundle(bundle(body="NEW_CONTENT"), thread=100, author=AUTHOR, operation="concurrent-update")
            return entry, data

        with patch.object(self.store, "read_bundle", side_effect=update_after_read):
            text = self.bridge._skill_command(100, 506, {"author_guid": AUTHOR}, "skill", "show example")
        self.assertIn(old, text)
        self.assertIn("SKILL_UNIQUE_INSTRUCTION", text)
        self.assertNotIn("NEW_CONTENT", text)

    def test_create_registers_expected_zip_in_thread_but_never_enables(self):
        """Создание проходит реальный task hook; результат импортируется только в тред."""
        self.bridge.transfer = Mock(return_value={"text": "created", "session": None, "files": [
            {"name": "new-skill.zip", "data": base64.b64encode(bundle("new-skill")).decode("ascii")},
        ]})
        self.command("/skill create new-skill Сохранять отчёты", stamp=510)
        self.assertEqual(self.store.get("new-skill", 100)["scope"], "thread")
        self.assertEqual(self.store.active(100), [])
        sent = self.bridge.transfer.call_args.args[2]
        self.assertEqual(sent["_skill_create"], "new-skill")
        self.assertTrue(sent["text"].startswith("/task "))
        self.assertEqual(sent["_skills"], [])

    def test_create_wrong_name_cannot_mutate_registry(self):
        """Верно названный архив с чужим name отклоняется до добавления любой версии."""
        self.bridge.transfer = Mock(return_value={"text": "created", "session": None, "files": [
            {"name": "expected.zip", "data": base64.b64encode(bundle("other")).decode("ascii")},
        ]})
        self.command("/skill create expected Проверить", stamp=520)
        self.assertEqual(self.store.list_entries(100), [])
        self.assertEqual(self.db.execute("SELECT failed FROM replies WHERE incoming=520").fetchone()[0], 1)

    def test_export_is_deterministic_idempotent_and_rejects_linked_cache(self):
        """Экспорт использует стабильные ZIP и receipt; симлинк кеша не читается."""
        self.import_skill()
        self.command("/skill export example", stamp=530)
        self.command("/skill export example", stamp=530)
        self.assertEqual(self.messenger.send_file.call_count, 1)
        path = self.messenger.send_file.call_args.args[1]
        self.assertEqual(path.read_bytes(), self.store.bundle("example", 100))
        path.unlink()
        path.symlink_to(self.root / "unrelated")
        self.command("/skill export example", stamp=531)
        self.assertEqual(self.messenger.send_file.call_count, 1)

    def test_resource_package_requires_explicit_task_before_rpc(self):
        """Текстовый запрос с ресурсами не запускает worker и не включает инструменты."""
        self.import_skill(resources={"scripts/check.py": b"pass\n"})
        self.command("/skill enable example")
        message = {"text": "question"}
        self.bridge._prepare_response_profile(100, 540, message)
        self.bridge.transfer = Mock()
        with self.assertRaisesRegex(CodexTurnError, "skill_requires_task"):
            self.bridge._run_transfer(100, 540, message, task=False, session=None, delivery_parent=100)
        self.bridge.transfer.assert_not_called()

    def test_skill_controls_parse_without_swallowing_normal_text(self):
        """Распознать точные команды, но не цитаты и инструкции внутри обычного текста."""
        for text in ("/skills", "**/skill** show example", "`/skill enable example`"):
            self.assertIsNotNone(parse_chat_command(text))
        for text in ("# /skills", "> /skill confirm 123", "say /skills", "/skillful"):
            self.assertIsNone(parse_chat_command(text))

    def test_deleted_or_system_control_cannot_enable_or_publish_during_task(self):
        """Polling активной задачи игнорирует отозванные и системные управляющие сообщения."""
        self.import_skill()
        pending = self.store.request_publish("example", "installation", thread=100, author=AUTHOR, operation="pending")
        self.messenger.new_messages.return_value = [
            (600, {"text": "/skill confirm " + pending["code"], "author_guid": AUTHOR, "deleted": True}),
            (601, {"text": "/skill enable example", "author_guid": AUTHOR, "system_event": {"type": "update"}}),
            (602, {"text": "/skill create unwanted Отозванная команда", "author_guid": AUTHOR}),
            (603, {"text": "/skill import", "author_guid": AUTHOR}),
            (604, {"text": "/skill export example", "author_guid": AUTHOR}),
        ]
        self.bridge._poll_commands(100, 599)
        self.assertEqual(self.store.active(100), [])
        self.assertEqual(self.store.list_entries(101), [])
        self.assertEqual(self.db.execute("SELECT 1 FROM chat_commands WHERE incoming>=600").fetchall(), [])
        self.command("/skill confirm " + pending["code"], stamp=605)
        self.assertEqual(self.store.list_entries(101)[0]["scope"], "installation")

    def test_transfer_sends_snapshot_but_legacy_empty_request_keeps_old_schema(self):
        """В RPC попадают выбранные байты, а пустая библиотека не меняет digest старого job."""
        self.import_skill()
        self.command("/skill enable example")
        packets = self.store.snapshot(thread=100, operation="wire-test")
        result = {"text": "ok", "session": None, "files": []}
        with patch("messenger_worksheets.cloud_gateway.submit", return_value=result) as submit:
            self.bridge.transfer(100, 610, {"text": "/task work", "_skills": packets}, task=True, session=None)
            payload = submit.call_args.args[2]
            self.assertEqual(payload["skills"], packets)
            worker.Request.decode(payload)
            self.bridge.transfer(100, 611, {"text": "/task work", "_skills": []}, task=True, session=None)
            self.assertNotIn("skills", submit.call_args.args[2])


class SkillWorkerTest(unittest.TestCase):
    """Проверить wire-пакеты и запросы модели независимо от gateway-команд."""

    def setUp(self):
        """Создать приватный store для реальных канонических worker-пакетов."""
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.store = SkillStore(self.root / "registry", "0/0/11111111-1111-4111-8111-111111111111")

    def packets(self, resources=None):
        """Зарегистрировать и включить пакет, получить действительный immutable snapshot."""
        self.store.import_bundle(bundle(resources=resources), thread=1, author=AUTHOR, operation="import")
        self.store.enable("example", thread=1, operation="enable")
        return self.store.snapshot(thread=1, operation="snapshot")

    def request(self, **fields):
        """Создать прежний четырёхпольный RPC с конкретными полями навыков."""
        return worker.Request.decode({"text": "CURRENT_USER_REQUEST", "task": False, "session": None, "images": [], **fields})

    def test_first_api_turn_gets_instructions_without_tools_or_registry_paths(self):
        """Свежий API-тред без истории реально передаёт выбранный текстовый навык модели."""
        request = self.request(skills=self.packets())
        transport = Mock(return_value=json.dumps({"status": "completed", "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "ok"}]}]}).encode())
        with patch.dict(os.environ, {"WORKSHEET_CODEX_PROVIDER": "responses_direct", "WORKSHEET_CODEX_MODEL": "fixture", "WORKSHEET_CODEX_API_KEY": "test-only"}, clear=True), patch.object(worker, "post_model_response", transport):
            worker.execute(request, self.root)
        body = json.loads(transport.call_args.args[0].data)
        self.assertIn("SKILL_UNIQUE_INSTRUCTION", body["input"][0]["content"][0]["text"])
        self.assertEqual(body["tools"], [])
        self.assertEqual(body["tool_choice"], "none")
        self.assertNotIn(str(self.store.root), json.dumps(body))

    def test_task_materializes_copies_and_description_before_process(self):
        """Native task читает свои копии ресурсов; изменения копии не меняют исходный пакет."""
        packets = self.packets(resources={"references/справка.txt": b"ORIGINAL"})
        request = self.request(task=True, skills=packets)
        seen = []

        def invoke(argv, *, workspace, text, **kwargs):
            """Проверить файлы и инструкции в момент модельного вызова без запуска процесса."""
            path = workspace / "input/skills/example/references/справка.txt"
            self.assertEqual(path.read_bytes(), b"ORIGINAL")
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            path.write_bytes(b"CHANGED_COPY")
            self.assertIn("Тестовый навык", text)
            self.assertIn("input/skills/example/SKILL.md", text)
            self.assertNotIn(str(self.store.root), text)
            seen.append(workspace)
            events = [{"type": "thread.started", "thread_id": str(uuid.uuid4())}, {"type": "item.completed", "item": {"type": "agent_message", "text": "done"}}, {"type": "turn.completed"}]
            return subprocess.CompletedProcess(argv, 0, "\n".join(json.dumps(item) for item in events), "")

        with patch.dict(os.environ, {"WORKSHEET_CODEX_PROVIDER": "local_user", "WORKSHEET_CODEX_BINARY": "/bin/true"}, clear=True), patch.object(worker, "run_codex_process", side_effect=invoke):
            worker.execute(request, self.root)
        self.assertEqual(len(seen), 1)
        self.assertEqual(self.store.snapshot(thread=1, operation="snapshot"), packets)

    def test_invalid_version_and_resource_text_mode_are_rejected(self):
        """Worker сам проверяет digest и запрещает ресурсы в обычном API/chat."""
        packets = self.packets(resources={"scripts/check.py": b"pass"})
        with self.assertRaises(ValueError):
            self.request(skills=packets)
        altered = json.loads(json.dumps(packets))
        altered[0]["version"] = "0" * 64
        with self.assertRaises(ValueError):
            self.request(task=True, skills=altered)
        with self.assertRaises(ValueError):
            decode_skills(packets * 2)

    def test_materializer_never_follows_existing_skills_link(self):
        """Подмена папки skills не позволяет писать во внешний каталог."""
        packets = decode_skills(self.packets())
        inbound = self.root / "input"
        inbound.mkdir()
        outside = self.root / "outside"
        outside.mkdir()
        (inbound / "skills").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(FileExistsError):
            materialize_skills(packets, inbound)
        self.assertEqual(list(outside.iterdir()), [])

    def test_stdin_worker_and_http_share_skill_payload_limit(self):
        """Standalone worker не обрезает пакет, который допускает HTTP RPC."""
        input_stream = Mock()
        input_stream.buffer.read.return_value = json.dumps({"text": "hello", "task": False, "session": None, "images": []}).encode()
        with patch.object(worker.sys, "stdin", input_stream), patch.dict(os.environ, {"STATE_DIRECTORY": str(self.root)}), patch.object(worker, "execute", return_value={"text": "ok", "session": None, "files": []}), patch("builtins.print"), patch.object(worker.os, "umask"):
            worker.main()
        input_stream.buffer.read.assert_called_once_with(codex_rpc.MAX_INPUT_BYTES + 1)
        self.assertGreater(worker.MAX_INPUT_BYTES, (worker.MAX_IMAGE_BYTES + worker.MAX_HISTORY_BYTES + worker.MAX_SKILL_BYTES) * 4 // 3)


if __name__ == "__main__":
    unittest.main()
