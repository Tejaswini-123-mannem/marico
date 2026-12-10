"""Build the Marico SQLite database from the supplied synthetic workbook."""

import argparse
import sqlite3
from contextlib import closing
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from openpyxl import load_workbook

from callback_queue import REQUEST_SCHEMA

ROOT = Path(__file__).resolve().parent
SOURCE_TABLES = {
    "Retailer_Master": 100,
    "Product_Master": 20,
    "Purchase_History": 1000,
    "Distributor_Inventory": 200,
    "Retailer_Preferences": 100,
}
ACTION_TABLES = ("orders", "callbacks", "escalations")

SCHEMA = """
CREATE TABLE retailer_master (
    Retailer_ID TEXT PRIMARY KEY NOT NULL,
    Retailer_Name TEXT NOT NULL,
    City TEXT NOT NULL,
    State TEXT NOT NULL,
    Preferred_Language TEXT NOT NULL,
    Outlet_Type TEXT NOT NULL,
    Retailer_Segment TEXT NOT NULL,
    Distributor_ID TEXT NOT NULL,
    Synthetic_Contact_ID TEXT NOT NULL,
    Estimated_Monthly_Sales_INR NUMERIC NOT NULL
);

CREATE TABLE product_master (
    SKU_ID TEXT PRIMARY KEY NOT NULL,
    Brand TEXT NOT NULL,
    Product_Name TEXT NOT NULL,
    Pack_Size TEXT NOT NULL,
    Category TEXT NOT NULL,
    MRP_INR NUMERIC NOT NULL,
    Distributor_Billing_Price_INR NUMERIC NOT NULL CHECK (Distributor_Billing_Price_INR >= 0),
    Selling_Unit TEXT NOT NULL,
    MOQ_Units INTEGER NOT NULL CHECK (MOQ_Units > 0)
);

CREATE TABLE purchase_history (
    Transaction_ID TEXT PRIMARY KEY NOT NULL,
    Retailer_ID TEXT NOT NULL REFERENCES retailer_master(Retailer_ID),
    SKU_ID TEXT NOT NULL REFERENCES product_master(SKU_ID),
    Order_Date TEXT NOT NULL,
    Last_Order_Quantity_Units INTEGER NOT NULL,
    Previous_Order_Quantity_Units INTEGER NOT NULL,
    Average_Monthly_Quantity_Units NUMERIC NOT NULL,
    Days_Since_Last_Order INTEGER NOT NULL
);

CREATE INDEX purchase_history_retailer_idx ON purchase_history(Retailer_ID);

CREATE TABLE distributor_inventory (
    Distributor_ID TEXT NOT NULL,
    SKU_ID TEXT NOT NULL REFERENCES product_master(SKU_ID),
    Available_Stock_Units INTEGER NOT NULL CHECK (Available_Stock_Units >= 0),
    Stock_Status TEXT NOT NULL,
    Last_Updated TEXT NOT NULL,
    PRIMARY KEY (Distributor_ID, SKU_ID)
);

CREATE TABLE retailer_preferences (
    Retailer_ID TEXT PRIMARY KEY NOT NULL REFERENCES retailer_master(Retailer_ID),
    Preferred_Calling_Window TEXT NOT NULL,
    Preferred_Language TEXT NOT NULL,
    Preferred_Brands TEXT NOT NULL,
    Purchase_Frequency_Days INTEGER NOT NULL CHECK (Purchase_Frequency_Days > 0),
    Typical_Order_Value_INR NUMERIC NOT NULL,
    Cross_Sell_Opportunity TEXT NOT NULL,
    Do_Not_Call_Flag TEXT NOT NULL CHECK (Do_Not_Call_Flag IN ('Yes', 'No'))
);

CREATE TABLE orders (
    order_id TEXT PRIMARY KEY NOT NULL,
    retailer_id TEXT NOT NULL REFERENCES retailer_master(Retailer_ID),
    distributor_id TEXT NOT NULL,
    items_json TEXT NOT NULL,
    total_billing_value_inr NUMERIC NOT NULL,
    confirmation_status TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE callbacks (
    callback_id TEXT PRIMARY KEY NOT NULL,
    retailer_id TEXT NOT NULL REFERENCES retailer_master(Retailer_ID),
    requested_time TEXT NOT NULL,
    reason TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    due_at TEXT,
    claim_token TEXT,
    lease_until TEXT,
    next_attempt_at TEXT,
    retry_count INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX callbacks_due_idx ON callbacks(status, due_at, callback_id);
CREATE INDEX callbacks_retailer_time_idx ON callbacks(retailer_id, due_at);

CREATE TABLE escalations (
    ticket_id TEXT PRIMARY KEY NOT NULL,
    retailer_id TEXT NOT NULL REFERENCES retailer_master(Retailer_ID),
    category TEXT NOT NULL,
    summary TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
""" + REQUEST_SCHEMA + ";"


def load_sheet(connection, sheet, expected_count):
    table = sheet.title.lower()
    columns = tuple(row[1] for row in connection.execute(f"PRAGMA table_info({table})"))
    rows = sheet.values
    header = tuple(next(rows, ()))
    if header[:len(columns)] != columns or any(cell is not None for cell in header[len(columns):]):
        raise ValueError(f"{sheet.title}: expected headers {columns}, found {header}")

    placeholders = ", ".join("?" for _ in columns)
    for row_number, row in enumerate(rows, start=2):
        if all(cell is None for cell in row):
            continue
        values = tuple(
            cell.isoformat() if isinstance(cell, (date, datetime)) else cell
            for cell in row[:len(columns)]
        )
        try:
            connection.execute(f"INSERT INTO {table} VALUES ({placeholders})", values)
        except sqlite3.IntegrityError as error:
            raise ValueError(f"{sheet.title}, row {row_number}: {error}") from error

    count = connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    if count != expected_count:
        raise ValueError(f"{sheet.title}: expected {expected_count} rows, found {count}")
    return count


def build_database(workbook_path: Path, database_path: Path) -> dict[str, int]:
    if database_path.exists():
        raise FileExistsError(f"{database_path} already exists. Choose a new --database path.")

    with TemporaryDirectory(dir=database_path.parent) as directory:
        staged_database = Path(directory) / "marico.db"
        with closing(load_workbook(workbook_path, read_only=True, data_only=True)) as workbook:
            with closing(sqlite3.connect(staged_database)) as connection:
                connection.execute("PRAGMA foreign_keys = ON")
                connection.executescript(SCHEMA)
                with connection:
                    counts = {
                        sheet.lower(): load_sheet(connection, workbook[sheet], expected_count)
                        for sheet, expected_count in SOURCE_TABLES.items()
                    }
                    for table in ACTION_TABLES:
                        counts[table] = connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

        # Publish the complete database without replacing an existing one.
        database_path.hardlink_to(staged_database)
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workbook", type=Path, default=ROOT / "Marico_Synthetic_Data.xlsx")
    parser.add_argument("--database", type=Path, default=ROOT / "marico.db")
    args = parser.parse_args()
    try:
        counts = build_database(args.workbook, args.database)
    except (KeyError, OSError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"Import failed: {error}\n")
    print(f"Created {args.database}")
    for table, count in counts.items():
        print(f"  {table}: {count:,}")


if __name__ == "__main__":
    main()
