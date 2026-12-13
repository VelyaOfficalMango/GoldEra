[README.md](https://github.com/user-attachments/files/36284311/README.md)
# Золотая Орда (GoldEra)

OSINT-инструмент для поиска и анализа данных по открытым источникам: утечки, телефоны, email, логины, IP, домены, соцсети, юрлица и многое другое. Интерактивное меню + полноценный CLI, отчёты в JSON, работа без обязательных API-ключей.

- Версия: 1.0.0
- Автор: [@kartelmarpk67](https://www.tiktok.com/@kartelmarpk67) (TikTok)
- Лицензия: MIT (см. [LICENSE](LICENSE))
- Правовая оговорка: см. [DISCLAIMER.md](DISCLAIMER.md)

---

## Возможности

| Команда | Что делает |
|---|---|
| `email` | Поиск email в утечках (LeakCheck, XposedOrNot) + проверка регистрации на сервисах + пароли, пасты, репутация |
| `phone` | Поиск телефона в утечках + гео/оператор/валидация/спам-жалобы |
| `username` | Поиск логина в утечках + профили на 29 сайтах (GitHub, Telegram, TikTok и др.) |
| `password` | Проверка пароля по слитым базам (Pwned Passwords, k-анонимность — пароль не уходит в сеть) |
| `breaches` | Каталог известных утечек HIBP: 1000+ утечек (фильтры по домену, .ru, подстроке) |
| `ip` | OSINT по IP: гео, RDAP, BGP/ASN, whois, abuse-контакты, Tor, PTR |
| `domain` | OSINT по домену: RDAP, DNS, поддомены, HTTP-заголовки, CT-логи, Spamhaus DBL, Wayback |
| `mac` | Производитель устройства по MAC-адресу (OUI) |
| `vin` | Расшифровка VIN-номера (база NHTSA) |
| `ssl` | SSL-сертификат домена (SSL Labs) |
| `org` | Организации и ИП по ИНН/ОГРН/названию (ЕГРЮЛ/ЕГРИП ФНС) |
| `bin` | Банк-эмитент по первым 6 цифрам карты (BinList + HandyAPI) |
| `dadata` | DaData: компании, адреса, телефоны, паспорта, автомобили, email, банки |
| `kpro` | KontragentPro: карточка компании, финансы ГИР БО, события, листинг |
| `soc` | Соцсети TikTok/VK/OK: карточки профилей и удалённые фото из веб-архива |
| `providers` | Список всех бесплатных источников |
| `selftest` | Офлайн-проверка внутренних функций (без сети) |
| `menu` | Интерактивное меню (запускается и без команды) |

Бонусы: отчёты в JSON (`--json`), маскирование паролей и хешей в выводе (`--mask`), поддержка прокси, офлайн-каталог утечек.

---

## Требования

- **Python 3.9 или новее** (проверено на 3.12)
- **pip** (ставится вместе с Python)
- Доступ в интернет
- Пакеты из [requirements.txt](requirements.txt):
  - `requests` — обязательно, без него программа не запустится
  - `rich` — рекомендуется: красивый вывод и таблицы
  - `pystyle` — рекомендуется: золотой градиентный баннер
  - `phonenumbers` — рекомендуется: гео/оператор по телефону

Все необязательные пакеты подхватываются автоматически: без них программа тоже работает, просто проще.

---

## Установка

### Windows

1. **Установите Python:**
   - Скачайте установщик с [python.org/downloads](https://www.python.org/downloads/) (кнопка Latest Python 3.x).
   - Запустите установщик и **обязательно поставьте галочку `Add python.exe to PATH`** на первом экране.
   - Нажмите `Install Now`.
2. **Проверьте установку** — откройте PowerShell или терминал Windows:
   ```
   python --version
   ```
   Должно быть `Python 3.9` или новее. Если команда не найдена — перезагрузите компьютер или используйте `py --version` (питоновский лаунчер Windows).
3. **Скачайте проект** и распакуйте в папку, например `C:\GoldEra`.
4. **Откройте терминал в папке проекта:**
   ```
   cd C:\GoldEra
   ```
5. **(Рекомендуется) создайте виртуальное окружение и установите зависимости:**
   ```
   python -m venv .venv
   .venv\Scripts\activate
   pip install -r requirements.txt
   ```
6. **Запустите:**
   ```
   python GoldEra.py
   ```

> Совет: для корректного отображения золотого баннера и таблиц используйте [Windows Terminal](https://aka.ms/terminal) вместо старой консоли cmd.

### macOS

1. **Установите Python** (в macOS по умолчанию есть старый Python — нужен свежий):
   - Через [Homebrew](https://brew.sh/):
     ```
     brew install python
     ```
   - Или скачайте установщик с [python.org/downloads](https://www.python.org/downloads/).
2. **Проверьте установку:**
   ```
   python3 --version
   ```
3. **Скачайте проект** и перейдите в папку:
   ```
   cd ~/Downloads/GoldEra
   ```
4. **Создайте виртуальное окружение и установите зависимости:**
   ```
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   ```
5. **Запустите:**
   ```
   python3 GoldEra.py
   ```

### Linux

**Debian / Ubuntu / Mint:**
```
sudo apt update
sudo apt install -y python3 python3-pip python3-venv
```

**Fedora:**
```
sudo dnf install -y python3 python3-pip
```

**Arch / Manjaro:**
```
sudo pacman -S python python-pip
```

Далее для любого дистрибутива:

```
cd ~/GoldEra
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python3 GoldEra.py
```

> На свежих Ubuntu/Fedora `pip install` без виртуального окружения может завершаться ошибкой `externally-managed-environment` — это защита системы, поэтому и рекомендуется venv (шаг с `python3 -m venv`).

---

## Настройка API-ключей

Все базовые источники **бесплатные и работают без ключей**. Ключи нужны только для трёх сервисов:

| Имя в файле | Сервис | Для чего нужно | Обязателен |
|---|---|---|---|
| `NUMVERIFY_KEY` | [apilayer.net (NumVerify)](https://numverify.com) | Гео и оператор по номеру телефона | Нет |
| `DADATA_API_KEY`, `DADATA_SECRET` | [dadata.ru](https://dadata.ru) | Компании, адреса, паспорта, VIN, банки | Нет (для команды `dadata`) |
| `KPRO_API_KEY` | [kontragentpro.ru](https://kontragentpro.ru) | Карточки и финансы контрагентов | Нет (для команды `kpro`) |

Ключи выдаются бесплатно после регистрации на сайтах сервисов.

**Как подключить:** создайте файл `api_keys.txt` рядом с `GoldEra.py` (формат `ИМЯ = значение`, по одному ключу на строку):

```
NUMVERIFY_KEY = ваш_ключ
DADATA_API_KEY = ваш_ключ
DADATA_SECRET = ваш_секрет
KPRO_API_KEY = ваш_ключ
```

Альтернатива — переменные окружения с теми же именами (они имеют приоритет над файлом).

> Важно: никогда не публикуйте `api_keys.txt` и не коммитьте его в git — он уже добавлен в [.gitignore](.gitignore).

---

## Конфигурация (необязательно)

Программа читает INI-файл по пути `leaksearch.ini` рядом со скриптом, либо `~/.config/leaksearch/config.ini`, либо `~/.leaksearch.ini`:

```ini
[settings]
timeout = 30
limit = 0
proxy = http://user:pass@host:port
```

- `timeout` — таймаут HTTP-запроса в секундах (1–300)
- `limit` — максимум записей на провайдера (0 — без ограничения)
- `proxy` — HTTP(S)-прокси для всех запросов

---

## Быстрый старт

```bash
python GoldEra.py                 # интерактивное меню
python GoldEra.py selftest        # офлайн-проверка: все 68 тестов должны пройти
python GoldEra.py providers       # список бесплатных источников
```

Примеры команд:

```bash
python GoldEra.py email someone@example.com
python GoldEra.py phone +79161234567
python GoldEra.py username some_login --json report.json
python GoldEra.py password            # скрытый ввод пароля
python GoldEra.py ip 8.8.8.8 1.1.1.1
python GoldEra.py domain example.com
python GoldEra.py breaches --ru
python GoldEra.py org 7707083893
python GoldEra.py dadata address "Тверская 1 Москва"
python GoldEra.py soc tiktok_login
```

Результат можно сохранить в JSON: добавьте `--json report.json` (или `--json -` для вывода в stdout).

### Общие опции

| Опция | Описание |
|---|---|
| `--config PATH` | Путь к INI-файлу конфигурации |
| `--providers LIST` | Использовать только перечисленных провайдеров (через запятую) |
| `--timeout SEC` | Таймаут HTTP-запроса (по умолчанию 30) |
| `--limit N` | Лимит записей на провайдера (0 — все) |
| `--mask` | Скрыть пароли/хеши в выводе и JSON-отчёте |
| `--json PATH` | Сохранить JSON-отчёт (`-` — в stdout) |
| `--no-color` | Отключить цвета |
| `--no-banner` | Не печатать баннер |
| `--debug` | Показывать сырые ответы API |

---

## Устранение неполадок

| Проблема | Решение |
|---|---|
| `python не является внутренней или внешней командой` (Windows) | Переустановите Python с галочкой `Add python.exe to PATH` или используйте команду `py` |
| `pip: command not found` | Используйте `python -m pip install -r requirements.txt` |
| `externally-managed-environment` (Linux/macOS) | Используйте виртуальное окружение: `python3 -m venv .venv` → `source .venv/bin/activate` |
| Плоский баннер без золотого градиента | Установите pystyle: `pip install pystyle` |
| Ошибка 401 «ключ не принят» | Проверьте `api_keys.txt`: имя ключа, `=` и лишние пробелы |
| Лимит KontragentPro исчерпан | У сервиса квота 100 запросов в сутки — подождите или зарегистрируйте новый ключ |
| Медленные запросы / обрывы | Увеличьте таймаут: `--timeout 60` |
| Всё сломалось | Запустите `python GoldEra.py selftest` — покажет, какие функции работают офлайн |

---

## Правовая информация

Инструмент предназначен **только для законного использования**: OSINT-исследования, авторизованные аудиты, проверка собственных данных. Вы сами отвечаете за соблюдение законов вашей страны. Подробности — в [DISCLAIMER.md](DISCLAIMER.md).

## Лицензия

Проект распространяется по лицензии MIT — см. [LICENSE](LICENSE).
