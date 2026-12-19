"""Проверить независимые режимы экземпляров без root, сети и рабочих секретов."""

from __future__ import annotations

from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from deployment import provision_instances as provision
from messenger_worksheets import instance_config


CHAT_A = "0/0/11111111-1111-4111-8111-111111111111"
CHAT_B = "0/0/22222222-2222-4222-8222-222222222222"
API_TOKEN = "fixture-api-" * 8
NATIVE_TOKEN = "fixture-native-" * 8
LOCAL_TOKEN = "fixture-backup-" * 8


class ProvisionInstancesTest(unittest.TestCase):
    def config(self, entries, **fields):
        """Создать конфигурацию с искусственным email и заданными экземплярами."""
        return {"expected_email": "operator@example.test", "instances": entries, **fields}

    def existing(self):
        """Вернуть прежние безопасные профили для проверки сохранения настроек."""
        return {
            "gateway.env": {"WORKSHEET_MESSENGER_TOKEN": "fixture-oauth"},
            "worker.env": {
                "WORKSHEET_CODEX_API_KEY": "fixture-api-key",
                "WORKSHEET_CODEX_TRANSPORT_TOKEN": API_TOKEN,
                "WORKSHEET_CODEX_MODEL": "gpt-5.4",
                "WORKSHEET_CODEX_REASONING_EFFORT": "xhigh",
            },
            "worker-sandbox-admin.env": {
                "WORKSHEET_CODEX_TRANSPORT_TOKEN": NATIVE_TOKEN,
                "WORKSHEET_CODEX_MODEL": "gpt-6.2-sol",
                "WORKSHEET_CODEX_REASONING_EFFORT": "high",
            },
        }

    def plan(self, entries, resolved, *, existing=None, previous=None, **fields):
        """Собрать чистый план без чтения файлов и настоящих учётных данных."""
        return provision.build_plan(
            self.config(entries, **fields), resolved,
            self.existing() if existing is None else existing,
            messenger_token="fixture-oauth", binary="/fixed/codex",
            native_profile=("gpt-native-default", "medium"),
            previous_registry=previous,
            bot_token="fixture-bot-key" if fields.get("bot") else None,
        )

    def test_fresh_and_updated_gateways_share_skills_root_without_worker_access(self):
        """Новая установка и обновление используют один корень только в gateway env."""
        entries = {"first": {"mode": "api", "invite": "a"},
                   "second": {"mode": "codex", "invite": "b"}}
        fresh = {"worker.env": {"WORKSHEET_CODEX_API_KEY": "fixture-api-key"}}
        existing = self.existing()
        for name in ("worker.env", "worker-sandbox-admin.env"):
            existing[name]["WORKSHEET_SKILLS_ROOT"] = "/incorrect-worker-root"
        for name, chat in (("first", CHAT_A), ("second", CHAT_B)):
            existing[f"gateway-{name}.env"] = {
                "WORKSHEET_MESSENGER_CHAT_ID": chat,
                "WORKSHEET_SKILLS_ROOT": "/incorrect-gateway-root",
            }
        for profiles in (fresh, existing):
            plan = self.plan(entries, {"first": CHAT_A, "second": CHAT_B}, existing=profiles)
            for name in ("first", "second"):
                self.assertEqual(plan["envs"][f"gateway-{name}.env"]["WORKSHEET_SKILLS_ROOT"],
                                 instance_config.SKILLS_ROOT)
            for name, values in plan["envs"].items():
                if name.startswith("worker"):
                    self.assertNotIn("WORKSHEET_SKILLS_ROOT", values)

    def test_both_installers_create_private_storage_and_refuse_symlinks(self):
        """Оба настоящих блока установки закрывают каталог и не обходят ссылки."""
        deployment = Path(__file__).resolve().parents[1] / "deployment"
        setup_end = '  "${skills_root}"\n'
        runner = (
            'set -eu\nskills_root=$1\n'
            'install() {\n'
            '  [ "$*" = "-d -m 0700 -o worksheet-gateway -g worksheet-gateway $skills_root" ] || exit 91\n'
            '  command install -d -m 0700 "$skills_root"\n'
            '}\n'
        )
        for name in ("install.sh", "install_admin_helper.sh"):
            source = (deployment / name).read_text()
            self.assertIn(f"skills_root={instance_config.SKILLS_ROOT}\n", source)
            start = source.index('if [ -L "${skills_root}" ]; then\n')
            end = source.index(setup_end, start) + len(setup_end)
            setup = runner + source[start:end]
            with self.subTest(installer=name), tempfile.TemporaryDirectory() as directory:
                base = Path(directory)
                root = base / "skills"
                result = subprocess.run(["sh", "-c", setup, name, str(root)],
                                        env={"PATH": os.defpath}, capture_output=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(root.stat().st_mode & 0o777, 0o700)
                root.rmdir()
                for existing in (True, False):
                    target = base / ("actual" if existing else "missing")
                    if existing:
                        target.mkdir(mode=0o755)
                        target.chmod(0o755)
                    root.symlink_to(target, target_is_directory=True)
                    result = subprocess.run(["sh", "-c", setup, name, str(root)],
                                            env={"PATH": os.defpath}, capture_output=True, timeout=30)
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertTrue(root.is_symlink())
                    if existing:
                        self.assertEqual(target.stat().st_mode & 0o777, 0o755)
                    else:
                        self.assertFalse(target.exists())
                    root.unlink()

    def test_single_codex_needs_no_api_key_or_second_chat(self):
        """Один main/codex получает только native worker и собственный gateway."""
        plan = self.plan({"main": {"mode": "codex", "invite": "one"}}, {"main": CHAT_A}, existing={})
        self.assertEqual(set(plan["envs"]), {"worker-sandbox-admin.env", "gateway-main.env"})
        gateway = plan["envs"]["gateway-main.env"]
        self.assertEqual(gateway["WORKSHEET_INSTANCE_NAME"], "main")
        self.assertEqual(gateway["WORKSHEET_INSTANCE_MODE"], "codex")
        self.assertIn(":8445/", gateway["WORKSHEET_CODEX_WORKER_URL"])
        self.assertNotIn("WORKSHEET_TASK_WORKER_URL", gateway)
        self.assertNotIn("WORKSHEET_CODEX_API_KEY", plan["envs"]["worker-sandbox-admin.env"])
        self.assertEqual(set(plan["units"]), {"worksheet-gateway-main.service"})
        self.assertIn("StateDirectory=messenger-worksheets-gateway-main", plan["units"]["worksheet-gateway-main.service"])

    def test_single_api_has_api_text_and_native_task_routes(self):
        """Имя не задаёт режим: единственный research/api выбирает два маршрута."""
        plan = self.plan({"research": {"mode": "api", "invite": "one"}}, {"research": CHAT_A})
        gateway = plan["envs"]["gateway-research.env"]
        self.assertIn(":8443/", gateway["WORKSHEET_CODEX_WORKER_URL"])
        self.assertIn(":8445/", gateway["WORKSHEET_TASK_WORKER_URL"])
        self.assertEqual(gateway["WORKSHEET_CODEX_TRANSPORT_TOKEN"], API_TOKEN)
        self.assertEqual(gateway["WORKSHEET_TASK_WORKER_TRANSPORT_TOKEN"], NATIVE_TOKEN)
        self.assertEqual(plan["envs"]["worker.env"]["WORKSHEET_CODEX_PROVIDER"], "responses_direct")

    def test_two_modes_and_two_equal_modes_are_independent(self):
        """Два экземпляра получают разные чаты при любом сочетании явных режимов."""
        for first, second in (("api", "codex"), ("api", "api"), ("codex", "codex")):
            with self.subTest(first=first, second=second):
                plan = self.plan({
                    "alpha": {"mode": first, "invite": "first"},
                    "beta": {"mode": second, "invite": "second"},
                }, {"alpha": CHAT_A, "beta": CHAT_B})
                self.assertEqual(plan["envs"]["gateway-alpha.env"]["WORKSHEET_MESSENGER_CHAT_ID"], CHAT_A)
                self.assertEqual(plan["envs"]["gateway-beta.env"]["WORKSHEET_MESSENGER_CHAT_ID"], CHAT_B)
                self.assertEqual(len(plan["units"]), 2)

    def test_more_than_sixteen_instances_get_independent_deployment_files(self):
        """Подготовить 17 и 64 экземпляра обоих режимов без создания служб.

        Проверяет полный план установки: каждому чату соответствуют
        отдельные unit и env, а все экземпляры входят в итоговый реестр.
        Сеть и файловая система рабочего сервера не используются.
        """
        for count in (17, 64):
            with self.subTest(count=count):
                entries = {
                    f"instance-{index}": {
                        "mode": "api" if index % 2 else "codex", "invite": "fixture",
                    }
                    for index in range(count)
                }
                resolved = {
                    name: f"0/0/11111111-1111-4111-8111-{index:012x}"
                    for index, name in enumerate(entries)
                }
                plan = self.plan(entries, resolved)
                self.assertEqual(len(plan["units"]), count)
                self.assertEqual(len(plan["registry"]["instances"]), count)
                for name, fields in entries.items():
                    gateway = plan["envs"][f"gateway-{name}.env"]
                    self.assertEqual(gateway["WORKSHEET_MESSENGER_CHAT_ID"], resolved[name])
                    self.assertEqual(gateway["WORKSHEET_INSTANCE_MODE"], fields["mode"])
                    self.assertIn(f"worksheet-gateway-{name}.service", plan["units"])

    def test_existing_models_efforts_and_transport_tokens_are_preserved(self):
        """Повторная установка не возвращает модели к старым defaults и не ротирует ключи."""
        existing = self.existing()
        saved = json.loads(json.dumps(existing))
        plan = self.plan({"a": {"mode": "api", "invite": "a"}}, {"a": CHAT_A}, existing=existing)
        api, native = plan["envs"]["worker.env"], plan["envs"]["worker-sandbox-admin.env"]
        self.assertEqual((api["WORKSHEET_CODEX_MODEL"], api["WORKSHEET_CODEX_REASONING_EFFORT"]), ("gpt-5.4", "xhigh"))
        self.assertEqual((native["WORKSHEET_CODEX_MODEL"], native["WORKSHEET_CODEX_REASONING_EFFORT"]), ("gpt-6.2-sol", "high"))
        self.assertEqual(api["WORKSHEET_CODEX_TRANSPORT_TOKEN"], API_TOKEN)
        self.assertEqual(native["WORKSHEET_CODEX_TRANSPORT_TOKEN"], NATIVE_TOKEN)
        self.assertEqual(existing, saved)

    def test_missing_model_fields_get_defaults_only(self):
        """Отсутствующие настройки заполняются, а уже заданные остаются прежними."""
        existing = self.existing()
        existing["worker.env"].pop("WORKSHEET_CODEX_MODEL")
        existing["worker-sandbox-admin.env"].pop("WORKSHEET_CODEX_REASONING_EFFORT")
        plan = self.plan({"a": {"mode": "api", "invite": "a"}}, {"a": CHAT_A}, existing=existing)
        self.assertEqual(plan["envs"]["worker.env"]["WORKSHEET_CODEX_MODEL"], "gpt-5.3-codex")
        self.assertEqual(plan["envs"]["worker.env"]["WORKSHEET_CODEX_REASONING_EFFORT"], "xhigh")
        self.assertEqual(plan["envs"]["worker-sandbox-admin.env"]["WORKSHEET_CODEX_MODEL"], "gpt-6.2-sol")
        self.assertEqual(plan["envs"]["worker-sandbox-admin.env"]["WORKSHEET_CODEX_REASONING_EFFORT"], "medium")

    def test_legacy_production_names_and_state_paths_stay_exact(self):
        """Старая пара сохраняет api/sandbox-admin и резервный local-user профиль."""
        existing = self.existing()
        existing["worker-local-user.env"] = {
            "WORKSHEET_CODEX_TRANSPORT_TOKEN": LOCAL_TOKEN,
            "WORKSHEET_CODEX_MODEL": "gpt-6-luna",
            "WORKSHEET_CODEX_REASONING_EFFORT": "low",
        }
        plan = self.plan({"api": {"invite": "first"}, "local_user": {"invite": "second"}},
                         {"api": CHAT_A, "sandbox-admin": CHAT_B}, existing=existing)
        self.assertEqual([row["name"] for row in plan["registry"]["instances"]], ["api", "sandbox-admin"])
        self.assertIn("worker-local-user.env", plan["envs"])
        self.assertEqual(plan["envs"]["worker-local-user.env"]["WORKSHEET_CODEX_TRANSPORT_TOKEN"], LOCAL_TOKEN)
        self.assertEqual(plan["envs"]["worker-local-user.env"]["WORKSHEET_CODEX_MODEL"], "gpt-6-luna")
        self.assertEqual(plan["envs"]["gateway-local-user.env"]["WORKSHEET_MESSENGER_CHAT_ID"], CHAT_B)
        for name in ("api", "sandbox-admin"):
            unit = plan["units"][f"worksheet-gateway-{name}.service"]
            self.assertIn(f"StateDirectory=messenger-worksheets-gateway-{name}\n", unit)
            self.assertIn(f"EnvironmentFile=/etc/messenger-worksheets/gateway-{name}.env\n", unit)

    def test_api_key_is_required_only_for_api_mode(self):
        """Пустой bootstrap API key не мешает одному Codex, но запрещает API-маршрут."""
        existing = self.existing()
        existing["worker.env"]["WORKSHEET_CODEX_API_KEY"] = ""
        self.plan({"main": {"mode": "codex", "invite": "one"}}, {"main": CHAT_A}, existing=existing)
        with self.assertRaisesRegex(ValueError, "requires a configured"):
            self.plan({"main": {"mode": "api", "invite": "one"}}, {"main": CHAT_A}, existing=existing)

    def test_token_collision_does_not_trigger_silent_rotation(self):
        """Коллизия существующих worker tokens отклоняется вместо скрытой смены секрета."""
        existing = self.existing()
        existing["worker-sandbox-admin.env"]["WORKSHEET_CODEX_TRANSPORT_TOKEN"] = API_TOKEN
        with patch.object(provision.secrets, "token_hex") as new_token, self.assertRaisesRegex(ValueError, "distinct"):
            self.plan({"main": {"mode": "api", "invite": "one"}}, {"main": CHAT_A}, existing=existing)
        new_token.assert_not_called()

    def test_rebind_and_duplicate_chat_are_rejected(self):
        """Тот же ID не получает чужую историю, два gateway не получают один чат."""
        existing = self.existing()
        existing["gateway-main.env"] = {"WORKSHEET_MESSENGER_CHAT_ID": CHAT_A}
        with self.assertRaisesRegex(ValueError, "another chat"):
            self.plan({"main": {"mode": "codex", "invite": "one"}}, {"main": CHAT_B}, existing=existing)
        with self.assertRaises(ValueError):
            self.plan({"a": {"mode": "codex", "invite": "one"}, "b": {"mode": "api", "invite": "two"}},
                      {"a": CHAT_A, "b": CHAT_A})

    def test_mode_switch_keeps_state_and_previous_names_become_retired(self):
        """Изменение режима сохраняет ID; удалённые экземпляры только помечаются retired."""
        previous = {"version": 1, "instances": [
            {"name": "main", "mode": "api", "chat_id": CHAT_A},
            {"name": "other", "mode": "codex", "chat_id": CHAT_B}], "retired": []}
        plan = self.plan({"main": {"mode": "codex", "invite": "one"}}, {"main": CHAT_A}, previous=previous)
        self.assertEqual(plan["registry"]["retired"], ["other"])
        self.assertIn("StateDirectory=messenger-worksheets-gateway-main", plan["units"]["worksheet-gateway-main.service"])
        self.assertNotIn("gateway-other.env", plan["envs"])

    def test_bot_requires_compatible_fixed_layout(self):
        """Экспериментальный бот использует только службы, которые умеют переключать его команды."""
        bot = {"expected_name": "Test Bot", "token_file": "/private/test-token", "base_url": ""}
        plan = self.plan({"api": {"mode": "api", "invite": "one"}, "sandbox-admin": {"mode": "codex", "invite": "two"}},
                         {"api": CHAT_A, "sandbox-admin": CHAT_B}, bot=bot)
        self.assertEqual(plan["envs"]["gateway-bot.env"]["WORKSHEET_BOT_API_CHAT_ID"], CHAT_A)
        self.assertEqual(plan["envs"]["gateway-bot.env"]["WORKSHEET_BOT_SANDBOX_CHAT_ID"], CHAT_B)
        with self.assertRaisesRegex(ValueError, "one api and one codex"):
            self.plan({"main": {"mode": "codex", "invite": "one"}}, {"main": CHAT_A}, bot=bot)
        for entries, resolved in (
            ({"text": {"mode": "api", "invite": "one"}, "tools": {"mode": "codex", "invite": "two"}},
             {"text": CHAT_A, "tools": CHAT_B}),
            ({"api": {"mode": "codex", "invite": "one"}, "sandbox-admin": {"mode": "api", "invite": "two"}},
             {"api": CHAT_A, "sandbox-admin": CHAT_B}),
        ):
            with self.subTest(entries=entries), self.assertRaisesRegex(ValueError, "compatible api/sandbox-admin"):
                self.plan(entries, resolved, bot=bot)

    def test_bot_custom_names_fail_before_any_writes_or_token_reads(self):
        """Несовместимый bot layout отклоняется до OAuth, сети и публикации любого файла."""
        config = self.config({"text": {"mode": "api", "invite": "one"},
                              "tools": {"mode": "codex", "invite": "two"}},
                             bot={"expected_name": "Test Bot", "token_file": "/private/test-token"})
        with patch.object(provision, "read_registry") as read_registry, \
                patch.object(provision, "read_token_file") as read_token, \
                patch("messenger_user_client.MessengerUserClient") as client, \
                patch.object(provision, "write_env") as env, \
                patch.object(provision, "write_unit") as unit, \
                patch.object(provision, "write_registry") as registry:
            with self.assertRaisesRegex(ValueError, "compatible api/sandbox-admin"):
                provision.provision(config)
        for untouched in (read_registry, read_token, client, env, unit, registry):
            untouched.assert_not_called()

    def run_provision(self, config, existing, *, results=None, previous=None):
        """Выполнить orchestration с заменами всей сети, root-файлов и записей.

        Возвращает план и порядок публикаций. Никакой файл /etc или secret
        конфигурации не читается; чужое состояние не изменяется.
        """
        writes = []
        messenger = Mock()
        messenger.resolve_invite.side_effect = results or [
            {"found": True, "chat": {"chat_id": CHAT_A}},
        ]
        with patch.object(provision, "read_optional_env", side_effect=lambda path: existing.get(path.name, {})), \
                patch.object(provision, "read_registry", return_value=previous), \
                patch.object(provision, "local_user_profile", return_value=("gpt-default", "medium")) as profile, \
                patch.object(provision, "native_codex", return_value="/fixed/codex"), \
                patch("messenger_user_client.MessengerUserClient", return_value=messenger), \
                patch.object(provision, "write_env", side_effect=lambda path, value: writes.append(("env", path, value))), \
                patch.object(provision, "write_unit", side_effect=lambda path, value: writes.append(("unit", path, value))), \
                patch.object(provision, "write_registry", side_effect=lambda path, value: writes.append(("registry", path, value))), \
                redirect_stdout(StringIO()):
            plan = provision.provision(config)
        return plan, writes, messenger, profile

    def test_provision_publishes_registry_last_and_preserves_native_profile(self):
        """Успешная установка проверяет личность и публикует registry после env и unit."""
        config = self.config({"main": {"mode": "codex", "invite": "exact-invite"}})
        plan, writes, messenger, profile = self.run_provision(config, self.existing())
        self.assertEqual(writes[-1][0], "registry")
        self.assertEqual({kind for kind, _, _ in writes[:-1]}, {"env", "unit"})
        messenger.identity.assert_called_once_with()
        messenger.resolve_invite.assert_called_once_with("exact-invite")
        profile.assert_not_called()
        self.assertEqual(plan["envs"]["worker-sandbox-admin.env"]["WORKSHEET_CODEX_MODEL"], "gpt-6.2-sol")

    def test_validation_failure_does_not_write_any_part_of_plan(self):
        """Повторный чат после resolve и отсутствие API key не оставляют частично обновлённый deployment."""
        cases = [
            (self.config({"first": {"mode": "api", "invite": "a"}, "second": {"mode": "codex", "invite": "b"}}),
             self.existing(), [{"found": True, "chat": {"id": CHAT_A}}] * 2),
            (self.config({"main": {"mode": "api", "invite": "a"}}),
             {"gateway.env": {"WORKSHEET_MESSENGER_TOKEN": "fixture-oauth"}},
             [{"found": True, "chat": {"id": CHAT_A}}]),
        ]
        for config, existing, results in cases:
            with self.subTest(instances=list(config["instances"])):
                messenger = Mock()
                messenger.resolve_invite.side_effect = results
                with patch.object(provision, "read_optional_env", side_effect=lambda path: existing.get(path.name, {})), \
                        patch.object(provision, "read_registry", return_value=None), \
                        patch.object(provision, "local_user_profile", return_value=("gpt-default", "medium")), \
                        patch.object(provision, "native_codex", return_value="/fixed/codex"), \
                        patch("messenger_user_client.MessengerUserClient", return_value=messenger), \
                        patch.object(provision, "write_env") as env, \
                        patch.object(provision, "write_unit") as unit, \
                        patch.object(provision, "write_registry") as registry:
                    with self.assertRaises(ValueError):
                        provision.provision(config)
                env.assert_not_called()
                unit.assert_not_called()
                registry.assert_not_called()

    def test_registry_size_failure_prevents_all_deployment_writes(self):
        """Отклонить слишком большой реестр до изменения env, unit и прежнего JSON."""
        config = self.config({"main": {"mode": "codex", "invite": "fixture"}})
        existing = self.existing()
        messenger = Mock()
        messenger.resolve_invite.return_value = {"found": True, "chat": {"chat_id": CHAT_A}}
        with patch.object(instance_config, "MAX_REGISTRY_BYTES", 1), \
                patch.object(provision, "read_optional_env", side_effect=lambda path: existing.get(path.name, {})), \
                patch.object(provision, "read_registry", return_value=None), \
                patch.object(provision, "native_codex", return_value="/fixed/codex"), \
                patch("messenger_user_client.MessengerUserClient", return_value=messenger), \
                patch.object(provision, "write_env") as env, \
                patch.object(provision, "write_unit") as unit, \
                patch.object(provision, "write_registry") as registry:
            with self.assertRaisesRegex(ValueError, "exceeds size limit"):
                provision.provision(config)
        env.assert_not_called()
        unit.assert_not_called()
        registry.assert_not_called()

    def test_first_migration_tracks_old_pollers_as_retired(self):
        """Без старого registry прежние fixed gateway всё равно учитываются при переименовании."""
        existing = self.existing()
        existing["gateway-api.env"] = {"WORKSHEET_MESSENGER_CHAT_ID": CHAT_A}
        existing["gateway-sandbox-admin.env"] = {"WORKSHEET_MESSENGER_CHAT_ID": CHAT_B,
                                                   "WORKSHEET_CODEX_TRANSPORT_TOKEN": NATIVE_TOKEN}
        plan, _, _, _ = self.run_provision(self.config({"main": {"mode": "codex", "invite": "a"}}), existing)
        self.assertEqual(plan["registry"]["retired"], ["api", "sandbox-admin"])

    def test_atomic_writers_do_not_follow_parent_symlink(self):
        """Запись unit и registry не уходит через симлинк родительского каталога."""
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            (base / "real").mkdir()
            (base / "link").symlink_to(base / "real", target_is_directory=True)
            with self.assertRaises(ValueError):
                provision.write_unit(base / "link/service.service", "[Unit]\n")
            self.assertFalse((base / "real/service.service").exists())
            with self.assertRaises(ValueError):
                provision.write_env(base / "env", {"TOKEN": "fixture\ninjected"})
            self.assertFalse((base / "env").exists())

    def test_profile_reader_refuses_symlink_and_identity_failure_prevents_writes(self):
        """Профили не читаются через ссылки, отказ identity не публикует конфигурацию."""
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            target = base / "actual.env"
            target.write_text("WORKSHEET_MESSENGER_TOKEN=fixture-only\n")
            (base / "link.env").symlink_to(target)
            with self.assertRaises(OSError):
                provision.read_optional_env(base / "link.env")
        existing = self.existing()
        messenger = Mock()
        messenger.identity.side_effect = ValueError("fixture identity mismatch")
        with patch.object(provision, "read_optional_env", side_effect=lambda path: existing.get(path.name, {})), \
                patch.object(provision, "read_registry", return_value=None), \
                patch.object(provision, "native_codex", return_value="/fixed/codex"), \
                patch("messenger_user_client.MessengerUserClient", return_value=messenger), \
                patch.object(provision, "write_env") as env, \
                patch.object(provision, "write_unit") as unit, \
                patch.object(provision, "write_registry") as registry:
            with self.assertRaisesRegex(ValueError, "identity mismatch"):
                provision.provision(self.config({"main": {"mode": "codex", "invite": "a"}}))
        messenger.resolve_invite.assert_not_called()
        env.assert_not_called()
        unit.assert_not_called()
        registry.assert_not_called()

    def test_atomic_writes_have_expected_modes_and_no_temporary_leftovers(self):
        """Готовый env приватен, unit читаем, собственные временные копии удаляются."""
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            with patch.object(provision.os, "fchown"):
                provision.write_env(base / "profile.env", {"TOKEN": "fixture-only"})
                provision.write_unit(base / "gateway.service", "[Unit]\nDescription=Test\n")
            self.assertEqual((base / "profile.env").stat().st_mode & 0o777, 0o600)
            self.assertEqual((base / "gateway.service").stat().st_mode & 0o777, 0o644)
            self.assertEqual({path.name for path in base.iterdir()}, {"profile.env", "gateway.service"})


if __name__ == "__main__":
    unittest.main()
