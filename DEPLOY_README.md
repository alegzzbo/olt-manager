# Установка OLT Manager на Linux

Архив содержит исходники и документацию. Он не включает Git-историю, конфигурацию с секретами, локальную БД или виртуальное окружение.

## Установка

1. Распакуйте архив в `/opt/olt-man` и установите Python 3.11+, `python3-venv`, `unzip` и MariaDB (если используете MariaDB).
2. Создайте системного пользователя и установите приложение:

```bash
sudo useradd --system --home /opt/olt-man --shell /usr/sbin/nologin olt-man
sudo install -d -o olt-man -g olt-man /opt/olt-man
sudo unzip olt-man-deploy.zip -d /opt/olt-man
sudo chown -R olt-man:olt-man /opt/olt-man
sudo -u olt-man python3 -m venv /opt/olt-man/venv
sudo -u olt-man /opt/olt-man/venv/bin/pip install -r /opt/olt-man/requirements-deploy.txt
sudo install -o olt-man -g olt-man -m 640 /opt/olt-man/config.py.example /opt/olt-man/config.py
```

3. Скопируйте `/opt/olt-man/.env.example` в `/opt/olt-man/.env` и заполните параметры БД и секреты (приложение также читает `.env` напрямую при ручном запуске). Минимальный пример для SQLite:

```ini
OLT_DB_TYPE=sqlite
OLT_SECRET=СЛУЧАЙНЫЙ_СЕКРЕТ_ДЛЯ_СЕССИЙ
OLT_ENCRYPT_KEY=КЛЮЧ_FERNET
# За nginx/другим обратным прокси: число прокси, иначе лимиты запросов и входа общие для всех
#OLT_TRUSTED_PROXIES=1
```

Для MariaDB задайте `OLT_DB_TYPE=mariadb`, `OLT_DB_HOST`, `OLT_DB_PORT`, `OLT_DB_NAME`, `OLT_DB_USER` и `OLT_DB_PASSWORD`. Сгенерируйте значения секретов после установки зависимостей:

```bash
openssl rand -hex 32
/opt/olt-man/venv/bin/python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Защитите файл окружения: `sudo chown olt-man:olt-man /opt/olt-man/.env && sudo chmod 640 /opt/olt-man/.env`.

4. Проверьте `/opt/olt-man/olt-man.service`: он запускает один Gunicorn worker и загружает переменные из `/opt/olt-man/.env`. Если сайт обслуживается через HTTPS, добавьте `OLT_HTTPS=1` в `.env`. Затем установите и запустите службу:

```bash
sudo install -m 644 /opt/olt-man/olt-man.service /etc/systemd/system/olt-man.service
sudo systemctl daemon-reload
sudo systemctl enable --now olt-man
sudo journalctl -u olt-man -f
```

Перед открытием доступа проверьте настройки сети, БД и пароли оборудования. На чистой установке задайте `OLT_INITIAL_ADMIN_PASSWORD` (12–1024 символа) в защищённом окружении сервиса. После первого запуска и входа удалите переменную и смените пароль. Существующие пользователи не изменяются.

Дополнительные инструкции находятся в `docs/ADMIN_GUIDE.md`. `deploy.sh` намеренно не включён: в исходном проекте он копирует только часть файлов в жёстко заданный каталог.