-- Workload fixture for the optimizer eval harness.
-- Mirrors the shapes the rule catalog targets: indexed/unindexed filters,
-- self-subqueries, large offsets, leading wildcards.

CREATE TABLE customers (
  id INTEGER PRIMARY KEY,
  email TEXT NOT NULL,
  country TEXT,
  created_at TEXT
);
CREATE INDEX idx_customers_email ON customers (email);

CREATE TABLE orders (
  id INTEGER PRIMARY KEY,
  customer_id INTEGER REFERENCES customers(id),
  status TEXT,
  total REAL,
  created_at TEXT
);
CREATE INDEX idx_orders_customer ON orders (customer_id);

INSERT INTO customers (email, country, created_at) VALUES
  ('ana@example.com', 'ES', '2026-01-01'),
  ('luis@example.com', 'MX', '2026-01-02'),
  ('eva@example.com', 'AR', '2026-01-03');

INSERT INTO orders (customer_id, status, total, created_at) VALUES
  (1, 'paid', 10.0, '2026-02-01'),
  (1, 'paid', 22.5, '2026-02-03'),
  (2, 'pending', 5.0, '2026-02-04'),
  (3, 'paid', 99.0, '2026-02-05');
