"""Combine imported purchase history and orders confirmed in the simulator."""

# Bind :history_retailer_id to a retailer ID for a brief or NULL for the call plan.
# Imported ages describe the workbook snapshot. For a newer confirmed purchase,
# measure elapsed days from its timestamp and retain the historical monthly average.
EFFECTIVE_PURCHASE_HISTORY_SQL = """
WITH purchases AS (
    SELECT Retailer_ID, SKU_ID, Last_Order_Quantity_Units, Average_Monthly_Quantity_Units,
           Days_Since_Last_Order, julianday(Order_Date) AS ordered_at,
           0 AS confirmed, rowid AS purchase_sequence
    FROM purchase_history
    WHERE :history_retailer_id IS NULL OR Retailer_ID = :history_retailer_id
    UNION ALL
    SELECT o.retailer_id, json_extract(item.value, '$.sku_id'),
           json_extract(item.value, '$.quantity'), NULL,
           CAST(julianday(:now) - julianday(o.created_at) AS INTEGER),
           julianday(o.created_at), 1, o.rowid
    FROM orders o JOIN json_each(o.items_json) item
    WHERE o.confirmation_status = 'confirmed' AND julianday(o.created_at) <= julianday(:now)
      AND (:history_retailer_id IS NULL OR o.retailer_id = :history_retailer_id)
), ranked_purchases AS (
    SELECT *, ROW_NUMBER() OVER (
               PARTITION BY Retailer_ID, SKU_ID
               ORDER BY ordered_at DESC, confirmed DESC, purchase_sequence DESC
           ) AS recency,
           FIRST_VALUE(Average_Monthly_Quantity_Units) OVER (
               PARTITION BY Retailer_ID, SKU_ID
               ORDER BY confirmed, ordered_at DESC, purchase_sequence DESC
           ) AS historical_monthly_quantity
    FROM purchases
), effective_purchase_history AS (
    SELECT Retailer_ID, SKU_ID, Last_Order_Quantity_Units, Days_Since_Last_Order,
           COALESCE(historical_monthly_quantity, 0) AS Average_Monthly_Quantity_Units
    FROM ranked_purchases
    WHERE recency = 1
)
"""
