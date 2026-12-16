# DineFlow QR — Smart QR Restaurant Management System

A production-ready QR table ordering, real-time Kitchen Display System (KDS), Waiter Floor Desk, POS / dynamic UPI payment, and centralized Manager Control Center built with Flask, MySQL/SQLAlchemy, Flask-SocketIO, and Bootstrap 5.

## Demo Links & Portals (Local / Deployed Base URL)

When running locally (`python run.py`), open `http://127.0.0.1:5000` (or replace with your LAN IP / production `BASE_URL` domain):

### 1. Customer QR Ordering Website
| Feature / Page | Demo URL | Route |
| :--- | :--- | :--- |
| **Landing Page** | http://127.0.0.1:5000/ | `/` |
| **Table QR Scan Landing** | http://127.0.0.1:5000/table/`<qr_token>` | `/table/<qr_token>` |
| **Digital Menu** *(EN / GU / HI)* | http://127.0.0.1:5000/menu | `/menu` |
| **Dish Customization** | http://127.0.0.1:5000/food/1 | `/food/<item_id>` |
| **Cart & Checkout** | http://127.0.0.1:5000/cart | `/cart` |
| **Live Order Tracking & UPI Pay** | http://127.0.0.1:5000/track-order | `/track-order` |
| **Digital Receipt / PDF Invoice** | http://127.0.0.1:5000/orders/`<order_code>`/invoice | `/orders/<order_code>/invoice` |

### 2. Kitchen Display System (KDS)
| Portal / Endpoint | Demo URL | Access Role |
| :--- | :--- | :--- |
| **Kitchen Login** | http://127.0.0.1:5000/kitchen/login | `kitchen` / `manager` |
| **Live KDS Ticket Board** | http://127.0.0.1:5000/kitchen | `kitchen` / `manager` |
| **Live Kitchen JSON Feed** | http://127.0.0.1:5000/api/kitchen/orders | `kitchen` / `manager` |

### 3. Waiter Floor Desk
| Portal / Endpoint | Demo URL | Access Role |
| :--- | :--- | :--- |
| **Waiter Login** | http://127.0.0.1:5000/waiter/login | `waiter` / `manager` |
| **Waiter Floor Desk** | http://127.0.0.1:5000/waiter | `waiter` / `manager` |
| **Waiter Real-Time Snapshot Feed** | http://127.0.0.1:5000/waiter/api/feed | `waiter` / `manager` |

### 4. Manager Control Center (Central Portal)
| Portal / Module | Demo URL | Access Role |
| :--- | :--- | :--- |
| **Manager Login** | http://127.0.0.1:5000/manager/login | `manager` / `admin` |
| **Daily Operations Dashboard** | http://127.0.0.1:5000/manager/dashboard | `manager` / `admin` |
| **POS & Split-Payment Register** | http://127.0.0.1:5000/manager/pos | `manager` / `admin` |
| **Payments & UPI Transactions** | http://127.0.0.1:5000/manager/payments | `manager` / `admin` |
| **Orders & Order Timeline** | http://127.0.0.1:5000/manager/orders | `manager` / `admin` |
| **Menu & Category Management** | http://127.0.0.1:5000/manager/menu | `manager` / `admin` |
| **Tables & QR Code Generator** | http://127.0.0.1:5000/manager/tables | `manager` / `admin` |
| **Staff & Password Management** | http://127.0.0.1:5000/manager/staff | `manager` / `admin` |
| **Role & Access Control** | http://127.0.0.1:5000/manager/access-control | `manager` / `admin` |
| **Inventory Stock** | http://127.0.0.1:5000/manager/inventory | `manager` / `admin` |
| **Customer Requests & Complaints** | http://127.0.0.1:5000/manager/customer-requests | `manager` / `admin` |
| **Notifications Center** | http://127.0.0.1:5000/manager/notifications | `manager` / `admin` |
| **History, Reports & CSV Export** | http://127.0.0.1:5000/manager/history | `manager` / `admin` |
| **Sales Analytics** | http://127.0.0.1:5000/manager/reports | `manager` / `admin` |
| **UPI & Gateway Payment Settings** | http://127.0.0.1:5000/manager/settings/payment | `manager` / `admin` |
| **Restaurant Settings** | http://127.0.0.1:5000/manager/settings | `manager` / `admin` |
| **System Health & Audit Logs** | http://127.0.0.1:5000/manager/system-health | `manager` / `admin` |

### 5. Auth & Monitoring Utilities
- **Unified Staff Portal Login:** http://127.0.0.1:5000/staff/login
- **Health Check Endpoint (JSON):** http://127.0.0.1:5000/health
- **Seeded Role Accounts (`seed.py`):** Usernames default to `manager`, `kitchen`, and `waiter` with passwords read from `SEED_MANAGER_PASSWORD`, `SEED_KITCHEN_PASSWORD`, and `SEED_WAITER_PASSWORD` (or printed once during `python seed.py` if unset).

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
