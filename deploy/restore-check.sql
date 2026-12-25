DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM store_order o
        LEFT JOIN (
            -- Old backups predate the stored weighed amount and order discount.
            SELECT line.order_id,
                   SUM(COALESCE((to_jsonb(line)->>'weighed_subtotal')::numeric,
                                line.unit_price * line.quantity)) AS amount
            FROM store_orderline AS line GROUP BY line.order_id
        ) lines ON lines.order_id = o.id
        WHERE lines.order_id IS NULL
           OR o.total <> lines.amount - COALESCE((to_jsonb(o)->>'discount_amount')::numeric, 0)
    ) THEN
        RAISE EXCEPTION 'Order totals disagree with order lines';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM store_product p
        LEFT JOIN (
            SELECT product_id, SUM(quantity_delta) AS quantity
            FROM store_stockmovement GROUP BY product_id
        ) movements ON movements.product_id = p.id
        LEFT JOIN (
            SELECT line.product_id, SUM(line.quantity) AS quantity
            FROM store_orderline line JOIN store_order o ON line.order_id = o.id
            WHERE o.status = 'pending'
            GROUP BY line.product_id
        ) pending ON pending.product_id = p.id
        WHERE p.stock <> COALESCE(movements.quantity, 0)
           OR p.reserved <> COALESCE(pending.quantity, 0)
    ) THEN
        RAISE EXCEPTION 'Stock balances disagree with movements or order reservations';
    END IF;
END
$$;

SELECT (SELECT COUNT(*) FROM auth_user) AS accounts,
       (SELECT COUNT(*) FROM store_product) AS skus,
       (SELECT COUNT(*) FROM store_order) AS orders,
       (SELECT COUNT(*) FROM store_orderline) AS order_lines,
       (SELECT COUNT(*) FROM store_stockmovement) AS stock_movements;
