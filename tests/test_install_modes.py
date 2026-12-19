"""Проверить режимы настоящего install.sh без root и системных изменений."""

from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

from deployment.check_shell_scripts import SHELLS


ROOT = Path(__file__).resolve().parents[1]
OAUTH = "fixture-personal-oauth"
API_KEY = "fixture-api-key"


class InstallModesTest(unittest.TestCase):
    def setUp(self):
        """Выделить приватное место теста и найти установленные оболочки.

        Fizsh получает собственные HOME/ZDOTDIR только дочернего процесса,
        поэтому его запуск не меняет настройки текущего пользователя.
        """
        self.storage = tempfile.TemporaryDirectory(prefix="worksheet-install-mode-")
        self.addCleanup(self.storage.cleanup)
        self.base = Path(self.storage.name)
        self.shells = [shutil.which(name) for name in SHELLS if shutil.which(name)]
        self.assertTrue(self.shells)

    def fixture(self):
        """Создать комплект и безопасные двойники для исполнения установщика.

        Тест исполняет полный актуальный скрипт. В копии заменены только
        абсолютные каталоги установки и чтение TTY. Команда install умеет
        писать исключительно внутри созданного mkdtemp; остальные команды
        администрирования записывают вызовы и не выполняют системных действий.
        """
        directory = Path(tempfile.mkdtemp(dir=self.base, prefix="case-"))
        bundle = directory / "bundle"
        deployment = bundle / "deployment"
        deployment.mkdir(parents=True)
        package = bundle / "messenger-worksheets"
        for name in (
            "messenger_worksheets/cloud_gateway.py",
            "messenger_worksheets/codex_rpc.py",
            "messenger_user_client/client.py", "requirements.lock",
        ):
            path = package / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("fixture\n")
        for name in ("worksheet-worker.service", "worksheet-gateway.service"):
            (deployment / name).write_text("[Unit]\nDescription=Test\n")
        generator = deployment / "generate_tls.sh"
        generator.write_text("#!/usr/bin/env sh\nexit 97\n")
        generator.chmod(0o700)
        configuration = directory / "configuration"
        configuration.mkdir()
        for name in (
            "ca-api.crt", "ca-local-user.crt", "ca-sandbox-admin.crt",
            "worker/server.key", "local-user/server.key", "sandbox-admin/server.key",
        ):
            path = configuration / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("fixture\n")
        bin_directory = directory / "bin"
        bin_directory.mkdir()
        dispatcher = bin_directory / "fixture-command"
        dispatcher.write_text(
            f"#!{sys.executable}\n"
            "import json, os, pathlib, shutil, sys\n"
            "root = pathlib.Path(os.environ['INSTALL_FIXTURE_ROOT']).resolve()\n"
            "command = pathlib.Path(sys.argv[0]).name\n"
            "arguments = sys.argv[1:]\n"
            "with (root / 'commands.jsonl').open('a') as log:\n"
            "    log.write(json.dumps([command, *arguments]) + '\\n')\n"
            "if command == 'id':\n"
            "    print('0')\n"
            "elif command == 'openssl':\n"
            "    if arguments[:1] == ['rand']:\n"
            "        print('f' * 64)\n"
            "    elif arguments[:1] == ['x509']:\n"
            "        print('Certificate Sign')\n"
            "    else:\n"
            "        raise SystemExit(90)\n"
            "elif command == 'install':\n"
            "    paths, index, mode, directories = [], 0, 0o755, False\n"
            "    while index < len(arguments):\n"
            "        argument = arguments[index]\n"
            "        if argument in ('-o', '-g'):\n"
            "            index += 2\n"
            "            continue\n"
            "        if argument == '-m':\n"
            "            mode = int(arguments[index + 1], 8)\n"
            "            index += 2\n"
            "            continue\n"
            "        if argument == '-d':\n"
            "            directories = True\n"
            "        else:\n"
            "            path = pathlib.Path(argument)\n"
            "            if not path.resolve().is_relative_to(root):\n"
            "                raise SystemExit('fixture path escaped')\n"
            "            paths.append(path)\n"
            "        index += 1\n"
            "    if directories:\n"
            "        for path in paths:\n"
            "            path.mkdir(parents=True, exist_ok=True)\n"
            "            path.chmod(mode)\n"
            "    else:\n"
            "        target = paths[-1]\n"
            "        for source in paths[:-1]:\n"
            "            destination = target / source.name if target.is_dir() else target\n"
            "            shutil.copyfile(source, destination)\n"
            "            destination.chmod(mode)\n"
            "elif command not in {'chown', 'find', 'rsync', 'python', 'python3', 'systemctl', 'systemd-analyze', 'useradd'}:\n"
            "    raise SystemExit('unexpected fixture command')\n",
        )
        dispatcher.chmod(0o700)
        for command in (
            "id", "openssl", "install", "chown", "find", "rsync", "python3",
            "systemctl", "systemd-analyze", "useradd",
        ):
            (bin_directory / command).symlink_to(dispatcher)
        installation = directory / "installation"
        venv_bin = installation / "venv/bin"
        venv_bin.mkdir(parents=True)
        (venv_bin / "python").symlink_to(dispatcher)
        units = directory / "units"
        units.mkdir()
        source = (ROOT / "deployment/install.sh").read_text()
        for original, replacement in (
            ("install_root=/opt/messenger-worksheets", f"install_root={installation}"),
            ("config_target=/etc/messenger-worksheets", f"config_target={configuration}"),
            ("unit_target=/etc/systemd/system", f"unit_target={units}"),
            ("skills_root=/var/lib/messenger-worksheets-skills", f"skills_root={directory / 'skills'}"),
        ):
            self.assertIn(original, source)
            source = source.replace(original, replacement)
        function = (
            "read_secret() {\n"
            "  printf '%s\\n' \"$1\" >> \"$INSTALL_FIXTURE_PROMPTS\"\n"
            "  case $1 in\n"
            f"    *OAuth*) secret_value={OAUTH} ;;\n"
            f"    *API*) secret_value={API_KEY} ;;\n"
            "    *) exit 98 ;;\n"
            "  esac\n"
            "}"
        )
        source, count = re.subn(r"^read_secret\(\) \{\n.*?^\}", lambda match: function,
                                source, count=1, flags=re.M | re.S)
        self.assertEqual(count, 1)
        script = deployment / "install.sh"
        script.write_text(source)
        temporary = directory / "temporary"
        temporary.mkdir()
        environment = {
            "PATH": f"{bin_directory}{os.pathsep}{os.defpath}",
            "HOME": str(directory), "ZDOTDIR": str(directory),
            "LC_ALL": "C.UTF-8", "TMPDIR": str(temporary),
            "INSTALL_FIXTURE_ROOT": str(directory),
            "INSTALL_FIXTURE_PROMPTS": str(directory / "prompts.txt"),
        }
        return directory, configuration, script, environment

    def run_installer(self, shell, script, environment, arguments, expected=0):
        """Исполнить полную копию скрипта и проверить статус без настоящего root.

        В диагностике оставляются только stdout/stderr искусственного теста;
        окружение или содержимое создаваемых env-файлов не выводятся.
        """
        result = subprocess.run([shell, str(script), *arguments], env=environment,
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        self.assertNotIn(OAUTH, result.stdout + result.stderr)
        self.assertNotIn(API_KEY, result.stdout + result.stderr)
        return result

    def test_default_and_explicit_codex_ask_only_for_messenger_oauth(self):
        """Codex ставится без API key во всех доступных оболочках."""
        for shell in self.shells:
            for arguments in ((), ("--mode", "codex")):
                with self.subTest(shell=shell, arguments=arguments):
                    directory, configuration, script, environment = self.fixture()
                    self.run_installer(shell, script, environment, arguments)
                    self.assertEqual((directory / "prompts.txt").read_text().splitlines(),
                                     ["Личный OAuth Яндекс Мессенджера"])
                    worker_path = configuration / "worker.env"
                    if worker_path.exists():
                        worker = dict(line.split("=", 1) for line in worker_path.read_text().splitlines())
                        self.assertFalse(worker.get("WORKSHEET_CODEX_API_KEY"))
                    self.assertIn(OAUTH, (configuration / "gateway.env").read_text())
                    self.assertIn(f"WORKSHEET_SKILLS_ROOT={directory / 'skills'}\n",
                                  (configuration / "gateway.env").read_text())
                    self.assertEqual((directory / "skills").stat().st_mode & 0o777, 0o700)
                    self.assertNotIn("WORKSHEET_SKILLS_ROOT", worker_path.read_text())
                    self.assertEqual(list((directory / "temporary").iterdir()), [])

    def test_api_asks_for_key_and_keeps_it_only_in_private_worker_environment(self):
        """API-режим запрашивает оба секрета и записывает ключ в env с 0600."""
        for shell in self.shells:
            with self.subTest(shell=shell):
                directory, configuration, script, environment = self.fixture()
                self.run_installer(shell, script, environment, ("--mode", "api"))
                self.assertEqual((directory / "prompts.txt").read_text().splitlines(),
                                 ["Личный OAuth Яндекс Мессенджера", "Ключ OpenAI API"])
                worker = configuration / "worker.env"
                self.assertIn("WORKSHEET_CODEX_API_KEY=" + API_KEY, worker.read_text())
                self.assertEqual(worker.stat().st_mode & 0o777, 0o600)
                self.assertNotIn(API_KEY, (configuration / "gateway.env").read_text())
                self.assertNotIn(API_KEY, (directory / "commands.jsonl").read_text())
                self.assertEqual(list((directory / "temporary").iterdir()), [])

    def test_codex_install_preserves_existing_api_profile_byte_for_byte(self):
        """Выбор Codex не стирает ранее настроенный API key, модель или токен."""
        original = b"WORKSHEET_CODEX_API_KEY=existing-fixture\nWORKSHEET_CODEX_MODEL=custom-model\nWORKSHEET_CODEX_TRANSPORT_TOKEN=existing-token\n"
        for shell in self.shells:
            with self.subTest(shell=shell):
                directory, configuration, script, environment = self.fixture()
                worker = configuration / "worker.env"
                worker.write_bytes(original)
                worker.chmod(0o600)
                self.run_installer(shell, script, environment, ("--mode", "codex"))
                self.assertEqual(worker.read_bytes(), original)
                self.assertEqual(worker.stat().st_mode & 0o777, 0o600)
                self.assertEqual(len((directory / "prompts.txt").read_text().splitlines()), 1)

    def test_invalid_mode_or_arguments_fail_before_privileged_actions(self):
        """Неизвестный режим и неверный CLI завершаются до системных команд и записи."""
        for shell in self.shells:
            for arguments in (("--mode", "unknown"), ("--wrong", "api"), ("--mode",), ("extra",)):
                with self.subTest(shell=shell, arguments=arguments):
                    directory, configuration, script, environment = self.fixture()
                    self.run_installer(shell, script, environment, arguments, expected=64)
                    self.assertFalse((directory / "commands.jsonl").exists())
                    self.assertFalse((directory / "prompts.txt").exists())
                    self.assertFalse((configuration / "worker.env").exists())
                    self.assertFalse((configuration / "gateway.env").exists())


if __name__ == "__main__":
    unittest.main()
