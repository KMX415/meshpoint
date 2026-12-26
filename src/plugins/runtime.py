"""App-scoped optional plugin lifecycle using javastraat's manifest contract.

Registration is staged until a plugin succeeds. No global registries leak
between app instances; failed plugins cannot leave partially mounted routes.
"""
from __future__ import annotations

import asyncio
import importlib.util
import logging
import sys
import subprocess
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from types import SimpleNamespace

from fastapi import APIRouter, Depends
from src.api.auth.dependencies import require_admin, require_auth
from src.plugins.manifest import PluginManifest, parse_manifest
from src.plugins.dependencies import dependency_report
from src.plugins.private_state import plugin_state
from src.plugins.private_app import PrivateApp, check_prefix

logger = logging.getLogger(__name__)
SUPPORTED_CAPABILITIES = frozenset({"routes", "service", "sidebar", "hook", "listener", "topbar"})


class Registration:
    def __init__(self, manifest: PluginManifest, config: dict):
        self.manifest = manifest
        self.name = manifest.name
        self.config = dict(config)
        self.routers = []
        self.services = []
        self.listeners = []
        self.payload_handlers = {}
        self._registered = False

    def add_payload_handler(self, portnum, prefix, handler):
        """Register a PRIVATE_APP receiver for this service's channel."""
        from src.decode.portnum_handlers import PORTNUM_PRIVATE_APP

        if (self._registered or "service" not in self.manifest.provides or type(portnum) is not int
                or portnum != PORTNUM_PRIVATE_APP or not callable(handler)):
            raise ValueError("Expected a PRIVATE_APP service handler")
        check_prefix(prefix, self.payload_handlers)
        self.payload_handlers[prefix] = handler

    @cached_property
    def _private_state(self) -> tuple[Path, str]:
        # Legacy apps never need host provisioning. Take one snapshot per load.
        return plugin_state(self.manifest.name)

    @property
    def private_state_dir(self) -> Path:
        """Persistent plugin directory excluded from backups and restore."""
        return self._private_state[0]

    @property
    def restore_generation(self) -> str:
        """Opaque installation generation to bind to the plugin's local state."""
        return self._private_state[1]

    def add_listener(self, name, build, wire=None):
        """Register an idle receiver. build must not start or open hardware.

        The reviewed ACARS constructor only initializes buffers and locks;
        its separate admin-only /start endpoint claims and opens the SDR.
        """
        if "listener" not in self.manifest.provides or not callable(build):
            raise ValueError("Plugin listener must be declared with a callable builder")
        self.listeners.append((name, build, wire))

    def add_router(self, router, *, public=False):
        if "routes" not in self.manifest.provides or public:
            raise ValueError("Plugin routes must be declared and authenticated")
        if not isinstance(router, APIRouter):
            raise ValueError("Plugin must register an APIRouter")
        self.routers.append(router)

    def add_service(self, name, build, wire=None):
        if "service" not in self.manifest.provides or not callable(build):
            raise ValueError("Plugin service must be declared with a callable builder")
        self.services.append((name, build, wire))


@dataclass
class PluginState:
    name: str
    manifest: PluginManifest | None = None
    status: str = "installed"
    error: str = ""
    registration: Registration | None = None


class PluginRuntime:
    def __init__(self, apps_dir: Path, config):
        self.apps_dir = apps_dir
        self.config = config
        self.states = {}
        self.live = []
        self.mutation_lock = asyncio.Lock()
        self.load_order = []
        self._private_apps = {}
        self._pipeline = None

    def dependency(self, state):
        """Resolve a requires name or legacy hook route without importing code."""
        manifest = state.manifest
        if manifest is None:
            return None, None
        if manifest.requires:
            return manifest.requires, self.states.get(manifest.requires)
        if manifest.hook:
            return manifest.hook.host, next((s for s in self.states.values()
                if s.manifest and s.manifest.sidebar
                and s.manifest.sidebar.route == manifest.hook.host), None)
        return None, None

    def dependency_chain(self, state):
        chain, seen = [], {state.name}
        while True:
            reference, target = self.dependency(state)
            if reference is None:
                return chain
            if target is None or target.manifest is None:
                raise ValueError("Install dependency first: " + reference)
            if target.name in seen:
                raise ValueError("Plugin dependency cycle: " + target.name)
            seen.add(target.name)
            chain.append(target)
            state = target

    def discover(self):
        if not self.apps_dir.is_dir():
            return
        for folder in sorted(self.apps_dir.iterdir()):
            if not folder.is_dir() or folder.is_symlink():
                continue
            if folder.name in self.states:
                continue
            state = PluginState(folder.name)
            self.states[folder.name] = state
            try:
                state.manifest = parse_manifest(folder)
                unsupported = set(state.manifest.provides) - SUPPORTED_CAPABILITIES
                if unsupported:
                    state.status = "incompatible"
                    state.error = "Capabilities not yet integrated: " + ", ".join(sorted(unsupported))
            except Exception as exc:
                state.status = "failed"
                state.error = "Invalid plugin manifest: " + type(exc).__name__
                logger.warning("Invalid plugin manifest: %s", folder.name)

    def mount(self, app):
        occupied = {(r.path, method) for r in app.routes for method in getattr(r, "methods", ())}
        pending = []
        for state in self.states.values():
            conf = self.config.plugins.get(state.name, {})
            if state.status != "installed" or conf.get("enabled") is not True:
                continue
            try:
                chain = self.dependency_chain(state)
            except ValueError as exc:
                state.status, state.error = "failed", str(exc)
                continue
            pending.append((state, chain))
        pending.sort(key=lambda item: len(item[1]))
        self.load_order = [state for state, _ in pending]
        for state, chain in pending:
            conf = self.config.plugins.get(state.name, {})
            unavailable = next((s for s in chain if s.registration is None), None)
            if unavailable:
                state.status = "setup needed"
                state.error = "Dependency is not loaded: " + unavailable.name
                continue
            manifest = state.manifest
            if state.name == "reticulum":
                from src.plugins.python_dependencies import is_ready
                if not is_ready(self.apps_dir):
                    state.status = "setup needed"
                    continue
            if not dependency_report(manifest)["ready"]:
                state.status = "setup needed"
                continue
            if manifest.setup and not manifest.check:
                state.status = "setup needed"
                continue
            if manifest.check:
                try:
                    probe = subprocess.run(
                        ["bash", str(manifest.check_path)], cwd=manifest.path,
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        timeout=15, check=False,
                    )
                    if probe.returncode:
                        state.status = "setup needed"
                        continue
                except (OSError, subprocess.TimeoutExpired):
                    state.status = "setup needed"
                    continue
            module_name = f"meshpoint_plugin_{state.name.replace('-', '_')}_{id(self)}"
            try:
                backend = manifest.path / "backend" / "__init__.py"
                if manifest.path.resolve() not in backend.resolve().parents:
                    raise ValueError("Plugin backend escapes its directory")
                spec = importlib.util.spec_from_file_location(
                    module_name, backend, submodule_search_locations=[str(backend.parent)],
                )
                module = importlib.util.module_from_spec(spec)
                sys.modules[module_name] = module
                spec.loader.exec_module(module)
                registration = Registration(manifest, conf)
                registration.radio_region = self.config.radio.region
                module.register(registration)
                registration._registered = True
                if registration.payload_handlers:
                    channel = conf.get("channel", 0)
                    if type(channel) is not int or not 0 <= channel <= 7 or not registration.services:
                        raise ValueError("A private application needs a service and channel index")
                    for other in self.states.values():
                        reg = other.registration
                        if reg and reg.config.get("channel", 0) == channel:
                            for prefix in registration.payload_handlers:
                                check_prefix(prefix, reg.payload_handlers)
                staged = APIRouter()
                staged_keys = set()
                for router in registration.routers:
                    for route in router.routes:
                        if not route.path.startswith('/api/') or not getattr(route, 'methods', None):
                            raise ValueError("Only authenticated HTTP API routes are supported")
                        for method in route.methods:
                            key = (route.path, method)
                            if key in occupied or key in staged_keys:
                                raise ValueError("Plugin route conflicts with an existing route")
                            staged_keys.add(key)
                    auth = require_admin if registration.payload_handlers else require_auth
                    staged.include_router(router, dependencies=[Depends(auth)])
                app.include_router(staged)
                occupied.update(staged_keys)
                state.registration = registration
                state.status = "loaded"
            except Exception as exc:
                state.status = "failed"
                state.error = "Plugin registration failed: " + type(exc).__name__
                for key in list(sys.modules):
                    if key == module_name or key.startswith(module_name + '.'):
                        sys.modules.pop(key, None)
                logger.warning("Plugin %s failed to register (%s)", state.name, type(exc).__name__)

    async def start(self, pipeline, ws_manager, *, tx_service=None):
        for state in self.load_order:
            if state.registration is None:
                continue
            unavailable = next((s for s in self.dependency_chain(state) if s.status != "loaded"), None)
            if unavailable:
                state.status = "failed"
                state.error = "Dependency failed to start: " + unavailable.name
                continue
            for name, build, wire in state.registration.listeners:
                obj = None
                try:
                    obj = build()
                    if wire:
                        wire(obj)
                    for listener in obj if isinstance(obj, tuple) else (obj,):
                        self.live.append((state.name, listener))
                except Exception as exc:
                    state.status = "failed"
                    state.error = "Plugin listener failed: " + type(exc).__name__
                    for listener in obj if isinstance(obj, tuple) else (obj,):
                        if listener is not None:
                            await self._stop(listener)
                    logger.warning("Plugin listener %s failed (%s)", name, type(exc).__name__)
            context = SimpleNamespace(pipeline=pipeline, ws_manager=ws_manager, config=self.config,
                                      plugin_lock=self.mutation_lock)
            private = None
            if state.registration.payload_handlers:
                try:
                    private = PrivateApp.bind(state, self.config, pipeline, tx_service)
                except Exception:
                    # An unavailable optional transport must never take down the dashboard.
                    logger.warning("Private radio binding failed for %s", state.name)
                context.private_app = private
            started = False
            for name, build, wire in state.registration.services:
                service = None
                try:
                    service = build(context)
                    if service is None:
                        continue
                    if wire:
                        wire(service, context)
                    await asyncio.wait_for(service.start(), timeout=30)
                    self.live.append((state.name, service))
                    started = True
                except Exception as exc:
                    state.status = "failed"
                    state.error = "Plugin service failed: " + type(exc).__name__
                    if service is not None:
                        await self._stop(service)
                    logger.warning("Plugin service %s failed (%s)", name, type(exc).__name__)
            if private and started and state.status == "loaded":
                self._private_apps[state.name] = private
                private.activate()

        if self._private_apps:
            self._pipeline = pipeline
            pipeline.private_app_rx = self._receive_private

    def _receive_private(self, packet):
        for app in self._private_apps.values():
            app.receive(packet)

    def private_error(self, name):
        app = self._private_apps.get(name)
        if app is None:
            return "Private radio unavailable. Check the native receiver, identity and channel binding, then restart Meshpoint."
        if not app.current():
            return "Private radio binding changed. Check settings and restart Meshpoint."
        return ""

    async def revoke_private(self, names):
        # Invalidate all affected bindings before yielding to queued RX or TX.
        stopping = []
        for name in tuple(names):
            app = self._private_apps.pop(name, None)
            worker = app.close() if app else None
            if worker:
                stopping.append(worker)
        if stopping:
            await asyncio.wait(stopping, timeout=2)

    async def _stop(self, service):
        try:
            await asyncio.wait_for(service.stop(), timeout=10)
        except Exception:
            logger.warning("Plugin service cleanup failed")

    async def stop(self):
        if self._pipeline is not None:
            self._pipeline.private_app_rx = None
            self._pipeline = None
        await self.revoke_private(self._private_apps)
        for _, service in reversed(self.live):
            await self._stop(service)
        self.live.clear()
