"""Build the retailer context for a simulated outbound call."""

from datetime import datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from load_data import ROOT
from tools import open_database


IST = ZoneInfo("Asia/Kolkata")
CROSS_SELL_PRODUCTS = {
    "Saffola Gold replenishment": ("P006", "P007"),
    "Livon / Set Wet personal care cross-sell": ("P012", "P013", "P014", "P015"),
    "Saffola Oats cross-sell": ("P009", "P010", "P011"),
    "Parachute 200 ml to 500 ml trade-up": ("P001",),
}


def build_pre_call_brief(
    retailer_id: str,
    database_path: Path = ROOT / "marico.db",
    *,
    now: datetime | None = None,
) -> dict:
    current = now or datetime.now(IST)
    if current.utcoffset() is None:
        raise ValueError("now must include a time zone")
    local_time = current.astimezone(IST).time()
    with open_database(database_path) as connection:
        retailer = connection.execute(
            """SELECT r.Retailer_Name, r.Distributor_ID, p.Preferred_Language,
                      p.Preferred_Calling_Window, p.Do_Not_Call_Flag,
                      p.Purchase_Frequency_Days, p.Cross_Sell_Opportunity
               FROM retailer_master r JOIN retailer_preferences p USING (Retailer_ID)
               WHERE r.Retailer_ID = ?""",
            (retailer_id,),
        ).fetchone()
        if retailer is None:
            raise LookupError(f"Unknown retailer: {retailer_id}")

        window = retailer["Preferred_Calling_Window"]
        start, end = (time.fromisoformat(value) for value in window.split("-"))
        blocked = retailer["Do_Not_Call_Flag"] == "Yes"
        frequency = retailer["Purchase_Frequency_Days"]
        distributor_id = retailer["Distributor_ID"]
        brief = {
            "retailer_id": retailer_id,
            "retailer_name": retailer["Retailer_Name"],
            "distributor_id": distributor_id,
            "preferred_language": retailer["Preferred_Language"],
            "calling_window_ist": window,
            "within_calling_window": start <= local_time < end,
            "blocked": blocked,
            "replenishments": [],
            "cross_sell": None,
        }

        history = connection.execute(
            """SELECT h.SKU_ID, p.Product_Name, p.Pack_Size, p.Selling_Unit,
                      p.MOQ_Units, h.Days_Since_Last_Order, h.Last_Order_Quantity_Units,
                      h.Average_Monthly_Quantity_Units, i.Available_Stock_Units
               FROM purchase_history h JOIN product_master p USING (SKU_ID)
               JOIN distributor_inventory i USING (SKU_ID)
               WHERE h.Retailer_ID = ? AND i.Distributor_ID = ?
                 AND i.Available_Stock_Units >= p.MOQ_Units
               ORDER BY h.Days_Since_Last_Order DESC, h.SKU_ID""",
            (retailer_id, distributor_id),
        )
        for row in history:
            urgency = row["Days_Since_Last_Order"] / frequency
            if urgency < 0.8 or len(brief["replenishments"]) == 3:
                break
            suggested = min(
                row["Available_Stock_Units"],
                max(row["Last_Order_Quantity_Units"], round(row["Average_Monthly_Quantity_Units"])),
            )
            if suggested >= row["MOQ_Units"]:
                brief["replenishments"].append({
                    "sku_id": row["SKU_ID"],
                    "product": row["Product_Name"],
                    "pack_size": row["Pack_Size"],
                    "unit": row["Selling_Unit"],
                    "quantity": suggested,
                    "urgency_score": round(urgency, 2),
                })

        core_skus = {item["sku_id"] for item in brief["replenishments"]}
        opportunity = retailer["Cross_Sell_Opportunity"]
        for sku_id in CROSS_SELL_PRODUCTS.get(opportunity, ()):
            if sku_id in core_skus:
                continue
            product = connection.execute(
                """SELECT p.SKU_ID, p.Product_Name, p.Pack_Size
                   FROM product_master p JOIN distributor_inventory i USING (SKU_ID)
                   WHERE p.SKU_ID = ? AND i.Distributor_ID = ?
                     AND i.Available_Stock_Units >= p.MOQ_Units
                     AND NOT EXISTS (
                         SELECT 1 FROM purchase_history h WHERE h.SKU_ID = p.SKU_ID
                           AND h.Retailer_ID = ? AND h.Days_Since_Last_Order <= ?
                     )""",
                (sku_id, distributor_id, retailer_id, frequency),
            ).fetchone()
            if product:
                brief["cross_sell"] = {
                    "sku_id": product["SKU_ID"],
                    "product": product["Product_Name"],
                    "pack_size": product["Pack_Size"],
                    "opportunity": opportunity,
                    "pitch_after_core_item_agreed": True,
                }
                break
    return brief
