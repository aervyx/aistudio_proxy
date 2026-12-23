# aistudio_proxy

Локальный прокси, транслирующий Gemini API (Google AI Studio) в OpenAI-совместимый API RouterAI (`/chat/completions`). Позволяет подключать клиентов Gemini (OpenCode, SDK и др.) к RouterAI без изменения клиентского кода.

## Возможности

- `generateContent` и `streamGenerateContent` (включая SSE), `countTokens`.
- Interactions API (`/v1beta/interactions`, non-stream и SSE-стриминг).
- Текст, `tools` / `function_call`, structured output, `thinking` / `thinkingLevel`.
- Генерация и редактирование изображений (Nano Banana): `imageConfig` / `response_format`, маски, `task` (`layers`, `upscale`, `svg`), алиасы моделей изображений.
- Подмена моделей Gemini на модели RouterAI через `DEFAULT_MODEL_MAP` и переменную `ROUTERAI_MODEL_MAP`.
- Ошибки RouterAI (включая встроенные `{"error": ...}` с HTTP 200) возвращаются клиенту с корректным HTTP-статусом и сообщением.
- Проброс остальных запросов: тот же порт можно указать браузеру или системе как HTTP-прокси. Запросы к сторонним сайтам (обычный HTTP и HTTPS через `CONNECT`) прозрачно пробрасываются на целевые сайты; маршруты Gemini обрабатываются только для локального адреса прокси.
- HTTPS-перехват Gemini: при `CONNECT` к `generativelanguage.googleapis.com:443` прокси завершает TLS локальным сертификатом и передаёт расшифрованный запрос в свои Gemini-маршруты (`/v1beta/models/...`, `/v1beta/interactions`), подменяя ключ на `ROUTERAI_API_KEY`. Остальные HTTPS-сайты по-прежнему идут через обычный туннель.

## Запуск

Требования: Python 3.11+, `fastapi`, `uvicorn`, `httpx`; для HTTPS-перехвата Gemini — `cryptography`.

```powershell
pip install fastapi uvicorn httpx cryptography
$env:ROUTERAI_API_KEY = "sk-..."
$env:PORT = "8080"   # необязательно, по умолчанию 8080
python proxy.py
```

Прокси слушает `http://127.0.0.1:<PORT>`.

Пример запроса:

```bash
curl http://127.0.0.1:8080/v1beta/models/gemini-2.5-flash:generateContent \
  -H "Content-Type: application/json" \
  -H "x-goog-api-key: AIza-any" \
  -d '{"contents":[{"role":"user","parts":[{"text":"Привет"}]}]}'
```

Клиентский Google-ключ не обязателен: если задан `ROUTERAI_API_KEY`, используется он, а клиентский ключ в RouterAI не передаётся.

### Клиенты, которые ходят на `generativelanguage.googleapis.com`

Прокси может перехватывать HTTPS-запросы к `generativelanguage.googleapis.com` через обычный `CONNECT`-прокси. При первом запуске создаётся локальный CA в `~/.aistudio_proxy/ca.pem` (каталог меняется `PROXY_CA_DIR`). Чтобы Node-клиент (в том числе бэкенд приложения) пошёл через прокси, задайте перед запуском:

```powershell
$env:HTTP_PROXY = "http://127.0.0.1:8080"
$env:HTTPS_PROXY = "http://127.0.0.1:8080"
$env:NODE_USE_ENV_PROXY = "1"   # или NODE_OPTIONS="--use-env-proxy"
$env:NODE_EXTRA_CA_CERTS = "$HOME\.aistudio_proxy\ca.pem"
```

После этого запросы клиента к `https://generativelanguage.googleapis.com/v1beta/...` попадут в прокси и будут переведены в RouterAI; ключ клиента может быть любым непустым. Для браузера, использующего прокси, нужно дополнительно доверить `ca.pem` (см. раздел ниже).

### Свой сертификат для HTTPS-перехвата

По умолчанию прокси сам создаёт локальный CA и сертификат сервера в `PROXY_CA_DIR` (`~/.aistudio_proxy`) при первом запуске, если файлов ещё нет:

- `ca.pem`, `ca.key` — корневой CA, который нужно добавить в доверенные;
- `server.pem`, `server.key` — сертификат для `generativelanguage.googleapis.com`.

Чтобы перевыпустить сертификаты, удалите каталог `PROXY_CA_DIR` (или файлы в нём) и перезапустите прокси. Для использования собственных сертификатов положите в `PROXY_CA_DIR` файлы с такими же именами: `ca.pem`, `ca.key`, `server.pem`, `server.key`. Приватные ключи должны быть в PEM без пароля, а `server.pem` — содержать SAN для всех хостов из `PROXY_INTERCEPT_HOSTS`.

#### Выпуск через OpenSSL

Команды ниже — для bash (Linux, macOS; на Windows — WSL или Git Bash). В Git Bash на Windows добавьте `export MSYS_NO_PATHCONV=1`, иначе аргументы вида `/CN=...` будут преобразованы в пути Windows. В PowerShell на Windows сначала создайте каталог:

```powershell
New-Item -ItemType Directory -Force "$HOME\.aistudio_proxy" | Out-Null
```

```bash
CERT_DIR="$HOME/.aistudio_proxy"
mkdir -p "$CERT_DIR"
cd "$CERT_DIR"

# 1. Корневой CA
openssl genrsa -out ca.key 2048
openssl req -x509 -new -key ca.key -sha256 -days 3650 \
  -subj "/CN=aistudio_proxy Local CA" \
  -addext "basicConstraints=critical,CA:TRUE" \
  -addext "keyUsage=critical,keyCertSign,cRLSign" \
  -out ca.pem

# 2. Сертификат сервера для перехватываемого хоста
openssl genrsa -out server.key 2048
openssl req -new -key server.key \
  -subj "/CN=generativelanguage.googleapis.com" \
  -out server.csr

cat > server.ext <<'EOF'
basicConstraints=CA:FALSE
keyUsage=digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth
subjectAltName=DNS:generativelanguage.googleapis.com
subjectKeyIdentifier=hash
authorityKeyIdentifier=keyid,issuer
EOF

openssl x509 -req -in server.csr -CA ca.pem -CAkey ca.key -CAcreateserial \
  -out server.pem -days 825 -sha256 -extfile server.ext
```

Для нескольких хостов перечислите их в `subjectAltName` через запятую (`DNS:host1,DNS:host2`) и задайте тот же список в `PROXY_INTERCEPT_HOSTS`. На macOS/Linux ограничьте доступ к ключам: `chmod 600 ca.key server.key`.

В PowerShell файл `server.ext` можно создать так:

```powershell
@'
basicConstraints=CA:FALSE
keyUsage=digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth
subjectAltName=DNS:generativelanguage.googleapis.com
subjectKeyIdentifier=hash
authorityKeyIdentifier=keyid,issuer
'@ | Set-Content -Encoding ascii "$HOME\.aistudio_proxy\server.ext"
```

#### Доверие CA в разных ОС

**Windows** (текущий пользователь, без прав администратора; Chrome и Edge используют хранилище Windows):

```powershell
certutil -user -addstore Root "$HOME\.aistudio_proxy\ca.pem"
```

**macOS** (связка ключей пользователя):

```bash
security add-trusted-cert -d -r trustRoot \
  -k ~/Library/Keychains/login.keychain-db ~/.aistudio_proxy/ca.pem
```

Для доверия для всех пользователей используйте системную связку `/Library/Keychains/System.keychain` с `sudo`.

**Linux (Debian/Ubuntu)**:

```bash
sudo cp ~/.aistudio_proxy/ca.pem /usr/local/share/ca-certificates/aistudio_proxy.crt
sudo update-ca-certificates
```

**Linux (Fedora/RHEL/CentOS)**:

```bash
sudo cp ~/.aistudio_proxy/ca.pem /etc/pki/ca-trust/source/anchors/aistudio_proxy.pem
sudo update-ca-trust
```

**Linux (Arch)**:

```bash
sudo trust anchor --store ~/.aistudio_proxy/ca.pem
```

Для Chrome/Chromium в Linux может дополнительно понадобиться NSS-хранилище (`libnss3-tools`):

```bash
certutil -d sql:$HOME/.pki/nssdb -A -t "C,," -n "aistudio_proxy" -i ~/.aistudio_proxy/ca.pem
```

**Node.js (все ОС)**: системное хранилище не используется, путь к CA задаётся отдельно:

```powershell
$env:NODE_EXTRA_CA_CERTS = "$HOME\.aistudio_proxy\ca.pem"
```

```bash
export NODE_EXTRA_CA_CERTS="$HOME/.aistudio_proxy/ca.pem"
```

Не передавайте `ca.key` и `server.key` третьим лицам и не коммитьте их в репозиторий.

## Эндпоинты

| Метод | Путь | Назначение |
|---|---|---|
| `GET` | `/{version}/models` | список моделей |
| `GET` | `/{version}/models/{model}` | информация о модели |
| `POST` | `/{version}/models/{model}:generateContent` | генерация ответа |
| `POST` | `/{version}/models/{model}:streamGenerateContent` | потоковая генерация (SSE) |
| `POST` | `/{version}/models/{model}:countTokens` | подсчёт токенов |
| `POST` | `/{version}/interactions` | Interactions API |

## Переменные окружения

| Переменная | По умолчанию | Описание |
|---|---|---|
| `ROUTERAI_API_KEY` | — | ключ RouterAI; приоритетнее клиентского ключа |
| `ROUTERAI_ALLOW_CLIENT_TOKEN` | `false` | использовать клиентский ключ вместо серверного |
| `ROUTERAI_BASE_URL` | `https://routerai.ru/api/v1` | базовый URL RouterAI |
| `ROUTERAI_TIMEOUT` | `120` | таймаут обычных запросов, сек |
| `ROUTERAI_IMAGE_TIMEOUT` | `600` | таймаут запросов генерации изображений, сек |
| `ROUTERAI_MODEL_MAP` | — | JSON-объект с дополнительными/переопределяющими алиасами моделей |
| `ROUTERAI_MODEL_PREFIX` | `google/` | префикс для моделей, отсутствующих в карте |
| `PROXY_FORWARD_TIMEOUT` | `60` | таймаут проброса запросов сторонних сайтов, сек |
| `PROXY_INTERCEPT_HOSTS` | `generativelanguage.googleapis.com` | хосты через запятую, для которых выполняется HTTPS-перехват; пусто — отключить |
| `PROXY_CA_DIR` | `~/.aistudio_proxy` | каталог для локального CA и сертификата перехвата |
| `PORT` | `8080` | порт прокси (только `127.0.0.1`) |

## Тесты

Офлайн- и live-тесты описаны в [`tests/README.md`](tests/README.md).
