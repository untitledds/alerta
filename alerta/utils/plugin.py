import logging
import threading
from collections import OrderedDict
from importlib.metadata import PackageNotFoundError
from importlib.metadata import entry_points as _entry_points
from typing import TYPE_CHECKING, Any, Dict

from flask import Config, Flask

from alerta.plugins import app

LOG = logging.getLogger('alerta.plugins')

if TYPE_CHECKING:
    from typing import Iterable, Tuple  # noqa

    from alerta.models.alert import Alert  # noqa
    from alerta.plugins import PluginBase  # noqa


class Plugins:

    def __init__(self) -> None:
        self.plugins = OrderedDict()  # type: OrderedDict[str, PluginBase]
        self.rules = None  # entry point
        self.config = Config('/')
        self._ep_map = {}
        self._failed_plugins = set()
        self._lock = threading.RLock()

        app.init_app()  # fake app for plugin config (deprecated)

    def _load_plugin(self, name: str) -> 'PluginBase | None':
        ep = self._ep_map.get(name)
        if ep is None:
            LOG.error(f"Failed to load plugin '{name}': entry point not found")
            return None
        try:
            factory = ep.load()
            if not factory:
                return None
            plugin = factory()
            LOG.info(f"Server plugin '{name}' loaded.")
            return plugin
        except Exception as e:
            # Do not let a temporary dependency outage (e.g. RabbitMQ not ready
            # yet at startup) permanently disable a configured plugin. The name
            # is remembered and retried by recover_failed()/health().
            LOG.error(f"Failed to load plugin '{name}': {str(e)}")
            return None

    def register(self, app: Flask) -> None:
        self.config = app.config

        try:
            all_eps = _entry_points(group='alerta.plugins')
        except TypeError:
            all_eps = _entry_points().get('alerta.plugins', [])
        ep_map = {}
        for ep in all_eps:
            LOG.debug(f"Server plugin '{ep.name}' found.")
            ep_map[ep.name] = ep
        with self._lock:
            self._ep_map = ep_map
            for name in self.config['PLUGINS']:
                plugin = self._load_plugin(name)
                if plugin is not None:
                    self.plugins[name] = plugin
                    self._failed_plugins.discard(name)
                else:
                    self._failed_plugins.add(name)
        LOG.info(f"All server plugins enabled: {', '.join(self.plugins.keys())}")
        try:
            try:
                routing_eps = _entry_points(group='alerta.routing', name='rules')
            except TypeError:
                routing_eps = [ep for ep in _entry_points().get('alerta.routing', []) if ep.name == 'rules']
            if routing_eps:
                self.rules = routing_eps[0].load()  # type: ignore
            else:
                raise ImportError('No routing entry point found')
        except (PackageNotFoundError, ImportError):
            LOG.info('No plugin routing rules found. All plugins will be evaluated.')

    def recover_failed(self) -> list[str]:
        """Retry initializing plugins that failed to load (self-healing)."""
        if not self._failed_plugins:
            return []
        recovered = []
        with self._lock:
            for name in list(self._failed_plugins):
                if name in self.plugins:
                    self._failed_plugins.discard(name)
                    continue
                plugin = self._load_plugin(name)
                if plugin is not None:
                    self.plugins[name] = plugin
                    self._failed_plugins.discard(name)
                    recovered.append(name)
        if recovered:
            LOG.info("Recovered server plugins: %s", ', '.join(recovered))
        return recovered

    def health(self) -> Dict[str, Any]:
        """Return liveness of every configured server plugin.

        Failed loads are retried first (initial recovery). Plugins may implement
        an optional ``health()``/``health_check()`` hook returning bool, dict
        (``healthy``/``ok`` + ``detail``), or tuple ``(healthy, detail)``.
        """
        self.recover_failed()
        configured = list(self.config.get('PLUGINS') or [])
        with self._lock:
            loaded = dict(self.plugins)
            failed = set(self._failed_plugins)
        report = []
        overall = True
        for name in configured:
            if name in failed or name not in loaded:
                overall = False
                report.append({
                    'name': name,
                    'healthy': False,
                    'detail': 'plugin is not loaded',
                })
                continue
            plugin = loaded[name]
            checker = getattr(plugin, 'health', None) or getattr(plugin, 'health_check', None)
            if not callable(checker):
                report.append({'name': name, 'healthy': True, 'detail': 'ok'})
                continue
            try:
                result = checker()
            except Exception as e:
                overall = False
                report.append({'name': name, 'healthy': False, 'detail': str(e)})
                continue
            if isinstance(result, dict):
                healthy = bool(result.get('healthy', result.get('ok', True)))
                detail = str(result.get('detail') or result.get('error') or ('ok' if healthy else 'unhealthy'))
            elif isinstance(result, tuple):
                healthy = bool(result[0]) if result else False
                detail = str(result[1]) if len(result) > 1 else ('ok' if healthy else 'unhealthy')
            else:
                healthy = bool(result)
                detail = 'ok' if healthy else 'unhealthy'
            if not healthy:
                overall = False
            report.append({'name': name, 'healthy': healthy, 'detail': detail})
        return {'healthy': overall, 'plugins': report}

    def routing(self, alert: 'Alert') -> 'Tuple[Iterable[PluginBase], Config]':
        self.recover_failed()
        try:
            if self.plugins and self.rules:
                try:
                    r = self.rules(alert, self.plugins, config=self.config)
                except TypeError:
                    r = self.rules(alert, self.plugins)

                if isinstance(r, list):
                    return r, self.config
                else:
                    plugins, config = r
                    return plugins, Config('/', {**self.config, **config})

        except Exception as e:
            LOG.warning(f'Plugin routing rules failed: {e}')

        # default when no routing rules defined
        return self.plugins.values(), self.config
