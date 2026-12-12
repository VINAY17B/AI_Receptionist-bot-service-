"""Environment variables: the dev service names them all with a DEV_ prefix, production without one."""
import os


def _prefix():
    # one prefix for the whole process, so dev never picks up a production value
    return "DEV_" if os.environ.get("DEV_SUPABASE_URL") else ""


def env(name, default=None):
    return os.environ.get(_prefix() + name, default)


def env_required(name):
    return os.environ[_prefix() + name]
