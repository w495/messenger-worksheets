"""Проверить маршруты диагностики и видимые настройки именованных экземпляров."""

from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from deployment import check_messenger, smoke_test_commands, smoke_test_worker
from messenger_worksheets.chat_commands import ChatCommandMixin


CHAT = "0/0/11111111-1111-4111-8111-111111111111"


class InstanceRuntimeTest(unittest.TestCase):
    def profile(self, path, *, alternate=False, partial=False):
        """Создать искусственный RPC-профиль без OAuth и реальных credentials."""
        source = (
            "WORKSHEET_CODEX_WORKER_URL=https://example.test:8443/v1/codex-worksheet-jobs\n"
            "WORKSHEET_CODEX_WORKER_CA=/api-ca\n"
            "WORKSHEET_CODEX_TRANSPORT_TOKEN=API_TEST_VALUE\n"
        )
        if alternate:
            source += "WORKSHEET_TASK_WORKER_URL=https://example.test:8445/v1/codex-worksheet-jobs\n"
            source += "WORKSHEET_TASK_WORKER_CA=/codex-ca\n"
            if not partial:
                source += "WORKSHEET_TASK_WORKER_TRANSPORT_TOKEN=CODEX_TEST_VALUE\n"
        path.write_text(source)

    def registry(self, mode):
        """Вернуть минимальный реестр одного экземпляра с произвольным именем."""
        return {"version": 1, "instances": [{"name": "main", "mode": mode, "chat_id": CHAT}], "retired": []}

    def test_single_codex_selects_its_own_name_without_api_fallback(self):
        """Не требовать второго чата или API-профиля при одиночном Codex."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "instances.json").write_text("{}")
            self.profile(root / "gateway-main.env")
            with patch.object(smoke_test_worker, "ETC", root), \
                    patch.object(smoke_test_worker, "read_registry", return_value=self.registry("codex")), \
                    patch.dict(os.environ, {}, clear=True):
                smoke_test_worker.select_rpc_environment("codex")
                self.assertEqual(os.environ["WORKSHEET_CODEX_WORKER_CA"], "/api-ca")
                self.assertEqual(smoke_test_worker.configured_instances()[0][1].name, "gateway-main.env")
                with self.assertRaises(RuntimeError):
                    smoke_test_worker.select_rpc_environment("api")

    def test_api_only_uses_its_task_route_for_codex_checks(self):
        """Проверки Codex используют полный альтернативный маршрут API-экземпляра."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "instances.json").write_text("{}")
            path = root / "gateway-main.env"
            self.profile(path, alternate=True)
            with patch.object(smoke_test_worker, "ETC", root), \
                    patch.object(smoke_test_worker, "read_registry", return_value=self.registry("api")), \
                    patch.dict(os.environ, {}, clear=True):
                smoke_test_worker.select_rpc_environment("api")
                self.assertEqual(os.environ["WORKSHEET_CODEX_TRANSPORT_TOKEN"], "API_TEST_VALUE")
                smoke_test_worker.select_rpc_environment("codex")
                self.assertEqual(os.environ["WORKSHEET_CODEX_TRANSPORT_TOKEN"], "CODEX_TEST_VALUE")
                self.assertEqual(os.environ["WORKSHEET_CODEX_WORKER_CA"], "/codex-ca")
                self.profile(path, alternate=True, partial=True)
                with self.assertRaises(RuntimeError):
                    smoke_test_worker.select_rpc_environment("codex")

    def test_broken_registry_does_not_select_old_fixed_profiles(self):
        """Отказ проверки существующего реестра запрещает автоматический fallback."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "instances.json").symlink_to(root / "missing")
            with patch.object(smoke_test_worker, "ETC", root), \
                    patch.object(smoke_test_worker, "read_registry", side_effect=ValueError("invalid registry")):
                with self.assertRaises(ValueError):
                    smoke_test_worker.configured_instances()

    def test_catalogue_checks_only_configured_routes(self):
        """Не проверять вымышленную пару чатов при одном Codex-экземпляре."""
        profile = [("main", Path("/test/gateway-main.env"), "codex")]
        with patch.object(smoke_test_commands, "configured_instances", return_value=profile), \
                patch.object(smoke_test_commands, "load_rpc_environment") as load, \
                patch.object(smoke_test_commands, "worker_models", return_value={"available": True, "models": ["test-model"]}) as catalog, \
                patch.dict(os.environ, {"WORKSHEET_CODEX_WORKER_URL": "https://example.test/v1/codex-worksheet-jobs"}):
            self.assertEqual(smoke_test_commands.catalog_smoke(), [])
        load.assert_called_once_with(profile[0][1], task_route=False)
        catalog.assert_called_once()

    def test_check_rejects_registry_mismatch_before_network(self):
        """Ошибочный chat ID или режим останавливает проверку до запросов Messenger."""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "gateway-main.env"
            path.write_text(f"WORKSHEET_MESSENGER_CHAT_ID={CHAT}\nWORKSHEET_MESSENGER_EMAIL=user@example.test\nWORKSHEET_MESSENGER_TOKEN=TEST_ONLY\nWORKSHEET_INSTANCE_MODE=codex\n")
            for arguments in (["--expected-chat-id", "0/0/22222222-2222-4222-8222-222222222222"],
                              ["--expected-instance-mode", "api"]):
                with self.subTest(arguments=arguments), patch.object(check_messenger.os, "geteuid", return_value=0), \
                        patch.object(sys, "argv", ["check_messenger.py", "--environment-file", str(path), *arguments]), \
                        patch.dict(os.environ, {}, clear=True), \
                        patch("messenger_user_client.MessengerUserClient") as client:
                    with self.assertRaises(ValueError):
                        check_messenger.main()
                    client.assert_not_called()

    def test_help_names_current_instance_and_mode(self):
        """Показать режим текущего экземпляра, не заменяя им настройки моделей."""
        commands = object.__new__(ChatCommandMixin)
        commands._model_settings_text = Mock(return_value="MODEL_SETTINGS")
        with patch.dict(os.environ, {"WORKSHEET_INSTANCE_NAME": "main", "WORKSHEET_INSTANCE_MODE": "codex"}):
            text = commands._help_text(1)
        self.assertIn("Экземпляр: main. Режим: codex.", text)
        self.assertIn("MODEL_SETTINGS", text)


if __name__ == "__main__":
    unittest.main()
