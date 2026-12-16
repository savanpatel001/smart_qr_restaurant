-- MySQL 8.x Migration 002: Dynamic UPI Payment Settings, Credentials Encryption, Expiry & Status History
-- Preserves all existing payment and order rows cleanly.

ALTER TABLE payments
  ADD COLUMN IF NOT EXISTS upi_app VARCHAR(32) NOT NULL DEFAULT '' AFTER upi_txn_ref,
  ADD COLUMN IF NOT EXISTS currency VARCHAR(8) NOT NULL DEFAULT 'INR' AFTER upi_app,
  ADD COLUMN IF NOT EXISTS verified_at DATETIME NULL AFTER paid_at,
  ADD COLUMN IF NOT EXISTS expires_at DATETIME NULL AFTER verified_at,
  MODIFY COLUMN status ENUM('Unpaid', 'Pending Counter', 'Pending Verification', 'Paid', 'Failed', 'Cancelled', 'Expired') NOT NULL DEFAULT 'Pending Counter';

ALTER TABLE payment_events
  ADD COLUMN IF NOT EXISTS restaurant_id INT NULL AFTER id;

CREATE TABLE IF NOT EXISTS restaurant_payment_settings (
  id INT AUTO_INCREMENT PRIMARY KEY,
  restaurant_id INT NOT NULL UNIQUE,
  upi_enabled TINYINT(1) NOT NULL DEFAULT 1,
  upi_vpa VARCHAR(120) NOT NULL DEFAULT '',
  pending_upi_vpa VARCHAR(120) NOT NULL DEFAULT '',
  vpa_verify_hash VARCHAR(128) NOT NULL DEFAULT '',
  vpa_verify_expires_at DATETIME NULL,
  account_display_name VARCHAR(120) NOT NULL DEFAULT '',
  gateway_provider ENUM('direct_upi', 'razorpay') NOT NULL DEFAULT 'direct_upi',
  gateway_mode ENUM('test', 'live') NOT NULL DEFAULT 'test',
  encrypted_key_id TEXT NOT NULL,
  encrypted_key_secret TEXT NOT NULL,
  encrypted_webhook_secret TEXT NOT NULL,
  updated_by_id INT NULL,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  verified_at DATETIME NULL,
  CONSTRAINT fk_rps_rest FOREIGN KEY (restaurant_id) REFERENCES restaurants(id) ON DELETE CASCADE,
  CONSTRAINT fk_rps_admin FOREIGN KEY (updated_by_id) REFERENCES admins(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS payment_status_history (
  id INT AUTO_INCREMENT PRIMARY KEY,
  payment_id INT NOT NULL,
  order_id INT NOT NULL,
  restaurant_id INT NOT NULL,
  previous_status VARCHAR(32) NOT NULL DEFAULT '',
  new_status VARCHAR(32) NOT NULL,
  source VARCHAR(40) NOT NULL DEFAULT 'system',
  note VARCHAR(255) NOT NULL DEFAULT '',
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  INDEX idx_psh_payment_created (payment_id, created_at),
  CONSTRAINT fk_psh_payment FOREIGN KEY (payment_id) REFERENCES payments(id) ON DELETE CASCADE,
  CONSTRAINT fk_psh_order FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE CASCADE,
  CONSTRAINT fk_psh_rest FOREIGN KEY (restaurant_id) REFERENCES restaurants(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
