#!/usr/bin/env python3
from __future__ import annotations

import argparse
import functools
import json
import os
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path

from openssl_tools import OpenSSLResolutionError, resolve_openssl


class DevStateError(RuntimeError):
    pass


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Prepare stable local-development runtime state.")
    parser.add_argument("--repo-dir", required=True, type=Path)
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--personal-workspace-dir", required=True, type=Path)
    parser.add_argument("--competency-trainer-dir", required=True, type=Path)
    parser.add_argument("--auth-api-dir", required=True, type=Path)
    parser.add_argument("--content-api-dir", required=True, type=Path)
    parser.add_argument("--i18n-dir", required=True, type=Path)
    parser.add_argument("--frontend-dir", required=True, type=Path)
    parser.add_argument("--backend-sdk-dir", type=Path)
    return parser.parse_args()


def ensure_directory(path: Path, mode: int = 0o700) -> None:
    if path.is_symlink():
        raise DevStateError(f"Local development directory must not be a symlink: {path}")
    if path.exists() and not path.is_dir():
        raise DevStateError(f"Local development path must be a directory: {path}")
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(mode)


def validate_checkout(path: Path, label: str, required_paths: tuple[str, ...]) -> Path:
    try:
        resolved = path.expanduser().resolve(strict=True)
    except FileNotFoundError as exc:
        raise DevStateError(f"{label} checkout could not be found: {path}") from exc
    for relative_path in required_paths:
        candidate = resolved / relative_path
        if not candidate.is_file():
            raise DevStateError(f"{label} checkout is missing {relative_path}: {resolved}")
    return resolved


def atomic_write(path: Path, value: str, mode: int = 0o600) -> None:
    ensure_directory(path.parent)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            output.write(value)
        temporary_path.chmod(mode)
        temporary_path.replace(path)
    except BaseException:
        temporary_path.unlink(missing_ok=True)
        raise


def stable_file(
    path: Path,
    factory,
    *,
    allow_empty: bool = False,
    mode: int = 0o600,
) -> str:
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise DevStateError(f"Local development value must be a regular file: {path}")
    if path.exists():
        value = path.read_text(encoding="utf-8")
        if value or allow_empty:
            path.chmod(mode)
            return value
        raise DevStateError(f"Local development value is unexpectedly empty: {path}")
    value = factory()
    if not value and not allow_empty:
        raise DevStateError(f"Generated local development value is empty: {path}")
    atomic_write(path, value, mode)
    return value


def random_token(bytes_count: int = 32) -> str:
    return secrets.token_urlsafe(bytes_count)


@functools.cache
def openssl_binary() -> Path:
    try:
        return resolve_openssl()
    except OpenSSLResolutionError as exc:
        raise DevStateError(str(exc)) from exc


def execute_openssl(
    *arguments: str,
    capture_stdout: bool = False,
    text: bool = True,
) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            [str(openssl_binary()), *arguments],
            check=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE if capture_stdout else subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=text,
        )
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.strip() or "unknown OpenSSL error"
        if isinstance(detail, bytes):
            detail = detail.decode("utf-8", errors="replace")
        raise DevStateError(f"Could not generate local development PKI: {detail}") from exc


def run_openssl(*arguments: str) -> None:
    execute_openssl(*arguments)


def validate_auth_key_pair(
    private_key: Path,
    public_key: Path,
    *,
    label: str,
    algorithm: str,
) -> None:
    details = execute_openssl(
        "pkey", "-in", str(private_key), "-text", "-noout", capture_stdout=True
    ).stdout.upper()
    expected_detail = {
        "EC_P256": "NIST CURVE: P-256",
        "ED25519": "ED25519",
    }[algorithm]
    if expected_detail not in details:
        display_algorithm = "P-256" if algorithm == "EC_P256" else "Ed25519"
        raise DevStateError(f"{label} must use {display_algorithm}.")
    private_public = execute_openssl(
        "pkey",
        "-in",
        str(private_key),
        "-pubout",
        "-outform",
        "DER",
        capture_stdout=True,
        text=False,
    ).stdout
    declared_public = execute_openssl(
        "pkey",
        "-pubin",
        "-in",
        str(public_key),
        "-outform",
        "DER",
        capture_stdout=True,
        text=False,
    ).stdout
    if private_public != declared_public:
        raise DevStateError(f"{label} does not match.")


def require_complete_group(paths: tuple[Path, ...], label: str) -> bool:
    existing = [path.exists() or path.is_symlink() for path in paths]
    if any(existing) and not all(existing):
        raise DevStateError(
            f"{label} is incomplete in local development state; remove .dev-state and its "
            "Docker volumes together before recreating it."
        )
    if all(existing):
        for path in paths:
            if path.is_symlink() or not path.is_file() or path.stat().st_size == 0:
                raise DevStateError(f"{label} contains an invalid file: {path}")
        return True
    return False


def ensure_auth_key_pair(
    secret_dir: Path,
    *,
    label: str,
    algorithm: str,
    public_key_name: str,
    mode: int = 0o600,
) -> tuple[Path, Path]:
    private_key = secret_dir / "auth_private_key"
    public_key = secret_dir / public_key_name
    if require_complete_group((private_key, public_key), label):
        validate_auth_key_pair(
            private_key,
            public_key,
            label=label,
            algorithm=algorithm,
        )
        private_key.chmod(mode)
        public_key.chmod(mode)
        return private_key, public_key

    if algorithm == "EC_P256":
        run_openssl(
            "genpkey",
            "-algorithm",
            "EC",
            "-pkeyopt",
            "ec_paramgen_curve:P-256",
            "-pkeyopt",
            "ec_param_enc:named_curve",
            "-out",
            str(private_key),
        )
    elif algorithm == "ED25519":
        run_openssl("genpkey", "-algorithm", "ED25519", "-out", str(private_key))
    else:
        raise DevStateError(f"Unsupported local development auth key algorithm: {algorithm}")
    run_openssl("pkey", "-in", str(private_key), "-pubout", "-out", str(public_key))
    private_key.chmod(mode)
    public_key.chmod(mode)
    validate_auth_key_pair(
        private_key,
        public_key,
        label=label,
        algorithm=algorithm,
    )
    return private_key, public_key




def ensure_tls(state_dir: Path) -> None:
    tls_dir = state_dir / "tls"
    ensure_directory(tls_dir, 0o755)
    root_key = tls_dir / "local-development-ca.key.pem"
    root_certificate = tls_dir / "local-development-ca.cert.pem"
    private_key = tls_dir / "privkey.pem"
    fullchain = tls_dir / "fullchain.pem"
    group = (root_key, root_certificate, private_key, fullchain)
    has_existing_hierarchy = require_complete_group(group, "Local HTTPS certificate hierarchy")
    if has_existing_hierarchy:
        run_openssl("verify", "-CAfile", str(root_certificate), str(fullchain))
        required_hostnames = (
            "alittlemore.localhost",
            "s3.localhost",
        )
        certificate_details = subprocess.run(
            [str(openssl_binary()), "x509", "-in", str(fullchain), "-noout", "-text"],
            check=False,
            capture_output=True,
            text=True,
        )
        if certificate_details.returncode == 0 and all(
            f"DNS:{hostname}" in certificate_details.stdout for hostname in required_hostnames
        ):
            return

    request = tls_dir / "server.csr.pem"
    extension = tls_dir / "server.ext"
    leaf = tls_dir / "server.cert.pem"
    if not has_existing_hierarchy:
        run_openssl(
            "genpkey",
            "-algorithm",
            "EC",
            "-pkeyopt",
            "ec_paramgen_curve:P-256",
            "-pkeyopt",
            "ec_param_enc:named_curve",
            "-out",
            str(root_key),
        )
        run_openssl(
            "req",
            "-x509",
            "-new",
            "-sha256",
            "-key",
            str(root_key),
            "-days",
            "3650",
            "-subj",
            "/CN=alittlemore.dev Local Development CA",
            "-addext",
            "basicConstraints=critical,CA:TRUE,pathlen:0",
            "-addext",
            "keyUsage=critical,keyCertSign,cRLSign",
            "-out",
            str(root_certificate),
        )
        run_openssl(
            "genpkey",
            "-algorithm",
            "EC",
            "-pkeyopt",
            "ec_paramgen_curve:P-256",
            "-pkeyopt",
            "ec_param_enc:named_curve",
            "-out",
            str(private_key),
        )
    run_openssl(
        "req",
        "-new",
        "-sha256",
        "-key",
        str(private_key),
        "-subj",
        "/CN=alittlemore.localhost",
        "-out",
        str(request),
    )
    atomic_write(
        extension,
        "basicConstraints=critical,CA:FALSE\n"
        "keyUsage=critical,digitalSignature,keyEncipherment\n"
        "extendedKeyUsage=serverAuth\n"
        "subjectAltName=DNS:alittlemore.localhost,"
        "DNS:s3.localhost\n",
    )
    run_openssl(
        "x509",
        "-req",
        "-sha256",
        "-in",
        str(request),
        "-CA",
        str(root_certificate),
        "-CAkey",
        str(root_key),
        "-set_serial",
        "1",
        "-days",
        "365",
        "-extfile",
        str(extension),
        "-out",
        str(leaf),
    )
    atomic_write(
        fullchain,
        leaf.read_text(encoding="utf-8") + root_certificate.read_text(encoding="utf-8"),
        0o644,
    )
    root_key.chmod(0o600)
    root_certificate.chmod(0o644)
    private_key.chmod(0o644)
    request.unlink(missing_ok=True)
    extension.unlink(missing_ok=True)
    leaf.unlink(missing_ok=True)
    run_openssl("verify", "-CAfile", str(root_certificate), str(fullchain))


def dotenv_value(value: str) -> str:
    return json.dumps(value.replace("$", "$$"), ensure_ascii=True)


def development_dockerfile(checkout: Path, state_dir: Path) -> Path:
    source = (checkout / "Dockerfile").read_text(encoding="utf-8")
    boundary = source.find("\nFROM ", source.find("FROM ") + 1)
    if boundary < 0 or "AS builder" not in source[:boundary]:
        raise DevStateError("Backend Dockerfile must expose a builder stage for the local SDK.")
    overlay = (
        "\nFROM builder AS sdk-development-builder\n"
        "COPY --from=backend_sdk /dist /backend-sdk-dist\n"
        "RUN uv pip install --python /project/.venv/bin/python --no-deps /backend-sdk-dist/*.whl\n"
    )
    final_stage = source[boundary:].replace("COPY --from=builder ", "COPY --from=sdk-development-builder ")
    target = state_dir / "dockerfiles" / f"{checkout.name}.Dockerfile"
    atomic_write(target, source[:boundary] + overlay + final_stage, 0o600)
    return target


def frontend_development_dockerfile(checkout: Path, state_dir: Path) -> Path:
    source = (checkout / "Dockerfile").read_text(encoding="utf-8")
    build_instruction = "RUN npm run build\n"
    if source.count(build_instruction) != 1:
        raise DevStateError("Frontend Dockerfile must expose its npm build instruction.")
    target = state_dir / "dockerfiles" / "frontend.Dockerfile"
    atomic_write(target, source.replace(build_instruction, "RUN NG_BUILD_MAX_WORKERS=1 npm run build\n"), 0o600)
    return target


def prepare(args: argparse.Namespace) -> None:
    repo_dir = args.repo_dir.expanduser().resolve(strict=True)
    personal_workspace = validate_checkout(
        args.personal_workspace_dir, "Personal Workspace", ("Dockerfile",)
    )
    competency_trainer = validate_checkout(
        args.competency_trainer_dir, "Competency Trainer", ("Dockerfile",)
    )
    auth_api = validate_checkout(args.auth_api_dir, "Auth API", ("Dockerfile",))
    content_api = validate_checkout(args.content_api_dir, "Content API", ("Dockerfile",))
    i18n = validate_checkout(args.i18n_dir, "I18n", ("Dockerfile",))
    frontend = validate_checkout(args.frontend_dir, "Frontend", ("Dockerfile",))
    state_dir = args.state_dir.expanduser().absolute()
    ensure_directory(state_dir)
    state_dir = state_dir.resolve(strict=True)

    secrets_dir = state_dir / "secrets"
    ensure_directory(secrets_dir)
    platform_secrets = secrets_dir / "platform"
    personal_secrets = secrets_dir / "personal-workspace"
    competency_secrets = secrets_dir / "competency-trainer"
    content_api_secrets = secrets_dir / "content-api"
    ensure_directory(content_api_secrets)
    stable_file(content_api_secrets / "db_password", random_token, mode=0o444)
    stable_file(content_api_secrets / "app_secret_key", lambda: random_token(48), mode=0o444)
    stable_file(content_api_secrets / "sentry_dsn", str, allow_empty=True, mode=0o444)
    i18n_secrets = secrets_dir / "i18n"
    ensure_directory(i18n_secrets)
    stable_file(i18n_secrets / "sentry_dsn", str, allow_empty=True, mode=0o444)
    auth_api_secrets = secrets_dir / "auth-api"
    for directory in (platform_secrets, personal_secrets, competency_secrets, auth_api_secrets):
        ensure_directory(directory)

    for legacy_owner_file in (
        state_dir / "credentials",
        state_dir / "owner-password",
        auth_api_secrets / "owner_init_password",
    ):
        legacy_owner_file.unlink(missing_ok=True)

    values = {
        platform_secrets / "minio_root_access_key": lambda: f"local-root-{secrets.token_hex(6)}",
        platform_secrets / "minio_root_secret_key": random_token,
        platform_secrets / "backup_minio_access_key": lambda: f"local-backup-{secrets.token_hex(6)}",
        platform_secrets / "backup_minio_secret_key": random_token,
        personal_secrets / "db_password": random_token,
        personal_secrets / "minio_access_key": lambda: f"local-personal-{secrets.token_hex(6)}",
        personal_secrets / "minio_secret_key": random_token,
        competency_secrets / "db_password": random_token,
        competency_secrets / "minio_access_key": lambda: f"local-competency-{secrets.token_hex(6)}",
        competency_secrets / "minio_secret_key": random_token,
    }
    for path, factory in values.items():
        stable_file(path, factory)
    stable_file(personal_secrets / "app_secret_key", lambda: random_token(48), mode=0o444)
    stable_file(personal_secrets / "sentry_dsn", str, allow_empty=True)
    stable_file(personal_secrets / "telegram_bot_token", str, allow_empty=True)
    stable_file(personal_secrets / "telegram_proxy_urls", lambda: "[]", allow_empty=True)
    stable_file(personal_secrets / "telegram_webhook_secret", str, allow_empty=True)
    stable_file(competency_secrets / "app_secret_key", lambda: random_token(48), mode=0o444)
    stable_file(competency_secrets / "sentry_dsn", str, allow_empty=True)
    stable_file(auth_api_secrets / "app_secret_key", lambda: random_token(48), mode=0o444)
    stable_file(auth_api_secrets / "db_password", random_token, mode=0o444)
    stable_file(
        auth_api_secrets / "minio_access_key",
        lambda: f"local-auth-api-{secrets.token_hex(6)}",
        mode=0o444,
    )
    stable_file(auth_api_secrets / "minio_secret_key", random_token, mode=0o444)
    stable_file(auth_api_secrets / "sentry_dsn", str, allow_empty=True, mode=0o444)
    stable_file(auth_api_secrets / "telegram_service_secret", random_token, mode=0o444)
    auth_api_private_key, auth_api_public_key = ensure_auth_key_pair(
        auth_api_secrets,
        label="Auth API auth key pair",
        algorithm="ED25519",
        public_key_name="auth_public_key",
        mode=0o444,
    )
    ensure_tls(state_dir)

    environment = {
        "PERSONAL_WORKSPACE_BUILD_CONTEXT": str(personal_workspace),
        "COMPETENCY_BUILD_CONTEXT": str(competency_trainer),
        "AUTH_API_BUILD_CONTEXT": str(auth_api),
        "CONTENT_API_BUILD_CONTEXT": str(content_api),
        "I18N_BUILD_CONTEXT": str(i18n),
        "COMPOSE_CONTENT_API_DB_PASSWORD_FILE": str(content_api_secrets / "db_password"),
        "COMPOSE_CONTENT_API_APP_SECRET_KEY_FILE": str(content_api_secrets / "app_secret_key"),
        "COMPOSE_CONTENT_API_SENTRY_DSN_FILE": str(content_api_secrets / "sentry_dsn"),
        "COMPOSE_I18N_SENTRY_DSN_FILE": str(i18n_secrets / "sentry_dsn"),
        "FRONTEND_BUILD_CONTEXT": str(frontend),
        "FRONTEND_DEV_DOCKERFILE": str(frontend_development_dockerfile(frontend, state_dir)),
        "NGINX_CERTS_DIR": str(state_dir / "tls"),
        "COMPOSE_MINIO_ROOT_ACCESS_KEY_FILE": str(platform_secrets / "minio_root_access_key"),
        "COMPOSE_MINIO_ROOT_SECRET_KEY_FILE": str(platform_secrets / "minio_root_secret_key"),
        "COMPOSE_BACKUP_MINIO_ACCESS_KEY_FILE": str(platform_secrets / "backup_minio_access_key"),
        "COMPOSE_BACKUP_MINIO_SECRET_KEY_FILE": str(platform_secrets / "backup_minio_secret_key"),
        "COMPOSE_PERSONAL_WORKSPACE_APP_SECRET_KEY_FILE": str(personal_secrets / "app_secret_key"),
        "COMPOSE_PERSONAL_WORKSPACE_DB_PASSWORD_FILE": str(personal_secrets / "db_password"),
        "COMPOSE_PERSONAL_WORKSPACE_MINIO_ACCESS_KEY_FILE": str(personal_secrets / "minio_access_key"),
        "COMPOSE_PERSONAL_WORKSPACE_MINIO_SECRET_KEY_FILE": str(personal_secrets / "minio_secret_key"),
        "COMPOSE_PERSONAL_WORKSPACE_SENTRY_DSN_FILE": str(personal_secrets / "sentry_dsn"),
        "COMPOSE_PERSONAL_WORKSPACE_TELEGRAM_BOT_TOKEN_FILE": str(personal_secrets / "telegram_bot_token"),
        "COMPOSE_PERSONAL_WORKSPACE_TELEGRAM_PROXY_URLS_FILE": str(personal_secrets / "telegram_proxy_urls"),
        "COMPOSE_PERSONAL_WORKSPACE_TELEGRAM_SERVICE_SECRET_FILE": str(auth_api_secrets / "telegram_service_secret"),
        "COMPOSE_PERSONAL_WORKSPACE_TELEGRAM_WEBHOOK_SECRET_FILE": str(personal_secrets / "telegram_webhook_secret"),
        "COMPOSE_COMPETENCY_APP_SECRET_KEY_FILE": str(competency_secrets / "app_secret_key"),
        "COMPOSE_COMPETENCY_DB_PASSWORD_FILE": str(competency_secrets / "db_password"),
        "COMPOSE_COMPETENCY_MINIO_ACCESS_KEY_FILE": str(competency_secrets / "minio_access_key"),
        "COMPOSE_COMPETENCY_MINIO_SECRET_KEY_FILE": str(competency_secrets / "minio_secret_key"),
        "COMPOSE_COMPETENCY_SENTRY_DSN_FILE": str(competency_secrets / "sentry_dsn"),
        "COMPOSE_AUTH_API_APP_SECRET_KEY_FILE": str(auth_api_secrets / "app_secret_key"),
        "COMPOSE_AUTH_API_TELEGRAM_SERVICE_SECRET_FILE": str(auth_api_secrets / "telegram_service_secret"),
        "COMPOSE_AUTH_API_AUTH_PRIVATE_KEY_FILE": str(auth_api_private_key),
        "COMPOSE_AUTH_API_AUTH_PUBLIC_KEY_FILE": str(auth_api_public_key),
        "COMPOSE_AUTH_API_DB_PASSWORD_FILE": str(auth_api_secrets / "db_password"),
        "COMPOSE_AUTH_API_MINIO_ACCESS_KEY_FILE": str(auth_api_secrets / "minio_access_key"),
        "COMPOSE_AUTH_API_MINIO_SECRET_KEY_FILE": str(auth_api_secrets / "minio_secret_key"),
        "COMPOSE_AUTH_API_SENTRY_DSN_FILE": str(auth_api_secrets / "sentry_dsn"),
    }
    # Compose bind-mounts file secrets as-is. Stage readable mounts inside a
    # private directory without changing permissions on the owner's source files.
    for name, value in environment.items():
        if name.startswith("COMPOSE_") and name.endswith("_FILE"):
            source = Path(value)
            if source.stat().st_mode & 0o004:
                continue
            target = state_dir / "compose-secrets" / name
            atomic_write(target, source.read_text(encoding="utf-8"), mode=0o444)
            environment[name] = str(target)

    if args.backend_sdk_dir is not None:
        backend_sdk = validate_checkout(args.backend_sdk_dir, "Backend SDK", ("pyproject.toml",))
        wheels = list((backend_sdk / "dist").glob("*.whl"))
        if len(wheels) != 1:
            raise DevStateError("Build exactly one local backend SDK wheel with make build.")
        environment["BACKEND_SDK_BUILD_CONTEXT"] = str(backend_sdk)
        for service, checkout in (
            ("PERSONAL_WORKSPACE", personal_workspace),
            ("COMPETENCY_TRAINER", competency_trainer),
            ("AUTH_API", auth_api),
        ):
            environment[f"{service}_DEV_DOCKERFILE"] = str(development_dockerfile(checkout, state_dir))

    backup_config_dir = state_dir / "backup/config"
    backup_recovery_dir = state_dir / "backup/recovery"
    ensure_directory(backup_config_dir, mode=0o755)
    ensure_directory(backup_recovery_dir, mode=0o755)
    sources = json.loads((repo_dir / "infra/backup/sources.json").read_text())
    recovery_paths = []
    for service in ("platform", "personal-workspace", "competency-trainer", "auth-api", "content-api", "i18n"):
        relative = f"config/{service}/development.env"
        target = backup_recovery_dir / relative
        ensure_directory(target.parent, mode=0o755)
        atomic_write(target, (repo_dir / relative).read_text(), mode=0o444)
        recovery_paths.append(relative)
    for source in sources["sources"]:
        if source["type"] == "config":
            source["paths"] = recovery_paths
    atomic_write(backup_config_dir / "sources.json", json.dumps(sources), mode=0o444)
    atomic_write(backup_config_dir / "destinations.json", (repo_dir / "config/platform/backup.destinations.json").read_text(), mode=0o444)
    environment.update(BACKUP_DEV_CONFIG_DIR=str(backup_config_dir), BACKUP_DEV_RECOVERY_DIR=str(backup_recovery_dir), BACKUP_METADATA_DIR=str(state_dir / "backup/metadata"))

    compose_environment = "".join(
        f"{name}={dotenv_value(value)}\n" for name, value in sorted(environment.items())
    )
    atomic_write(state_dir / "compose.env", compose_environment)
    if repo_dir == state_dir or repo_dir in state_dir.parents:
        relative_state = state_dir.relative_to(repo_dir)
        print(f"Local development state is ready in {relative_state}.")
    else:
        print(f"Local development state is ready in {state_dir}.")


def main() -> int:
    try:
        prepare(parse_args())
    except (DevStateError, OSError) as exc:
        print(f"prepare_dev_state.py: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
