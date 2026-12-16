-- MySQL 8.x Migration 003: Composite Indexes for Today-Only Dashboard & Paginated History Queries
-- All historical records remain permanently intact; indexes accelerate IST date-range scans and search.

CREATE INDEX idx_orders_rest_status_created ON orders (restaurant_id, status, created_at);
CREATE INDEX idx_orders_rest_customer ON orders (restaurant_id, customer_name);

CREATE INDEX idx_payments_status_paid_at ON payments (status, paid_at);
CREATE INDEX idx_payments_created_at ON payments (created_at);
CREATE INDEX idx_payments_txn_ref ON payments (transaction_ref);

CREATE INDEX idx_waiter_rest_status_created ON waiter_calls (restaurant_id, status, created_at);

CREATE INDEX idx_billreq_rest_created ON bill_requests (restaurant_id, created_at);
CREATE INDEX idx_billreq_rest_status_created ON bill_requests (restaurant_id, status, created_at);

CREATE INDEX idx_notif_rest_created ON notifications (restaurant_id, created_at);

CREATE INDEX idx_creq_rest_created ON customer_requests (restaurant_id, created_at);
CREATE INDEX idx_creq_rest_status_created ON customer_requests (restaurant_id, status, created_at);

CREATE INDEX idx_login_rest_created ON staff_login_history (restaurant_id, created_at);
CREATE INDEX idx_login_rest_user_created ON staff_login_history (restaurant_id, username_attempted, created_at);

CREATE INDEX idx_audit_rest_actor_created ON audit_logs (restaurant_id, actor_username, created_at);
