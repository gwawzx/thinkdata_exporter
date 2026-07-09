SELECT
    p."$part_date" AS event_date,
    p.server_id,
    p.role_id,
    p.payment_name
FROM ta.v_event_94 p
WHERE p."$part_date" = CAST(current_date AS VARCHAR)
LIMIT 10;
