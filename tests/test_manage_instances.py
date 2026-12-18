"""Проверить управление экземплярами без root и настоящих systemd-операций."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import call, patch

from deployment import manage_instances as manager


def registry(two: bool = True, retired: bool = False) -> dict:
    """Создать синтетический реестр одного или двух независимых чатов."""
    rows = [{"name": "main", "mode": "codex", "chat_id": "0/0/11111111-1111-4111-8111-111111111111"}]
    if two:
        rows = [
            {"name": "api", "mode": "api", "chat_id": "0/0/11111111-1111-4111-8111-111111111111"},
            {"name": "sandbox-admin", "mode": "codex", "chat_id": "0/0/22222222-2222-4222-8222-222222222222"},
        ]
    return {"version": 1, "instances": rows, "retired": ["old"] if retired else []}


class RegistryReadTest(unittest.TestCase):
    def setUp(self):
        """Создать реальный временный файл без изменения его владельца на root."""
        self.storage = tempfile.TemporaryDirectory(prefix="worksheet-registry-test-")
        self.addCleanup(self.storage.cleanup)
        self.directory = Path(self.storage.name)
        self.path = self.directory / "instances.json"
        self.path.write_text(json.dumps(registry()))
        self.path.chmod(0o600)

    def metadata_owner(self, owner=0):
        """Подменить только UID в fstat, имитируя root-owned файл без sudo.

        Все размерные, inode, временные и mode-проверки работают с реальными
        файловыми объектами теста. Это подмена только на время unit-теста.
        """
        actual = os.fstat

        def metadata(descriptor):
            """Сохранить фактические свойства файла, заменив лишь владельца."""
            value = actual(descriptor)
            fields = ("st_dev", "st_ino", "st_mode", "st_nlink", "st_size", "st_mtime_ns", "st_ctime_ns")
            return SimpleNamespace(st_uid=owner, **{name: getattr(value, name) for name in fields})

        return patch.object(manager.os, "fstat", side_effect=metadata)

    def test_reads_fixed_default_path_with_root_file_validation(self):
        """Прочитать допустимый реестр через текущую константу, не через CLI-путь."""
        with patch.object(manager, "REGISTRY", self.path), self.metadata_owner():
            self.assertEqual(manager.read_registry(), registry())
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_reads_more_than_sixteen_instances_with_file_security_checks(self):
        """Прочитать 64 экземпляра через штатную проверку защищённого реестра.

        Используется настоящий временный файл. Подменён только UID,
        поэтому проверки размера, прав, inode и изменения файла работают.
        """
        rows = [
            {"name": f"instance-{index}", "mode": "codex",
             "chat_id": f"0/0/11111111-1111-4111-8111-{index:012x}"}
            for index in range(64)
        ]
        value = {"version": 1, "instances": rows, "retired": []}
        self.path.write_text(json.dumps(value))
        with self.metadata_owner():
            self.assertEqual(manager.read_registry(self.path), value)

    def test_rejects_non_root_owner_and_group_writable_file(self):
        """Не использовать конфигурацию, которую может заменить обычный пользователь."""
        with self.metadata_owner(owner=1001), self.assertRaises(ValueError):
            manager.read_registry(self.path)
        self.path.chmod(0o620)
        with self.metadata_owner(), self.assertRaises(ValueError):
            manager.read_registry(self.path)

    def test_rejects_symlink_parent_symlink_hardlink_and_fifo(self):
        """Не следовать ссылкам и не зависать на специальном файле вместо реестра."""
        alias = self.directory / "alias.json"
        alias.symlink_to(self.path)
        with self.assertRaises(OSError):
            manager.read_registry(alias)
        directory_alias = self.directory / "alias-directory"
        directory_alias.symlink_to(self.directory, target_is_directory=True)
        with self.assertRaises(OSError):
            manager.read_registry(directory_alias / self.path.name)
        hardlink = self.directory / "hardlink.json"
        os.link(self.path, hardlink)
        with self.metadata_owner(), self.assertRaises(ValueError):
            manager.read_registry(self.path)
        hardlink.unlink()
        special = self.directory / "fifo"
        os.mkfifo(special, 0o600)
        with self.metadata_owner(), self.assertRaises(ValueError):
            manager.read_registry(special)

    def test_rejects_over_limit_duplicate_keys_and_invalid_names(self):
        """Отклонить неоднозначные и опасные данные до построения команд."""
        with patch.object(manager, "MAX_REGISTRY_BYTES", 8), self.metadata_owner(), self.assertRaises(ValueError):
            manager.read_registry(self.path)
        self.path.write_text('{"version":1,"version":1,"instances":[],"retired":[]}')
        with self.metadata_owner(), self.assertRaises(ValueError):
            manager.read_registry(self.path)
        value = registry(False)
        value["instances"][0]["name"] = "../../other.service"
        self.path.write_text(json.dumps(value))
        with self.metadata_owner(), self.assertRaises(ValueError):
            manager.read_registry(self.path)

    def test_rejects_file_modified_during_read(self):
        """Обнаружить замену содержимого после первого чтения дескриптора."""
        actual = os.read
        changed = False

        def read(descriptor, size):
            """Изменить реальный тестовый файл после получения первого блока."""
            nonlocal changed
            data = actual(descriptor, size)
            if data and not changed:
                changed = True
                self.path.write_text(json.dumps(registry(False)))
            return data

        with self.metadata_owner(), patch.object(manager.os, "read", side_effect=read), self.assertRaises(ValueError):
            manager.read_registry(self.path)


class ManageInstancesTest(unittest.TestCase):
    def test_start_stops_retired_pollers_before_starting_current_instances(self):
        """Исключить параллельный polling старого и нового gateway одного чата."""
        with patch.object(manager, "systemctl", return_value=SimpleNamespace(returncode=0)) as run:
            manager.manage("start", registry(retired=True))
        self.assertEqual(run.call_args_list, [
            call("disable", "--now", "worksheet-gateway-old.service", check=False),
            call("disable", "--now", "worksheet-gateway.service", check=False),
            call("disable", "--now", "worksheet-gateway-local-user.service", check=False),
            call("start", "worksheet-worker.service", "worksheet-worker-sandbox-admin.service"),
            call("start", "worksheet-gateway-api.service", "worksheet-gateway-sandbox-admin.service"),
        ])

    def test_single_codex_enable_does_not_start_or_kill_api_worker(self):
        """Для одного Codex-экземпляра отключить только автозапуск ненужного API."""
        with patch.object(manager, "systemctl", return_value=SimpleNamespace(returncode=0)) as run:
            manager.manage("enable", registry(False))
        self.assertEqual(run.call_args_list, [
            call("disable", "--now", "worksheet-gateway.service", check=False),
            call("disable", "--now", "worksheet-gateway-local-user.service", check=False),
            call("disable", "worksheet-worker.service"),
            call("enable", "worksheet-worker-sandbox-admin.service", "worksheet-gateway-main.service"),
        ])

    def test_stop_leaves_shared_workers_running(self):
        """Остановить все текущие и прежние pollers, не затрагивая общие workers."""
        with patch.object(manager, "systemctl", return_value=SimpleNamespace(returncode=0)) as run:
            manager.manage("stop", registry(retired=True))
        self.assertEqual(run.call_args_list, [
            call("stop", "worksheet-gateway-api.service", "worksheet-gateway-sandbox-admin.service"),
            call("disable", "--now", "worksheet-gateway-old.service", check=False),
            call("disable", "--now", "worksheet-gateway.service", check=False),
            call("disable", "--now", "worksheet-gateway-local-user.service", check=False),
        ])

    def test_stop_accepts_missing_retired_units_only_when_not_found(self):
        """Остановку после rename не должна блокировать уже удалённая служба."""
        def commands(*arguments, **kwargs):
            """Имитировать успешный stop и отсутствие отключаемых старых units."""
            return SimpleNamespace(returncode=1 if arguments[0] == "disable" else 0)

        with patch.object(manager, "systemctl", side_effect=commands), \
                patch.object(manager.subprocess, "run", return_value=SimpleNamespace(stdout="not-found\n")):
            manager.manage("stop", registry(False, retired=True))
        with patch.object(manager, "systemctl", side_effect=commands), \
                patch.object(manager.subprocess, "run", return_value=SimpleNamespace(stdout="loaded\n")), \
                self.assertRaises(subprocess.CalledProcessError):
            manager.manage("stop", registry(False, retired=True))

    def test_legacy_layout_guard_has_no_side_effects_and_ignores_row_order(self):
        """Разрешить старые helper-операции только при прежней точной паре режимов."""
        compatible = registry(retired=True)
        compatible["instances"].reverse()
        with patch.object(manager, "systemctl") as systemctl, \
                patch.object(manager.subprocess, "run") as run:
            manager.manage("legacy-layout", compatible)
        systemctl.assert_not_called()
        run.assert_not_called()

    def test_legacy_layout_guard_rejects_other_names_or_modes_before_commands(self):
        """Не дать старой команде поднять retired или переопределённый экземпляр."""
        changed_mode = registry()
        changed_mode["instances"][0]["mode"] = "codex"
        changed_name = registry()
        changed_name["instances"][1]["name"] = "assistant"
        for value in (registry(False), changed_mode, changed_name):
            with self.subTest(value=value), patch.object(manager, "systemctl") as systemctl, \
                    patch.object(manager.subprocess, "run") as run, self.assertRaises(ValueError):
                manager.manage("legacy-layout", value)
            systemctl.assert_not_called()
            run.assert_not_called()

    def test_restart_reloads_workers_and_recovers_gateways_on_failure(self):
        """Перезапуск должен загрузить новый worker-код и не скрыть ошибку восстановления."""
        with patch.object(manager, "systemctl", return_value=SimpleNamespace(returncode=0)) as run:
            manager.manage("restart", registry(False))
        self.assertEqual(run.call_args_list, [
            call("stop", "worksheet-gateway-main.service"),
            call("disable", "--now", "worksheet-gateway.service", check=False),
            call("disable", "--now", "worksheet-gateway-local-user.service", check=False),
            call("restart", "worksheet-worker-sandbox-admin.service"),
            call("start", "worksheet-gateway-main.service"),
        ])
        original = subprocess.CalledProcessError(1, [manager.SYSTEMCTL, "restart"])

        def fail(*arguments, **kwargs):
            """Имитировать отказ workers после остановки gateway."""
            if arguments[0] == "restart":
                raise original
            return SimpleNamespace(returncode=0)

        with patch.object(manager, "systemctl", side_effect=fail) as run:
            with self.assertRaises(subprocess.CalledProcessError) as error:
                manager.manage("restart", registry(False))
        self.assertIs(error.exception, original)
        self.assertEqual(run.call_args_list[-1], call("start", "worksheet-gateway-main.service", check=False))

    def test_missing_retired_unit_is_accepted_only_after_systemd_not_found(self):
        """Не игнорировать действительную ошибку отключения существующего poller."""
        with patch.object(manager, "systemctl", return_value=SimpleNamespace(returncode=1)), \
                patch.object(manager.subprocess, "run", return_value=SimpleNamespace(stdout="not-found\n")):
            manager.disable_retired(registry(False))
        with patch.object(manager, "systemctl", return_value=SimpleNamespace(returncode=1)), \
                patch.object(manager.subprocess, "run", return_value=SimpleNamespace(stdout="loaded\n")), \
                self.assertRaises(subprocess.CalledProcessError):
            manager.disable_retired(registry(False))

    def test_restart_does_not_restore_new_poller_when_retired_stop_failed(self):
        """Не запускать новый poller, пока остановка прежнего не подтверждена.

        После изменения имени экземпляра прежняя служба может обслуживать
        тот же чат. Попытка восстановления допустима только после успешного
        отключения всех retired-служб, иначе возникнут два читателя.
        """
        original = subprocess.CalledProcessError(1, [manager.SYSTEMCTL, "disable"])
        with patch.object(manager, "systemctl", return_value=SimpleNamespace(returncode=0)) as run, \
                patch.object(manager, "disable_retired", side_effect=original), \
                self.assertRaises(subprocess.CalledProcessError) as error:
            manager.manage("restart", registry(False, retired=True))
        self.assertIs(error.exception, original)
        self.assertEqual(run.call_args_list, [call("stop", "worksheet-gateway-main.service")])

    def test_check_uses_only_derived_fixed_env_paths_and_clean_environment(self):
        """Проверка аккаунта получает точные env-пути и не наследует credentials оператора."""
        with patch.dict(os.environ, {"SYNTHETIC_SECRET": "PRIVATE_FIXTURE", "PYTHONPATH": "/tmp/untrusted"}), \
                patch.object(manager.subprocess, "run") as run:
            manager.manage("check", registry())
        self.assertEqual(len(run.call_args_list), 2)
        for action, row in zip(run.call_args_list, registry()["instances"], strict=True):
            self.assertEqual(action.args[0], [
                manager.sys.executable, "/opt/messenger-worksheets/admin/check_messenger.py",
                "--environment-file", f"/etc/messenger-worksheets/gateway-{row['name']}.env", "--backend", "cleanroom",
                "--expected-chat-id", row["chat_id"], "--expected-instance-mode", row["mode"],
            ])
            self.assertEqual(action.kwargs["env"]["PYTHONPATH"], "/opt/messenger-worksheets/app")
            self.assertNotIn("SYNTHETIC_SECRET", action.kwargs["env"])

    def test_verify_checks_generated_gateways_and_only_required_workers(self):
        """Проверить реальные unit-пути нового одиночного экземпляра без API-службы."""
        with patch.object(manager.subprocess, "run") as run:
            manager.manage("verify", registry(False))
        self.assertEqual(run.call_args.args[0], [
            "/usr/bin/systemd-analyze", "verify", "/etc/systemd/system/worksheet-gateway-main.service",
            "/etc/systemd/system/worksheet-worker-sandbox-admin.service",
        ])
        self.assertTrue(run.call_args.kwargs["check"])

    def test_status_prints_mode_without_chats_or_environment_values(self):
        """Показать оператору режимы, не читая и не печатая содержимое env."""
        output = StringIO()
        with redirect_stdout(output), patch.object(manager, "systemctl") as run:
            manager.manage("status", registry())
        self.assertIn("instance=api mode=api", output.getvalue())
        self.assertIn("instance=sandbox-admin mode=codex", output.getvalue())
        self.assertNotIn("0/0/", output.getvalue())
        self.assertEqual(run.call_args.args[0], "show")
        self.assertNotIn("Environment", run.call_args.args)

    def test_systemctl_uses_absolute_binary_without_shell(self):
        """Не передавать имя исполняемого файла или shell-код из конфигурации."""
        with patch.object(manager.subprocess, "run") as run:
            manager.systemctl("start", "worksheet-gateway-main.service")
        self.assertEqual(run.call_args.args[0], ["/usr/bin/systemctl", "start", "worksheet-gateway-main.service"])
        self.assertNotIn("shell", run.call_args.kwargs)
        self.assertNotIn("PYTHONPATH", run.call_args.kwargs["env"])


class ManagerEntryPointTest(unittest.TestCase):
    def test_unprivileged_main_cannot_read_registry_or_run_commands(self):
        """Отказ без root должен случиться до чтения защищённой конфигурации."""
        with patch.object(manager.os, "geteuid", return_value=1001), \
                patch.object(manager, "read_registry") as read, \
                patch.object(manager, "manage") as manage, redirect_stderr(StringIO()):
            self.assertEqual(manager.main(), 64)
        read.assert_not_called()
        manage.assert_not_called()

    def test_main_redacts_internal_errors_and_rejects_extra_arguments(self):
        """В публичную ошибку не попадают сырой диагностический текст и значения файлов."""
        error = StringIO()
        with patch.object(manager.os, "geteuid", return_value=0), \
                patch.object(manager.sys, "argv", ["manage_instances.py", "status"]), \
                patch.object(manager, "read_registry", side_effect=ValueError("PRIVATE_DIAGNOSTIC token=fixture")), \
                redirect_stderr(error):
            self.assertEqual(manager.main(), 1)
        self.assertIn("category=ValueError", error.getvalue())
        self.assertNotIn("PRIVATE_DIAGNOSTIC", error.getvalue())
        self.assertNotIn("token=", error.getvalue())
        with patch.object(manager.os, "geteuid", return_value=0), \
                patch.object(manager.sys, "argv", ["manage_instances.py", "start", "other.service"]), \
                patch.object(manager, "read_registry") as read, redirect_stderr(StringIO()), \
                self.assertRaises(SystemExit) as result:
            manager.main()
        self.assertEqual(result.exception.code, 2)
        read.assert_not_called()


if __name__ == "__main__":
    unittest.main()
