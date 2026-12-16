-- Smart QR-Based Restaurant Management System — MySQL 8.x Schema
-- Run this script in MySQL Workbench or mysql CLI after creating the database.

CREATE DATABASE IF NOT EXISTS smart_qr_restaurant
  CHARACTER SET utf8mb4
  COLLATE utf8mb4_unicode_ci;

USE smart_qr_restaurant;

CREATE TABLE IF NOT EXISTS restaurants (
  id INT AUTO_INCREMENT PRIMARY KEY,
  name VARCHAR(120) NOT NULL,
  tagline VARCHAR(180) NOT NULL DEFAULT '',
  address VARCHAR(255) NOT NULL DEFAULT '',
  phone VARCHAR(40) NOT NULL DEFAULT '',
  currency_symbol VARCHAR(8) NOT NULL DEFAULT '$',
  upi_vpa VARCHAR(120) NOT NULL DEFAULT '',
  upi_merchant_name VARCHAR(120) NOT NULL DEFAULT '',
  upi_enabled TINYINT(1) NOT NULL DEFAULT 1,
  tax_rate DECIMAL(5,4) NOT NULL DEFAULT 0.0500,
  service_charge_rate DECIMAL(5,4) NOT NULL DEFAULT 0.0500,
  prep_sla_minutes INT NOT NULL DEFAULT 20,
  timezone VARCHAR(64) NOT NULL DEFAULT 'Asia/Kolkata',
  sound_alerts_enabled TINYINT(1) NOT NULL DEFAULT 1,
  auto_accept_orders TINYINT(1) NOT NULL DEFAULT 0,
  is_active TINYINT(1) NOT NULL DEFAULT 1,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS admins (
  id INT AUTO_INCREMENT PRIMARY KEY,
  restaurant_id INT NOT NULL,
  username VARCHAR(64) NOT NULL UNIQUE,
  email VARCHAR(120) NOT NULL UNIQUE,
  full_name VARCHAR(120) NOT NULL,
  password_hash VARCHAR(255) NOT NULL,
  role ENUM('manager', 'admin', 'kitchen', 'waiter') NOT NULL DEFAULT 'manager',
  permissions_json TEXT NOT NULL,
  preferred_lang VARCHAR(8) NOT NULL DEFAULT 'en',
  must_change_password TINYINT(1) NOT NULL DEFAULT 0,
  session_version INT NOT NULL DEFAULT 1,
  sound_alerts_enabled TINYINT(1) NOT NULL DEFAULT 1,
  last_login_at DATETIME NULL,
  password_changed_at DATETIME NULL,
  is_active TINYINT(1) NOT NULL DEFAULT 1,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  CONSTRAINT fk_admins_restaurant FOREIGN KEY (restaurant_id) REFERENCES restaurants(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS tables (
  id INT AUTO_INCREMENT PRIMARY KEY,
  restaurant_id INT NOT NULL,
  table_number VARCHAR(24) NOT NULL,
  zone VARCHAR(64) NOT NULL DEFAULT 'Main Dining',
  capacity INT NOT NULL DEFAULT 4,
  qr_token VARCHAR(64) NOT NULL UNIQUE,
  qr_image_path VARCHAR(255) NOT NULL DEFAULT '',
  status ENUM('Available', 'Occupied', 'Reserved') NOT NULL DEFAULT 'Available',
  is_active TINYINT(1) NOT NULL DEFAULT 1,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  UNIQUE KEY uq_restaurant_table_number (restaurant_id, table_number),
  CONSTRAINT fk_tables_restaurant FOREIGN KEY (restaurant_id) REFERENCES restaurants(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS food_categories (
  id INT AUTO_INCREMENT PRIMARY KEY,
  restaurant_id INT NOT NULL,
  name VARCHAR(80) NOT NULL,
  name_gu VARCHAR(80) NOT NULL DEFAULT '',
  name_hi VARCHAR(80) NOT NULL DEFAULT '',
  slug VARCHAR(90) NOT NULL,
  icon VARCHAR(64) NOT NULL DEFAULT 'bi-tag',
  description VARCHAR(255) NOT NULL DEFAULT '',
  display_order INT NOT NULL DEFAULT 0,
  is_active TINYINT(1) NOT NULL DEFAULT 1,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  UNIQUE KEY uq_restaurant_category_name (restaurant_id, name),
  CONSTRAINT fk_categories_restaurant FOREIGN KEY (restaurant_id) REFERENCES restaurants(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS food_items (
  id INT AUTO_INCREMENT PRIMARY KEY,
  restaurant_id INT NOT NULL,
  category_id INT NOT NULL,
  name VARCHAR(140) NOT NULL,
  name_gu VARCHAR(140) NOT NULL DEFAULT '',
  name_hi VARCHAR(140) NOT NULL DEFAULT '',
  short_desc VARCHAR(255) NOT NULL DEFAULT '',
  short_desc_gu VARCHAR(255) NOT NULL DEFAULT '',
  short_desc_hi VARCHAR(255) NOT NULL DEFAULT '',
  description TEXT NOT NULL,
  description_gu TEXT NOT NULL,
  description_hi TEXT NOT NULL,
  price DECIMAL(10,2) NOT NULL,
  prep_time VARCHAR(40) NOT NULL DEFAULT '12-15 min',
  calories VARCHAR(40) NOT NULL DEFAULT '',
  spice_level VARCHAR(24) NOT NULL DEFAULT 'Mild',
  allergens_json TEXT NOT NULL,
  addons_json TEXT NOT NULL,
  image_path VARCHAR(255) NOT NULL DEFAULT 'images/dish-pizza.jpg',
  is_veg TINYINT(1) NOT NULL DEFAULT 1,
  is_bestseller TINYINT(1) NOT NULL DEFAULT 0,
  is_available TINYINT(1) NOT NULL DEFAULT 1,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  CONSTRAINT fk_food_restaurant FOREIGN KEY (restaurant_id) REFERENCES restaurants(id) ON DELETE CASCADE,
  CONSTRAINT fk_food_category FOREIGN KEY (category_id) REFERENCES food_categories(id) ON DELETE RESTRICT
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS customers (
  id INT AUTO_INCREMENT PRIMARY KEY,
  name VARCHAR(120) NOT NULL,
  phone VARCHAR(32) NOT NULL DEFAULT '',
  email VARCHAR(120) NOT NULL DEFAULT '',
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS orders (
  id INT AUTO_INCREMENT PRIMARY KEY,
  order_code VARCHAR(32) NOT NULL UNIQUE,
  tracking_token VARCHAR(64) NOT NULL UNIQUE,
  idempotency_key VARCHAR(64) NULL UNIQUE,
  restaurant_id INT NOT NULL,
  table_id INT NOT NULL,
  customer_id INT NULL,
  customer_name VARCHAR(120) NOT NULL,
  notes VARCHAR(500) NOT NULL DEFAULT '',
  status ENUM('Pending', 'Preparing', 'Ready', 'Completed', 'Cancelled') NOT NULL DEFAULT 'Pending',
  subtotal DECIMAL(10,2) NOT NULL,
  tax_amount DECIMAL(10,2) NOT NULL,
  service_charge DECIMAL(10,2) NOT NULL,
  total_amount DECIMAL(10,2) NOT NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  accepted_at DATETIME NULL,
  preparing_at DATETIME NULL,
  ready_at DATETIME NULL,
  served_at DATETIME NULL,
  completed_at DATETIME NULL,
  cancelled_at DATETIME NULL,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  INDEX idx_orders_status_created (status, created_at),
  INDEX idx_orders_rest_created (restaurant_id, created_at),
  INDEX idx_orders_rest_status_created (restaurant_id, status, created_at),
  INDEX idx_orders_rest_customer (restaurant_id, customer_name),
  CONSTRAINT fk_orders_restaurant FOREIGN KEY (restaurant_id) REFERENCES restaurants(id) ON DELETE CASCADE,
  CONSTRAINT fk_orders_table FOREIGN KEY (table_id) REFERENCES tables(id) ON DELETE RESTRICT,
  CONSTRAINT fk_orders_customer FOREIGN KEY (customer_id) REFERENCES customers(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS order_items (
  id INT AUTO_INCREMENT PRIMARY KEY,
  order_id INT NOT NULL,
  food_item_id INT NOT NULL,
  item_name_snapshot VARCHAR(140) NOT NULL,
  unit_price_snapshot DECIMAL(10,2) NOT NULL,
  quantity INT NOT NULL,
  addons_text VARCHAR(500) NOT NULL DEFAULT '',
  addons_total DECIMAL(10,2) NOT NULL DEFAULT 0.00,
  special_note VARCHAR(255) NOT NULL DEFAULT '',
  line_total DECIMAL(10,2) NOT NULL,
  CONSTRAINT fk_order_items_order FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE CASCADE,
  CONSTRAINT fk_order_items_food FOREIGN KEY (food_item_id) REFERENCES food_items(id) ON DELETE RESTRICT
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS payments (
  id INT AUTO_INCREMENT PRIMARY KEY,
  order_id INT NOT NULL UNIQUE,
  payment_method VARCHAR(32) NOT NULL DEFAULT 'counter_cash',
  gateway_provider VARCHAR(32) NOT NULL DEFAULT '',
  gateway_order_id VARCHAR(120) NULL UNIQUE,
  gateway_payment_id VARCHAR(120) NULL UNIQUE,
  upi_txn_ref VARCHAR(64) NULL UNIQUE,
  upi_app VARCHAR(32) NOT NULL DEFAULT '',
  currency VARCHAR(8) NOT NULL DEFAULT 'INR',
  amount DECIMAL(10,2) NOT NULL,
  paid_amount DECIMAL(10,2) NOT NULL DEFAULT 0.00,
  status ENUM('Unpaid', 'Pending Counter', 'Pending Verification', 'Partially Paid', 'Paid', 'Failed', 'Cancelled', 'Expired') NOT NULL DEFAULT 'Pending Counter',
  transaction_ref VARCHAR(120) NOT NULL DEFAULT '',
  failure_reason VARCHAR(255) NOT NULL DEFAULT '',
  verified_by_admin_id INT NULL,
  refund_status ENUM('None', 'Partial', 'Refunded') NOT NULL DEFAULT 'None',
  refund_amount DECIMAL(10,2) NOT NULL DEFAULT 0.00,
  refund_reason VARCHAR(255) NOT NULL DEFAULT '',
  refunded_by_id INT NULL,
  refunded_at DATETIME NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  paid_at DATETIME NULL,
  verified_at DATETIME NULL,
  expires_at DATETIME NULL,
  INDEX idx_payments_status_paid_at (status, paid_at),
  INDEX idx_payments_created_at (created_at),
  INDEX idx_payments_txn_ref (transaction_ref),
  CONSTRAINT fk_payments_order FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE CASCADE,
  CONSTRAINT fk_payments_admin FOREIGN KEY (verified_by_admin_id) REFERENCES admins(id) ON DELETE SET NULL,
  CONSTRAINT fk_payments_refunded_by FOREIGN KEY (refunded_by_id) REFERENCES admins(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS reviews (
  id INT AUTO_INCREMENT PRIMARY KEY,
  order_id INT NOT NULL UNIQUE,
  restaurant_id INT NOT NULL,
  table_id INT NOT NULL,
  customer_id INT NULL,
  customer_name VARCHAR(120) NOT NULL,
  rating TINYINT NOT NULL,
  comment VARCHAR(600) NOT NULL DEFAULT '',
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  CONSTRAINT fk_reviews_order FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE CASCADE,
  CONSTRAINT fk_reviews_restaurant FOREIGN KEY (restaurant_id) REFERENCES restaurants(id) ON DELETE CASCADE,
  CONSTRAINT fk_reviews_table FOREIGN KEY (table_id) REFERENCES tables(id) ON DELETE RESTRICT,
  CONSTRAINT fk_reviews_customer FOREIGN KEY (customer_id) REFERENCES customers(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS waiter_calls (
  id INT AUTO_INCREMENT PRIMARY KEY,
  restaurant_id INT NOT NULL,
  table_id INT NOT NULL,
  reason VARCHAR(160) NOT NULL,
  note VARCHAR(255) NOT NULL DEFAULT '',
  status ENUM('Open', 'Assigned', 'Accepted', 'In Progress', 'Resolved', 'Cancelled') NOT NULL DEFAULT 'Open',
  assigned_staff_id INT NULL,
  assigned_at DATETIME NULL,
  accepted_at DATETIME NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  resolved_at DATETIME NULL,
  INDEX idx_waiter_rest_created (restaurant_id, created_at),
  INDEX idx_waiter_rest_status_created (restaurant_id, status, created_at),
  CONSTRAINT fk_waiter_restaurant FOREIGN KEY (restaurant_id) REFERENCES restaurants(id) ON DELETE CASCADE,
  CONSTRAINT fk_waiter_table FOREIGN KEY (table_id) REFERENCES tables(id) ON DELETE CASCADE,
  CONSTRAINT fk_waiter_assigned_staff FOREIGN KEY (assigned_staff_id) REFERENCES admins(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS bill_requests (
  id INT AUTO_INCREMENT PRIMARY KEY,
  restaurant_id INT NOT NULL,
  table_id INT NOT NULL,
  order_id INT NULL,
  payment_preference VARCHAR(32) NOT NULL DEFAULT 'counter_cash',
  note VARCHAR(255) NOT NULL DEFAULT '',
  status ENUM('Open', 'Resolved') NOT NULL DEFAULT 'Open',
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  resolved_at DATETIME NULL,
  INDEX idx_billreq_rest_created (restaurant_id, created_at),
  INDEX idx_billreq_rest_status_created (restaurant_id, status, created_at),
  CONSTRAINT fk_billreq_restaurant FOREIGN KEY (restaurant_id) REFERENCES restaurants(id) ON DELETE CASCADE,
  CONSTRAINT fk_billreq_table FOREIGN KEY (table_id) REFERENCES tables(id) ON DELETE CASCADE,
  CONSTRAINT fk_billreq_order FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS inventory_items (
  id INT AUTO_INCREMENT PRIMARY KEY,
  restaurant_id INT NOT NULL,
  food_item_id INT NULL,
  sku VARCHAR(40) NOT NULL DEFAULT '',
  item_name VARCHAR(140) NOT NULL,
  unit VARCHAR(24) NOT NULL DEFAULT 'units',
  current_stock DECIMAL(10,2) NOT NULL DEFAULT 0.00,
  reorder_level DECIMAL(10,2) NOT NULL DEFAULT 10.00,
  is_active TINYINT(1) NOT NULL DEFAULT 1,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  CONSTRAINT fk_inv_restaurant FOREIGN KEY (restaurant_id) REFERENCES restaurants(id) ON DELETE CASCADE,
  CONSTRAINT fk_inv_food FOREIGN KEY (food_item_id) REFERENCES food_items(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS notifications (
  id INT AUTO_INCREMENT PRIMARY KEY,
  notification_uid VARCHAR(40) NOT NULL UNIQUE,
  restaurant_id INT NOT NULL,
  event_type VARCHAR(40) NOT NULL,
  table_id INT NULL,
  order_id INT NULL,
  priority ENUM('low', 'normal', 'high', 'critical') NOT NULL DEFAULT 'normal',
  title VARCHAR(160) NOT NULL,
  message VARCHAR(500) NOT NULL DEFAULT '',
  is_read TINYINT(1) NOT NULL DEFAULT 0,
  assigned_staff_id INT NULL,
  resolution_status ENUM('Open', 'Acknowledged', 'Resolved') NOT NULL DEFAULT 'Open',
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  read_at DATETIME NULL,
  resolved_at DATETIME NULL,
  INDEX idx_notif_rest_read_created (restaurant_id, is_read, created_at),
  INDEX idx_notif_rest_created (restaurant_id, created_at),
  CONSTRAINT fk_notif_restaurant FOREIGN KEY (restaurant_id) REFERENCES restaurants(id) ON DELETE CASCADE,
  CONSTRAINT fk_notif_table FOREIGN KEY (table_id) REFERENCES tables(id) ON DELETE SET NULL,
  CONSTRAINT fk_notif_order FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE SET NULL,
  CONSTRAINT fk_notif_staff FOREIGN KEY (assigned_staff_id) REFERENCES admins(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS customer_requests (
  id INT AUTO_INCREMENT PRIMARY KEY,
  request_code VARCHAR(32) NOT NULL UNIQUE,
  restaurant_id INT NOT NULL,
  table_id INT NULL,
  order_id INT NULL,
  customer_id INT NULL,
  customer_name VARCHAR(120) NOT NULL DEFAULT 'Guest',
  session_token VARCHAR(64) NOT NULL DEFAULT '',
  request_type ENUM('complaint', 'feedback', 'service', 'other') NOT NULL DEFAULT 'complaint',
  subject VARCHAR(160) NOT NULL,
  message VARCHAR(800) NOT NULL DEFAULT '',
  priority ENUM('Low', 'Normal', 'High', 'Urgent') NOT NULL DEFAULT 'Normal',
  status ENUM('New', 'Assigned', 'In Progress', 'Resolved', 'Closed') NOT NULL DEFAULT 'New',
  assigned_staff_id INT NULL,
  customer_reply VARCHAR(600) NOT NULL DEFAULT '',
  internal_note VARCHAR(600) NOT NULL DEFAULT '',
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  resolved_at DATETIME NULL,
  INDEX idx_creq_rest_created (restaurant_id, created_at),
  INDEX idx_creq_rest_status_created (restaurant_id, status, created_at),
  CONSTRAINT fk_creq_restaurant FOREIGN KEY (restaurant_id) REFERENCES restaurants(id) ON DELETE CASCADE,
  CONSTRAINT fk_creq_table FOREIGN KEY (table_id) REFERENCES tables(id) ON DELETE SET NULL,
  CONSTRAINT fk_creq_order FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE SET NULL,
  CONSTRAINT fk_creq_customer FOREIGN KEY (customer_id) REFERENCES customers(id) ON DELETE SET NULL,
  CONSTRAINT fk_creq_staff FOREIGN KEY (assigned_staff_id) REFERENCES admins(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS staff_login_history (
  id INT AUTO_INCREMENT PRIMARY KEY,
  restaurant_id INT NULL,
  admin_id INT NULL,
  username_attempted VARCHAR(64) NOT NULL,
  role VARCHAR(24) NOT NULL DEFAULT '',
  success TINYINT(1) NOT NULL DEFAULT 0,
  failure_reason VARCHAR(160) NOT NULL DEFAULT '',
  ip_address VARCHAR(64) NOT NULL DEFAULT '',
  user_agent VARCHAR(255) NOT NULL DEFAULT '',
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  INDEX idx_login_rest_created (restaurant_id, created_at),
  INDEX idx_login_rest_user_created (restaurant_id, username_attempted, created_at),
  CONSTRAINT fk_login_hist_rest FOREIGN KEY (restaurant_id) REFERENCES restaurants(id) ON DELETE SET NULL,
  CONSTRAINT fk_login_hist_admin FOREIGN KEY (admin_id) REFERENCES admins(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS audit_logs (
  id INT AUTO_INCREMENT PRIMARY KEY,
  restaurant_id INT NULL,
  actor_id INT NULL,
  actor_username VARCHAR(64) NOT NULL DEFAULT 'system',
  actor_role VARCHAR(24) NOT NULL DEFAULT '',
  action VARCHAR(80) NOT NULL,
  target_type VARCHAR(40) NOT NULL DEFAULT '',
  target_id VARCHAR(64) NOT NULL DEFAULT '',
  details_json TEXT NOT NULL,
  ip_address VARCHAR(64) NOT NULL DEFAULT '',
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  INDEX idx_audit_rest_created (restaurant_id, created_at),
  INDEX idx_audit_rest_actor_created (restaurant_id, actor_username, created_at),
  CONSTRAINT fk_audit_rest FOREIGN KEY (restaurant_id) REFERENCES restaurants(id) ON DELETE SET NULL,
  CONSTRAINT fk_audit_actor FOREIGN KEY (actor_id) REFERENCES admins(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS payment_events (
  id INT AUTO_INCREMENT PRIMARY KEY,
  restaurant_id INT NULL,
  payment_id INT NULL,
  order_id INT NULL,
  provider VARCHAR(32) NOT NULL,
  event_key VARCHAR(120) NOT NULL,
  event_type VARCHAR(64) NOT NULL,
  status VARCHAR(32) NOT NULL,
  amount DECIMAL(10,2) NOT NULL DEFAULT 0.00,
  raw_payload_json TEXT NOT NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  UNIQUE KEY uq_payment_event_provider_key (provider, event_key),
  CONSTRAINT fk_payevt_rest FOREIGN KEY (restaurant_id) REFERENCES restaurants(id) ON DELETE CASCADE,
  CONSTRAINT fk_payevt_payment FOREIGN KEY (payment_id) REFERENCES payments(id) ON DELETE SET NULL,
  CONSTRAINT fk_payevt_order FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS restaurant_payment_settings (
  id INT AUTO_INCREMENT PRIMARY KEY,
  restaurant_id INT NOT NULL UNIQUE,
  upi_enabled TINYINT(1) NOT NULL DEFAULT 1,
  cash_enabled TINYINT(1) NOT NULL DEFAULT 1,
  card_enabled TINYINT(1) NOT NULL DEFAULT 1,
  split_enabled TINYINT(1) NOT NULL DEFAULT 1,
  other_methods_json TEXT NOT NULL,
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
  receipt_printer_enabled TINYINT(1) NOT NULL DEFAULT 0,
  printer_header_note VARCHAR(255) NOT NULL DEFAULT '',
  CONSTRAINT fk_rps_rest FOREIGN KEY (restaurant_id) REFERENCES restaurants(id) ON DELETE CASCADE,
  CONSTRAINT fk_rps_admin FOREIGN KEY (updated_by_id) REFERENCES admins(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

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
