"""Optional plugin startup must not change core behavior when absent or broken."""
from __future__ import annotations
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from fastapi import FastAPI
from fastapi.testclient import TestClient
from src.config import AppConfig
from src.plugins.runtime import PluginRuntime


class TestPluginRuntime(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.config = AppConfig()

    def tearDown(self):
        self.tmp.cleanup()

    def plugin(self, name, code, *, enabled=True, provides='"routes"', requires=None):
        folder = self.root / name
        (folder / "backend").mkdir(parents=True)
        (folder / "plugin.toml").write_text(
            f'name="{name}"\nversion="1"\nmeshpoint_api=1\nprovides=[{provides}]\n'
            + (f'requires="{requires}"\n' if requires else ''),
            encoding="utf-8",
        )
        (folder / "backend" / "__init__.py").write_text(code, encoding="utf-8")
        self.config.plugins[name] = {"enabled": enabled}

    def build(self):
        app = FastAPI()
        @app.get("/api/core")
        def core():
            return {"core": True}
        runtime = PluginRuntime(self.root, self.config)
        runtime.discover()
        runtime.mount(app)
        return app, runtime

    async def test_empty_directory_preserves_core(self):
        app, runtime = self.build()
        self.assertEqual(runtime.states, {})
        self.assertEqual(TestClient(app).get("/api/core").json(), {"core": True})
        await runtime.start(None, None)
        await runtime.stop()

    async def test_disabled_plugin_is_not_imported(self):
        self.plugin("disabled", 'raise AssertionError("must not import")', enabled=False)
        _, runtime = self.build()
        self.assertEqual(runtime.states["disabled"].status, "installed")

    async def test_disabled_plugin_observes_restore_on_next_registration(self):
        # The host reports the generation. Only this fixture plugin decides
        # whether its previous state can be used with it.
        self.plugin("optional", """def register(reg):
    identity = reg.private_state_dir / 'identity'
    reg.locked = identity.exists() and identity.read_text() != reg.restore_generation
""")
        private = Path(self.enterContext(tempfile.TemporaryDirectory()))
        identity = private / "identity"
        self.config.plugins["optional"].update(private_state_dir="data", restore_generation="old")
        with patch("src.plugins.runtime.plugin_state", return_value=(private, "first")) as get_state:
            _, runtime = self.build()
            reg = runtime.states["optional"].registration
            self.assertFalse(reg.locked)
            identity.write_text(reg.restore_generation)
            self.assertFalse(self.build()[1].states["optional"].registration.locked)
            self.config.plugins["optional"]["enabled"] = False
            get_state.reset_mock()
            get_state.return_value = (private, "second")
            self.assertIsNone(self.build()[1].states["optional"].registration)
            get_state.assert_not_called()
            self.config.plugins["optional"]["enabled"] = True
            _, restarted = self.build()
            current = restarted.states["optional"].registration
            self.assertTrue(current.locked)
            self.assertEqual(current.restore_generation, "second")
            self.assertEqual(identity.read_text(), "first")
            get_state.assert_called_once_with("optional")

    async def test_unavailable_storage_only_blocks_plugins_that_request_it(self):
        self.plugin("needs-state", "def register(reg): reg.private_state_dir")
        self.plugin("ordinary", "def register(reg): pass")
        with patch("src.plugins.runtime.plugin_state", side_effect=PermissionError("fixture-secret")):
            with self.assertLogs("src.plugins.runtime", level="WARNING") as messages:
                app, runtime = self.build()
        state = runtime.states["needs-state"]
        self.assertEqual(state.status, "failed")
        self.assertIsNone(state.registration)
        self.assertNotIn("fixture-secret", state.error + str(messages.output))
        self.assertEqual(runtime.states["ordinary"].status, "loaded")
        self.assertEqual(TestClient(app).get("/api/core").status_code, 200)

    async def test_dependency_loads_before_alphabetically_earlier_consumer(self):
        self.plugin("aa-page", 'def register(reg): pass', requires="zz-service")
        self.plugin("zz-service", 'def register(reg): pass')
        _, runtime = self.build()
        self.assertEqual([state.name for state in runtime.load_order], ["zz-service", "aa-page"])
        self.assertEqual(runtime.states["aa-page"].status, "loaded")

    async def test_disabled_dependency_prevents_consumer_import(self):
        self.plugin("consumer", 'raise AssertionError("must not import")', requires="host")
        self.plugin("host", 'def register(reg): pass', enabled=False)
        _, runtime = self.build()
        self.assertEqual(runtime.states["consumer"].status, "setup needed")
        self.assertIsNone(runtime.states["consumer"].registration)

    async def test_missing_and_cyclic_dependencies_do_not_break_core(self):
        self.plugin("missing", 'raise AssertionError()', requires="absent")
        self.plugin("cycle-a", 'raise AssertionError()', requires="cycle-b")
        self.plugin("cycle-b", 'raise AssertionError()', requires="cycle-a")
        app, runtime = self.build()
        self.assertTrue(all(state.status == "failed" for state in runtime.states.values()))
        self.assertEqual(TestClient(app).get("/api/core").status_code, 200)

    async def test_failed_host_service_prevents_dependent_service_start(self):
        self.plugin("host", 'class Service:\n async def start(self): raise RuntimeError()\n'
            ' async def stop(self): pass\ndef register(reg): reg.add_service("host", lambda ctx: Service())', provides='"service"')
        self.plugin("consumer", 'def register(reg): pass', requires="host")
        _, runtime = self.build()
        await runtime.start(None, None)
        self.assertEqual(runtime.states["consumer"].status, "failed")
        self.assertIn("Dependency failed", runtime.states["consumer"].error)

    async def test_partial_registration_is_discarded(self):
        self.plugin("broken", """from fastapi import APIRouter
router = APIRouter()
@router.get('/api/broken')
def route(): return {}
def register(reg):
    reg.add_router(router)
    raise ValueError('failed')
""")
        app, runtime = self.build()
        self.assertEqual(runtime.states["broken"].status, "failed")
        self.assertEqual(TestClient(app).get("/api/broken").status_code, 404)
        self.assertEqual(TestClient(app).get("/api/core").status_code, 200)

    async def test_plugin_routes_require_authentication(self):
        self.plugin("secure", """from fastapi import APIRouter
router = APIRouter()
@router.get('/api/secure')
def route(): return {}
def register(reg): reg.add_router(router)
""")
        app, runtime = self.build()
        self.assertEqual(runtime.states["secure"].status, "loaded")
        self.assertEqual(TestClient(app).get("/api/secure").status_code, 401)
        other = PluginRuntime(self.root / "empty", AppConfig())
        other.discover()
        second = FastAPI()
        other.mount(second)
        self.assertEqual(TestClient(second).get("/api/secure").status_code, 404)

    async def test_failed_service_is_cleaned_up(self):
        self.plugin("service", """class Service:
    async def start(self): raise RuntimeError('start failed')
    async def stop(self): self.stopped = True
service = Service()
def register(reg): reg.add_service('test', lambda ctx: service)
""", provides='"service"')
        _, runtime = self.build()
        registration = runtime.states["service"].registration
        service = registration.services[0][1](None)
        await runtime.start(None, None)
        self.assertTrue(service.stopped)
        self.assertEqual(runtime.states["service"].status, "failed")
        self.assertFalse(runtime.live)


if __name__ == "__main__":
    unittest.main()
