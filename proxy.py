import asyncio
import contextlib
import json
import os
import re
import socket
import ssl
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, AsyncIterator

import httpx
from fastapi import FastAPI, Header, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse

ROUTERAI_BASE_URL = os.getenv("ROUTERAI_BASE_URL", "https://routerai.ru/api/v1").rstrip("/")
DEFAULT_MODEL_PREFIX = os.getenv("ROUTERAI_MODEL_PREFIX", "google/")
REQUEST_TIMEOUT = float(os.getenv("ROUTERAI_TIMEOUT", "120"))
# Генерация изображений (особенно layers/8K) может занимать минуты.
IMAGE_TIMEOUT = float(os.getenv("ROUTERAI_IMAGE_TIMEOUT", "600"))
ROUTERAI_API_KEY = (os.getenv("ROUTERAI_API_KEY") or "").strip() or None
# Клиентский ключ (X-Goog-Api-Key / ?key= / Authorization) используется, только если
# включён ALLOW_CLIENT_TOKEN или не задан серверный ROUTERAI_API_KEY.
ALLOW_CLIENT_TOKEN = os.getenv("ROUTERAI_ALLOW_CLIENT_TOKEN", "false").lower() in ("1", "true", "yes", "on")

# Только реально существующие у RouterAI модели + алиасы для старых имён AI Studio.
DEFAULT_MODEL_MAP: dict[str, str] = {
    "gemini-2.5-flash": "~google/gemini-flash-latest",
    "gemini-2.5-pro": "~google/gemini-pro-latest",
    "gemini-flash-latest": "~google/gemini-flash-latest",
    # Алиас ~google/gemini-flash-lite-latest есть в /models RouterAI, но в chat/completions не работает;
    # 2.5-flash-lite отдаёт ошибку 503 в стриме, поэтому используем актуальную 3.5-flash-lite.
    "gemini-flash-lite-latest": "google/gemini-3.5-flash-lite",
    "gemini-pro-latest": "~google/gemini-pro-latest",
    "gemini-3.5-flash": "google/gemini-3.5-flash",
    "gemini-3.8-flash": "google/gemini-3.8-flash",
    "gemini-3.1-pro-preview": "google/gemini-3.1-pro-preview",
    # Vision-модель Gemini 4 Hydrogen.
    "gemini-4-hydrogen": "google/gemini-4-hydrogen",
    # Модели генерации изображений (Nano Banana).
    "gemini-nano-banana-3": "google/gemini-nano-banana-3",
    "gemini-nano-banana-2.1": "google/gemini-nano-banana-2.1",
    "nano-banana-pro-preview": "google/gemini-3-pro-image-preview",
    "gemini-3-pro-image": "google/gemini-3-pro-image",
    "gemini-3-pro-image-preview": "google/gemini-3-pro-image-preview",
    "gemini-3.1-flash-image": "google/gemini-3.1-flash-image",
    "gemini-3.1-flash-image-preview": "google/gemini-3.1-flash-image-preview",
    "gemini-3.1-flash-lite-image": "google/gemini-3.1-flash-lite-image",
    "gemini-2.5-flash-image": "google/gemini-2.5-flash-image",
}


def load_model_map() -> dict[str, str]:
    raw = os.getenv("ROUTERAI_MODEL_MAP")
    if not raw:
        return dict(DEFAULT_MODEL_MAP)
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("ROUTERAI_MODEL_MAP must be a JSON object")
    merged = dict(DEFAULT_MODEL_MAP)
    for k, v in parsed.items():
        if isinstance(k, str) and isinstance(v, str):
            merged[k.removeprefix("models/").strip()] = v.strip()
    return merged


MODEL_MAP = load_model_map()

app = FastAPI(title="Gemini-to-RouterAI Proxy")

PUBLIC_PORT = int(os.getenv("PORT", "8080"))
FORWARD_TIMEOUT = float(os.getenv("PROXY_FORWARD_TIMEOUT", "60"))
_INTERCEPT_HOSTS_RAW = os.getenv("PROXY_INTERCEPT_HOSTS")
if _INTERCEPT_HOSTS_RAW is None:
    _INTERCEPT_HOSTS_RAW = "generativelanguage.googleapis.com"
INTERCEPT_HOSTS = {
    h.strip().lower() for h in _INTERCEPT_HOSTS_RAW.split(",") if h.strip()
}
PROXY_CA_DIR = Path(os.getenv("PROXY_CA_DIR") or (Path.home() / ".aistudio_proxy"))
_HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "proxy-connection",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}
_LOCAL_HOSTNAMES = {"127.0.0.1", "localhost", "::1", "testserver"}


def _parse_host_port(host_header: str, default_port: int = 80) -> tuple[str, int]:
    host = (host_header or "").strip()
    if host.startswith("["):
        end = host.find("]")
        if end != -1:
            hostname = host[1:end].lower()
            rest = host[end + 1 :]
            if rest.startswith(":") and rest[1:].isdigit():
                return hostname, int(rest[1:])
            return hostname, default_port
    if host.count(":") == 1:
        hostname, port_s = host.rsplit(":", 1)
        if port_s.isdigit():
            return hostname.strip().lower(), int(port_s)
    return host.lower(), default_port


def _is_self_host(host_header: str) -> bool:
    hostname, port = _parse_host_port(host_header, PUBLIC_PORT)
    if hostname in INTERCEPT_HOSTS:
        return True
    return hostname in _LOCAL_HOSTNAMES and port == PUBLIC_PORT


def _prepare_intercept_tls() -> ssl.SSLContext | None:
    """Локальный CA и сертификат для HTTPS-перехвата Gemini-хостов."""
    if not INTERCEPT_HOSTS:
        return None
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
    except ImportError:
        print(
            "HTTPS-перехват Gemini отключён: установите cryptography (pip install cryptography).",
            flush=True,
        )
        return None

    PROXY_CA_DIR.mkdir(parents=True, exist_ok=True)
    ca_key_path = PROXY_CA_DIR / "ca.key"
    ca_cert_path = PROXY_CA_DIR / "ca.pem"
    server_key_path = PROXY_CA_DIR / "server.key"
    server_cert_path = PROXY_CA_DIR / "server.pem"
    now = datetime.now(timezone.utc)

    if not (ca_key_path.exists() and ca_cert_path.exists()):
        ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        ca_name = x509.Name(
            [x509.NameAttribute(NameOID.COMMON_NAME, "aistudio_proxy Local CA")]
        )
        ca_cert = (
            x509.CertificateBuilder()
            .subject_name(ca_name)
            .issuer_name(ca_name)
            .public_key(ca_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=3650))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()),
                critical=False,
            )
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=True,
                    crl_sign=True,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .sign(ca_key, hashes.SHA256())
        )
        ca_key_path.write_bytes(
            ca_key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        ca_cert_path.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    else:
        ca_key = serialization.load_pem_private_key(ca_key_path.read_bytes(), password=None)
        ca_cert = x509.load_pem_x509_certificate(ca_cert_path.read_bytes())

    need_leaf = not (server_key_path.exists() and server_cert_path.exists())
    if not need_leaf:
        try:
            old_cert = x509.load_pem_x509_certificate(server_cert_path.read_bytes())
            san = old_cert.extensions.get_extension_for_class(
                x509.SubjectAlternativeName
            ).value.get_values_for_type(x509.DNSName)
            if not INTERCEPT_HOSTS.issubset(set(san)):
                need_leaf = True
        except Exception:
            need_leaf = True

    if need_leaf:
        leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        hosts = sorted(INTERCEPT_HOSTS)
        leaf_cert = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hosts[0])]))
            .issuer_name(ca_cert.subject)
            .public_key(leaf_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=825))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(leaf_key.public_key()),
                critical=False,
            )
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
                critical=False,
            )
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True,
                    content_commitment=False,
                    key_encipherment=True,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=False,
                    crl_sign=False,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .add_extension(
                x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
            )
            .add_extension(
                x509.SubjectAlternativeName([x509.DNSName(h) for h in hosts]),
                critical=False,
            )
            .sign(ca_key, hashes.SHA256())
        )
        server_key_path.write_bytes(
            leaf_key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        server_cert_path.write_bytes(leaf_cert.public_bytes(serialization.Encoding.PEM))

    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(str(server_cert_path), str(server_key_path))
    print(
        f"HTTPS-перехват включён для: {', '.join(sorted(INTERCEPT_HOSTS))}; "
        f"CA-сертификат: {ca_cert_path}",
        flush=True,
    )
    return ctx


def _external_target_url(request: Request) -> str | None:
    """URL стороннего сайта для запроса, пришедшего через HTTP-прокси."""
    host = request.headers.get("host")
    if not host or _is_self_host(host):
        return None
    raw_path = request.scope.get("raw_path")
    if isinstance(raw_path, bytes) and raw_path:
        path = raw_path.decode("latin-1")
    else:
        path = request.url.path or "/"
    if not path.startswith("/"):
        path = "/" + path
    query = request.scope.get("query_string") or b""
    url = f"http://{host.strip()}{path}"
    if query:
        url += "?" + query.decode("latin-1")
    return url


async def _forward_http_request(request: Request, url: str) -> Any:
    headers = [
        (k, v)
        for k, v in request.headers.items()
        if k.lower() not in _HOP_BY_HOP_HEADERS and k.lower() != "host"
    ]
    body = await request.body()
    client = httpx.AsyncClient(
        trust_env=False,
        follow_redirects=False,
        timeout=httpx.Timeout(FORWARD_TIMEOUT, connect=15.0),
    )
    try:
        upstream_req = client.build_request(request.method, url, headers=headers, content=body)
        upstream_resp = await client.send(upstream_req, stream=True)
    except httpx.HTTPError as exc:
        await client.aclose()
        return PlainTextResponse(f"Bad Gateway: {exc}", status_code=502)

    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in upstream_resp.headers.multi_items()
        if k.lower() not in _HOP_BY_HOP_HEADERS
    ]

    async def relay_body() -> AsyncIterator[bytes]:
        try:
            async for chunk in upstream_resp.aiter_raw():
                if chunk:
                    yield chunk
        finally:
            await upstream_resp.aclose()
            await client.aclose()

    response = StreamingResponse(relay_body(), status_code=upstream_resp.status_code)
    response.raw_headers = raw_headers
    return response


@app.middleware("http")
async def forward_external_requests(request: Request, call_next: Any) -> Any:
    target_url = _external_target_url(request)
    if target_url is None:
        return await call_next(request)
    return await _forward_http_request(request, target_url)


def extract_token(
    x_goog_api_key: str | None,
    authorization: str | None,
    key_param: str | None,
) -> str | None:
    client_token: str | None = None
    if x_goog_api_key and x_goog_api_key.strip():
        client_token = x_goog_api_key.strip()
    elif key_param and key_param.strip():
        client_token = key_param.strip()
    elif authorization and authorization.lower().startswith("bearer "):
        token = authorization.split(" ", 1)[1].strip()
        if token:
            client_token = token

    if ALLOW_CLIENT_TOKEN and client_token:
        return client_token
    # Серверный ключ приоритетнее клиентского: клиент (например, AI Studio/Gemini SDK)
    # может прислать свой Google-ключ AIza..., который RouterAI не примет.
    return ROUTERAI_API_KEY or client_token


def resolve_model_name(raw_model: str) -> str:
    clean = raw_model.removeprefix("models/").strip()
    if clean in MODEL_MAP:
        return MODEL_MAP[clean]
    if clean.startswith("~"):
        # Алиасы RouterAI вида ~google/gemini-flash-latest не префиксуются
        return clean
    if "/" not in clean and DEFAULT_MODEL_PREFIX:
        return f"{DEFAULT_MODEL_PREFIX}{clean}"
    return clean


def _sanitize_schema(schema: Any) -> Any:
    if isinstance(schema, dict):
        out: dict[str, Any] = {}
        for k, v in schema.items():
            if k == "propertyOrdering":
                # Gemini-специфичный ключ, не входящий в JSON Schema
                continue
            if k == "nullable":
                continue
            if k == "type" and isinstance(v, str):
                out[k] = v.lower()
            else:
                out[k] = _sanitize_schema(v)
        if schema.get("nullable") is True and isinstance(out.get("type"), str):
            out["type"] = [out["type"], "null"]
        return out
    if isinstance(schema, list):
        return [_sanitize_schema(x) for x in schema]
    return schema


def gemini_tools_to_openai(tools_cfg: Any) -> list[dict[str, Any]]:
    if not isinstance(tools_cfg, list):
        return []
    openai_tools: list[dict[str, Any]] = []
    for entry in tools_cfg:
        if not isinstance(entry, dict):
            continue
        decls = entry.get("functionDeclarations") or entry.get("function_declarations") or []
        for decl in decls:
            if not isinstance(decl, dict) or "name" not in decl:
                continue
            params = decl.get("parameters") or decl.get("parametersJsonSchema") or {"type": "object", "properties": {}}
            openai_tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": decl["name"],
                        "description": decl.get("description", ""),
                        "parameters": _sanitize_schema(params),
                    },
                }
            )
    return openai_tools


_DATA_URL_RE = re.compile(r"^data:([^;,]+)(?:;[^,]*)?;base64,(.*)$", re.S)
_MIME_BY_EXT = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
    ".bmp": "image/bmp",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    ".heic": "image/heic",
    ".heif": "image/heif",
}
_IMAGE_SIZE_VALUES = {"512", "768", "1K", "1.5K", "2K", "2.5K", "3.5K", "4K", "8K"}
# RouterAI /chat/completions image_config.task: layers, upscale, svg.
# В Gemini Interactions API SVG-задача называется svg_layering (RouterAI: svg).
_IMAGE_TASK_ALIASES = {
    "layers": "layers",
    "upscale": "upscale",
    "svg": "svg",
    "svg_layering": "svg",
}


def _split_data_url(url: str) -> tuple[str, str] | None:
    match = _DATA_URL_RE.match(url.strip())
    if not match:
        return None
    return match.group(1).strip().lower(), match.group(2).strip()


def _mime_from_uri(uri: str) -> str:
    path = uri.split("?", 1)[0].split("#", 1)[0]
    for ext, mime in _MIME_BY_EXT.items():
        if path.lower().endswith(ext):
            return mime
    return "image/png"


def _openai_image_media(item: Any) -> tuple[str | None, str | None]:
    """Элемент images[]/content[] от RouterAI -> (mime_type, base64) либо (None, uri)."""
    if isinstance(item, str):
        item = {"url": item}
    if not isinstance(item, dict):
        return None, None

    b64 = item.get("b64_json") or item.get("data")
    mime = item.get("mime_type") or item.get("mimeType") or item.get("media_type")
    if isinstance(b64, str) and b64:
        return (mime if isinstance(mime, str) and mime else "image/png"), b64

    url = item.get("url")
    if not isinstance(url, str):
        image_url = item.get("image_url")
        if isinstance(image_url, dict):
            url = image_url.get("url")
        elif isinstance(image_url, str):
            url = image_url
    if not isinstance(url, str) or not url:
        return None, None

    parts = _split_data_url(url)
    if parts:
        data_mime, data = parts
        return (mime if isinstance(mime, str) and mime else data_mime), data
    return None, url


def openai_images_to_gemini_parts(images: Any) -> list[dict[str, Any]]:
    """images[] RouterAI -> Gemini parts с inlineData/fileData."""
    if isinstance(images, dict):
        images = [images]
    if not isinstance(images, list):
        return []
    parts: list[dict[str, Any]] = []
    for item in images:
        mime, payload = _openai_image_media(item)
        if not payload:
            continue
        if mime:
            parts.append({"inlineData": {"mimeType": mime, "data": payload}})
        else:
            parts.append({"fileData": {"mimeType": _mime_from_uri(payload), "fileUri": payload}})
    return parts


def openai_images_to_interaction_blocks(images: Any) -> list[dict[str, Any]]:
    """images[] RouterAI -> контент-блоки Interactions API ({"type":"image",...})."""
    if isinstance(images, dict):
        images = [images]
    if not isinstance(images, list):
        return []
    blocks: list[dict[str, Any]] = []
    for item in images:
        mime, payload = _openai_image_media(item)
        if not payload:
            continue
        if mime:
            blocks.append({"type": "image", "mime_type": mime, "data": payload})
        else:
            blocks.append({"type": "image", "mime_type": _mime_from_uri(payload), "uri": payload})
    return blocks


def _normalize_image_size(value: Any) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    if not text:
        return None
    upper = text.upper()
    if upper in _IMAGE_SIZE_VALUES:
        return upper
    if upper.endswith("K") and upper[:-1].replace(".", "", 1).isdigit():
        return upper
    return text


def normalize_image_config(raw: Any) -> dict[str, Any]:
    """Gemini imageConfig / Interactions response_format -> RouterAI image_config."""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, Any] = {}
    aspect = raw.get("aspect_ratio", raw.get("aspectRatio"))
    if isinstance(aspect, str) and aspect.strip():
        out["aspect_ratio"] = aspect.strip()
    size = raw.get("image_size", raw.get("imageSize"))
    if size is None:
        size = raw.get("resolution")
    normalized_size = _normalize_image_size(size)
    if normalized_size:
        out["image_size"] = normalized_size
    background = raw.get("background")
    if isinstance(background, str) and background.strip():
        out["background"] = background.strip().lower()
    task = raw.get("task")
    if isinstance(task, str):
        mapped_task = _IMAGE_TASK_ALIASES.get(task.strip().lower())
        if mapped_task:
            out["task"] = mapped_task
    return out


def _wants_image_output(cfg: Any) -> bool:
    """responseModalities/response_modalities содержат IMAGE."""
    if not isinstance(cfg, dict):
        return False
    modalities = cfg.get("response_modalities", cfg.get("responseModalities"))
    if isinstance(modalities, str):
        modalities = [modalities]
    if not isinstance(modalities, list):
        return False
    return any(str(m).strip().lower() == "image" for m in modalities)


def _upstream_error_detail(body_text: str) -> tuple[str, str | None]:
    text = (body_text or "").strip()
    if not text:
        return "", None
    try:
        parsed = json.loads(text)
    except ValueError:
        return text, None
    if not isinstance(parsed, dict):
        return text, None
    err = parsed.get("error")
    tag: Any = None
    message: Any = None
    if isinstance(err, dict):
        message = err.get("message") or err.get("detail") or err.get("status") or err.get("type")
        tag = err.get("status") or err.get("type") or err.get("code")
    elif isinstance(err, str) and err.strip():
        message = err
    else:
        message = parsed.get("message") or parsed.get("detail")
        tag = parsed.get("status") or parsed.get("code")
    if isinstance(message, str) and message.strip():
        return message.strip(), (str(tag) if tag is not None and str(tag).strip() else None)
    if message is not None:
        return json.dumps(message, ensure_ascii=False), (str(tag) if tag is not None and str(tag).strip() else None)
    return text, None


def upstream_http_error(status_code: int, body_text: str) -> JSONResponse:
    message, tag = _upstream_error_detail(body_text)
    if not message:
        message = "RouterAI request failed"
    error_obj: dict[str, Any] = {"code": status_code, "message": message}
    if tag:
        error_obj["status"] = tag
    return JSONResponse({"error": error_obj}, status_code=status_code)


def _error_status_from_upstream(code: Any, message: str) -> int:
    if isinstance(code, int) and not isinstance(code, bool) and 400 <= code <= 599:
        return code
    if isinstance(code, str):
        clean = code.strip().lower()
        if clean.isdigit():
            num = int(clean)
            if 400 <= num <= 599:
                return num
        if clean in {
            "invalid_request_error",
            "bad_request",
            "invalid_argument",
            "content_filter",
            "safety",
            "prompt_blocked",
        }:
            return 400
        if clean in {"authentication_error", "unauthorized", "api_key_invalid", "unauthenticated"}:
            return 401
        if clean in {"permission_error", "permission_denied", "forbidden"}:
            return 403
        if clean in {"not_found_error", "not_found"}:
            return 404
        if clean in {"rate_limit_error", "rate_limit_exceeded", "resource_exhausted", "too_many_requests"}:
            return 429
        if clean in {"timeout", "deadline_exceeded"}:
            return 504
    low = (message or "").lower()
    if "api key not valid" in low or "invalid api key" in low or "unauthorized" in low:
        return 401
    if "rate limit" in low or "quota exceeded" in low or "too many requests" in low:
        return 429
    if "content filter" in low or "safety" in low:
        return 400
    return 502


def embedded_upstream_error(data: Any) -> tuple[int, dict[str, Any]] | None:
    """RouterAI иногда отдаёт ошибку с HTTP 200 в теле {"error": {...}}."""
    if not isinstance(data, dict) or "error" not in data:
        return None
    raw_err = data.get("error")
    if raw_err is None:
        return None
    tag: Any = None
    if isinstance(raw_err, str):
        message = raw_err.strip() or "RouterAI error"
        raw_code: Any = None
    elif isinstance(raw_err, dict):
        message = (
            raw_err.get("message")
            or raw_err.get("detail")
            or raw_err.get("status")
            or raw_err.get("type")
            or "RouterAI error"
        )
        if not isinstance(message, str):
            message = json.dumps(message, ensure_ascii=False)
        raw_code = raw_err.get("code")
        if raw_code is None:
            raw_code = raw_err.get("type")
        tag = raw_err.get("status")
    else:
        message = str(raw_err)
        raw_code = None
    status = _error_status_from_upstream(raw_code, message)
    error_obj: dict[str, Any] = {"code": status, "message": message}
    if isinstance(tag, str) and tag.strip():
        error_obj["status"] = tag.strip()
    elif isinstance(raw_code, str) and raw_code.strip():
        error_obj["status"] = raw_code.strip()
    return status, error_obj


def gemini_tool_choice_to_openai(tool_config: Any) -> Any:
    if not isinstance(tool_config, dict):
        return None
    fn_cfg = tool_config.get("functionCallingConfig") or tool_config.get("function_calling_config")
    if not isinstance(fn_cfg, dict):
        return None
    mode = str(fn_cfg.get("mode", "")).upper()
    if mode == "AUTO":
        return "auto"
    if mode == "NONE":
        return "none"
    if mode == "ANY":
        allowed = fn_cfg.get("allowedFunctionNames") or fn_cfg.get("allowed_function_names") or []
        if len(allowed) == 1:
            return {"type": "function", "function": {"name": allowed[0]}}
        return "required"
    return None


def gemini_to_openai_payload(body: dict[str, Any], model: str, stream: bool) -> dict[str, Any]:
    messages: list[dict[str, Any]] = []
    call_id_to_name: dict[str, str] = {}
    # Очереди id вызовов по имени функции: нужны, чтобы связать functionResponse
    # (в Gemini обычно без id) с соответствующим assistant.tool_calls[].id.
    pending_call_ids: dict[str, list[str]] = {}
    call_seq = 0

    def next_call_id(name: str, prefix: str = "call") -> str:
        nonlocal call_seq
        call_seq += 1
        return f"{prefix}_{name or 'fn'}_{call_seq}"

    sys_instr = body.get("systemInstruction") or body.get("system_instruction")
    if isinstance(sys_instr, dict):
        sys_parts = [
            p.get("text", "")
            for p in sys_instr.get("parts", [])
            if isinstance(p, dict) and "text" in p
        ]
        if sys_parts:
            messages.append({"role": "system", "content": "\n".join(sys_parts)})

    for item in body.get("contents", []):
        if not isinstance(item, dict):
            continue
        raw_role = item.get("role", "user")
        parts = item.get("parts", [])

        # Function responses в Gemini приходят как role="user" с part.functionResponse
        fn_responses = [
            p.get("functionResponse") or p.get("function_response")
            for p in parts
            if isinstance(p, dict) and ("functionResponse" in p or "function_response" in p)
        ]
        if fn_responses and raw_role != "model":
            for resp in fn_responses:
                if not isinstance(resp, dict):
                    continue
                name = resp.get("name", "")
                call_id = resp.get("id")
                if not call_id:
                    queue = pending_call_ids.get(name) or []
                    call_id = queue.pop(0) if queue else next_call_id(name, "call_resp")
                response_obj = resp.get("response", {})
                content_str = (
                    response_obj
                    if isinstance(response_obj, str)
                    else json.dumps(response_obj, ensure_ascii=False)
                )
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": content_str,
                    }
                )
            continue

        role = "assistant" if raw_role == "model" else raw_role
        text_chunks: list[str] = []
        multimodal_parts: list[dict[str, Any]] = []
        tool_calls: list[dict[str, Any]] = []
        has_media = False

        for part in parts:
            if not isinstance(part, dict):
                continue
            if "text" in part:
                text_chunks.append(part["text"])
                multimodal_parts.append({"type": "text", "text": part["text"]})
            elif "inlineData" in part or "inline_data" in part:
                has_media = True
                blob = part.get("inlineData") or part.get("inline_data") or {}
                mime = blob.get("mimeType") or blob.get("mime_type") or "image/png"
                data = blob.get("data", "")
                multimodal_parts.append(
                    {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{data}"}}
                )
            elif "functionCall" in part or "function_call" in part:
                fc = part.get("functionCall") or part.get("function_call") or {}
                name = fc.get("name", "")
                call_id = fc.get("id") or next_call_id(name)
                call_id_to_name[call_id] = name
                pending_call_ids.setdefault(name, []).append(call_id)
                args = fc.get("args", {})
                args_str = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
                tool_calls.append(
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {"name": name, "arguments": args_str},
                    }
                )

        msg: dict[str, Any] = {"role": role}
        if has_media:
            msg["content"] = multimodal_parts
        else:
            joined = "".join(text_chunks)
            if joined or not tool_calls:
                msg["content"] = joined
            else:
                msg["content"] = None

        if tool_calls and role == "assistant":
            msg["tool_calls"] = tool_calls

        messages.append(msg)

    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "stream": stream,
    }

    openai_tools = gemini_tools_to_openai(body.get("tools"))
    if openai_tools:
        payload["tools"] = openai_tools
        tool_choice = gemini_tool_choice_to_openai(body.get("toolConfig") or body.get("tool_config"))
        if tool_choice is not None:
            payload["tool_choice"] = tool_choice

    gen_cfg = body.get("generationConfig") or body.get("generation_config") or {}
    if not isinstance(gen_cfg, dict):
        gen_cfg = {}

    if "temperature" in gen_cfg:
        payload["temperature"] = gen_cfg["temperature"]
    if "topP" in gen_cfg or "top_p" in gen_cfg:
        payload["top_p"] = gen_cfg.get("topP", gen_cfg.get("top_p"))
    if "topK" in gen_cfg or "top_k" in gen_cfg:
        payload["top_k"] = gen_cfg.get("topK", gen_cfg.get("top_k"))
    if "maxOutputTokens" in gen_cfg or "max_output_tokens" in gen_cfg:
        payload["max_tokens"] = gen_cfg.get("maxOutputTokens", gen_cfg.get("max_output_tokens"))
    if "candidateCount" in gen_cfg or "candidate_count" in gen_cfg:
        payload["n"] = gen_cfg.get("candidateCount", gen_cfg.get("candidate_count"))
    if "seed" in gen_cfg:
        payload["seed"] = gen_cfg["seed"]
    for gem_key, oa_key in (
        ("presencePenalty", "presence_penalty"),
        ("frequencyPenalty", "frequency_penalty"),
    ):
        if gem_key in gen_cfg:
            payload[oa_key] = gen_cfg[gem_key]

    stop_sequences = gen_cfg.get("stopSequences") or gen_cfg.get("stop_sequences")
    if stop_sequences:
        payload["stop"] = stop_sequences

    # Structured output: responseMimeType / responseSchema -> response_format
    mime = gen_cfg.get("responseMimeType") or gen_cfg.get("response_mime_type")
    schema = gen_cfg.get("responseSchema") or gen_cfg.get("response_schema")
    if schema:
        payload["response_format"] = {
            "type": "json_schema",
            "json_schema": {
                "name": "response",
                "strict": False,
                "schema": _sanitize_schema(schema),
            },
        }
    elif isinstance(mime, str) and mime.lower() == "application/json":
        payload["response_format"] = {"type": "json_object"}

    # thinkingConfig -> reasoning_effort (RouterAI/OpenRouter-совместимый параметр)
    thinking_cfg = gen_cfg.get("thinkingConfig") or gen_cfg.get("thinking_config")
    if isinstance(thinking_cfg, dict):
        effect = None
        level = thinking_cfg.get("thinkingLevel") or thinking_cfg.get("thinking_level")
        budget = thinking_cfg.get("thinkingBudget", thinking_cfg.get("thinking_budget"))
        if isinstance(level, str) and level.strip():
            effect = level.strip().lower()
        elif isinstance(budget, (int, float)) and not isinstance(budget, bool):
            if budget == 0:
                effect = "none"
            elif budget > 0:
                if budget <= 2048:
                    effect = "low"
                elif budget <= 8192:
                    effect = "medium"
                else:
                    effect = "high"
        if effect:
            payload["reasoning_effort"] = effect

    # Генерация изображений: responseModalities + imageConfig -> modalities/image_config.
    image_cfg = normalize_image_config(gen_cfg.get("imageConfig") or gen_cfg.get("image_config"))
    if _wants_image_output(gen_cfg) or image_cfg:
        payload["modalities"] = ["image", "text"]
        if image_cfg:
            payload["image_config"] = image_cfg
    mask = body.get("mask")
    if isinstance(mask, dict) and mask:
        payload["mask"] = mask

    return payload


def should_include_thoughts(body: dict[str, Any]) -> bool:
    gen_cfg = body.get("generationConfig") or body.get("generation_config") or {}
    if not isinstance(gen_cfg, dict):
        return False
    thinking_cfg = gen_cfg.get("thinkingConfig") or gen_cfg.get("thinking_config")
    if not isinstance(thinking_cfg, dict):
        return False
    return bool(thinking_cfg.get("includeThoughts") or thinking_cfg.get("include_thoughts"))


def estimate_token_count(body: dict[str, Any]) -> int:
    """Грубая локальная оценка (RouterAI не предоставляет /countTokens)."""
    chunks: list[str] = []
    media_tokens = 0

    def collect(value: Any, key: str = "") -> None:
        nonlocal media_tokens
        if isinstance(value, str):
            chunks.append(value)
        elif isinstance(value, dict):
            if key in ("inlineData", "inline_data"):
                media_tokens += 258
                return
            for k, v in value.items():
                collect(v, k)
        elif isinstance(value, list):
            for entry in value:
                collect(entry, key)

    for field in (
        "systemInstruction",
        "system_instruction",
        "contents",
        "tools",
        "toolConfig",
        "tool_config",
    ):
        if field in body:
            collect(body[field], field)

    text_tokens = (len("\n".join(chunks)) + 3) // 4
    return max(1, text_tokens + media_tokens)


def _parse_args_json(raw_args: str) -> dict[str, Any]:
    if not raw_args:
        return {}
    try:
        parsed = json.loads(raw_args)
        return parsed if isinstance(parsed, dict) else {"value": parsed}
    except json.JSONDecodeError:
        return {"_raw_arguments": raw_args}


def openai_to_gemini_response(
    data: dict[str, Any],
    model: str,
    include_thoughts: bool = False,
) -> dict[str, Any]:
    choices = data.get("choices", [])
    candidates: list[dict[str, Any]] = []

    finish_map = {
        "stop": "STOP",
        "length": "MAX_TOKENS",
        "content_filter": "SAFETY",
        "tool_calls": "STOP",
        "function_call": "STOP",
    }

    for idx, ch in enumerate(choices):
        src = ch.get("message") or ch.get("delta") or {}
        parts: list[dict[str, Any]] = []

        if include_thoughts:
            reasoning = src.get("reasoning") or src.get("reasoning_content")
            if isinstance(reasoning, str) and reasoning:
                parts.append({"text": reasoning, "thought": True})

        content = src.get("content")
        if isinstance(content, str) and content:
            parts.append({"text": content})
        elif isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text":
                    parts.append({"text": block.get("text", "")})
                elif block.get("type") in ("image_url", "image", "output_image"):
                    parts.extend(openai_images_to_gemini_parts([block]))
        for block in src.get("images") or []:
            parts.extend(openai_images_to_gemini_parts([block]))

        for tc in src.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") or {}
            name = fn.get("name")
            if not name:
                continue
            part: dict[str, Any] = {
                "functionCall": {
                    "name": name,
                    "args": _parse_args_json(fn.get("arguments", "")),
                }
            }
            if tc.get("id"):
                part["functionCall"]["id"] = tc["id"]
            parts.append(part)

        finish_reason = finish_map.get(ch.get("finish_reason") or "", None)
        cand: dict[str, Any] = {"index": idx, "content": {"role": "model", "parts": parts}}
        if finish_reason:
            cand["finishReason"] = finish_reason
        candidates.append(cand)

    usage = data.get("usage") or {}
    out: dict[str, Any] = {
        "candidates": candidates,
        "modelVersion": model,
        "responseId": data.get("id", f"proxy-{uuid.uuid4().hex[:12]}"),
    }
    if usage:
        out["usageMetadata"] = {
            "promptTokenCount": usage.get("prompt_tokens", 0),
            "candidatesTokenCount": usage.get("completion_tokens", 0),
            "totalTokenCount": usage.get("total_tokens", 0),
        }
    return out


def interaction_usage_from_openai(usage: Any) -> dict[str, Any] | None:
    if not isinstance(usage, dict):
        return None
    prompt_tokens = int(usage.get("prompt_tokens") or 0)
    completion_tokens = int(usage.get("completion_tokens") or 0)
    prompt_details = usage.get("prompt_tokens_details") or {}
    completion_details = usage.get("completion_tokens_details") or {}
    cached_tokens = prompt_details.get("cached_tokens", 0) if isinstance(prompt_details, dict) else 0
    reasoning_tokens = completion_details.get("reasoning_tokens", 0) if isinstance(completion_details, dict) else 0
    if not reasoning_tokens:
        reasoning_tokens = usage.get("reasoning_tokens") or 0
    reasoning_tokens = int(reasoning_tokens or 0)
    total_tokens = usage.get("total_tokens")
    if total_tokens is None:
        total_tokens = prompt_tokens + completion_tokens
    return {
        "total_input_tokens": prompt_tokens,
        "total_cached_tokens": int(cached_tokens or 0),
        # Interactions API считает токены размышлений отдельно от output (OpenCode их складывает).
        "total_output_tokens": max(completion_tokens - reasoning_tokens, 0),
        "total_thought_tokens": reasoning_tokens,
        "total_tokens": int(total_tokens or 0),
    }


def _interaction_media_url(block: dict[str, Any]) -> str | None:
    mime = block.get("mime_type") or block.get("mimeType") or "image/png"
    data = block.get("data")
    if isinstance(data, str) and data:
        return f"data:{mime};base64,{data}"
    uri = block.get("uri") or block.get("file_uri") or block.get("fileUri")
    if isinstance(uri, str) and uri:
        return uri
    return None


def interaction_blocks_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        content = [content]
    if not isinstance(content, list):
        return ""
    chunks: list[str] = []
    for block in content:
        if isinstance(block, str):
            chunks.append(block)
        elif isinstance(block, dict):
            btype = block.get("type")
            if btype == "text" or (btype is None and "text" in block):
                text = block.get("text")
                if isinstance(text, str):
                    chunks.append(text)
    return "\n".join(chunks)


def interaction_function_result_text(result: Any) -> str:
    if result is None:
        return ""
    if isinstance(result, str):
        return result
    if isinstance(result, list):
        parts: list[str] = []
        for block in result:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                btype = block.get("type")
                if btype == "text" and isinstance(block.get("text"), str):
                    parts.append(block["text"])
                elif btype in ("image", "audio", "document", "video"):
                    mime = block.get("mime_type") or block.get("mimeType") or ""
                    parts.append(f"[{btype} output{f' ({mime})' if mime else ''}]")
                else:
                    parts.append(json.dumps(block, ensure_ascii=False))
            else:
                parts.append(str(block))
        return "\n".join(parts)
    return json.dumps(result, ensure_ascii=False)


def interaction_user_content(content: Any) -> Any:
    """Content пользователя (user_input) -> строка или список частей OpenAI."""
    if isinstance(content, str):
        return content
    blocks = content if isinstance(content, list) else ([content] if isinstance(content, dict) else [])
    parts: list[dict[str, Any]] = []
    has_media = False
    for block in blocks:
        if isinstance(block, str):
            parts.append({"type": "text", "text": block})
            continue
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text" or (btype is None and "text" in block):
            text = block.get("text")
            if isinstance(text, str):
                parts.append({"type": "text", "text": text})
        elif btype == "image":
            url = _interaction_media_url(block)
            if url:
                has_media = True
                parts.append({"type": "image_url", "image_url": {"url": url}})
            else:
                parts.append({"type": "text", "text": "[image]"})
        elif btype in ("audio", "document", "video"):
            mime = block.get("mime_type") or block.get("mimeType") or ""
            parts.append({"type": "text", "text": f"[{btype} input{f' ({mime})' if mime else ''}]"})
        elif isinstance(block.get("text"), str):
            parts.append({"type": "text", "text": block["text"]})
    if not has_media:
        return "\n".join(p["text"] for p in parts if p["type"] == "text")
    return parts


def _is_mask_block(block: dict[str, Any]) -> bool:
    annotations = block.get("annotations")
    if not isinstance(annotations, list):
        return False
    for ann in annotations:
        if isinstance(ann, dict):
            ref = ann.get("reference_type") or ann.get("referenceType")
            if isinstance(ref, str) and ref.strip().lower() == "mask":
                return True
    return False


def _strip_interaction_masks(steps: list[Any]) -> tuple[list[Any], list[str]]:
    """Выделяет mask-изображения из input: RouterAI ждёт их в top-level `mask`, а не в messages."""
    mask_urls: list[str] = []
    cleaned: list[Any] = []
    for step in steps:
        if not isinstance(step, dict):
            cleaned.append(step)
            continue
        if step.get("type") == "image" and _is_mask_block(step):
            url = _interaction_media_url(step)
            if url:
                mask_urls.append(url)
            continue
        content = step.get("content")
        if isinstance(content, list):
            kept: list[Any] = []
            changed = False
            for block in content:
                if isinstance(block, dict) and block.get("type") == "image" and _is_mask_block(block):
                    url = _interaction_media_url(block)
                    if url:
                        mask_urls.append(url)
                    changed = True
                    continue
                kept.append(block)
            if changed:
                step = dict(step)
                step["content"] = kept
        cleaned.append(step)
    return cleaned, mask_urls


_LAYER_DECOMPOSE_RE = re.compile(
    r"\bdecompose\b[^\n]{0,160}?\binto\s+\d+\s+(?:separate\s+)?[^\n]{0,100}?\blayers\b",
    re.IGNORECASE,
)


def _interaction_input_info(raw_input: Any) -> tuple[bool, str]:
    """Есть ли в input изображение и какой текст (для эвристики task=layers)."""
    has_image = False
    texts: list[str] = []

    def walk(node: Any) -> None:
        nonlocal has_image
        if isinstance(node, str):
            texts.append(node)
            return
        if isinstance(node, list):
            for item in node:
                walk(item)
            return
        if not isinstance(node, dict):
            return
        btype = node.get("type")
        if btype in (
            "model_output",
            "modelOutput",
            "thought",
            "function_call",
            "functionCall",
            "function_result",
            "functionResult",
        ):
            return
        if btype in ("image", "image_url"):
            has_image = True
        if btype == "text" or (btype is None and "text" in node):
            text = node.get("text")
            if isinstance(text, str):
                texts.append(text)
        content = node.get("content")
        if isinstance(content, (str, list, dict)):
            walk(content)

    walk(raw_input)
    return has_image, "\n".join(texts)


def interaction_tools_to_openai(tools_cfg: Any) -> list[dict[str, Any]]:
    if not isinstance(tools_cfg, list):
        return []
    openai_tools: list[dict[str, Any]] = []
    for entry in tools_cfg:
        if not isinstance(entry, dict):
            continue
        # Нативный формат Interactions API: {"type":"function","name":...,"description":...,"parameters":...}
        if entry.get("type") == "function" and "name" in entry:
            params = (
                entry.get("parameters")
                or entry.get("parameters_json_schema")
                or entry.get("parametersJsonSchema")
                or {"type": "object", "properties": {}}
            )
            openai_tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": entry["name"],
                        "description": entry.get("description", ""),
                        "parameters": _sanitize_schema(params),
                    },
                }
            )
            continue
        # На всякий случай: OpenAI-подобный {"type":"function","function":{...}}
        fn = entry.get("function")
        if entry.get("type") == "function" and isinstance(fn, dict) and "name" in fn:
            params = fn.get("parameters") or {"type": "object", "properties": {}}
            openai_tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": fn["name"],
                        "description": fn.get("description", ""),
                        "parameters": _sanitize_schema(params),
                    },
                }
            )
            continue
        # Gemini-формат {"functionDeclarations":[...]}
        decls = entry.get("functionDeclarations") or entry.get("function_declarations")
        if decls:
            openai_tools.extend(gemini_tools_to_openai([entry]))
    return openai_tools


def interaction_tool_choice_to_openai(choice: Any) -> Any:
    if isinstance(choice, str):
        return {
            "auto": "auto",
            "none": "none",
            "any": "required",
            "required": "required",
            "validated": "required",
        }.get(choice.strip().lower())
    if not isinstance(choice, dict):
        return None
    cfg = choice.get("allowed_tools") or choice.get("allowedTools") or choice
    if not isinstance(cfg, dict):
        return None
    mode = str(cfg.get("mode", "")).strip().lower()
    names = cfg.get("tools") or []
    if isinstance(names, list) and len(names) == 1:
        single = names[0]
        name = single.get("name") if isinstance(single, dict) else single
        if isinstance(name, str) and name:
            return {"type": "function", "function": {"name": name}}
    if mode in ("any", "validated", "required") or (isinstance(names, list) and len(names) > 1):
        return "required"
    if mode == "none":
        return "none"
    if mode == "auto":
        return "auto"
    return None


def interactions_to_openai_payload(body: dict[str, Any], model: str, stream: bool) -> dict[str, Any]:
    messages: list[dict[str, Any]] = []
    sys_text = interaction_blocks_text(body.get("system_instruction") or body.get("systemInstruction"))
    if sys_text:
        messages.append({"role": "system", "content": sys_text})

    openai_tools = interaction_tools_to_openai(body.get("tools"))
    pending_call_ids: dict[str, list[str]] = {}
    call_seq = 0

    def next_call_id(name: str, prefix: str = "call") -> str:
        nonlocal call_seq
        call_seq += 1
        return f"{prefix}_{name or 'fn'}_{call_seq}"

    def append_assistant_text(text: str) -> None:
        if not text:
            return
        last = messages[-1] if messages else None
        if last is not None and last.get("role") == "assistant":
            if last.get("content") is None:
                last["content"] = text
            elif isinstance(last.get("content"), str):
                last["content"] += text
        else:
            messages.append({"role": "assistant", "content": text})

    def append_assistant_tool_call(call_id: str, name: str, args_str: str) -> None:
        last = messages[-1] if messages else None
        if last is None or last.get("role") != "assistant":
            last = {"role": "assistant", "content": None}
            messages.append(last)
        last.setdefault("content", None)
        last.setdefault("tool_calls", []).append(
            {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": args_str},
            }
        )

    raw_input = body.get("input")
    if isinstance(raw_input, str):
        steps: list[Any] = [{"type": "user_input", "content": [{"type": "text", "text": raw_input}]}]
    elif isinstance(raw_input, dict):
        steps = [raw_input]
    elif isinstance(raw_input, list):
        steps = raw_input
    else:
        steps = []

    steps, mask_urls = _strip_interaction_masks(steps)
    bare_content_blocks: list[Any] = []

    def flush_bare_content() -> None:
        if not bare_content_blocks:
            return
        content = interaction_user_content(list(bare_content_blocks))
        bare_content_blocks.clear()
        if content:
            messages.append({"role": "user", "content": content})

    for step in steps:
        if isinstance(step, str):
            step = {"type": "user_input", "content": [{"type": "text", "text": step}]}
        if not isinstance(step, dict):
            continue
        stype = step.get("type")
        if stype in (None, "text", "image", "audio", "document", "video"):
            bare_content_blocks.append(step)
            continue
        flush_bare_content()

        if stype in ("user_input", "userInput"):
            content = interaction_user_content(step.get("content"))
            if content:
                messages.append({"role": "user", "content": content})
        elif stype in ("model_output", "modelOutput"):
            append_assistant_text(interaction_blocks_text(step.get("content")))
        elif stype == "thought":
            # Прошлые размышления модели в OpenAI-совместимый запрос не передаём.
            continue
        elif stype in ("function_call", "functionCall"):
            name = step.get("name") or ""
            if not name:
                continue
            call_id = step.get("id") or next_call_id(name)
            pending_call_ids.setdefault(name, []).append(call_id)
            raw_args = step.get("arguments", {})
            args_str = (
                raw_args
                if isinstance(raw_args, str)
                else json.dumps(raw_args if raw_args is not None else {}, ensure_ascii=False)
            )
            append_assistant_tool_call(call_id, name, args_str)
        elif stype in ("function_result", "functionResult", "tool_result"):
            name = step.get("name") or ""
            call_id = step.get("call_id") or step.get("callId") or step.get("id")
            if not call_id:
                queue = pending_call_ids.get(name) or []
                call_id = queue.pop(0) if queue else next_call_id(name, "call_resp")
            text = interaction_function_result_text(step.get("result", step.get("output")))
            messages.append({"role": "tool", "tool_call_id": call_id, "content": text})
        elif stype == "system_input":
            text = interaction_blocks_text(step.get("content"))
            if text:
                messages.append({"role": "system", "content": text})
            added_tools = step.get("added_tools") or step.get("addedTools")
            if added_tools:
                openai_tools.extend(interaction_tools_to_openai(added_tools))
        # Неизвестные/серверные шаги (code_execution_call и т.п.) пропускаем.

    flush_bare_content()

    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "stream": stream,
    }

    if openai_tools:
        payload["tools"] = openai_tools
        tool_choice = interaction_tool_choice_to_openai(body.get("tool_choice"))
        gen_cfg_for_choice = body.get("generation_config") or body.get("generationConfig") or {}
        if tool_choice is None and isinstance(gen_cfg_for_choice, dict):
            tool_choice = interaction_tool_choice_to_openai(
                gen_cfg_for_choice.get("tool_choice", gen_cfg_for_choice.get("toolChoice"))
            )
        if tool_choice is not None:
            payload["tool_choice"] = tool_choice

    gen_cfg = body.get("generation_config") or body.get("generationConfig") or {}
    if not isinstance(gen_cfg, dict):
        gen_cfg = {}

    def cfg(*names: str) -> Any:
        for name in names:
            if name in gen_cfg and gen_cfg[name] is not None:
                return gen_cfg[name]
        return None

    max_tokens = cfg("max_output_tokens", "maxOutputTokens")
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    temperature = cfg("temperature")
    if temperature is not None:
        payload["temperature"] = temperature
    top_p = cfg("top_p", "topP")
    if top_p is not None:
        payload["top_p"] = top_p
    top_k = cfg("top_k", "topK")
    if top_k is not None:
        payload["top_k"] = top_k
    seed = cfg("seed")
    if seed is not None:
        payload["seed"] = seed
    stop_sequences = cfg("stop_sequences", "stopSequences")
    if stop_sequences:
        payload["stop"] = stop_sequences

    response_format = body.get("response_format")
    if response_format is None:
        response_format = body.get("responseFormat")
    if response_format is None:
        response_format = cfg("response_format", "responseFormat")

    image_cfg: dict[str, Any] = {}

    def handle_response_format(item: Any) -> None:
        if not isinstance(item, dict):
            return
        rtype = str(item.get("type") or "").strip().lower()
        if rtype == "image":
            payload["modalities"] = ["image", "text"]
            image_cfg.update(normalize_image_config(item))
        elif rtype in ("json_schema", "json_object"):
            payload["response_format"] = item

    if isinstance(response_format, list):
        for item in response_format:
            handle_response_format(item)
    else:
        handle_response_format(response_format)

    # Gemini-style response_modalities (top-level в Interactions) / image_config в generation_config.
    if _wants_image_output(body) or _wants_image_output(gen_cfg):
        payload["modalities"] = ["image", "text"]
    image_cfg.update(normalize_image_config(gen_cfg.get("image_config") or gen_cfg.get("imageConfig")))
    # Некоторые клиенты просят декомпозицию изображения на слои только промптом (без task),
    # а RouterAI отдаёт несколько слоёв лишь при image_config.task="layers".
    if image_cfg.get("task") is None and payload.get("modalities"):
        has_input_image, input_text = _interaction_input_info(raw_input)
        if has_input_image and _LAYER_DECOMPOSE_RE.search(input_text):
            image_cfg["task"] = "layers"
    if image_cfg:
        payload["image_config"] = image_cfg
        payload.setdefault("modalities", ["image", "text"])

    mask = body.get("mask")
    if isinstance(mask, dict) and mask:
        payload["mask"] = mask
    elif mask_urls:
        payload["mask"] = {"image_url": {"url": mask_urls[0]}}

    thinking_level = cfg("thinking_level", "thinkingLevel")
    if isinstance(thinking_level, str) and thinking_level.strip():
        effect = thinking_level.strip().lower()
        if effect in ("xhigh", "extra_high"):
            effect = "high"
        elif effect in ("off", "disabled"):
            effect = "none"
        if effect in ("none", "minimal", "low", "medium", "high"):
            payload["reasoning_effort"] = effect

    return payload


def interaction_includes_thoughts(body: dict[str, Any]) -> bool:
    gen_cfg = body.get("generation_config") or body.get("generationConfig") or {}
    if not isinstance(gen_cfg, dict):
        return True
    summaries = gen_cfg.get("thinking_summaries", gen_cfg.get("thinkingSummaries"))
    return not (isinstance(summaries, str) and summaries.strip().lower() == "none")


def openai_to_interaction_response(data: dict[str, Any], model: str) -> dict[str, Any]:
    steps: list[dict[str, Any]] = []
    finish_reason: str | None = None
    has_tool_calls = False
    output_image: dict[str, Any] | None = None
    choices = data.get("choices") or []
    for ch in choices[:1]:
        if not isinstance(ch, dict):
            continue
        msg = ch.get("message") or {}
        finish_reason = ch.get("finish_reason") or finish_reason
        reasoning = msg.get("reasoning") or msg.get("reasoning_content")
        if isinstance(reasoning, str) and reasoning:
            steps.append({"type": "thought", "summary": [{"type": "text", "text": reasoning}]})
        content = msg.get("content")
        content_blocks: list[dict[str, Any]] = []
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            text = "".join(
                block.get("text", "") for block in content if isinstance(block, dict) and block.get("type") == "text"
            )
            for block in content:
                if isinstance(block, dict) and block.get("type") in ("image_url", "image", "output_image"):
                    content_blocks.extend(openai_images_to_interaction_blocks([block]))
        else:
            text = ""
        if text:
            content_blocks.insert(0, {"type": "text", "text": text})
        content_blocks.extend(openai_images_to_interaction_blocks(msg.get("images")))
        if content_blocks:
            steps.append({"type": "model_output", "content": content_blocks})
            if output_image is None:
                output_image = next(
                    (b for b in content_blocks if b.get("type") == "image" and b.get("data")),
                    None,
                )
        for tc in msg.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") or {}
            name = fn.get("name")
            if not name:
                continue
            has_tool_calls = True
            call_id = tc.get("id") or f"call_{name}_{len(steps) + 1}"
            steps.append(
                {
                    "type": "function_call",
                    "id": call_id,
                    "name": name,
                    "arguments": _parse_args_json(fn.get("arguments") or ""),
                }
            )

    if has_tool_calls:
        status = "requires_action"
    elif finish_reason in ("length", "content_filter"):
        status = "incomplete"
    else:
        status = "completed"

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    out: dict[str, Any] = {
        "id": data.get("id") or f"proxy-{uuid.uuid4().hex[:12]}",
        "object": "interaction",
        "model": model,
        "status": status,
        "created": now,
        "updated": now,
        "steps": steps,
    }
    usage = interaction_usage_from_openai(data.get("usage"))
    if usage:
        out["usage"] = usage
    if output_image is not None:
        out["output_image"] = output_image
    return out


def _gemini_model_entry(model_id: str, display_name: str | None = None) -> dict[str, Any]:
    return {
        "name": f"models/{model_id}",
        "displayName": display_name or model_id,
        "supportedGenerationMethods": ["generateContent", "streamGenerateContent", "countTokens"],
    }


async def _fetch_upstream_models(token: str) -> tuple[list[dict[str, Any]] | None, JSONResponse | None]:
    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
            resp = await client.get(
                f"{ROUTERAI_BASE_URL}/models",
                headers={"Authorization": f"Bearer {token}"},
            )
    except httpx.HTTPError as exc:
        return None, JSONResponse(
            {"error": {"code": 502, "message": f"RouterAI request failed: {exc}"}},
            status_code=502,
        )

    if resp.status_code >= 400:
        return None, upstream_http_error(resp.status_code, resp.text)

    try:
        raw_items = resp.json().get("data", [])
    except ValueError:
        return None, JSONResponse(
            {"error": {"code": 502, "message": f"Invalid JSON from RouterAI: {resp.text[:500]}"}},
            status_code=502,
        )

    if not isinstance(raw_items, list):
        raw_items = []
    return [item for item in raw_items if isinstance(item, dict) and "id" in item], None


@app.get("/{version}/models")
async def list_models(
    version: str,
    x_goog_api_key: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
    key: str | None = Query(default=None),
) -> JSONResponse:
    token = extract_token(x_goog_api_key, authorization, key)
    if not token:
        return JSONResponse({"error": {"code": 401, "message": "Missing RouterAI token"}}, status_code=401)

    raw_items, error_response = await _fetch_upstream_models(token)
    if error_response is not None:
        return error_response

    models = [_gemini_model_entry(item["id"]) for item in raw_items or []]
    return JSONResponse({"models": models})


@app.get("/{version}/models/{model_name:path}")
async def get_model(
    version: str,
    model_name: str,
    x_goog_api_key: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
    key: str | None = Query(default=None),
) -> JSONResponse:
    token = extract_token(x_goog_api_key, authorization, key)
    if not token:
        return JSONResponse({"error": {"code": 401, "message": "Missing RouterAI token"}}, status_code=401)

    clean = model_name.removeprefix("models/").strip()
    resolved = resolve_model_name(clean)

    raw_items, error_response = await _fetch_upstream_models(token)
    if error_response is not None:
        return error_response

    candidates = {clean, resolved, f"~{clean}"}
    matched = next((item for item in raw_items or [] if item.get("id") in candidates), None)
    if matched is None:
        return JSONResponse(
            {"error": {"code": 404, "message": f"Model '{clean}' not found in RouterAI"}},
            status_code=404,
        )
    return JSONResponse(_gemini_model_entry(clean, matched.get("name") or matched.get("id")))


@app.post("/{version}/models/{model_action:path}")
async def generate_proxy(
    version: str,
    model_action: str,
    request: Request,
    x_goog_api_key: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
    key: str | None = Query(default=None),
) -> Any:
    token = extract_token(x_goog_api_key, authorization, key)
    if not token:
        return JSONResponse({"error": {"code": 401, "message": "Missing RouterAI token"}}, status_code=401)

    match = re.match(r"^(.+?):(generateContent|streamGenerateContent|countTokens)$", model_action)
    if not match:
        return JSONResponse(
            {"error": {"code": 404, "message": f"Unsupported Gemini action path: /{version}/models/{model_action}"}},
            status_code=404,
        )

    raw_model, action = match.group(1), match.group(2)
    requested_model = raw_model.removeprefix("models/").strip()
    is_stream = action == "streamGenerateContent"
    target_model = resolve_model_name(raw_model)

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": {"code": 400, "message": "Request body must be valid JSON"}}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": {"code": 400, "message": "Request body must be a JSON object"}}, status_code=400)

    if action == "countTokens":
        return JSONResponse({"totalTokens": estimate_token_count(body)})

    include_thoughts = should_include_thoughts(body)
    payload = gemini_to_openai_payload(body, target_model, stream=is_stream)
    request_timeout = IMAGE_TIMEOUT if payload.get("modalities") else REQUEST_TIMEOUT

    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }

    if not is_stream:
        try:
            async with httpx.AsyncClient(timeout=request_timeout) as client:
                resp = await client.post(
                    f"{ROUTERAI_BASE_URL}/chat/completions",
                    headers=headers,
                    json=payload,
                )
        except httpx.HTTPError as exc:
            return JSONResponse(
                {"error": {"code": 502, "message": f"RouterAI request failed: {exc}"}},
                status_code=502,
            )

        if resp.status_code >= 400:
            return upstream_http_error(resp.status_code, resp.text)

        try:
            data = resp.json()
        except ValueError:
            return JSONResponse(
                {"error": {"code": 502, "message": f"Invalid JSON from RouterAI: {resp.text[:500]}"}},
                status_code=502,
            )
        embedded = embedded_upstream_error(data)
        if embedded is not None:
            status, error_obj = embedded
            return JSONResponse({"error": error_obj}, status_code=status)
        return JSONResponse(openai_to_gemini_response(data, requested_model, include_thoughts))

    # Стриминг: сначала открываем upstream-запрос, чтобы при ошибке до начала SSE
    # вернуть честный HTTP-статус, а не 200 с error внутри потока.
    client = httpx.AsyncClient(timeout=None)
    try:
        upstream_request = client.build_request(
            "POST",
            f"{ROUTERAI_BASE_URL}/chat/completions",
            headers=headers,
            json=payload,
        )
        resp = await client.send(upstream_request, stream=True)
    except httpx.HTTPError as exc:
        await client.aclose()
        return JSONResponse(
            {"error": {"code": 502, "message": f"RouterAI request failed: {exc}"}},
            status_code=502,
        )

    if resp.status_code >= 400:
        err_text = (await resp.aread()).decode("utf-8", errors="replace")
        await resp.aclose()
        await client.aclose()
        return upstream_http_error(resp.status_code, err_text)

    async def sse_stream() -> AsyncIterator[str]:
        # Накапливаем tool_calls по (choice_index, tool_index), чтобы отдавать валидный JSON args
        tool_buffers: dict[tuple[int, int], dict[str, str]] = {}
        response_id = f"proxy-{uuid.uuid4().hex[:12]}"
        last_usage: dict[str, Any] | None = None
        usage_emitted = False
        finish_map = {
            "stop": "STOP",
            "length": "MAX_TOKENS",
            "content_filter": "SAFETY",
            "tool_calls": "STOP",
            "function_call": "STOP",
        }

        def usage_metadata(usage: dict[str, Any]) -> dict[str, Any]:
            return {
                "promptTokenCount": usage.get("prompt_tokens", 0),
                "candidatesTokenCount": usage.get("completion_tokens", 0),
                "totalTokenCount": usage.get("total_tokens", 0),
            }

        try:
            async for line in resp.aiter_lines():
                if not line.startswith("data:"):
                    continue
                raw = line[5:].strip()
                if not raw:
                    continue
                if raw == "[DONE]":
                    break

                try:
                    chunk = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(chunk, dict):
                    continue

                embedded = embedded_upstream_error(chunk)
                if embedded is not None:
                    _status, error_obj = embedded
                    yield f"data: {json.dumps({'error': error_obj}, ensure_ascii=False)}\n\n"
                    return

                response_id = chunk.get("id", response_id)
                if isinstance(chunk.get("usage"), dict):
                    last_usage = chunk["usage"]

                choices = chunk.get("choices") or []
                gemini_choices: list[dict[str, Any]] = []
                has_non_tool_payload = False

                for ch in choices:
                    if not isinstance(ch, dict):
                        continue
                    c_idx = ch.get("index", 0)
                    delta = ch.get("delta") or {}
                    parts: list[dict[str, Any]] = []

                    if include_thoughts:
                        reasoning_piece = delta.get("reasoning") or delta.get("reasoning_content")
                        if isinstance(reasoning_piece, str) and reasoning_piece:
                            parts.append({"text": reasoning_piece, "thought": True})
                            has_non_tool_payload = True

                    if isinstance(delta.get("content"), str) and delta["content"]:
                        parts.append({"text": delta["content"]})
                        has_non_tool_payload = True

                    for block in delta.get("images") or []:
                        image_parts = openai_images_to_gemini_parts([block])
                        if image_parts:
                            parts.extend(image_parts)
                            has_non_tool_payload = True

                    for tc in delta.get("tool_calls") or []:
                        if not isinstance(tc, dict):
                            continue
                        t_idx = tc.get("index", 0)
                        key_pair = (c_idx, t_idx)
                        buf = tool_buffers.setdefault(key_pair, {"id": "", "name": "", "args": ""})
                        if tc.get("id"):
                            buf["id"] = tc["id"]
                        fn = tc.get("function") or {}
                        if fn.get("name"):
                            buf["name"] = fn["name"]
                        if isinstance(fn.get("arguments"), str):
                            buf["args"] += fn["arguments"]

                    finish_reason = ch.get("finish_reason")
                    if finish_reason in ("tool_calls", "function_call"):
                        for (bc_idx, _bt_idx), buf in list(tool_buffers.items()):
                            if bc_idx != c_idx or not buf["name"]:
                                continue
                            fc_obj: dict[str, Any] = {
                                "name": buf["name"],
                                "args": _parse_args_json(buf["args"]),
                            }
                            if buf["id"]:
                                fc_obj["id"] = buf["id"]
                            parts.append({"functionCall": fc_obj})
                        for k in [k for k in tool_buffers if k[0] == c_idx]:
                            del tool_buffers[k]
                        has_non_tool_payload = True

                    if has_non_tool_payload or finish_reason:
                        cand: dict[str, Any] = {"index": c_idx, "content": {"role": "model", "parts": parts}}
                        mapped_finish = finish_map.get(finish_reason or "")
                        if mapped_finish:
                            cand["finishReason"] = mapped_finish
                        gemini_choices.append(cand)

                if gemini_choices:
                    out: dict[str, Any] = {
                        "candidates": gemini_choices,
                        "modelVersion": requested_model,
                        "responseId": response_id,
                    }
                    if last_usage:
                        out["usageMetadata"] = usage_metadata(last_usage)
                        usage_emitted = True
                    yield f"data: {json.dumps(out, ensure_ascii=False)}\n\n"

            # На случай, если провайдер закрыл стрим без finish_reason="tool_calls"
            if tool_buffers:
                grouped: dict[int, list[dict[str, Any]]] = {}
                for (c_idx, _t_idx), buf in tool_buffers.items():
                    if not buf["name"]:
                        continue
                    fc_obj = {
                        "name": buf["name"],
                        "args": _parse_args_json(buf["args"]),
                    }
                    if buf["id"]:
                        fc_obj["id"] = buf["id"]
                    grouped.setdefault(c_idx, []).append({"functionCall": fc_obj})
                if grouped:
                    out = {
                        "candidates": [
                            {
                                "index": c_idx,
                                "content": {"role": "model", "parts": group_parts},
                                "finishReason": "STOP",
                            }
                            for c_idx, group_parts in grouped.items()
                        ],
                        "modelVersion": requested_model,
                        "responseId": response_id,
                    }
                    if last_usage:
                        out["usageMetadata"] = usage_metadata(last_usage)
                        usage_emitted = True
                    yield f"data: {json.dumps(out, ensure_ascii=False)}\n\n"

            # usage может прийти отдельным чанком уже после finish_reason
            if last_usage and not usage_emitted:
                out = {
                    "candidates": [],
                    "modelVersion": requested_model,
                    "responseId": response_id,
                    "usageMetadata": usage_metadata(last_usage),
                }
                yield f"data: {json.dumps(out, ensure_ascii=False)}\n\n"
        except httpx.HTTPError as exc:
            err_obj = {"error": {"code": 502, "message": f"RouterAI stream failed: {exc}"}}
            yield f"data: {json.dumps(err_obj, ensure_ascii=False)}\n\n"
        finally:
            await resp.aclose()
            await client.aclose()

    return StreamingResponse(
        sse_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/{version}/interactions")
async def interactions_proxy(
    version: str,
    request: Request,
    x_goog_api_key: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
    key: str | None = Query(default=None),
) -> Any:
    """Gemini Interactions API (используется OpenCode Google provider) -> RouterAI."""
    token = extract_token(x_goog_api_key, authorization, key)
    if not token:
        return JSONResponse({"error": {"code": 401, "message": "Missing RouterAI token"}}, status_code=401)

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": {"code": 400, "message": "Request body must be valid JSON"}}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": {"code": 400, "message": "Request body must be a JSON object"}}, status_code=400)

    raw_model = body.get("model")
    if not isinstance(raw_model, str) or not raw_model.strip():
        return JSONResponse({"error": {"code": 400, "message": "Field 'model' is required"}}, status_code=400)
    requested_model = raw_model.removeprefix("models/").strip()
    target_model = resolve_model_name(requested_model)
    is_stream = bool(body.get("stream"))
    include_thoughts = interaction_includes_thoughts(body)
    payload = interactions_to_openai_payload(body, target_model, stream=is_stream)
    request_timeout = IMAGE_TIMEOUT if payload.get("modalities") else REQUEST_TIMEOUT

    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }

    if not is_stream:
        try:
            async with httpx.AsyncClient(timeout=request_timeout) as client:
                resp = await client.post(
                    f"{ROUTERAI_BASE_URL}/chat/completions",
                    headers=headers,
                    json=payload,
                )
        except httpx.HTTPError as exc:
            return JSONResponse(
                {"error": {"code": 502, "message": f"RouterAI request failed: {exc}"}},
                status_code=502,
            )
        if resp.status_code >= 400:
            return upstream_http_error(resp.status_code, resp.text)
        try:
            data = resp.json()
        except ValueError:
            return JSONResponse(
                {"error": {"code": 502, "message": f"Invalid JSON from RouterAI: {resp.text[:500]}"}},
                status_code=502,
            )
        embedded = embedded_upstream_error(data)
        if embedded is not None:
            status, error_obj = embedded
            return JSONResponse({"error": error_obj}, status_code=status)
        return JSONResponse(openai_to_interaction_response(data, requested_model))

    # Стриминг: открываем upstream-запрос до возврата StreamingResponse,
    # чтобы ошибки RouterAI до начала SSE отдавались реальным HTTP-статусом.
    client = httpx.AsyncClient(timeout=None)
    try:
        upstream_request = client.build_request(
            "POST",
            f"{ROUTERAI_BASE_URL}/chat/completions",
            headers=headers,
            json=payload,
        )
        resp = await client.send(upstream_request, stream=True)
    except httpx.HTTPError as exc:
        await client.aclose()
        return JSONResponse(
            {"error": {"code": 502, "message": f"RouterAI request failed: {exc}"}},
            status_code=502,
        )

    if resp.status_code >= 400:
        err_text = (await resp.aread()).decode("utf-8", errors="replace")
        await resp.aclose()
        await client.aclose()
        return upstream_http_error(resp.status_code, err_text)

    async def interaction_sse() -> AsyncIterator[str]:
        interaction_id = f"proxy-{uuid.uuid4().hex[:12]}"
        next_index = 0
        text_step: int | None = None
        thought_step: int | None = None
        # (choice_index, tool_index) -> состояние шага function_call
        tool_state: dict[tuple[int, int], dict[str, Any]] = {}
        tool_order: list[tuple[int, int]] = []
        has_tool_calls = False
        finish_reason: str | None = None
        last_usage: dict[str, Any] | None = None

        def sse_event(obj: dict[str, Any]) -> str:
            return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n"

        def close_text_step() -> str:
            nonlocal text_step
            if text_step is None:
                return ""
            idx = text_step
            text_step = None
            return sse_event({"event_type": "step.stop", "index": idx})

        def close_thought_step() -> str:
            nonlocal thought_step
            if thought_step is None:
                return ""
            idx = thought_step
            thought_step = None
            return sse_event({"event_type": "step.stop", "index": idx})

        def ensure_tool_started(tool_key: tuple[int, int]) -> str:
            nonlocal next_index, has_tool_calls
            st = tool_state.get(tool_key)
            if st is None or st["started"] or not st["name"]:
                return ""
            pieces: list[str] = [close_thought_step(), close_text_step()]
            idx = next_index
            next_index += 1
            call_id = st["id"] or f"call_{st['name']}_{idx}"
            st["started"] = True
            st["index"] = idx
            st["id"] = call_id
            has_tool_calls = True
            pieces.append(
                sse_event(
                    {
                        "event_type": "step.start",
                        "index": idx,
                        "step": {"type": "function_call", "id": call_id, "name": st["name"], "arguments": {}},
                    }
                )
            )
            if st["pending_args"]:
                fragment = "".join(st["pending_args"])
                st["pending_args"].clear()
                pieces.append(
                    sse_event(
                        {
                            "event_type": "step.delta",
                            "index": idx,
                            "delta": {"type": "arguments_delta", "arguments": fragment},
                        }
                    )
                )
            return "".join(pieces)

        try:
            yield sse_event(
                {
                    "event_type": "interaction.created",
                    "interaction": {
                        "id": interaction_id,
                        "object": "interaction",
                        "status": "in_progress",
                        "model": requested_model,
                    },
                }
            )

            async for line in resp.aiter_lines():
                if not line.startswith("data:"):
                    continue
                raw = line[5:].strip()
                if not raw:
                    continue
                if raw == "[DONE]":
                    break
                try:
                    chunk = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(chunk, dict):
                    continue

                embedded = embedded_upstream_error(chunk)
                if embedded is not None:
                    _status, error_obj = embedded
                    yield sse_event(
                        {
                            "event_type": "error",
                            "error": {
                                "code": error_obj.get("code", _status),
                                "message": error_obj.get("message", "RouterAI stream error"),
                            },
                        }
                    )
                    return

                if isinstance(chunk.get("usage"), dict):
                    last_usage = chunk["usage"]

                for ch in chunk.get("choices") or []:
                    if not isinstance(ch, dict):
                        continue
                    c_idx = ch.get("index", 0)
                    delta = ch.get("delta") or {}
                    fr = ch.get("finish_reason")
                    if fr:
                        finish_reason = fr

                    if include_thoughts:
                        reasoning_piece = delta.get("reasoning")
                        if not isinstance(reasoning_piece, str) or not reasoning_piece:
                            reasoning_piece = delta.get("reasoning_content")
                        if isinstance(reasoning_piece, str) and reasoning_piece:
                            out = close_text_step()
                            if thought_step is None:
                                idx = next_index
                                next_index += 1
                                thought_step = idx
                                out += sse_event(
                                    {"event_type": "step.start", "index": idx, "step": {"type": "thought"}}
                                )
                            out += sse_event(
                                {
                                    "event_type": "step.delta",
                                    "index": thought_step,
                                    "delta": {"type": "thought_summary", "content": {"type": "text", "text": reasoning_piece}},
                                }
                            )
                            yield out

                    content_piece = delta.get("content")
                    if isinstance(content_piece, str) and content_piece:
                        out = close_thought_step()
                        if text_step is None:
                            idx = next_index
                            next_index += 1
                            text_step = idx
                            out += sse_event(
                                {"event_type": "step.start", "index": idx, "step": {"type": "model_output"}}
                            )
                        out += sse_event(
                            {
                                "event_type": "step.delta",
                                "index": text_step,
                                "delta": {"type": "text", "text": content_piece},
                            }
                        )
                        yield out

                    for image_block in openai_images_to_interaction_blocks(delta.get("images")):
                        out = close_thought_step()
                        if text_step is None:
                            idx = next_index
                            next_index += 1
                            text_step = idx
                            out += sse_event(
                                {"event_type": "step.start", "index": idx, "step": {"type": "model_output"}}
                            )
                        out += sse_event(
                            {
                                "event_type": "step.delta",
                                "index": text_step,
                                "delta": image_block,
                            }
                        )
                        yield out

                    for tc in delta.get("tool_calls") or []:
                        if not isinstance(tc, dict):
                            continue
                        t_idx = tc.get("index", 0)
                        tool_key = (c_idx, t_idx)
                        st = tool_state.get(tool_key)
                        if st is None:
                            st = {"id": "", "name": "", "started": False, "index": None, "pending_args": []}
                            tool_state[tool_key] = st
                            tool_order.append(tool_key)
                        if tc.get("id"):
                            st["id"] = tc["id"]
                        fn = tc.get("function") or {}
                        if fn.get("name"):
                            st["name"] = fn["name"]
                        arg_fragment = fn.get("arguments")
                        if isinstance(arg_fragment, str) and arg_fragment:
                            if st["started"]:
                                yield sse_event(
                                    {
                                        "event_type": "step.delta",
                                        "index": st["index"],
                                        "delta": {"type": "arguments_delta", "arguments": arg_fragment},
                                    }
                                )
                            else:
                                st["pending_args"].append(arg_fragment)
                        out = ensure_tool_started(tool_key)
                        if out:
                            yield out

                    if fr in ("tool_calls", "function_call"):
                        for tool_key in tool_order:
                            out = ensure_tool_started(tool_key)
                            if out:
                                yield out

            for tool_key in tool_order:
                out = ensure_tool_started(tool_key)
                if out:
                    yield out

            closing = close_thought_step() + close_text_step()
            for tool_key in tool_order:
                st = tool_state[tool_key]
                if st["started"]:
                    closing += sse_event({"event_type": "step.stop", "index": st["index"]})
            if closing:
                yield closing

            if has_tool_calls:
                status = "requires_action"
            elif finish_reason in ("length", "content_filter"):
                status = "incomplete"
            else:
                status = "completed"

            interaction_obj: dict[str, Any] = {
                "id": interaction_id,
                "object": "interaction",
                "status": status,
                "model": requested_model,
            }
            usage_obj = interaction_usage_from_openai(last_usage)
            if usage_obj:
                interaction_obj["usage"] = usage_obj
            yield sse_event({"event_type": "interaction.completed", "interaction": interaction_obj})
        except httpx.HTTPError as exc:
            yield sse_event(
                {
                    "event_type": "error",
                    "error": {"code": "upstream_error", "message": f"RouterAI stream failed: {exc}"},
                }
            )
        finally:
            await resp.aclose()
            await client.aclose()

    return StreamingResponse(
        interaction_sse(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.api_route(
    "/{full_path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
)
async def fallback(full_path: str) -> PlainTextResponse:
    return PlainTextResponse(
        f"Path /{full_path} is not mapped to RouterAI /api/v1 endpoints.",
        status_code=501,
    )


async def _pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
    try:
        while True:
            data = await src.read(65536)
            if not data:
                break
            dst.write(data)
            await dst.drain()
    except (ConnectionError, OSError, asyncio.CancelledError):
        pass
    finally:
        try:
            dst.close()
        except Exception:
            pass


async def _relay(
    client_reader: asyncio.StreamReader,
    client_writer: asyncio.StreamWriter,
    remote_reader: asyncio.StreamReader,
    remote_writer: asyncio.StreamWriter,
) -> None:
    tasks = [
        asyncio.create_task(_pipe(client_reader, remote_writer)),
        asyncio.create_task(_pipe(remote_reader, client_writer)),
    ]
    try:
        _done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for writer in (client_writer, remote_writer):
            try:
                writer.close()
            except Exception:
                pass


async def _handle_front_connection(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    internal_port: int,
    tls_context: ssl.SSLContext | None = None,
) -> None:
    """Принимает запросы браузера: CONNECT туннелирует, остальное отдаёт FastAPI."""
    try:
        first_line = await asyncio.wait_for(reader.readline(), timeout=30)
    except Exception:
        writer.close()
        return
    if not first_line:
        writer.close()
        return

    if first_line.lstrip().upper().startswith(b"CONNECT "):
        parts = first_line.split()
        if len(parts) < 2:
            writer.write(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await writer.drain()
            writer.close()
            return
        target = parts[1].decode("latin-1")
        try:
            while True:
                line = await asyncio.wait_for(reader.readline(), timeout=15)
                if not line or line in (b"\r\n", b"\n"):
                    break
        except Exception:
            pass
        host, port = _parse_host_port(target, 443)
        if tls_context is not None and host.lower() in INTERCEPT_HOSTS:
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            try:
                await asyncio.wait_for(writer.start_tls(tls_context), timeout=15)
                remote_reader, remote_writer = await asyncio.open_connection(
                    "127.0.0.1", internal_port
                )
            except Exception:
                writer.close()
                return
            await _relay(reader, writer, remote_reader, remote_writer)
            return
        try:
            remote_reader, remote_writer = await asyncio.wait_for(
                asyncio.open_connection(host, port), timeout=15
            )
        except Exception:
            writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await writer.drain()
            writer.close()
            return
        writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await writer.drain()
        await _relay(reader, writer, remote_reader, remote_writer)
        return

    try:
        remote_reader, remote_writer = await asyncio.open_connection("127.0.0.1", internal_port)
    except Exception:
        writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        await writer.drain()
        writer.close()
        return
    remote_writer.write(first_line)
    await remote_writer.drain()
    await _relay(reader, writer, remote_reader, remote_writer)


async def _serve() -> None:
    import uvicorn

    tls_context = _prepare_intercept_tls()
    internal_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    internal_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    internal_sock.bind(("127.0.0.1", 0))
    internal_sock.listen(128)
    internal_port = internal_sock.getsockname()[1]

    class _InternalServer(uvicorn.Server):
        @contextlib.contextmanager
        def capture_signals(self):
            yield

    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=internal_port,
        log_level="warning",
        access_log=False,
    )
    server = _InternalServer(config)
    uvicorn_task = asyncio.create_task(server.serve(sockets=[internal_sock]))
    try:
        while not server.started:
            if uvicorn_task.done():
                await uvicorn_task
                raise RuntimeError("uvicorn failed to start")
            await asyncio.sleep(0.01)
        public_server = await asyncio.start_server(
            lambda r, w: _handle_front_connection(r, w, internal_port, tls_context),
            host="127.0.0.1",
            port=PUBLIC_PORT,
            reuse_address=True,
        )
        print(
            f"Прокси запущен: http://127.0.0.1:{PUBLIC_PORT} "
            "(Gemini API + HTTP/CONNECT прокси для остальных сайтов)",
            flush=True,
        )
        async with public_server:
            await public_server.serve_forever()
    finally:
        server.should_exit = True
        with contextlib.suppress(Exception):
            await uvicorn_task


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(_serve())
