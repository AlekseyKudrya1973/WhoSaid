# -*- coding: utf-8 -*-
"""Тесты «Настройки модели»: каталог, хранилище, ключи и OAuth-шаги."""
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import whosaid_models as models
import whosaid_oauth as oauth

import copy
from contextlib import contextmanager
from io import BytesIO

import whosaid_ai as ai
import whosaid_providers as providers


def _deny_read(path, replacement=None):
    read = Path.read_text

    def guarded(p, *args, **kwargs):
        if p == path:
            if replacement is not None:
                return replacement
            raise PermissionError("busy")
        return read(p, *args, **kwargs)

    return mock.patch.object(Path, "read_text", guarded)


@contextmanager
def _no_raw_error(case, error):
    try:
        yield
    except error as exc:
        case.fail(f"Unexpected {type(exc).__name__}: {exc}")


def _check_bad_endpoint(case, url):
    @contextmanager
    def step(name):
        with case.subTest(step=name), _no_raw_error(case, ValueError):
            yield

    s = case._store()
    with mock.patch.object(models.urllib.request, "urlopen",
                           side_effect=lambda *a, **k: BytesIO(
                               b'{"models":[{"name":"m"}]}')) as send:
        with step("add"), case.assertRaises(models.ModelError):
            s.add_custom_provider("relay", "Relay", url)
        with step("edit"), case.assertRaises(models.ModelError):
            s.update_provider("ollama", base_url=url)
        row = s._provider_ref("ollama")
        row.update(base_url=url, models=[])
        with step("discover"):
            case.assertEqual(s.effective_models("ollama"), [])
        with step("refresh"), case.assertRaises(models.ModelError):
            s.refresh_ollama()
        row["models"] = [{"id": "m"}]
        with step("resolve"), case.assertRaisesRegex(
                models.ModelError, "(?i)адрес"):
            s.resolve_runtime("ollama", "m")
        with step("diagnose"), mock.patch.object(
                ai, "OLLAMA_URL", url), case.assertRaises(ai.OllamaError):
            ai.list_models()
        send.assert_not_called()


class ModelStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="whosaid-models-test-")
        root = Path(self.temp.name)
        self.settings_path = root / "models.json"
        self.credentials_path = root / "credentials.json"
        self.legacy_key_path = root / "zai_key.txt"
        self.env = mock.patch.dict(os.environ, {
            "WHOSAID_MODEL_SETTINGS_FILE": str(self.settings_path),
            "WHOSAID_CREDENTIALS_FILE": str(self.credentials_path),
            "WHOSAID_ZAI_KEY_FILE": str(self.legacy_key_path),
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(self.temp.cleanup)

    def _store(self) -> models.ModelStore:
        return models.ModelStore(
            settings_path=self.settings_path,
            credentials_path=self.credentials_path)

    def test_catalog_contains_expected_providers(self) -> None:
        store = self._store()
        for provider_id in (
            "openai", "anthropic", "xai", "google",
            "deepseek", "openrouter", "zai", "mistral",
        ):
            self.assertIn(provider_id, store.catalog["providers"])
        for provider_id in ("anthropic", "xai", "openrouter"):
            entry = store.catalog_entry(provider_id)
            self.assertTrue(entry and entry.get("models"))

    def test_defaults_are_ollama_and_zai(self) -> None:
        store = self._store()
        self.assertEqual(store.provider_ids()[:2], ["ollama", "zai"])
        self.assertEqual(store.providers()[0]["protocol"], "ollama")
        self.assertTrue(self.settings_path.exists())
        self.assertTrue(self.credentials_path.exists())

    def test_legacy_zai_key_is_migrated(self) -> None:
        self.legacy_key_path.write_text("legacy-zai-key", encoding="utf-8")
        store = self._store()
        key, source = store.api_key("zai")
        self.assertEqual(key, "legacy-zai-key")
        self.assertEqual(source, "stored")
        saved = json.loads(self.credentials_path.read_text(encoding="utf-8"))
        self.assertEqual(
            saved["providers"]["zai"]["api_key"], "legacy-zai-key")

    def test_custom_provider_and_model(self) -> None:
        store = self._store()
        store.add_custom_provider(
            "local-test", "Local Test", "http://127.0.0.1:9999/v1",
            "openai-completions")
        store.add_model("local-test", {"id": "m1", "name": "M1"})
        models_list = store.effective_models("local-test")
        self.assertEqual(models_list[0]["id"], "m1")
        self.assertEqual(models_list[0]["api"], "openai-completions")
        store.set_api_key("local-test", "test-key")
        runtime = store.resolve_runtime("local-test", "m1")
        self.assertEqual(runtime["api_key"], "test-key")
        self.assertEqual(runtime["base_url"], "http://127.0.0.1:9999/v1")
        self.assertIn("local-test", store.available_provider_ids())

    def test_all_catalog_models_then_explicit_add(self) -> None:
        store = self._store()
        store.add_catalog_provider("openai")
        self.assertEqual(store.get_provider("openai")["models_mode"], "all")
        all_models = store.effective_models("openai")
        self.assertGreater(len(all_models), 1)
        store.add_model("openai", {"id": "my-model"})
        explicit = store.effective_models("openai")
        self.assertEqual([item["id"] for item in explicit], ["my-model"])
        self.assertEqual(store.get_provider("openai")["models_mode"], "list")
        store.reset_models_to_catalog("openai")
        self.assertEqual(
            len(store.effective_models("openai")), len(all_models))

    def test_add_model_keep_all_and_remove(self) -> None:
        store = self._store()
        store.add_catalog_provider("openai")
        count = len(store.effective_models("openai"))
        store.add_model("openai", {"id": "my-model"}, keep_all=True)
        self.assertEqual(len(store.effective_models("openai")), count + 1)
        store.remove_model("openai", "my-model")
        self.assertEqual(len(store.effective_models("openai")), count)

    def test_catalog_model_add_uses_catalog_details(self) -> None:
        store = self._store()
        store.add_catalog_provider("anthropic")
        canonical = store.effective_models("anthropic")[0]
        store.add_model("anthropic", {"id": canonical["id"]})
        added = store.effective_models("anthropic")[0]
        self.assertEqual(added["api"], canonical["api"])
        self.assertEqual(added["base_url"], canonical["base_url"])

    def test_api_key_env_fallback(self) -> None:
        store = self._store()
        store.add_catalog_provider("openai")
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "env-key"}):
            key, source = store.api_key("openai")
            self.assertEqual(key, "env-key")
            self.assertEqual(source, "OPENAI_API_KEY")
            self.assertIn("openai", store.available_provider_ids())

    def test_oauth_credential_resolution(self) -> None:
        store = self._store()
        store.add_catalog_provider("openrouter")
        model_id = store.effective_models("openrouter")[0]["id"]
        future = time.time() + 3600
        store.set_oauth("openrouter", {
            "type": "oauth", "access": "oauth-access",
            "refresh": "refresh", "expires": future,
        })
        store.set_api_key("openrouter", "api-key")
        runtime = store.resolve_runtime("openrouter", model_id)
        self.assertTrue(runtime["oauth"])
        self.assertEqual(runtime["api_key"], "oauth-access")

    def test_expired_oauth_is_refreshed(self) -> None:
        store = self._store()
        store.add_catalog_provider("openrouter")
        model_id = store.effective_models("openrouter")[0]["id"]
        store.set_oauth("openrouter", {
            "type": "oauth", "access": "old", "refresh": "r",
            "expires": time.time() - 10,
        })
        with mock.patch.object(
                models, "refresh_credential",
                return_value={
                    "type": "oauth", "access": "new", "refresh": "r2",
                    "expires": time.time() + 3600,
                }) as refresh:
            runtime = store.resolve_runtime("openrouter", model_id)
        refresh.assert_called_once()
        self.assertEqual(runtime["api_key"], "new")
        self.assertEqual(store.oauth_credential("openrouter")["access"], "new")

    def test_ollama_refresh_uses_store(self) -> None:
        store = self._store()
        with mock.patch.object(models, "_ollama_models",
                               return_value=["a:1", "b:2"]):
            names = store.refresh_ollama()
        self.assertEqual(names, ["a:1", "b:2"])
        self.assertEqual(
            [item["id"] for item in store.effective_models("ollama")],
            ["a:1", "b:2"])

    def _profile_key(self):
        os.environ["APPDATA"] = self.temp.name
        os.environ.pop("WHOSAID_ZAI_KEY_FILE", None)
        p = Path(self.temp.name) / "WhoSaid" / "zai_key.txt"
        p.parent.mkdir(exist_ok=True)
        p.write_text("old", encoding="utf-8")
        return p

    def test_diagnostic_no_io(self):
        import inspect

        p = self._profile_key()
        read = Path.read_text
        seen = []

        def record(path, *a, **kw):
            seen.append(path)
            return read(path, *a, **kw)

        kw = ({"migrate_profile": False} if "migrate_profile" in
              inspect.signature(models.ModelStore).parameters else {})
        with mock.patch.object(Path, "read_text", record):
            s = models.ModelStore(settings_path=self.settings_path,
                                  credentials_path=self.credentials_path,
                                  **kw)
        self.assertNotIn(p, seen)
        self.assertFalse(self.settings_path.exists())
        self.assertFalse(self.credentials_path.exists())
        self.assertEqual(p.read_text("utf-8"), "old")
        self.assertIn("zai", s.provider_ids())
        self.assertEqual(self._store().api_key("zai"), ("old", "stored"))
        self.assertFalse(p.exists())

    def test_keep_other_legacy(self):
        self._store().set_api_key("zai", "new")
        p = self._profile_key()
        self.assertEqual(self._store().api_key("zai"), ("new", "stored"))
        self.assertEqual(p.read_text("utf-8"), "old")

    def test_upgrade_after_forget(self):
        self._store()
        self.credentials_path.write_text(
            '{"providers":{"zai":{}}}', "utf-8")
        self.legacy_key_path.write_text("old", "utf-8")
        with mock.patch.dict(os.environ, {"ZAI_API_KEY": ""}):
            for _ in range(2):
                self.assertEqual(self._store().api_key("zai"), ("", ""))
        self.assertTrue(json.loads(self.settings_path.read_text("utf-8"))
                        ["legacy_zai_key_imported"])
        self.assertEqual(self.legacy_key_path.read_text("utf-8"), "old")

    def test_forget_before_file_returns(self):
        s = self._store()
        s.set_api_key("zai", "new")
        s.forget_api_key("zai")
        self.assertTrue(json.loads(self.settings_path.read_text("utf-8"))
                        ["legacy_zai_key_imported"])
        self.legacy_key_path.write_text("old", "utf-8")
        with mock.patch.dict(os.environ, {"ZAI_API_KEY": ""}):
            self.assertEqual(self._store().api_key("zai"), ("", ""))

    def test_bad_legacy_encoding(self):
        self._store().set_api_key("zai", "new")
        self.legacy_key_path.write_bytes(b"\xff\xfeX\x00")
        self.assertEqual(self._store().api_key("zai"), ("new", "stored"))

    def test_scrub_orphans(self):
        self._store().add_catalog_provider("openrouter")
        keep = {"access": "OR", "expires": 0}
        records = {
            k: {"oauth": {"access": "X", "refresh": "Y"}, "api_key": k}
            for k in ("anthropic", "xai", "openai-codex")
        }
        expected = {k: {"api_key": k} for k in records}
        records["openrouter"] = expected["openrouter"] = {"oauth": keep}
        self.credentials_path.write_text(
            json.dumps({"providers": records}), "utf-8")
        for _ in range(2):
            self._store()
            self.assertEqual(
                json.loads(self.credentials_path.read_text("utf-8"))
                ["providers"], expected)

    def test_no_migration_after_read_error(self):
        s = self._store()
        s.add_catalog_provider("anthropic")
        s.set_api_key("anthropic", "K")
        s._provider_map()["anthropic"]["oauth"] = "anthropic"
        s.set_oauth("anthropic", {"access": "OLD"})
        paths = [self.settings_path, self.credentials_path]
        before = [p.read_bytes() for p in paths]
        read = Path.read_text

        for bad in paths:
            def fail(path, *a, **kw):
                if path == bad:
                    raise PermissionError("busy")
                return read(path, *a, **kw)

            with self.subTest(bad=bad), \
                    mock.patch.object(Path, "read_text", fail):
                self._store()
                self.assertEqual([p.read_bytes() for p in paths], before)

        self.assertEqual(self._store().api_key("anthropic"), ("K", "stored"))

    def test_anthropic_env(self):
        s = self._store()
        p = "anthropic"
        key = "ANTHROPIC_API_KEY"
        bad = ["ANTHROPIC_" + x for x in (
            "AUTH_TOKEN", "OAUTH_TOKEN", "FEDERATION_RULE_ID",
            "ORGANIZATION_ID", "IDENTITY_TOKEN_FILE",
            "SERVICE_ACCOUNT_ID", "WORKSPACE_ID",
        )]
        self.assertEqual(s.catalog_entry(p)["api_key_env"], [key])
        s.add_catalog_provider(p)
        mid = s.effective_models(p)[0]["id"]
        s._provider_map()[p]["api_key_env"] = bad + [key]
        s.save()

        for store in (s, self._store()):
            with mock.patch.dict(
                    os.environ, dict.fromkeys(bad, "DROP"), clear=True):
                self.assertFalse(store.provider_ready(p))
                with self.assertRaises(models.ModelError):
                    store.resolve_runtime(p, mid)
                os.environ[key] = "KEEP"
                self.assertEqual(
                    store.resolve_runtime(p, mid)["api_key"], "KEEP")

        self.assertEqual(
            json.loads(self.settings_path.read_text("utf-8"))
            ["providers"][p]["api_key_env"], [key])

    def test_retired_ids(self):
        s = self._store()
        ids = ("github-copilot kimi-coding openai-codex zai-coding-cn "
               "qwen-token-plan qwen-token-plan-cn qwen-token-plan-individual "
               "qwen-token-plan-individual-cn xiaomi-token-plan-ams "
               "xiaomi-token-plan-cn xiaomi-token-plan-sgp").split()
        for p in ids:
            with self.subTest(p=p):
                raw = " " + p.upper() + " "
                reason = models.retired_reason(p)
                self.assertTrue(reason)
                self.assertEqual(models.retired_reason(raw), reason)
                self.assertIsNone(s.catalog_entry(p))
                with self.assertRaises(models.ModelError) as cm:
                    s.add_custom_provider(
                        raw, "X", "https://relay.invalid/v1")
                self.assertEqual(str(cm.exception), reason)
                self.assertNotIn(p, s.provider_ids())

    def test_retired_before_lookup(self):
        s = self._store()
        p = "openai-codex"
        s._provider_map()[p] = dict(
            id=p, name="OpenAI Codex", catalog=True, models_mode="all")
        with self.assertRaises(models.ModelError) as cm:
            s.resolve_runtime(p, "gpt-5.6-luna")
        self.assertEqual(str(cm.exception), models.retired_reason(p))

    def test_blocked_add_edit_runtime(self):
        s = self._store()
        good = "https://relay.invalid/v1"
        s.add_custom_provider("ok", "OK", good)
        s.add_model("ok", {"id": "m"})
        s.set_api_key("ok", "K")
        self.assertEqual(s.resolve_runtime("ok", "m")["base_url"], good)
        urls = [
            "api.kimi.com/coding/v1",
            "chatgpt.com/backend-api/codex",
            "open.bigmodel.cn/api/coding/paas/v4",
            "api.individual.githubcopilot.com",
            "token-plan.maas.qwencloudapi.com/compatible-mode/v1",
            "token-plan.maas.qianwenaiapi.com/compatible-mode/v1",
        ]
        urls += [
            f"token-plan-{r}.xiaomimimo.com/v1"
            for r in ("ams", "cn", "sgp")
        ]
        for i, endpoint in enumerate(urls):
            with self.subTest(endpoint=endpoint):
                url = "https://" + endpoint
                with self.assertRaisesRegex(models.ModelError, "Адрес"):
                    s.add_custom_provider(f"x{i}", "X", url)
                with self.assertRaisesRegex(models.ModelError, "Адрес"):
                    s.update_provider("ok", base_url=url)
                self.assertEqual(s.get_provider("ok")["base_url"], good)

                old = self._store()
                record = old._provider_map()["ok"]
                record["base_url"] = record["models"][0]["base_url"] = url
                with self.assertRaisesRegex(models.ModelError, "Адрес"):
                    old.resolve_runtime("ok", "m")

    def test_stale_custom_copy(self):
        s = self._store()
        s.add_custom_provider("cu", "CU", "https://b.invalid/v1")
        s.add_model("cu", {
            "id": "m", "base_url": "https://a.invalid/v1"})
        s.set_api_key("cu", "K")
        for host in ("b", "c"):
            url = f"https://{host}.invalid/v1"
            s.update_provider("cu", base_url=url)
            self.assertEqual(
                self._store().resolve_runtime("cu", "m")["base_url"], url)

    def test_cloud_aliases(self):
        s = self._store()
        mark = " — облако, текст уходит в интернет"
        with mock.patch.object(
                models, "_ollama_models", return_value=["x:cloud"]):
            self.assertEqual(
                s.effective_models("ollama")[0]["name"], "x:cloud" + mark)

        for mid, name, expected in (
            ("x:cloud", "", "x:cloud" + mark),
            ("y:120b-cloud", "Моя модель", "Моя модель" + mark),
            ("a:cloud", "a:cloud" + mark, "a:cloud" + mark),
            ("z:8b", "Дом", "Дом"),
        ):
            s.add_model("ollama", {"id": mid, "name": name})
            rt = s.resolve_runtime("ollama", mid)
            self.assertEqual(
                (rt["model_id"], rt["model_name"]), (mid, expected))
    def test_unreadable_credentials_survive_selection(self):
        s = self._store()
        s.add_model("ollama", {"id": "local"})
        s.set_api_key("zai", "KEEP")
        before = self.credentials_path.read_bytes()
        read = Path.read_text

        def fail(path, *a, **kw):
            if path == self.credentials_path:
                raise PermissionError("busy")
            return read(path, *a, **kw)

        with mock.patch.object(Path, "read_text", fail):
            s = self._store()

        self.assertEqual(self.credentials_path.read_bytes(), before)
        try:
            s.set_selected_model("ollama", "local")
        except models.ModelError:
            pass
        self.assertEqual(self.credentials_path.read_bytes(), before)
        self.assertEqual(self._store().api_key("zai"), ("KEEP", "stored"))

    def test_reject_wrapped_retired_url(self):
        s = self._store()
        with self.assertRaises(models.ModelError):
            s.add_custom_provider(
                "k", "K", "URL: https://api.kimi.com/coding/v1")

    def test_relay_prefix_and_saved_protocol(self):
        s = self._store()
        p = "fireworks"
        mid = "accounts/fireworks/models/glm-5p3"
        s.add_catalog_provider(p)
        s.set_api_key(p, "K")

        with self.subTest(case="prefix"):
            s.update_provider(
                p, base_url="https://relay.invalid/tenant/inference")
            self.assertEqual(
                s.resolve_runtime(p, mid)["base_url"],
                "https://relay.invalid/tenant/inference/v1")

        with self.subTest(case="successive edits"):
            s.add_model(p, {"id": mid})
            s.update_provider(
                p, base_url="https://api.fireworks.ai/inference/v1")
            s.update_provider(p, base_url="https://relay.invalid/inference")
            saved = s.resolve_runtime(p, mid)["base_url"]
            s.reset_models_to_catalog(p)
            catalog = s.resolve_runtime(p, mid)["base_url"]
            self.assertEqual(saved, catalog)
            self.assertEqual(catalog, "https://relay.invalid/inference/v1")

    def test_old_manual_model_under_catalog_provider(self):
        s = self._store()
        s.add_catalog_provider("openai")
        s.set_api_key("openai", "K")
        s.update_provider("openai", base_url="https://b.invalid/v1")
        s.add_model("openai", {
            "id": "my-model",
            "base_url": "https://a.invalid/v1",
        })
        s = self._store()
        s.update_provider("openai", base_url="https://c.invalid/v1")
        self.assertEqual(
            s.resolve_runtime("openai", "my-model")["base_url"],
            "https://c.invalid/v1")
    def test_unreadable_profile_mutations(self):
        s = self._store()
        s.add_catalog_provider("openai")
        s.update_provider("openai", base_url="https://old.invalid/v1")
        s.set_api_key("openai", "K")
        s.add_model("openai", {"id": "chat-latest"})
        s.add_model("ollama", {"id": "local"})
        paths = (self.settings_path, self.credentials_path)
        saved = [p.read_bytes() for p in paths]
        for path in paths:
            with self.subTest(path=path):
                with _deny_read(path):
                    s = self._store()
                ops = [
                    (s.add_catalog_provider, ("openai",), {}),
                    (s.add_catalog_provider, ("openai",), {}),
                    (s.add_custom_provider, ("z", "Z", "https://z.invalid"), {}),
                    (s.remove_provider, ("openai",), {}),
                    (s.update_provider, ("ollama",),
                     {"base_url": "https://new.invalid"}),
                    (s.add_model, ("ollama", {"id": "extra"}), {}),
                    (s.remove_model, ("ollama", "local"), {}),
                    (s.reset_models_to_catalog, ("openai",), {}),
                    (s.set_ollama_models, ("ollama", ["m"]), {}),
                    (s.set_api_key, ("zai", "K"), {}),
                    (s.forget_api_key, ("zai",), {}),
                    (s.set_oauth, ("openrouter", {"access": "new"}), {}),
                    (s.logout_oauth, ("openrouter",), {}),
                ]
                for i, (op, args, kw) in enumerate(ops):
                    with self.subTest(i=i, op=op.__name__):
                        lock = getattr(s, "_lock", None)
                        before = copy.deepcopy(vars(s), {id(lock): lock})
                        with self.assertRaises(models.ModelError) as err:
                            op(*args, **kw)
                        self.assertEqual(str(err.exception),
                                         models.PROFILE_UNREADABLE)
                        self.assertTrue(vars(s) == before, op.__name__)
                if path == self.settings_path:
                    self.assertNotIn("openai", s.available_provider_ids())
                    with self.assertRaises(models.ModelError):
                        s.resolve_runtime("openai", "chat-latest")
                s.set_selected_model("ollama", "local")
                self.assertEqual(s.selected_model("ollama"), "local")
                self.assertEqual([p.read_bytes() for p in paths], saved)
                rt = self._store().resolve_runtime("openai", "chat-latest")
                self.assertEqual(rt["base_url"], "https://old.invalid/v1")
    # ROLLBACK: r4 — new/whosaid_models.py:540-541,578,614,630,731,780,800,810,876,887,902,909

    def test_endpoint_boundaries(self):
        for url in ("https://api%2Ekimi.com/coding/v1", "http://[::1",
                    "http://localhost:port", "http://localhost:65536"):
            with self.subTest(url=url):
                _check_bad_endpoint(self, url)
    # ROLLBACK: r4 — new/whosaid_models.py:128-142,587,639,690,828,1067 and new/whosaid_ai.py:127

    def test_encoded_port_separator(self):
        _check_bad_endpoint(self, "https://api.kimi.com%3A443/coding/v1")
    # ROLLBACK: r5 — new/whosaid_models.py:136-141

    def test_bad_catalog_url_and_ports(self):
        for url in ("http://localhost:11434", "http://127.0.0.1:11434",
                    "http://[::1]:11434", "https://[2001:db8::1]:8443/v1",
                    "https://x.invalid:8443/v1", "https://x.invalid/a%20b"):
            self.assertEqual(models.url_problem(url), "", url)
        bad = "http://[::1"
        with self.subTest(step="reason"), _no_raw_error(self, ValueError):
            self.assertEqual(models.prohibited_endpoint_reason(bad), "")
        s = self._store()
        s.add_catalog_provider("fireworks")
        s.set_api_key("fireworks", "K")
        s._provider_ref("fireworks")["base_url"] = bad
        with _no_raw_error(self, ValueError), self.assertRaisesRegex(
                models.ModelError, "(?i)адрес"):
            s.resolve_runtime("fireworks", "accounts/fireworks/models/glm-5p3")
    # ROLLBACK: r4 — new/whosaid_models.py:128-133,153-156,1021-1027

    def test_ambiguous_relay_path(self):
        root = "https://relay.invalid/tenant"
        for pid, mid, suffix, request in (
            ("openrouter", "~anthropic/claude-fable-latest",
             "/api/v1", "/api/v1/messages"),
            ("fireworks", "accounts/fireworks/models/glm-5p3",
             "/inference", "/inference/v1/chat/completions"),
        ):
            s = self._store()
            s.add_catalog_provider(pid)
            s.set_api_key(pid, "K")
            entry = s.catalog_entry(pid)
            other = next(m["id"] for m in entry["models"]
                         if m["base_url"] == entry["base_url"])
            for explicit in (False, True):
                with self.subTest(pid=pid, explicit=explicit):
                    if explicit:
                        for ident in (mid, other):
                            s.add_model(pid, {"id": ident})
                        s = self._store()
                    s.update_provider(pid, base_url=root + "/v1")
                    body = b'{"content":"ok","choices":[{"message":{"content":"ok"}}]}'
                    with mock.patch.object(providers.urllib.request, "urlopen",
                                           return_value=BytesIO(body)) as send:
                        with self.assertRaises(models.ModelError) as err:
                            s.resolve_runtime(pid, mid)
                        self.assertIn(suffix, str(err.exception))
                        self.assertEqual(s.resolve_runtime(pid, other)["base_url"],
                                         root + "/v1")
                        send.assert_not_called()
                        s.update_provider(pid, base_url=root + suffix)
                        rt = s.resolve_runtime(pid, mid)
                        self.assertEqual(providers.chat(mid, [], rt), "ok")
                        send.assert_called_once()
                        self.assertEqual(send.call_args.args[0].full_url,
                                         root + request)
    # ROLLBACK: r4 — new/whosaid_models.py:1030-1047

    def test_manual_known_id_during_catalog_read_failure(self):
        s = self._store()
        s.add_catalog_provider("openai")
        s.update_provider("openai", base_url="https://a.invalid/v1")
        s.set_api_key("openai", "K")
        s.add_model("ollama", {"id": "local"})
        path = models._base_dir() / "whosaid_provider_catalog.json"
        before = self.settings_path.read_bytes()
        for data in (None, '{"providers":{}}'):
            with _deny_read(path, data):
                broken = self._store()
            self.assertEqual(broken.resolve_runtime("ollama", "local")["model_id"],
                             "local")
            for op, arg in ((broken.add_model, {"id": "chat-latest"}),
                            (broken.resolve_runtime, "chat-latest")):
                with self.subTest(data=data, op=op.__name__):
                    with self.assertRaisesRegex(models.ModelError, "каталог") as err:
                        op("openai", arg)
                    self.assertEqual(str(err.exception), models.CATALOG_UNREADABLE)
            self.assertEqual(self.settings_path.read_bytes(), before)
        s = self._store()
        s.add_model("openai", {"id": "chat-latest"})
        s.add_model("openai", {"id": "local-extra"})
        self.assertNotIn("base_url", s.get_provider("openai")["models"][-1])
        dest = "https://b.invalid/v1"
        s.update_provider("openai", base_url=dest)
        for live in (s, self._store()):
            for mid in ("chat-latest", "local-extra"):
                self.assertEqual(live.resolve_runtime("openai", mid)["base_url"],
                                 dest)
    # ROLLBACK: r5 — new/whosaid_models.py:256-263,736-739,754-758,1058-1059

    def test_profile_read_and_stat_failure(self):
        self._store()
        stat = Path.stat

        def denied(p, *a, **kw):
            if p == self.settings_path:
                raise PermissionError("busy")
            return stat(p, *a, **kw)

        with _no_raw_error(self, OSError), _deny_read(self.settings_path), \
                mock.patch.object(Path, "stat", denied), \
                mock.patch.object(models, "_write_json") as write:
            s = self._store()
            self.assertTrue(s.profile_unreadable)
            s.set_selected_model("ollama", "local")
            with self.assertRaises(models.ModelError):
                s.save()
            write.assert_not_called()
    # ROLLBACK: r5 — new/whosaid_models.py:379-385


class OAuthHelperTests(unittest.TestCase):
    def test_parse_code_input(self) -> None:
        code, state = oauth.parse_code_input("abc#xyz")
        self.assertEqual((code, state), ("abc", "xyz"))
        code, state = oauth.parse_code_input(
            "https://platform.claude.com/oauth/code/callback?code=abc&state=xyz")
        self.assertEqual((code, state), ("abc", "xyz"))
        code, state = oauth.parse_code_input("just-code")
        self.assertEqual((code, state), ("just-code", ""))

    def test_openrouter_url_and_exchange(self) -> None:
        session = oauth.openrouter_start("http://127.0.0.1:9999/oauth/callback")
        self.assertIn("openrouter.ai/auth", session["authorize_url"])
        self.assertIn("code_challenge_method=S256", session["authorize_url"])
        self.assertIn("callback_url=", session["authorize_url"])
        with mock.patch.object(
                oauth, "_post_json",
                return_value={"key": "openrouter-key"}) as post:
            credential = oauth.openrouter_exchange(
                "code", session["verifier"])
        self.assertEqual(credential["access"], "openrouter-key")
        self.assertEqual(credential["expires"], 0.0)
        self.assertEqual(post.call_args.args[0], oauth.OPENROUTER_TOKEN_URL)
        self.assertEqual(post.call_args.args[1]["code_challenge_method"], "S256")

if __name__ == "__main__":
    unittest.main()
