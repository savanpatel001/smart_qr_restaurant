-- MySQL 8.x Migration 001: Daily Tracking Timezone & Accurate Lifecycle Milestone Timestamps
-- Safe to execute on existing DineFlow QR databases preserving all historical records.

ALTER TABLE restaurants
  ADD COLUMN IF NOT EXISTS timezone VARCHAR(64) NOT NULL DEFAULT 'Asia/Kolkata' AFTER prep_sla_minutes;

ALTER TABLE orders
  ADD COLUMN IF NOT EXISTS accepted_at DATETIME NULL AFTER created_at,
  ADD COLUMN IF NOT EXISTS preparing_at DATETIME NULL AFTER accepted_at,
  ADD COLUMN IF NOT EXISTS ready_at DATETIME NULL AFTER preparing_at,
  ADD COLUMN IF NOT EXISTS served_at DATETIME NULL AFTER ready_at,
  ADD COLUMN IF NOT EXISTS completed_at DATETIME NULL AFTER served_at,
  ADD COLUMN IF NOT EXISTS cancelled_at DATETIME NULL AFTER completed_at;

ALTER TABLE waiter_calls
  ADD COLUMN IF NOT EXISTS assigned_at DATETIME NULL AFTER assigned_staff_id,
  ADD COLUMN IF NOT EXISTS accepted_at DATETIME NULL AFTER assigned_at;

CREATE INDEX idx_orders_rest_created ON orders (restaurant_id, created_at);
CREATE INDEX idx_payments_status_paid ON payments (status, paid_at);
CREATE INDEX idx_waiter_rest_created ON waiter_calls (restaurant_id, created_at);
CREATE INDEX idx_billreq_rest_created ON bill_requests (restaurant_id, created_at);
CREATE INDEX idx_creq_rest_created ON customer_requests (restaurant_id, created_at);
