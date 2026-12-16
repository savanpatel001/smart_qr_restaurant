-- MySQL 8.x Migration 004: POS Register, Split Payments, Configurable Methods & Receipt Settings
-- Preserves all existing orders, payments, and historical rows cleanly.

ALTER TABLE payments
  ADD COLUMN IF NOT EXISTS paid_amount DECIMAL(10,2) NOT NULL DEFAULT 0.00 AFTER amount,
  MODIFY COLUMN payment_method VARCHAR(32) NOT NULL DEFAULT 'counter_cash',
  MODIFY COLUMN status ENUM('Unpaid', 'Pending Counter', 'Pending Verification', 'Partially Paid', 'Paid', 'Failed', 'Cancelled', 'Expired') NOT NULL DEFAULT 'Pending Counter';

UPDATE payments SET paid_amount = amount WHERE status = 'Paid' AND paid_amount = 0.00;

ALTER TABLE restaurant_payment_settings
  ADD COLUMN IF NOT EXISTS cash_enabled TINYINT(1) NOT NULL DEFAULT 1 AFTER upi_enabled,
  ADD COLUMN IF NOT EXISTS card_enabled TINYINT(1) NOT NULL DEFAULT 1 AFTER cash_enabled,
  ADD COLUMN IF NOT EXISTS split_enabled TINYINT(1) NOT NULL DEFAULT 1 AFTER card_enabled,
  ADD COLUMN IF NOT EXISTS other_methods_json TEXT NOT NULL AFTER split_enabled,
  ADD COLUMN IF NOT EXISTS receipt_printer_enabled TINYINT(1) NOT NULL DEFAULT 0 AFTER verified_at,
  ADD COLUMN IF NOT EXISTS printer_header_note VARCHAR(255) NOT NULL DEFAULT '' AFTER receipt_printer_enabled;

CREATE TABLE IF NOT EXISTS payment_splits (
  id INT AUTO_INCREMENT PRIMARY KEY,
  payment_id INT NOT NULL,
  order_id INT NOT NULL,
  restaurant_id INT NOT NULL,
  method VARCHAR(32) NOT NULL,
  method_label VARCHAR(64) NOT NULL DEFAULT '',
  amount DECIMAL(10,2) NOT NULL,
  tendered_amount DECIMAL(10,2) NULL,
  status VARCHAR(24) NOT NULL DEFAULT 'Pending',
  upi_app VARCHAR(32) NOT NULL DEFAULT '',
  transaction_ref VARCHAR(120) NOT NULL DEFAULT '',
  gateway_order_id VARCHAR(120) NULL,
  gateway_payment_id VARCHAR(120) NULL,
  idempotency_key VARCHAR(64) NULL UNIQUE,
  recorded_by_id INT NULL,
  paid_at DATETIME NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  INDEX idx_psplit_payment_created (payment_id, created_at),
  INDEX idx_psplit_rest_created (restaurant_id, created_at),
  INDEX idx_psplit_txn_ref (transaction_ref),
  CONSTRAINT fk_psplit_payment FOREIGN KEY (payment_id) REFERENCES payments(id) ON DELETE CASCADE,
  CONSTRAINT fk_psplit_order FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE CASCADE,
  CONSTRAINT fk_psplit_rest FOREIGN KEY (restaurant_id) REFERENCES restaurants(id) ON DELETE CASCADE,
  CONSTRAINT fk_psplit_admin FOREIGN KEY (recorded_by_id) REFERENCES admins(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
