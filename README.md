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

## Запуск

Требования: Python 3.11+, `fastapi`, `uvicorn`, `httpx`.

```powershell
pip install fastapi uvicorn httpx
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
| `PORT` | `8080` | порт прокси (только `127.0.0.1`) |

## Тесты

Офлайн- и live-тесты описаны в [`tests/README.md`](tests/README.md).
