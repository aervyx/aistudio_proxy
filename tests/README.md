# Тесты прокси

Запускаются обычным Python, без pytest. Все скрипты возвращают код выхода `0` при успехе и `1` при ошибке.
Секреты в тестах не хранятся: для живых тестов ключ RouterAI передаётся только через окружение запущенного `proxy.py`.

## Зависимости

- Python 3.11+ (используется синтаксис `X | Y` в `proxy.py`)
- Пакеты из окружения `proxy.py`: `fastapi`, `httpx`, `uvicorn` и т.д.
- Для live-тестов картинок: `Pillow`, `numpy`
- Для `test_image_mock_e2e.py`: `httpx` + `starlette`/`fastapi` (`TestClient`)

## Офлайн-тесты (без ключа RouterAI)

Конвертация запросов/ответов Gemini API и Interactions API, без обращения к RouterAI:

```powershell
python tests\test_units.py
python tests\test_interactions_units.py
python tests\test_image_units.py
```

Сквозной мок-тест с фейковым RouterAI на `127.0.0.1:8782` (сам поднимает сервер, живой ключ не нужен):

```powershell
python tests\test_image_mock_e2e.py
```

Проброс сторонних сайтов, CONNECT-туннель, HTTPS-перехват `generativelanguage.googleapis.com` и работа Gemini API через тот же порт:

```powershell
python tests\test_forward_proxy.py
```

`test_interactions_units.py` использует обезличенный фикстур `tests/fixtures/capture_requests.jsonl`
(реальные запросы OpenCode 2.5.1 к `/v1beta/interactions`, без заголовков и ключей).

## Live-тесты (нужен ключ RouterAI и запущенный прокси)

Запустите прокси в отдельном терминале:

```powershell
$env:ROUTERAI_API_KEY = "sk-..."
$env:PORT = "8770"
python proxy.py
```

Live-тесты обращаются к `http://127.0.0.1:8770` по умолчанию. Другой адрес задаётся переменной `PROXY_URL`:

```powershell
$env:PROXY_URL = "http://127.0.0.1:8770"
```

### Interactions API

Проверяет текст, стриминг SSE, thinking, `thinking_summaries`, вызов инструмента с продолжением, генерацию заголовка, ошибки:

```powershell
python tests\test_interactions_e2e.py
```

### Генерация изображений (Nano Banana 3)

Проверяет `generateContent` (text-to-image, стриминг, редактирование, `imageConfig`), Interactions (`aspect_ratio`, `image_size`, `background: transparent`, `task: layers/upscale/svg_layering`, маска). Тест сохраняет результат в `tests/_output/image_live/` (каталог в `.gitignore`).

```powershell
python tests\test_image_live_e2e.py
```

Можно запустить отдельные блоки:

```powershell
python tests\test_image_live_e2e.py text2img_gen stream_gen transparent layers
```

Доступные блоки: `text2img_gen`, `stream_gen`, `transparent`, `stream_inter`, `layers`, `upscale`, `mask`, `svg`.
Таймаут запросов задаётся `LIVE_TEST_TIMEOUT` (по умолчанию 620 с; сложные слои и 8K генерируются долго).

### Базовые тесты generateContent

```powershell
python tests\test_proxy2.py   # проверки с PASS/FAIL, прокси по умолчанию на порту 8765
python tests\test_proxy.py    # ручной smoke-вывод запросов/ответов (без проверок)
```

Для них `PROXY_URL` по умолчанию `http://127.0.0.1:8765`; можно запустить прокси на 8765 или указать `PROXY_URL`.
