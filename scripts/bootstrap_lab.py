"""Prepare private local configuration; never start Docker or print credentials.

Run from the repository root with ``python scripts/bootstrap_lab.py prepare``.
Key provisioning is a separate, explicit action after the gateway is running.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import tempfile
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from assistant_lab.config import ConfigError, load_env


class SetupError(ValueError):
    """Safe user-facing error containing no secret values or response bodies."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _check_file(path: Path) -> None:
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & 0x400 or info.st_size > 65_536):
        raise SetupError("Configuration must be a regular private file without links.")


def _write_new(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
        stream.write(text)


def _replace_private(path: Path, text: str) -> None:
    _check_file(path)
    fd, temporary = tempfile.mkstemp(prefix=".bootstrap-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _dump_env(values: dict[str, str]) -> str:
    # Generated values avoid Compose interpolation and shell/dotenv escaping.
    if any(not re.fullmatch(r"[A-Z][A-Z0-9_]*", key)
           or any(c in value for c in "\r\n\x00$'\"") for key, value in values.items()):
        raise SetupError("Configuration contains unsupported characters.")
    return "# Private generated configuration. Do not commit or paste into chat.\n" + "".join(
        f"{key}={value}\n" for key, value in values.items()
    )


def _read_env(path: Path) -> dict[str, str]:
    _check_file(path)
    values = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if "=" not in line:
            raise SetupError("Generated configuration is invalid.")
        key, value = line.split("=", 1)
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*", key):
            raise SetupError("Generated configuration is invalid.")
        values[key] = value
    return values


def _model_id(value: str) -> str:
    if not value or len(value) > 512 or not re.fullmatch(r"[A-Za-z0-9._:/@+\-]+", value):
        raise SetupError("Provide the exact backend model ID using --model.")
    return value


def _port(value: int) -> int:
    if type(value) is not int or not 1 <= value <= 65535:
        raise SetupError("Port must be between 1 and 65535.")
    return value


def container_base_url(value: str) -> str:
    try:
        parts = urlsplit(value.strip())
        port = parts.port
        if (parts.scheme not in {"http", "https"} or not parts.hostname
                or parts.username is not None or parts.password is not None
                or parts.query or parts.fragment or parts.path.rstrip("/") not in {"", "/v1"}
                or port == 0):
            raise ValueError()
        host = parts.hostname
        if host in {"localhost", "127.0.0.1", "::1"}:
            host = "host.docker.internal"
        authority = f"[{host}]" if ":" in host else host
        if port is not None:
            authority += f":{port}"
        result = urlunsplit((parts.scheme, authority, "/v1", "", ""))
        if any(c in result for c in "\r\n\x00$'\" "):
            raise ValueError()
        return result
    except ValueError:
        raise SetupError("Provide a valid container-to-backend base URL ending in /v1.") from None


def proxy_config(embeddings: bool) -> dict:
    models = [{
        "model_name": "assistant-local",
        "litellm_params": {
            "model": "os.environ/LITELLM_UPSTREAM_CHAT_MODEL",
            "api_base": "os.environ/UNSLOTH_API_BASE",
            "api_key": "os.environ/UNSLOTH_API_KEY",
        },
        # Local hardware time is not a paid-provider invoice. Token quotas live in the app.
        "model_info": {"mode": "chat", "input_cost_per_token": 0, "output_cost_per_token": 0},
    }]
    if embeddings:
        models.append({
            "model_name": "assistant-embedding",
            "litellm_params": {
                "model": "os.environ/EMBEDDING_UPSTREAM_MODEL",
                "api_base": "os.environ/EMBEDDING_API_BASE",
                "api_key": "os.environ/EMBEDDING_API_KEY",
            },
            "model_info": {"mode": "embedding", "input_cost_per_token": 0, "output_cost_per_token": 0},
        })
    return {
        "model_list": models,
        "litellm_settings": {"turn_off_message_logging": True, "set_verbose": False,
                             "request_timeout": 120},
        "general_settings": {
            "master_key": "os.environ/LITELLM_MASTER_KEY",
            "database_url": "os.environ/DATABASE_URL",
            "store_prompts_in_spend_logs": False,
            "disable_spend_logs": False,
            "disable_master_key_return": True,
            "fail_closed_budget_enforcement": True,
            "database_connection_pool_limit": 5,
            "proxy_batch_write_at": 1,
        },
    }


def prepare(root: Path, *, source_env: Path | None = None, model: str | None = None,
            upstream_base_url: str | None = None, postgres_port: int = 5434,
            gateway_port: int = 4000, embedding_model: str | None = None,
            embedding_base_url: str | None = None, context_tokens: int = 8192) -> bool:
    deploy = root / "deploy"
    deploy.mkdir(exist_ok=True)
    if deploy.is_symlink() or getattr(deploy.stat(), "st_file_attributes", 0) & 0x400:
        raise SetupError("Deployment directory must not be a link.")
    generated = [deploy / ".env", deploy / "assistant.env", deploy / "litellm.config.json"]
    present = [os.path.lexists(p) for p in generated]
    if any(present):
        if not all(present):
            raise SetupError("Partial setup exists; preserve its secrets and recover configuration manually.")
        for path in generated:
            _check_file(path)
        return False
    existing = load_env(source_env or root / ".env")
    if type(context_tokens) is not int or not 2048 <= context_tokens <= 1_000_000:
        raise SetupError("Context tokens must be between 2048 and 1000000 and match the backend.")
    # Backend auth is copied only into private gateway configuration, never the app profile.
    selected_model = _model_id(model or existing.get("ASSISTANT_MODEL", ""))
    upstream = container_base_url(upstream_base_url or existing.get("ASSISTANT_BASE_URL", "http://127.0.0.1:8888/v1"))
    if bool(embedding_model) != bool(embedding_base_url):
        raise SetupError("Embedding model and base URL must be configured together.")
    selected_embedding = _model_id(embedding_model) if embedding_model else ""
    embedding_base = container_base_url(embedding_base_url) if embedding_base_url else ""
    postgres_port, gateway_port = _port(postgres_port), _port(gateway_port)
    if postgres_port == gateway_port:
        raise SetupError("PostgreSQL and gateway require different host ports.")
    admin_password, gateway_password, app_password = [secrets.token_hex(32) for _ in range(3)]
    deployment = {
        "POSTGRES_PASSWORD": admin_password,
        "LITELLM_DB_PASSWORD": gateway_password,
        "ASSISTANT_DB_PASSWORD": app_password,
        "LITELLM_DATABASE_URL": f"postgresql://litellm:{gateway_password}@postgres:5432/litellm",
        "LITELLM_MASTER_KEY": "sk-" + secrets.token_hex(32),
        "LITELLM_SALT_KEY": secrets.token_hex(32),
        "UNSLOTH_MODEL": selected_model,
        "LITELLM_UPSTREAM_CHAT_MODEL": "openai/" + selected_model,
        "UNSLOTH_API_BASE": upstream,
        "UNSLOTH_API_KEY": existing.get("ASSISTANT_API_KEY") or "local-not-secret",
        "EMBEDDING_API_BASE": embedding_base,
        "EMBEDDING_UPSTREAM_MODEL": "openai/" + selected_embedding if selected_embedding else "",
        "EMBEDDING_API_KEY": "local-not-secret",
        "ASSISTANT_POSTGRES_PORT": str(postgres_port),
        "ASSISTANT_GATEWAY_PORT": str(gateway_port),
    }
    application = {
        "ASSISTANT_GATEWAY_URL": f"http://127.0.0.1:{gateway_port}/v1",
        "ASSISTANT_MODEL": "assistant-local",
        "ASSISTANT_API_KEY": "",
        "ASSISTANT_DATABASE_URL": f"postgresql://assistant:{app_password}@127.0.0.1:{postgres_port}/assistant",
        "ASSISTANT_EMBEDDING_MODEL": "assistant-embedding" if selected_embedding else "",
        "ASSISTANT_CONTEXT_TOKENS": str(context_tokens),
        "ASSISTANT_MAX_TOKENS": "1024",
        "ASSISTANT_READ_BUDGET": "4096",
    }
    texts = [_dump_env(deployment), _dump_env(application),
             json.dumps(proxy_config(bool(selected_embedding)), ensure_ascii=False, indent=2) + "\n"]
    for path, text in zip(generated, texts):
        _write_new(path, text)
    return True


def _request_json(url: str, key: str, body: dict | None) -> dict:
    request = Request(url, data=json.dumps(body).encode("utf-8") if body is not None else None, headers={
        "Authorization": "Bearer " + key, "Content-Type": "application/json",
    })
    try:
        with build_opener(ProxyHandler({}), _NoRedirect()).open(request, timeout=30) as response:
            raw = response.read(65_537)
        if len(raw) > 65_536:
            raise ValueError()
        value = json.loads(raw.decode("utf-8"))
        if not isinstance(value, dict):
            raise ValueError()
        return value
    except HTTPError as error:
        status = error.code
        error.close()
        raise SetupError(f"Gateway returned HTTP {status}; response body is suppressed.") from None
    except (URLError, OSError, UnicodeError, ValueError):
        raise SetupError("Gateway is unavailable or returned invalid data; no runtime fallback is allowed.") from None


def configure_embedding(root: Path, *, model: str, base_url: str, identity: str,
                        profile: str = "raw", api_key_env: str | None = None,
                        use_unsloth_key: bool = False) -> bool:
    """Change only the embedding route in an already prepared private setup.

    No services or network calls. Restart the gateway, then provision-key to
    reconcile the existing runtime key's exact allowed aliases.
    """
    model, base = _model_id(model), container_base_url(base_url)
    if (not isinstance(identity, str) or not re.fullmatch(r"[A-Za-z0-9._:/@+\-]{1,256}", identity)
            or profile not in {"raw", "embeddinggemma2"}):
        raise SetupError("Provide a stable embedding identity and a supported prompt profile.")
    if api_key_env is not None and (not isinstance(api_key_env, str)
                                  or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,127}", api_key_env)):
        raise SetupError("Provide an environment variable name for the backend credential.")
    if api_key_env and use_unsloth_key:
        raise SetupError("Choose one embedding credential source.")
    deploy = root / "deploy"
    for component in [*reversed(deploy.parents), deploy]:
        info = component.lstat()
        if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400 or stat.S_ISLNK(info.st_mode):
            raise SetupError("Deployment directory must not contain links.")
    env_path, app_path, config_path = deploy / ".env", deploy / "assistant.env", deploy / "litellm.config.json"
    deployment, application = _read_env(env_path), _read_env(app_path)
    _check_file(config_path)
    try:
        config = json.loads(config_path.read_text(encoding="utf-8-sig"))
        models = config["model_list"]
        if (not isinstance(config, dict) or not isinstance(models, list)
                or not all(isinstance(row, dict) and isinstance(row.get("model_name"), str) for row in models)
                or len([row for row in models if row["model_name"] == "assistant-embedding"]) > 1
                or not any(row["model_name"] == "assistant-local" for row in models)):
            raise ValueError()
    except (OSError, UnicodeError, KeyError, TypeError, ValueError):
        raise SetupError("Existing gateway model configuration is invalid; no files changed.") from None
    if api_key_env:
        backend_key = os.environ.get(api_key_env, "")
        if not backend_key:
            raise SetupError("Embedding credential environment variable is empty.")
    elif use_unsloth_key:
        backend_key = deployment.get("UNSLOTH_API_KEY", "")
        if not backend_key:
            raise SetupError("Existing Unsloth credential is missing.")
    elif deployment.get("EMBEDDING_API_BASE") == base:
        backend_key = deployment.get("EMBEDDING_API_KEY") or "local-not-secret"
    else:
        # Never forward a previous backend's secret to a different address.
        backend_key = "local-not-secret"
    deployment.update(EMBEDDING_API_BASE=base, EMBEDDING_UPSTREAM_MODEL="openai/" + model,
                      EMBEDDING_API_KEY=backend_key)
    application.update(ASSISTANT_EMBEDDING_MODEL="assistant-embedding", ASSISTANT_EMBEDDING_ID=identity,
                       ASSISTANT_EMBEDDING_PROFILE=profile)
    route = proxy_config(True)["model_list"][1]
    config["model_list"] = [route if row["model_name"] == "assistant-embedding" else row for row in models]
    if not any(row["model_name"] == "assistant-embedding" for row in models):
        config["model_list"].append(route)
    changes = [(env_path, _dump_env(deployment)), (config_path, json.dumps(config, ensure_ascii=False, indent=2) + "\n"),
               (app_path, _dump_env(application))]
    if any(len(text.encode("utf-8")) > 65_536 for _, text in changes):
        raise SetupError("Updated private configuration exceeds its size limit; no files changed.")
    # Validate/serialize all three before the first write. Each replace is
    # atomic, but the group is not a filesystem transaction. A rerun repairs
    # a partially completed update without rotating any credential.
    changed = False
    for path, text in changes:
        if path.read_text(encoding="utf-8-sig") != text:
            _replace_private(path, text)
            changed = True
    return changed


def _management_parts(base: str):
    parts = urlsplit(base)
    try:
        if (parts.scheme != "http" or parts.hostname not in {"127.0.0.1", "localhost", "::1"}
                or parts.path != "/v1" or parts.username is not None or parts.password is not None
                or parts.query or parts.fragment or parts.port == 0):
            raise ValueError()
    except ValueError:
        raise SetupError("Key provisioning requires the configured loopback gateway endpoint.") from None
    return parts


def _sync_key_models(base: str, master: str, current: str, models: list[str], requester) -> bool:
    # LiteLLM accepts the SHA-256 token hash for key/info. Never put the raw
    # runtime key into a URL, access log or error message.
    parts = _management_parts(base)
    digest = hashlib.sha256(current.encode("utf-8")).hexdigest()
    info_url = urlunsplit((parts.scheme, parts.netloc, "/key/info", "key=" + digest, ""))

    def scope():
        response = requester(info_url, master, None)
        info = response.get("info") if isinstance(response, dict) else None
        allowed = info.get("models") if isinstance(info, dict) else None
        if (not isinstance(allowed, list) or not allowed
                or not all(isinstance(item, str) for item in allowed) or len(set(allowed)) != len(allowed)
                or not set(allowed) <= {"assistant-local", "assistant-embedding"}):
            raise SetupError("Runtime key has an unexpected model scope; verify it manually.")
        return set(allowed)

    if scope() == set(models):
        return False
    requester(urlunsplit((parts.scheme, parts.netloc, "/key/update", "", "")), master,
              {"key": current, "models": models})
    if scope() != set(models):
        raise SetupError("Gateway did not confirm the runtime key model scope.")
    return True


def provision_key(root: Path, *, request_json=None) -> bool:
    deployment = _read_env(root / "deploy" / ".env")
    app_path = root / "deploy" / "assistant.env"
    application = _read_env(app_path)
    master = deployment.get("LITELLM_MASTER_KEY", "")
    if not master.startswith("sk-") or len(master) < 40:
        raise SetupError("Gateway management credential is missing or invalid.")
    current = application.get("ASSISTANT_API_KEY", "")
    requester = _request_json if request_json is None else request_json
    if current:
        if secrets.compare_digest(current, master):
            raise SetupError("Application must not use the management credential.")
        if application.get("ASSISTANT_EMBEDDING_MODEL"):
            return _sync_key_models(application.get("ASSISTANT_GATEWAY_URL", ""), master, current,
                                    ["assistant-local", "assistant-embedding"], requester)
        return False
    base = application.get("ASSISTANT_GATEWAY_URL", "")
    parts = _management_parts(base)
    models = ["assistant-local"]
    if application.get("ASSISTANT_EMBEDDING_MODEL"):
        models.append("assistant-embedding")
    response = requester(urlunsplit((parts.scheme, parts.netloc, "/key/generate", "", "")), master, {
        "key_alias": "assistant-runtime",
        "models": models,
        "max_budget": 1.0,
        "budget_duration": "30d",
        "rpm_limit": 20,
        "tpm_limit": 60000,
        "metadata": {"store_prompts_in_spend_logs": False},
    })
    key = response.get("key")
    if (not isinstance(key, str) or not re.fullmatch(r"sk-[A-Za-z0-9_\-]{20,}", key)
            or secrets.compare_digest(key, master)):
        raise SetupError("Gateway did not return a valid scoped runtime key.")
    application["ASSISTANT_API_KEY"] = key
    _replace_private(app_path, _dump_env(application))
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    prep = sub.add_parser("prepare", help="Generate local private configuration without starting services")
    prep.add_argument("--source-env", type=Path)
    prep.add_argument("--model")
    prep.add_argument("--upstream-base-url")
    prep.add_argument("--postgres-port", type=int, default=5434)
    prep.add_argument("--gateway-port", type=int, default=4000)
    prep.add_argument("--embedding-model")
    prep.add_argument("--embedding-base-url")
    prep.add_argument("--context-tokens", type=int, default=8192)
    sub.add_parser("provision-key", help="Create a scoped key using the running local gateway")
    embed = sub.add_parser("configure-embedding", help="Add/update an embedding route without rotating existing credentials")
    embed.add_argument("--model", required=True)
    embed.add_argument("--base-url", required=True)
    embed.add_argument("--identity", required=True, help="Stable model revision + prompt-profile identity for vector isolation")
    embed.add_argument("--profile", choices=("raw", "embeddinggemma2"), default="raw")
    auth = embed.add_mutually_exclusive_group()
    auth.add_argument("--api-key-env", help="Name of a process environment variable; never pass a key value")
    auth.add_argument("--use-unsloth-key", action="store_true", help="Explicitly reuse existing private Unsloth backend auth")
    args = parser.parse_args(argv)
    try:
        if args.action == "prepare":
            changed = prepare(ROOT, source_env=args.source_env, model=args.model,
                              upstream_base_url=args.upstream_base_url,
                              postgres_port=args.postgres_port, gateway_port=args.gateway_port,
                              embedding_model=args.embedding_model,
                              embedding_base_url=args.embedding_base_url, context_tokens=args.context_tokens)
            print("OK: private deployment configuration created." if changed else
                  "OK: existing deployment configuration preserved; no files changed.")
            print("No services started. Application key stays empty until provision-key succeeds.")
            print("Container-to-Windows backend connectivity must be checked explicitly.")
        elif args.action == "configure-embedding":
            changed = configure_embedding(ROOT, model=args.model, base_url=args.base_url, identity=args.identity,
                                           profile=args.profile, api_key_env=args.api_key_env,
                                           use_unsloth_key=args.use_unsloth_key)
            print("OK: embedding route configured." if changed else "OK: embedding configuration already matches.")
            print("Restart the gateway, then run provision-key to synchronize its existing runtime key.")
            print("No services started; credentials and chat settings were preserved.")
        else:
            changed = provision_key(ROOT)
            print("OK: scoped runtime key installed or its allowed model aliases synchronized." if changed else
                  "OK: runtime key already matches; no files changed.")
    except (SetupError, ConfigError) as error:
        print("FAIL: " + str(error), file=sys.stderr)
        return 2
    except Exception:
        print("FAIL: local setup failed; secret values and raw exceptions are suppressed.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
