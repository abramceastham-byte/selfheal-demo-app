import os
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import sentry_sdk
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).parent


def init_sentry():
    dsn = os.environ.get("SENTRY_DSN")
    if not dsn:
        return False
    sentry_sdk.init(
        dsn=dsn,
        environment=os.environ.get("SENTRY_ENVIRONMENT", "production"),
        traces_sample_rate=0.0,
    )
    return True


def db_path():
    return os.environ.get("DATABASE_PATH", str(BASE_DIR.parent / "reviews.db"))


def connect():
    conn = sqlite3.connect(db_path())
    conn.row_factory = sqlite3.Row
    return conn


SEED_PRODUCTS = [
    ("Trail Backpack", "Waterproof 30L pack for day hikes."),
    ("Ceramic Mug", "Dishwasher-safe 350ml mug."),
    ("Desk Lamp", "Dimmable LED lamp with USB charging."),
]

# (product_id, rating, comment, days ago), imported from the old store's export.
SEED_REVIEWS = [
    (1, 5, "Carried it all summer.", 3),
    (1, 4, "Great, straps could be softer.", 12),
    (2, 3, "Fine for the price.", 20),
    (2, 4, "Keeps coffee hot.", 45),
]


def seed_reviews():
    now = datetime.now(timezone.utc).replace(microsecond=0)
    return [
        (product_id, rating, comment, (now - timedelta(days=days)).isoformat())
        for product_id, rating, comment, days in SEED_REVIEWS
    ]


def init_db(seed=True):
    with connect() as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS products ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '')"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS reviews ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, product_id INTEGER NOT NULL REFERENCES products(id), "
            "rating INTEGER NOT NULL CHECK (rating BETWEEN 1 AND 5), comment TEXT NOT NULL DEFAULT '', "
            "created_at TEXT)"
        )
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(reviews)")}
        if "created_at" not in columns:
            conn.execute("ALTER TABLE reviews ADD COLUMN created_at TEXT")
        count = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
        if seed and count == 0:
            conn.executemany("INSERT INTO products (name, description) VALUES (?, ?)", SEED_PRODUCTS)
            conn.executemany(
                "INSERT INTO reviews (product_id, rating, comment, created_at) VALUES (?, ?, ?, ?)",
                seed_reviews(),
            )


def average_rating(ratings):
    if not ratings:
        return None
    return round(sum(ratings) / len(ratings), 2)


@asynccontextmanager
async def lifespan(app):
    init_sentry()
    init_db(seed=os.environ.get("SEED_DEMO_DATA", "1") != "0")
    yield


app = FastAPI(title="Product Reviews", lifespan=lifespan)


class ProductIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=500)


class ReviewIn(BaseModel):
    rating: int = Field(ge=1, le=5)
    comment: str = Field(default="", max_length=1000)


def get_product_or_404(conn, product_id):
    row = conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Product not found")
    return row


@app.get("/")
def index():
    return FileResponse(BASE_DIR / "static" / "index.html")


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/products")
def list_products():
    with connect() as conn:
        rows = conn.execute("SELECT id, name, description FROM products ORDER BY id").fetchall()
    return [dict(r) for r in rows]


@app.get("/products/trending")
def trending_products(days: int = Query(30, ge=1, le=365), limit: int = Query(5, ge=1, le=50)):
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    with connect() as conn:
        rows = conn.execute(
            "SELECT p.id, p.name, r.rating, r.created_at FROM reviews r "
            "JOIN products p ON p.id = r.product_id WHERE r.created_at IS NOT NULL"
        ).fetchall()

    stats = {}
    for row in rows:
        created = datetime.fromisoformat(row["created_at"])
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        else:
            created = created.astimezone(timezone.utc)
        if created < cutoff:
            continue
        s = stats.setdefault(row["id"], {"product_id": row["id"], "name": row["name"],
                                         "ratings": [], "last_review_at": created})
        s["ratings"].append(row["rating"])
        s["last_review_at"] = max(s["last_review_at"], created)

    ranked = sorted(stats.values(), key=lambda s: (len(s["ratings"]), s["last_review_at"]), reverse=True)
    return [
        {
            "product_id": s["product_id"],
            "name": s["name"],
            "recent_reviews": len(s["ratings"]),
            "average_rating": average_rating(s["ratings"]),
            "last_review_at": s["last_review_at"].isoformat(),
        }
        for s in ranked[:limit]
    ]


@app.post("/products", status_code=201)
def create_product(product: ProductIn):
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO products (name, description) VALUES (?, ?)",
            (product.name, product.description),
        )
        product_id = cur.lastrowid
    return {"id": product_id, "name": product.name, "description": product.description}


@app.post("/products/{product_id}/reviews", status_code=201)
def add_review(product_id: int, review: ReviewIn):
    with connect() as conn:
        get_product_or_404(conn, product_id)
        created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        cur = conn.execute(
            "INSERT INTO reviews (product_id, rating, comment, created_at) VALUES (?, ?, ?, ?)",
            (product_id, review.rating, review.comment, created_at),
        )
        review_id = cur.lastrowid
    return {"id": review_id, "product_id": product_id, "rating": review.rating,
            "comment": review.comment, "created_at": created_at}


@app.get("/products/{product_id}/reviews")
def list_reviews(product_id: int):
    with connect() as conn:
        get_product_or_404(conn, product_id)
        rows = conn.execute(
            "SELECT id, rating, comment, created_at FROM reviews WHERE product_id = ? ORDER BY id DESC",
            (product_id,),
        ).fetchall()
    return [dict(r) for r in rows]


@app.get("/products/{product_id}/rating")
def product_rating(product_id: int):
    with connect() as conn:
        product = get_product_or_404(conn, product_id)
        ratings = [
            r["rating"]
            for r in conn.execute("SELECT rating FROM reviews WHERE product_id = ?", (product_id,))
        ]
    return {
        "product_id": product["id"],
        "average_rating": average_rating(ratings),
        "review_count": len(ratings),
    }
