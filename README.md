# DineFlow QR — Smart QR Restaurant Management System

## Demo Links & Access Credentials (Local / Self-Hosted)

After copying `.env.example` to `.env`, running `python seed.py`, and starting the server (`python run.py`), open these four portals:

| Portal | Demo Link | Username | Password |
| :--- | :--- | :--- | :--- |
| **Customer QR Ordering Website** | [http://127.0.0.1:5000/table/tbl-01-a9f4c2](http://127.0.0.1:5000/table/tbl-01-a9f4c2) *(or [Menu](http://127.0.0.1:5000/menu))* | — | No password required (QR guest access) |
| **Manager Portal** | [http://127.0.0.1:5000/manager/login](http://127.0.0.1:5000/manager/login) | `manager` | `ManagerPass!123` |
| **Kitchen Dashboard (KDS)** | [http://127.0.0.1:5000/kitchen/login](http://127.0.0.1:5000/kitchen/login) | `kitchen` | `KitchenPass!123` |
| **Waiter Floor Desk** | [http://127.0.0.1:5000/waiter/login](http://127.0.0.1:5000/waiter/login) | `waiter` | `WaiterPass!123` |

> **Note:** Replace `http://127.0.0.1:5000` with your `BASE_URL` domain when deployed, and change default passwords in `.env` before production use.

## Setup & Running (Windows / PowerShell)

1. Activate virtual environment and copy environment settings:
   ```powershell
   .\.venv\Scripts\Activate.ps1
   Copy-Item .env.example .env
   ```
2. Configure `.env` with your MySQL credentials (`MYSQL_HOST`, `MYSQL_USER`, `MYSQL_PASSWORD`, `MYSQL_DB`) or `DATABASE_URL`, `SECRET_KEY`, and optionally `DEFAULT_CURRENCY_SYMBOL=₹` for INR.
3. Initialize schema & seed data:
   ```powershell
   python seed.py
   ```
4. Start the server:
   - Development: `$env:FLASK_DEBUG='true'; python run.py`
   - Default (safe mode, debug off): `python run.py`
   - Production WSGI (Linux/macOS): `gunicorn -b 0.0.0.0:5000 wsgi:application`
   - Production WSGI (Windows with Waitress): `waitress-serve --host=0.0.0.0 --port=5000 wsgi:application`

## Database Backup & Recovery

Create a timestamped backup automatically using the active `.env` (`MYSQL_*` or `DATABASE_URL`):

```powershell
python scripts/backup_db.py
```

By default backups are saved in `./backups/` (`dineflow_mysql_YYYYMMDD_HHMMSS.sql` or `dineflow_sqlite_YYYYMMDD_HHMMSS.db`). Pass `--output-dir D:\db_backups` to choose another destination.

### Restoring from Backup

- **MySQL:**
  ```powershell
  mysql -h 127.0.0.1 -u smart_qr_user -p smart_qr_restaurant < backups\dineflow_mysql_YYYYMMDD_HHMMSS.sql
  ```
- **SQLite:** Stop the Flask process cleanly and copy the `.db` backup over your configured `DATABASE_URL` file path.

## Running Automated Tests

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```
