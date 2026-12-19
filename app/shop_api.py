#!/usr/bin/env python3
"""
Demo Shop API: a small auth -> browse -> cart -> checkout service used as a
load-test target.

It runs in two modes:

  --mode before   ships three deliberate, realistic defects
  --mode after    the same service with the defects remediated

Defects present in "before" mode:

  1. N+1 queries on the product listing. One query for the product page,
     then one inventory query per product, all while holding a pooled
     database connection.
  2. An undersized payment-gateway connection pool. Each checkout holds a
     gateway connection for the duration of the (slow) authorization call.
     When the pool is exhausted, the request gives up after a short wait.
  3. Silent failures. Business errors (pool exhausted, empty cart, out of
     stock) are returned as HTTP 200 with {"status": "FAILED"} in the body,
     so any test that only checks status codes reports them as passes.

The remote database and payment gateway are simulated: every SQL statement
pays a fixed network round trip (DB_ROUND_TRIP_S) and every payment
authorization takes a randomised gateway latency. Everything else (SQLite
storage, connection pools, sessions, carts, orders) is real.

Standard library only. Python 3.8+.
"""

import argparse
import json
import os
import queue
import random
import re
import sqlite3
import tempfile
import threading
import time
import uuid
from collections import Counter
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# --- Tunables --------------------------------------------------------------

DB_ROUND_TRIP_S = 0.004          # simulated network round trip per SQL statement
DB_POOL_SIZE = 4                 # same in both modes: the fix is in the code, not the pool
DB_ACQUIRE_TIMEOUT_S = 5.0

GATEWAY_LATENCY_S = (0.35, 0.65)  # simulated payment authorization time
GATEWAY_ACQUIRE_TIMEOUT_S = 0.5

MODES = {
    # mode: (gateway pool size, use N+1 listing, honest status codes)
    "before": {"gateway_pool": 4, "n_plus_one": True, "honest_status": False},
    "after": {"gateway_pool": 16, "n_plus_one": False, "honest_status": True},
}

PRODUCT_COUNT = 30
USER_COUNT = 500
DEMO_PASSWORD = "demo-pass"


class PoolExhausted(Exception):
    pass


class Pool:
    """A fixed-size connection pool with an acquire timeout."""

    def __init__(self, name, size, factory, acquire_timeout):
        self.name = name
        self.size = size
        self.acquire_timeout = acquire_timeout
        self._q = queue.Queue(maxsize=size)
        for _ in range(size):
            self._q.put(factory())

    @contextmanager
    def connection(self):
        try:
            conn = self._q.get(timeout=self.acquire_timeout)
        except queue.Empty:
            raise PoolExhausted(self.name)
        try:
            yield conn
        finally:
            self._q.put(conn)

    def in_use(self):
        return self.size - self._q.qsize()


class Store:
    def __init__(self, mode):
        cfg = MODES[mode]
        self.mode = mode
        self.n_plus_one = cfg["n_plus_one"]
        self.honest_status = cfg["honest_status"]

        fd, self.db_path = tempfile.mkstemp(prefix="demo-shop-", suffix=".db")
        os.close(fd)
        self._seed()

        self.db = Pool("database", DB_POOL_SIZE, self._connect, DB_ACQUIRE_TIMEOUT_S)
        self.gateway = Pool("payment-gateway", cfg["gateway_pool"], object,
                            GATEWAY_ACQUIRE_TIMEOUT_S)

        self.sessions = {}              # token -> username
        self.carts = {}                 # token -> {product_id: qty}
        self.lock = threading.Lock()
        self.stats = Counter()

    def bump(self, key, n=1):
        with self.lock:
            self.stats[key] += n

    # -- database -----------------------------------------------------------

    def _connect(self):
        conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def _seed(self):
        rnd = random.Random(42)
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE users (username TEXT PRIMARY KEY, password TEXT NOT NULL);
            CREATE TABLE products (id INTEGER PRIMARY KEY, name TEXT, category TEXT,
                                   price_cents INTEGER);
            CREATE TABLE inventory (product_id INTEGER PRIMARY KEY, stock INTEGER);
            CREATE TABLE orders (id TEXT PRIMARY KEY, username TEXT, total_cents INTEGER,
                                 status TEXT, created_at REAL);
            """
        )
        conn.executemany(
            "INSERT INTO users VALUES (?, ?)",
            [("user%03d" % i, DEMO_PASSWORD) for i in range(1, USER_COUNT + 1)],
        )
        categories = ["home", "garden", "kitchen", "outdoor", "office"]
        for pid in range(1, PRODUCT_COUNT + 1):
            conn.execute(
                "INSERT INTO products VALUES (?, ?, ?, ?)",
                (pid, "Product %02d" % pid, categories[pid % len(categories)],
                 rnd.randint(500, 15000)),
            )
            conn.execute("INSERT INTO inventory VALUES (?, ?)", (pid, 1_000_000))
        conn.commit()
        conn.close()

    def query(self, conn, sql, params=()):
        time.sleep(DB_ROUND_TRIP_S)  # simulated network round trip to the DB server
        self.bump("db_queries")
        return conn.execute(sql, params).fetchall()

    def write(self, conn, sql, params=()):
        time.sleep(DB_ROUND_TRIP_S)
        self.bump("db_queries")
        with self.lock:
            conn.execute(sql, params)
            conn.commit()

    # -- business operations -------------------------------------------------

    def login(self, username, password):
        with self.db.connection() as conn:
            rows = self.query(conn, "SELECT password FROM users WHERE username = ?",
                              (username,))
        if not rows or rows[0]["password"] != password:
            return None
        token = uuid.uuid4().hex
        with self.lock:
            self.sessions[token] = username
            self.carts[token] = {}
        return token

    def list_products(self, category=None):
        kind = "category" if category else "catalogue"
        with self.db.connection() as conn:
            if self.n_plus_one:
                sql = "SELECT id, name, category, price_cents FROM products"
                params = ()
                if category:
                    sql += " WHERE category = ?"
                    params = (category,)
                products = [dict(r) for r in self.query(conn, sql, params)]
                for p in products:  # one round trip per product
                    stock = self.query(conn, "SELECT stock FROM inventory WHERE product_id = ?",
                                       (p["id"],))
                    p["in_stock"] = stock[0]["stock"] > 0
                self.bump("db_queries:" + kind, 1 + len(products))
            else:
                sql = ("SELECT p.id, p.name, p.category, p.price_cents, i.stock "
                       "FROM products p JOIN inventory i ON i.product_id = p.id")
                params = ()
                if category:
                    sql += " WHERE p.category = ?"
                    params = (category,)
                products = []
                for r in self.query(conn, sql, params):
                    p = dict(r)
                    p["in_stock"] = p.pop("stock") > 0
                    products.append(p)
                self.bump("db_queries:" + kind, 1)
        return products

    def add_to_cart(self, token, product_id, qty):
        with self.db.connection() as conn:
            rows = self.query(conn, "SELECT stock FROM inventory WHERE product_id = ?",
                              (product_id,))
        if not rows:
            return "UNKNOWN_PRODUCT"
        if rows[0]["stock"] < qty:
            return "OUT_OF_STOCK"
        with self.lock:
            cart = self.carts.setdefault(token, {})
            cart[product_id] = cart.get(product_id, 0) + qty
        return None

    def checkout(self, token):
        with self.lock:
            cart = self.carts.get(token) or {}
            if not cart:
                return None, "CART_EMPTY"
            self.carts[token] = {}
            items = dict(cart)
        username = self.sessions[token]

        with self.db.connection() as conn:
            ids = list(items)
            marks = ",".join("?" * len(ids))
            prices = {r["id"]: r["price_cents"] for r in self.query(
                conn, "SELECT id, price_cents FROM products WHERE id IN (%s)" % marks, ids)}
        total = sum(prices[pid] * qty for pid, qty in items.items())

        try:
            with self.gateway.connection():
                # The gateway connection is held for the whole authorization call.
                time.sleep(random.uniform(*GATEWAY_LATENCY_S))
        except PoolExhausted:
            with self.lock:  # put the items back so the user can retry
                cart = self.carts.setdefault(token, {})
                for pid, qty in items.items():
                    cart[pid] = cart.get(pid, 0) + qty
            return None, "PAYMENT_GATEWAY_UNAVAILABLE"

        order_id = uuid.uuid4().hex[:12]
        with self.db.connection() as conn:
            self.write(conn, "INSERT INTO orders VALUES (?, ?, ?, 'CONFIRMED', ?)",
                       (order_id, username, total, time.time()))
        return {"order_id": order_id, "total_cents": total}, None

    def get_order(self, token, order_id):
        username = self.sessions.get(token)
        with self.db.connection() as conn:
            rows = self.query(conn, "SELECT id, total_cents, status FROM orders "
                                    "WHERE id = ? AND username = ?", (order_id, username))
        return dict(rows[0]) if rows else None


# --- HTTP layer -------------------------------------------------------------

ERROR_STATUS = {  # used only when the service reports errors honestly
    "CART_EMPTY": 409,
    "OUT_OF_STOCK": 409,
    "UNKNOWN_PRODUCT": 404,
    "PAYMENT_GATEWAY_UNAVAILABLE": 503,
    "DATABASE_UNAVAILABLE": 503,
}


def make_handler(store):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "DemoShop/1.0"

        def log_message(self, *args):  # keep the console quiet under load
            pass

        # -- helpers --

        def _send(self, status, body, headers=None):
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _business_error(self, code):
            store.bump("business_error:" + code)
            body = {"status": "FAILED", "error": code}
            if store.honest_status:
                headers = {"Retry-After": "1"} if ERROR_STATUS[code] == 503 else None
                self._send(ERROR_STATUS[code], body, headers)
            else:
                self._send(200, body)  # the silent failure

        def _json(self):
            length = int(self.headers.get("Content-Length") or 0)
            if not length:
                return {}
            try:
                return json.loads(self.rfile.read(length))
            except ValueError:
                return None

        def _token(self):
            auth = self.headers.get("Authorization", "")
            token = auth[7:] if auth.startswith("Bearer ") else ""
            return token if token in store.sessions else None

        # -- routing --

        def do_GET(self):
            self._dispatch("GET")

        def do_POST(self):
            self._dispatch("POST")

        def _dispatch(self, method):
            path, _, qs = self.path.partition("?")
            params = dict(p.split("=", 1) for p in qs.split("&") if "=" in p)
            try:
                self._route(method, path, params)
            except PoolExhausted:
                self._business_error("DATABASE_UNAVAILABLE")
            except Exception as exc:  # pragma: no cover - surfaced as a real 500
                self._send(500, {"status": "ERROR", "error": type(exc).__name__})

        def _route(self, method, path, params):
            if method == "GET" and path == "/health":
                return self._send(200, {"status": "UP", "mode": store.mode})

            if path == "/admin/stats":
                if method == "POST":
                    store.stats.clear()
                    return self._send(200, {"status": "RESET"})
                return self._send(200, {"mode": store.mode, "counters": dict(store.stats)})

            if method == "POST" and path == "/api/login":
                body = self._json() or {}
                token = store.login(body.get("username", ""), body.get("password", ""))
                if not token:
                    return self._send(401, {"status": "FAILED", "error": "INVALID_CREDENTIALS"})
                store.bump("logins")
                return self._send(200, {"status": "OK", "token": token})

            token = self._token()
            if token is None:
                return self._send(401, {"status": "FAILED", "error": "UNAUTHENTICATED"})

            if method == "GET" and path == "/api/products":
                category = params.get("category")
                items = store.list_products(category)
                store.bump("listings:" + ("category" if category else "catalogue"))
                return self._send(200, {"status": "OK", "count": len(items), "items": items})

            if method == "POST" and path == "/api/cart/items":
                body = self._json()
                if not body or "product_id" not in body:
                    return self._send(400, {"status": "FAILED", "error": "BAD_REQUEST"})
                err = store.add_to_cart(token, int(body["product_id"]), int(body.get("qty", 1)))
                if err:
                    return self._business_error(err)
                store.bump("cart_adds")
                return self._send(200, {"status": "OK"})

            if method == "POST" and path == "/api/orders":
                order, err = store.checkout(token)
                if err:
                    store.bump("orders_failed")
                    return self._business_error(err)
                store.bump("orders_confirmed")
                return self._send(200, dict(status="CONFIRMED", **order))

            m = re.fullmatch(r"/api/orders/([0-9a-f]+)", path)
            if method == "GET" and m:
                order = store.get_order(token, m.group(1))
                if not order:
                    return self._send(404, {"status": "FAILED", "error": "NOT_FOUND"})
                return self._send(200, order)

            return self._send(404, {"status": "FAILED", "error": "NO_ROUTE"})

    return Handler


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--mode", choices=sorted(MODES), default="before")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args()

    store = Store(args.mode)
    ThreadingHTTPServer.request_queue_size = 256
    server = ThreadingHTTPServer((args.host, args.port), make_handler(store))
    server.daemon_threads = True
    print("Demo Shop API (%s mode) on http://%s:%d" % (args.mode, args.host, args.port),
          flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        os.unlink(store.db_path)


if __name__ == "__main__":
    main()
