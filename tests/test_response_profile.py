"""Проверить подпись запроса, реальные options и доставку без сети и модели."""

from __future__ import annotations

from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
import threading
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

os.environ.setdefault("WORKSHEET_MESSENGER_CHAT_ID", "0/0/00000000-0000-0000-0000-000000000000")
os.environ.setdefault("WORKSHEET_MESSENGER_EMAIL", "user@example.test")

from messenger_codex.bridge import Bridge
from messenger_worksheets.cloud_gateway import CloudBridge
from messenger_worksheets.response_profile import make_profile, profile_line, strip_profile, validate_workdir
from messenger_worksheets.text_messages import utf16_length
from messenger_worksheets.thread_workspace import ThreadScope, workspace_path


class ProfileFormatTest(unittest.TestCase):
    def test_workspace_is_bounded_canonical_and_safe_in_code_span(self):
        """Путь отображается без обращения к диску и не может стать разметкой или командой."""
        self.assertEqual(validate_workdir("/srv/worker/папка с пробелами"), "/srv/worker/папка с пробелами")
        self.assertIsNone(validate_workdir(None))
        for value in ("", "relative", "/tmp/../secret", "/tmp/./folder", "//tmp/folder", "/tmp//folder",
                      "/tmp/`break`", "/tmp/a\nb", "/tmp/a\x00b", "/tmp/a\u202eb", "/" + "x" * 1024, 123):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_workdir(value)

    def test_old_profile_keeps_old_body_and_new_api_does_not_invent_cwd(self):
        """Старые receipts не меняются; API без инструментов явно не имеет cwd модели."""
        old = {"task": False, "backend": "api", "options": {"model": "old-model"}}
        line = profile_line(old)
        self.assertNotIn("Папка:", line)
        self.assertEqual(strip_profile(line + "\n\nОтвет"), "Ответ")
        current = make_profile(False, {}, {"mode": "responses_direct", "workdir": "/private/not-model-cwd"})
        self.assertIn("Папка: не используется (API без инструментов)", profile_line(current))
        self.assertNotIn("/private", profile_line(current))

    def test_only_safe_worker_fields_and_explicit_overrides_are_used(self):
        """Явный выбор приоритетен; credentials и неизвестные metadata не переносятся."""
        profile = make_profile(True, {"model": "selected", "reasoning_effort": "low", "mode": "review"}, {
            "model": "default", "reasoning_effort": "high", "mode": "sandbox_admin",
            "token": "PRIVATE_FIXTURE", "endpoint": "https://private.invalid/",
        })
        line = profile_line(profile)
        self.assertIn("`selected`", line)
        self.assertIn("`codex / review`", line)
        self.assertIn("`low`", line)
        self.assertNotIn("PRIVATE", json.dumps(profile))
        self.assertNotIn("private.invalid", json.dumps(profile))

    def test_unknown_metadata_is_not_invented_or_rendered_as_markdown(self):
        """Неверные model/effort/mode не становятся подписью или опциями модели."""
        profile = make_profile(False, {}, {"model": "bad`\nsecret", "reasoning_effort": "secret", "mode": "secret"})
        line = profile_line(profile)
        self.assertEqual(profile["options"], {})
        self.assertIn("не определена", line)
        self.assertIn("не определён / chat", line)
        self.assertNotIn("secret", line)

    def test_profiles_are_removed_only_from_message_edges(self):
        """История очищается от служебной строки, но не теряет текст и внутренний код."""
        line = profile_line(make_profile(False, {}, {"mode": "responses_direct"}))
        self.assertEqual(strip_profile(line + "\n\nОтвет\n# код"), "Ответ\n# код")
        self.assertEqual(strip_profile("✅ Готово.\n" + line), "✅ Готово.")
        self.assertEqual(strip_profile("Код:\n" + line + "\nконец"), "Код:\n" + line + "\nконец")
        self.assertTrue(Bridge._is_context_service_message("✅ Готово.\n" + line))
        self.assertTrue(Bridge._is_context_service_message("`|` Задача выполняется …\n" + line))


class ProfileDeliveryTest(unittest.TestCase):
    def setUp(self):
        """Создать настоящий gateway и SQLite с искусственными worker и Messenger."""
        self.enterContext(redirect_stdout(StringIO()))
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.enterContext(patch.dict(os.environ, {
            "WORKSHEET_CODEX_WORKER_URL": "https://127.0.0.1:8443/v1/codex-worksheet-jobs",
            "WORKSHEET_TASK_WORKER_URL": "https://127.0.0.1:8445/v1/codex-worksheet-jobs",
            "WORKSHEET_TASK_WORKER_TRANSPORT_TOKEN": "fixture-only",
            "WORKSHEET_TASK_WORKER_CA": "/fixture/ca.crt",
            "WORKSHEET_ALLOW_TASKS_FROM_ANY_PARTICIPANT": "true",
            "WORKSHEET_REPLY_IN_THREADS": "true",
        }))
        self.messenger = Mock()
        self.messenger.chat = os.environ["WORKSHEET_MESSENGER_CHAT_ID"]
        self.messenger.identity = {"guid": "service"}
        self.messenger.send.return_value = 777
        self.messenger.context_messages.return_value = []
        self.messenger.new_messages.return_value = []
        self.bridge = self.make_bridge()

    def make_bridge(self):
        """Восстановить процесс над той же БД, сохранив реальную доставку и профили."""
        bridge = CloudBridge(self.db, self.messenger, self.directory / "gateway")
        bridge._command_schema()
        def metadata(endpoint, *, scope=None, **kwargs):
            """Сообщить синтетический cwd по тем же scope, что получил бы worker."""
            native = ":8445/" in endpoint
            return {
                "model": "native-model" if native else "api-model",
                "reasoning_effort": "high" if native else "medium",
                "mode": "sandbox_admin" if native else "responses_direct",
                "workdir": str(workspace_path(Path("/srv/worker"), ThreadScope.decode(scope))) if native and scope else None,
            }
        bridge._worker_capabilities = Mock(side_effect=metadata)
        bridge.transfer = Mock(return_value={
            "text": "Ответ модели", "session": "11111111-1111-4111-8111-111111111111", "files": [],
        })
        return bridge

    def respond(self, text="Вопрос", stamp=100):
        """Выполнить один настоящий цикл gateway с синтетическим входящим сообщением."""
        return self.bridge._respond(0, stamp, "", {"text": text, "ts": stamp, "author_guid": "human"}, None)

    def test_accept_started_answer_and_done_share_explicit_actual_profile(self):
        """Раннее подтверждение, запуск, ответ и итог содержат тот же профиль API."""
        self.respond()
        line = self.bridge._response_annotation(0, 100)
        self.assertIn("`api-model`", line)
        self.assertIn("`api / chat`", line)
        self.assertIn("`medium`", line)
        texts = [call.args[1] for call in self.messenger.send.call_args_list]
        texts += [call.args[2] for call in self.messenger.edit.call_args_list]
        for text in texts:
            self.assertIn(line, text)
            self.assertLessEqual(utf16_length(text), 4096)
        self.assertTrue(any("Сообщение принято" in text for text in texts))
        self.assertTrue(any("Задача запущена" in text for text in texts))
        self.assertTrue(any("✅ Готово." in text for text in texts))
        self.assertEqual(self.bridge.transfer.call_args.args[2]["_model_options"], {
            "model": "api-model", "reasoning_effort": "medium",
        })
        self.assertEqual(self.bridge._worker_capabilities.call_count, 1)

    def test_task_plan_and_review_use_native_route_and_current_overrides(self):
        """Каждый тип задачи получает свой режим и актуальный выбор треда."""
        for stamp, command, mode in ((100, "/task Тест", "task"), (200, "/plan Тест", "plan"), (300, "/review Тест", "review")):
            with self.subTest(mode=mode):
                self.bridge._model_command(stamp, "task selected-model xhigh")
                self.respond(command, stamp)
                line = self.bridge._response_annotation(0, stamp)
                self.assertIn("`selected-model`", line)
                self.assertIn(f"`codex / {mode}`", line)
                self.assertIn("`xhigh`", line)
                self.assertIn("Папка: `/srv/worker/threads/", line)
                self.assertEqual(self.bridge.transfer.call_args.args[2]["_model_options"]["model"], "selected-model")

    def test_changing_model_and_effort_during_call_does_not_change_profile(self):
        """Переключение настроек влияет на следующий запрос, но не на ответ текущего."""
        def finish(*args, **kwargs):
            """Вернуть ответ без доступа к SQLite из фонового потока."""
            return {"text": "Ответ", "session": "11111111-1111-4111-8111-111111111111", "files": []}
        self.bridge.transfer.side_effect = finish
        self.bridge._prepare_response_profile(0, 100, {"text": "Вопрос"})
        before = self.bridge._response_annotation(0, 100)
        self.bridge._model_command(100, "new-model ultra")
        self.respond()
        self.assertEqual(self.bridge._response_annotation(0, 100), before)
        self.bridge._respond(100, 200, "", {"text": "Уточнение", "ts": 200, "author_guid": "human"}, None)
        self.assertIn("new-model", self.bridge._response_annotation(100, 200))
        self.assertIn("ultra", self.bridge._response_annotation(100, 200))

    def test_failure_and_unavailable_metadata_are_explicit_without_secret_leaks(self):
        """Недоступные metadata не блокируют запрос; финальная ошибка также подписана."""
        self.bridge._worker_capabilities.side_effect = RuntimeError("PRIVATE_FIXTURE")
        self.bridge.transfer.side_effect = HTTPError("https://fixture.invalid/", 503, "PRIVATE_FIXTURE", {}, None)
        self.respond()
        texts = [call.args[1] for call in self.messenger.send.call_args_list]
        texts += [call.args[2] for call in self.messenger.edit.call_args_list]
        self.assertTrue(any("❌ Ошибка." in text for text in texts))
        self.assertTrue(all("Модель:" in text and "effort:" in text for text in texts))
        self.assertNotIn("PRIVATE_FIXTURE", "".join(texts))

    def test_running_spinner_keeps_profile_while_control_changes_next_request(self):
        """Настоящее ожидание future обновляет спиннер, не перечитывая профиль worker."""
        release = threading.Event()
        foreground = threading.get_ident()
        def transfer(*args, **kwargs):
            """Подождать управляющего poll в фоне без доступа к SQLite."""
            self.assertNotEqual(threading.get_ident(), foreground)
            self.assertTrue(release.wait(2))
            return {"text": "Ответ", "session": "11111111-1111-4111-8111-111111111111", "files": []}
        def controls(*args):
            """Изменить параметры следующего запроса в разрешённом основном потоке."""
            self.assertEqual(threading.get_ident(), foreground)
            self.bridge._model_command(100, "following-model ultra")
            release.set()
        self.bridge.transfer.side_effect = transfer
        self.bridge._poll_commands = Mock(side_effect=controls)
        with patch("messenger_worksheets.cloud_gateway.PROGRESS_SECONDS", 0.01):
            self.respond()
        texts = [call.args[2] for call in self.messenger.edit.call_args_list]
        self.assertTrue(any("Задача выполняется" in text for text in texts))
        self.assertTrue(all("api-model" in text and "`medium`" in text for text in texts))
        self.assertEqual(self.bridge._worker_capabilities.call_count, 1)
        self.assertEqual(self.bridge._model_options(100, False)["model"], "following-model")

    def test_legacy_pending_answer_does_not_change_body_or_query_current_profile(self):
        """Старый ответ без профиля сохраняет прежний текст и payload при обновлении."""
        payload = "22222222-2222-4222-8222-222222222222"
        with self.db:
            self.db.execute("INSERT INTO replies(parent,incoming,payload,draft) VALUES(0,100,?,?)", (payload, "Старый ответ"))
            self.db.execute("INSERT INTO reply_text_plans(parent,incoming) VALUES(0,100)")
        self.respond()
        self.messenger.send.assert_any_call(100, "Старый ответ", payload)
        self.bridge._worker_capabilities.assert_not_called()
        self.bridge.transfer.assert_not_called()

    def test_retry_after_restart_preserves_all_parts_profiles_and_payloads(self):
        """Ответ с emoji делится с учётом подписи и повторяется без новой модели."""
        text = "Первый абзац.\n\n" + "🐅" * 3000 + "\n" + "z" * 4500
        self.bridge.transfer.return_value["text"] = text
        received, attempts = {}, []
        failed = False
        def send(parent, part, payload):
            """Имитировать принятие второй части до потери ACK и проверить стабильность."""
            nonlocal failed
            if part.startswith("Модель:"):
                self.assertLessEqual(utf16_length(part), 4096)
                self.assertTrue(payload not in received or received[payload] == part)
                received[payload] = part
                attempts.append(payload)
                if len(attempts) == 2 and not failed:
                    failed = True
                    raise RuntimeError("lost ACK fixture")
            return 777
        self.messenger.send.side_effect = send
        with self.assertRaisesRegex(RuntimeError, "lost ACK"):
            self.respond()
        self.bridge = self.make_bridge()
        self.bridge._worker_capabilities.side_effect = AssertionError("must not refresh during delivery")
        self.respond()
        self.bridge.transfer.assert_not_called()
        self.assertEqual("".join(strip_profile(part) for part in received.values()), text)
        self.assertEqual(attempts[1], attempts[2])

    def test_profile_is_not_saved_in_model_context(self):
        """Модель получает содержимое ответов, а не технические подписи шлюза."""
        self.respond()
        snapshot = self.bridge._context_store().snapshot(100, before=200)
        self.assertEqual(snapshot["messages"][-1]["text"], "Ответ модели")

    def test_early_profile_uses_cached_task_context_without_reading_files(self):
        """Продолжение файлового треда сразу показывает Codex, не обращаясь к файлам."""
        store = self.bridge._context_store()
        store.remember(100, 100, "user", "Предыдущая задача", task=True)
        self.db.commit()
        self.bridge._prepare_response_profile(100, 200, {"text": "Продолжить", "author_guid": "human"})
        self.assertIn("`codex / task`", self.bridge._response_annotation(100, 200))
        self.assertIn("native-model", self.bridge._response_annotation(100, 200))

    def test_legacy_job_options_are_used_before_accepting_replayed_request(self):
        """Раннее подтверждение старого UUID тоже использует прежние опции, а не новые defaults."""
        options = {"model": "old-model", "reasoning_effort": "low"}
        self.bridge._begin_job(0, 100, self.bridge._job_identifier(0, 100), False, options)
        self.respond()
        self.assertIn("old-model", self.messenger.send.call_args_list[0].args[1])
        self.assertEqual(self.bridge.transfer.call_args.args[2]["_model_options"], options)


    def test_workspace_generation_after_reset_is_sent_before_first_status(self):
        """Подпись использует cutoff reset, а не папку прежнего поколения треда."""
        self.bridge._context_store().reset(100, 150)
        self.db.commit()
        self.bridge._prepare_response_profile(100, 200, {"text": "/task Проверка", "author_guid": "human"})
        call = self.bridge._worker_capabilities.call_args
        self.assertEqual(call.kwargs["scope"]["reset_after"], 150)
        expected = str(workspace_path(Path("/srv/worker"), ThreadScope(self.messenger.chat, 100, 150)))
        self.assertIn("Папка: `" + expected + "`", self.bridge._response_annotation(100, 200))

    def test_native_long_answer_keeps_workspace_on_every_chunk(self):
        """Длинная подпись cwd входит в бюджет каждого сообщения, включая emoji-ответ."""
        workdir = "/srv/" + "d" * 900
        self.bridge._worker_capabilities.side_effect = None
        self.bridge._worker_capabilities.return_value = {
            "model": "native-model", "reasoning_effort": "high", "mode": "sandbox_admin", "workdir": workdir,
        }
        self.bridge.transfer.return_value["text"] = "🐅" * 3000
        self.respond("/task Проверка")
        parts = [call.args[1] for call in self.messenger.send.call_args_list if call.args[1].startswith("Модель:")]
        self.assertGreater(len(parts), 1)
        self.assertTrue(all("Папка: `" + workdir + "`" in part and utf16_length(part) <= 4096 for part in parts))
        self.assertEqual("".join(strip_profile(part) for part in parts), "🐅" * 3000)


if __name__ == "__main__":
    unittest.main()
