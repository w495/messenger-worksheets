"""Проверить независимость имени, режима и чата без сети или системных прав."""

from __future__ import annotations

import copy
from dataclasses import FrozenInstanceError
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from messenger_worksheets import instance_config

from messenger_worksheets.instance_config import (
    API_WORKER, CODEX_WORKER, SKILLS_ROOT, InstanceSpec, build_registry, parse_instances,
    render_gateway_unit, serialize_registry, validate_registry, workers_for_registry,
)


CHAT_A = "0/0/11111111-1111-4111-8111-111111111111"
CHAT_B = "0/0/22222222-2222-4222-8222-222222222222"
CHAT_C = "0/0/33333333-3333-4333-8333-333333333333"
INVITE = "https://messenger.360.yandex.ru/#/join/EXAMPLE"


class InstanceConfigTest(unittest.TestCase):
    def config(self, entries):
        """Добавить общие поля, не относящиеся к pure-модели экземпляров."""
        return {"expected_email": "user@example.test", "instances": entries}

    def registry(self, rows, retired=None):
        """Создать минимальный JSON-подобный реестр для проверки границ."""
        return {"version": 1, "instances": rows, "retired": retired or []}

    def test_single_codex_and_api_do_not_require_second_instance(self):
        """Один произвольно названный экземпляр достаточен для любого режима."""
        for mode, workers in (("codex", (CODEX_WORKER,)), ("api", (API_WORKER, CODEX_WORKER))):
            with self.subTest(mode=mode):
                source = self.config({"main": {"mode": mode, "invite": INVITE}})
                original = copy.deepcopy(source)
                specs = parse_instances(source)
                self.assertEqual(specs, (InstanceSpec("main", mode, INVITE),))
                result = build_registry(specs, {"main": CHAT_A})
                self.assertEqual(workers_for_registry(result), workers)
                self.assertEqual(source, original)
                self.assertNotIn("invite", result["instances"][0])

    def test_instance_name_and_mode_are_independent(self):
        """Имя api может использовать Codex, а произвольное имя — режим API."""
        specs = parse_instances(self.config({
            "api": {"mode": "codex", "invite": INVITE},
            "classroom": {"mode": "api", "invite": INVITE},
        }))
        result = build_registry(specs, {"api": CHAT_A, "classroom": CHAT_B})
        self.assertEqual([row["mode"] for row in result["instances"]], ["codex", "api"])
        self.assertEqual(specs[0].state_name, "messenger-worksheets-gateway-api")
        self.assertNotIn(API_WORKER, render_gateway_unit(specs[0]))
        self.assertIn(API_WORKER, render_gateway_unit(specs[1]))

    def test_two_instances_of_same_mode_have_separate_paths(self):
        """Два экземпляра одинакового режима не делят gateway-конфигурацию и историю."""
        for mode in ("api", "codex"):
            with self.subTest(mode=mode):
                specs = parse_instances(self.config({
                    "first": {"mode": mode, "invite": INVITE},
                    "second": {"mode": mode, "invite": INVITE},
                }))
                build_registry(specs, {"first": CHAT_A, "second": CHAT_B})
                self.assertNotEqual(specs[0].unit_name, specs[1].unit_name)
                self.assertNotEqual(specs[0].env_name, specs[1].env_name)
                self.assertNotEqual(specs[0].state_name, specs[1].state_name)

    def test_legacy_pair_preserves_production_unit_and_state_names(self):
        """Прежние api/local_user переходят на явные режимы без переноса SQLite."""
        specs = parse_instances(self.config({"api": {"invite": INVITE}, "local_user": {"invite": INVITE}}))
        self.assertEqual([(spec.name, spec.mode) for spec in specs], [("api", "api"), ("sandbox-admin", "codex")])
        expected = (
            ("worksheet-gateway-api.service", "gateway-api.env", "messenger-worksheets-gateway-api"),
            ("worksheet-gateway-sandbox-admin.service", "gateway-sandbox-admin.env", "messenger-worksheets-gateway-sandbox-admin"),
        )
        for spec, names in zip(specs, expected, strict=True):
            self.assertEqual((spec.unit_name, spec.env_name, spec.state_name), names)
            unit = render_gateway_unit(spec)
            self.assertIn("EnvironmentFile=/etc/messenger-worksheets/" + spec.env_name, unit)
            self.assertIn("StateDirectory=" + spec.state_name, unit)
            self.assertIn("Environment=HOME=/var/lib/" + spec.state_name, unit)
        self.assertIn("Conflicts=worksheet-gateway-local-user.service", render_gateway_unit(specs[1]))

    def test_individual_legacy_entries_are_supported(self):
        """Совместимый формат не сохраняет требования обязательной пары чатов."""
        for name, normalized, mode in (("api", "api", "api"), ("local_user", "sandbox-admin", "codex")):
            with self.subTest(name=name):
                self.assertEqual(parse_instances(self.config({name: {"invite": INVITE}})), (InstanceSpec(normalized, mode, INVITE),))

    def test_mode_is_required_except_for_legacy_entries(self):
        """Не угадывать режим нового экземпляра и не принимать неизвестные поля."""
        invalid = (
            {"main": {"invite": INVITE}},
            {"main": {"mode": "other", "invite": INVITE}},
            {"main": {"mode": [], "invite": INVITE}},
            {"main": {"mode": None, "invite": INVITE}},
            {"main": {"mode": "api", "invite": INVITE, "command": "bad"}},
            {"main": {"mode": "api"}},
            {"main": INVITE},
        )
        for entries in invalid:
            with self.subTest(entries=entries), self.assertRaises(ValueError):
                parse_instances(self.config(entries))

    def test_dangerous_reserved_and_noncanonical_names_are_rejected(self):
        """Имена не должны стать путём, shell-кодом или systemd-спецификатором."""
        for name in ("", "../main", "api.service", "a/b", "a%u", "a\nExecStart=x", "a b", "a;id", "Main", "1main", "local_user", "bot", "local-user", "a" * 33, 1):
            with self.subTest(name=name), self.assertRaises(ValueError):
                InstanceSpec(name, "codex", INVITE)
        self.assertEqual(InstanceSpec("a" * 32, "codex", INVITE).name, "a" * 32)

    def test_invites_are_opaque_bounded_and_never_rendered_into_unit(self):
        """Не выполнять приглашение и не включать его в генерируемый unit."""
        for invite in ("", " \t ", "x\rvalue", "x\nvalue", "a" * 4097, None):
            with self.subTest(invite=invite), self.assertRaises(ValueError):
                InstanceSpec("main", "codex", invite)
        invite = " https://example.test/opaque?value=$(do-not-run) "
        spec = InstanceSpec("main", "codex", invite)
        self.assertEqual(spec.invite, invite)
        self.assertNotIn(invite, render_gateway_unit(spec))
        with self.assertRaises(FrozenInstanceError):
            spec.mode = "api"

    def test_empty_invalid_instances_and_normalization_collision(self):
        """Отклонять пустую конфигурацию, неверный тип и совпадение нормализованных имён."""
        for entries in ({}, [], None, False, "main"):
            with self.subTest(entries_type=type(entries)), self.assertRaises(ValueError):
                parse_instances(self.config(entries))
        with self.assertRaises(ValueError):
            parse_instances(self.config({"local_user": {"invite": INVITE}, "sandbox-admin": {"mode": "codex", "invite": INVITE}}))

    def test_instance_count_has_no_fixed_upper_bound(self):
        """Принимать больше 16 экземпляров на всех этапах проверки схемы.

        Наборы из 17, 64 и 1024 записей проходят разбор конфигурации,
        построение и проверку реестра без сети и создания служб. Для
        каждого экземпляра задан отдельный канонический chat ID.
        """
        for count in (17, 64, 1024):
            with self.subTest(count=count):
                entries = {
                    f"instance-{index}": {"mode": "codex", "invite": INVITE}
                    for index in range(count)
                }
                specs = parse_instances(self.config(entries))
                resolved = {
                    spec.name: f"0/0/11111111-1111-4111-8111-{index:012x}"
                    for index, spec in enumerate(specs)
                }
                for sequence in (specs, list(specs)):
                    result = build_registry(sequence, resolved)
                    self.assertEqual(len(result["instances"]), count)
                    self.assertEqual(validate_registry(result), result)
                self.assertEqual(len(specs), count)

    def test_empty_or_invalid_registry_and_specs_are_rejected(self):
        """Не разрешать ноль экземпляров или неверные типы после снятия верхнего предела."""
        for entries in ([], {}, (), None, False, "main"):
            with self.subTest(registry_type=type(entries)), self.assertRaises(ValueError):
                validate_registry(self.registry(entries))
        for specs in ((), [], {}, None, False, "main", [object()]):
            with self.subTest(specs_type=type(specs)), self.assertRaises(ValueError):
                build_registry(specs, {})

    def test_serialized_registry_obeys_exact_reader_size_limit(self):
        """Разрешать точную границу UTF-8 JSON и отклонять превышение до записи.

        Лимит размера подменён длиной небольшой синтетической записи:
        тест не создаёт большой файл и не ограничивает число экземпляров.
        """
        value = self.registry([{"name": "main", "mode": "codex", "chat_id": CHAT_A}])
        text = serialize_registry(value)
        self.assertEqual(json.loads(text), value)
        self.assertTrue(text.endswith("\n"))
        with patch.object(instance_config, "MAX_REGISTRY_BYTES", len(text.encode("utf-8"))):
            self.assertEqual(serialize_registry(value), text)
        with patch.object(instance_config, "MAX_REGISTRY_BYTES", len(text.encode("utf-8")) - 1):
            with self.assertRaisesRegex(ValueError, "exceeds size limit"):
                serialize_registry(value)

    def test_resolved_chats_must_be_complete_unique_and_canonical(self):
        """Не запустить двух читателей одного чата и не потерять часть resolve-результатов."""
        specs = (InstanceSpec("first", "api", INVITE), InstanceSpec("second", "codex", INVITE))
        invalid = (
            {"first": CHAT_A},
            {"first": CHAT_A, "second": CHAT_B, "extra": CHAT_C},
            {"first": CHAT_A, "second": CHAT_A},
            {"first": CHAT_A, "second": "0/0/ABCDEFAB-1234-4123-8123-123456789012"},
            {"first": CHAT_A, "second": CHAT_B + "/123"},
            {"first": CHAT_A, "second": "0/0/22222222222242228222222222222222"},
        )
        for resolved in invalid:
            with self.subTest(resolved=resolved), self.assertRaises(ValueError):
                build_registry(specs, resolved)

    def test_registry_rejects_unknown_fields_modes_and_invalid_retired_names(self):
        """Реестр не разрешает произвольные unit-пути и повтор активных либо удалённых имён."""
        row = {"name": "main", "mode": "codex", "chat_id": CHAT_A}
        invalid = (
            {"version": True, "instances": [row], "retired": []},
            {"version": 2, "instances": [row], "retired": []},
            {"version": 1, "instances": [row]},
            {**self.registry([row]), "path": "/bad"},
            self.registry([{**row, "unit": "bad.service"}]),
            self.registry([{**row, "mode": "other"}]),
            self.registry([row, row]),
            self.registry([row], ["main"]),
            self.registry([row], ["retired", "retired"]),
            self.registry([row], ["../bad"]),
            self.registry([row], ["bot"]),
        )
        for registry in invalid:
            with self.subTest(registry=registry), self.assertRaises(ValueError):
                validate_registry(registry)

    def test_retirement_keeps_old_names_and_allows_reintroduction(self):
        """Удалённые экземпляры остаются в retired, возвращённые из него исключаются."""
        previous = self.registry([
            {"name": "old", "mode": "api", "chat_id": CHAT_A},
            {"name": "kept", "mode": "codex", "chat_id": CHAT_B},
        ], ["restored", "retired"])
        untouched = copy.deepcopy(previous)
        specs = (InstanceSpec("kept", "api", INVITE), InstanceSpec("restored", "codex", INVITE))
        result = build_registry(specs, {"kept": CHAT_B, "restored": CHAT_C}, previous)
        self.assertEqual(result["retired"], ["old", "retired"])
        self.assertEqual(previous, untouched)
        result["instances"][0]["mode"] = "codex"
        self.assertEqual(previous, untouched)

    def test_registry_validation_returns_independent_copy(self):
        """Вызывающий код не должен менять исходный реестр через возвращённый объект."""
        source = self.registry([{"name": "main", "mode": "api", "chat_id": CHAT_A}], ["old"])
        result = validate_registry(source)
        result["instances"][0]["name"] = "changed"
        result["retired"].append("another")
        self.assertEqual(source["instances"][0]["name"], "main")
        self.assertEqual(source["retired"], ["old"])

    def test_generated_units_preserve_gateway_security_controls(self):
        """Каждый режим сохраняет непривилегированного пользователя и прежнюю изоляцию."""
        for mode in ("api", "codex"):
            unit = render_gateway_unit(InstanceSpec("main", mode, INVITE))
            with self.subTest(mode=mode):
                for directive in (
                    "User=worksheet-gateway", "Group=worksheet-gateway", "UMask=0077",
                    "StateDirectoryMode=0700", "NoNewPrivileges=yes", "PrivateDevices=yes",
                    "PrivateTmp=yes", "ProtectControlGroups=yes", "ProtectHome=yes",
                    "ProtectKernelLogs=yes", "ProtectKernelModules=yes", "ProtectKernelTunables=yes",
                    "ProtectSystem=strict", "LockPersonality=yes", "RestrictRealtime=yes",
                    "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6", "SystemCallArchitectures=native",
                ):
                    self.assertIn(directive + "\n", unit)
                self.assertIn(CODEX_WORKER, unit)
                self.assertNotIn("Conflicts=", unit)

    def test_gateway_skill_storage_keeps_single_state_directory(self):
        """Общий реестр доступен gateway для записи без второго STATE_DIRECTORY."""
        for mode in ("api", "codex"):
            spec = InstanceSpec("main", mode, INVITE)
            unit = render_gateway_unit(spec)
            with self.subTest(mode=mode):
                self.assertIn(f"ReadWritePaths={SKILLS_ROOT}\n", unit)
                self.assertEqual(
                    [line for line in unit.splitlines() if line.startswith("StateDirectory=")],
                    [f"StateDirectory={spec.state_name}"],
                )
        deployment = Path(__file__).resolve().parents[1] / "deployment"
        bootstrap = (deployment / "worksheet-gateway.service").read_text()
        self.assertIn("ProtectSystem=strict\n", bootstrap)
        self.assertIn(f"ReadWritePaths={SKILLS_ROOT}\n", bootstrap)
        self.assertEqual(
            [line for line in bootstrap.splitlines() if line.startswith("StateDirectory=")],
            ["StateDirectory=messenger-worksheets-gateway"],
        )
        for path in deployment.glob("worksheet-worker*.service"):
            with self.subTest(worker=path.name):
                self.assertNotIn(SKILLS_ROOT, path.read_text())


if __name__ == "__main__":
    unittest.main()
