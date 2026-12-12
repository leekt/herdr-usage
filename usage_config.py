"""User configuration for herdr-usage; no machine-specific defaults."""
import os
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:
    import _tomli as tomllib


def config_path():
    return Path(os.environ.get('HERDR_USAGE_CONFIG',
                str(Path(os.environ.get('XDG_CONFIG_HOME', str(Path.home() / '.config')))
                    / 'herdr-usage/config.toml'))).expanduser()


def load_config(path=None):
    path = config_path() if path is None else Path(path)
    if not path.exists():
        return {}
    try:
        with path.open('rb') as stream:
            config = tomllib.load(stream)
        for key in ('refresh_seconds', 'stale_seconds', 'expire_seconds', 'claude_cache_seconds'):
            value = config.get(key)
            if value is not None and (type(value) is not int or value < 1):
                raise ValueError(key + ' must be a positive integer')
        for key in ('state_dir', 'herdr_binary', 'codex_binary', 'agy_binary', 'grok_binary', 'opencode_binary',
                    'ssh_binary', 'remote_command', 'remote_system_command'):
            if key in config and (not isinstance(config[key], str) or not config[key].strip()):
                raise ValueError(key + ' must be a nonempty string')
        if 'discover_saved_machines' in config and type(config['discover_saved_machines']) is not bool:
            raise ValueError('discover_saved_machines must be a boolean')
        if not isinstance(config.get('machines', []), list):
            raise ValueError('machines must be an array of tables')
        client = config.get('client', {})
        if not isinstance(client, dict) or any(not isinstance(value, str) or not value.strip()
                                               for value in client.values()):
            raise ValueError('client settings must be nonempty strings')
        seen = {'local'}
        for machine in config.get('machines', []):
            if not isinstance(machine, dict):
                raise ValueError('invalid machine')
            for key in ('id', 'label', 'target'):
                if not isinstance(machine.get(key), str) or not machine[key].strip():
                    raise ValueError('machine ' + key + ' is required')
            if machine['id'] in seen:
                raise ValueError('machine IDs must be unique and cannot be local')
            seen.add(machine['id'])
            target = machine['target']
            if target.startswith('-') or any(c.isspace() or ord(c) < 32 for c in target):
                raise ValueError('invalid SSH target')
            if 'enabled' in machine and type(machine['enabled']) is not bool:
                raise ValueError('machine enabled must be a boolean')
        return config
    except (OSError, ValueError) as error:
        raise RuntimeError('Invalid herdr-usage configuration: ' + str(error)) from None
