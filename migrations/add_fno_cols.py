"""Add F&O (futures & options) eligibility columns to stocks.

    is_fno           - stock currently has live NSE stock futures (FUTSTK) contracts
    fno_lot_size     - lot size of its nearest live futures contract
    fno_last_expiry  - its furthest live futures expiry. NSE stops listing new
                       months for a stock it is removing from F&O, so a value
                       earlier than other F&O stocks' furthest expiry means it
                       is on its way out.
    fno_updated_at   - when scripts/sync_fno_stocks.py last changed is_fno

Kept up to date daily by scripts/sync_fno_stocks.py.
"""
from sqlalchemy import text
from dotenv import load_dotenv
import os
import sys

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.helpers import get_project_root

if not os.getenv('DATABASE_URL'):
    load_dotenv(get_project_root() / 'web' / '.env')

from app.database import DatabaseManager

STATEMENTS = [
    "ALTER TABLE stocks ADD COLUMN IF NOT EXISTS is_fno BOOLEAN NOT NULL DEFAULT FALSE",
    "ALTER TABLE stocks ADD COLUMN IF NOT EXISTS fno_lot_size INTEGER",
    "ALTER TABLE stocks ADD COLUMN IF NOT EXISTS fno_last_expiry DATE",
    "ALTER TABLE stocks ADD COLUMN IF NOT EXISTS fno_updated_at TIMESTAMP",
    "CREATE INDEX IF NOT EXISTS ix_stocks_is_fno ON stocks (is_fno) WHERE is_fno",
]


def run_migration():
    print("Adding F&O columns to stocks...")
    db = DatabaseManager()
    with db.engine.begin() as conn:
        for stmt in STATEMENTS:
            conn.execute(text(stmt))
    print("Migration successful.")


if __name__ == "__main__":
    run_migration()
