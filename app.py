# app.py — Lead Scraper: Find local businesses without websites

import os
import re
import sqlite3
import csv
import io
import time
import traceback
from datetime import datetime

import requests
from flask import Flask, render_template, request, jsonify, Response
from dotenv import load_dotenv

_APP_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(_APP_DIR, ".env"), override=True)

app = Flask(__name__)
# Use /data on Render (persistent disk) or local dir otherwise
_DATA_DIR = "/data" if os.path.isdir("/data") else _APP_DIR
DB_PATH = os.path.join(_DATA_DIR, "leads.db")
GOOGLE_API_KEY = os.getenv("GOOGLE_PLACES_API_KEY", "")

print(f"  API Key loaded: {'YES' if GOOGLE_API_KEY else 'NO'}")

# Target locations — Northern Virginia
TARGET_ZIPS = [
    "20151", "20152", "20105", "20148", "22015", "22052",
]
TARGET_LOCATIONS = [
    "Fairfax, VA",
    "Chantilly, VA",
    "Herndon, VA",
    "Centreville, VA",
    "Ashburn, VA",
    "Aldie, VA",
    "Tysons, VA",
    "Manassas, VA",
    "Reston, VA",
    "Sterling, VA",
    "Leesburg, VA",
    "Springfield, VA",
    "Brambleton, VA",
    "South Riding, VA",
]

# Business categories to search
SEARCH_QUERIES = [
    "construction company",
    "general contractor",
    "roofing contractor",
    "plumbing contractor",
    "electrician",
    "HVAC contractor",
    "painting contractor",
    "landscaping company",
    "auto repair shop",
    "auto body shop",
    "mechanic shop",
    "tire shop",
    "auto detailing",
    "transmission shop",
]


# ── Database ─────────────────────────────────────────────────────────────────

def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_db()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS leads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            place_id TEXT UNIQUE,
            name TEXT NOT NULL,
            address TEXT,
            phone TEXT,
            category TEXT,
            zip_code TEXT,
            rating REAL,
            review_count INTEGER DEFAULT 0,
            has_website INTEGER DEFAULT 0,
            website TEXT,
            status TEXT DEFAULT 'new',
            notes TEXT DEFAULT '',
            found_date TEXT,
            contacted_date TEXT,
            google_maps_url TEXT
        )
    """)
    conn.commit()
    conn.close()


init_db()


# ── Google Places API ────────────────────────────────────────────────────────

def search_places(query: str, zip_code: str) -> list[dict]:
    """Search Google Places for businesses matching query near a zip code."""
    if not GOOGLE_API_KEY:
        return []

    results = []
    url = "https://maps.googleapis.com/maps/api/place/textsearch/json"
    params = {
        "query": f"{query} in {zip_code}",
        "key": GOOGLE_API_KEY,
    }

    while True:
        try:
            resp = requests.get(url, params=params, timeout=15)
            data = resp.json()
        except Exception as e:
            print(f"  [ERROR] Places API request failed: {e}")
            break

        status = data.get("status", "UNKNOWN")
        if status == "REQUEST_DENIED":
            print(f"  [ERROR] API denied: {data.get('error_message', 'unknown')}")
            break
        if status not in ("OK", "ZERO_RESULTS"):
            print(f"  [WARN] API status: {status}")
            break

        for place in data.get("results", []):
            results.append(place)

        next_token = data.get("next_page_token")
        if not next_token:
            break

        time.sleep(2)
        params = {"pagetoken": next_token, "key": GOOGLE_API_KEY}

    return results


def get_place_details(place_id: str) -> dict:
    """Get detailed info for a place (phone, website)."""
    if not GOOGLE_API_KEY:
        return {}

    url = "https://maps.googleapis.com/maps/api/place/details/json"
    params = {
        "place_id": place_id,
        "fields": "formatted_phone_number,website,url,name",
        "key": GOOGLE_API_KEY,
    }
    try:
        resp = requests.get(url, params=params, timeout=15)
        data = resp.json()
        if data.get("status") == "REQUEST_DENIED":
            print(f"  [ERROR] Details API denied: {data.get('error_message', '')}")
            return {}
        return data.get("result", {})
    except Exception as e:
        print(f"  [ERROR] Details request failed: {e}")
        return {}


def extract_zip(address: str) -> str:
    if not address:
        return ""
    match = re.search(r'\b(\d{5})\b', address)
    return match.group(1) if match else ""


# ── Routes ───────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return render_template("index.html", zip_codes=TARGET_ZIPS, locations=TARGET_LOCATIONS, categories=SEARCH_QUERIES)


@app.route("/api/check-key")
def api_check_key():
    """Check if API key is configured and working."""
    if not GOOGLE_API_KEY:
        return jsonify({"configured": False, "error": "No API key in .env"})

    # Test the key with a simple request
    try:
        url = "https://maps.googleapis.com/maps/api/place/textsearch/json"
        resp = requests.get(url, params={
            "query": "test",
            "key": GOOGLE_API_KEY,
        }, timeout=10)
        data = resp.json()
        status = data.get("status", "")
        if status == "REQUEST_DENIED":
            return jsonify({
                "configured": True,
                "working": False,
                "error": data.get("error_message", "API key denied — enable Places API in Google Cloud Console"),
            })
        return jsonify({"configured": True, "working": True})
    except Exception as e:
        return jsonify({"configured": True, "working": False, "error": str(e)})


@app.route("/api/search", methods=["POST"])
def api_search():
    """Run a search for businesses without websites."""
    try:
        if not GOOGLE_API_KEY:
            return jsonify({"error": "Google Places API key not configured. Add GOOGLE_PLACES_API_KEY to .env"}), 400

        data = request.json or {}
        zip_codes = data.get("zip_codes", TARGET_ZIPS)
        locations = data.get("locations", TARGET_LOCATIONS)
        categories = data.get("categories", SEARCH_QUERIES)
        no_website_only = data.get("no_website_only", True)

        # Combine zips and city names into one search list
        search_areas = list(zip_codes) + list(locations)

        conn = get_db()
        found = 0
        skipped = 0
        total_searched = 0
        errors = []

        for zip_code in search_areas:
            for category in categories:
                total_searched += 1
                print(f"  Searching: {category} in {zip_code}...")
                places = search_places(category, zip_code)

                if not places and total_searched == 1:
                    # First search returned nothing — might be API issue
                    url = "https://maps.googleapis.com/maps/api/place/textsearch/json"
                    resp = requests.get(url, params={
                        "query": f"{category} in {zip_code}",
                        "key": GOOGLE_API_KEY,
                    }, timeout=10)
                    check = resp.json()
                    if check.get("status") == "REQUEST_DENIED":
                        conn.close()
                        return jsonify({
                            "error": f"API key rejected: {check.get('error_message', 'Enable Places API in Google Cloud Console')}",
                        }), 400

                for place in places:
                    place_id = place.get("place_id", "")
                    name = place.get("name", "")
                    address = place.get("formatted_address", "")
                    rating = place.get("rating", 0)
                    review_count = place.get("user_ratings_total", 0)

                    existing = conn.execute(
                        "SELECT id FROM leads WHERE place_id = ?", (place_id,)
                    ).fetchone()
                    if existing:
                        skipped += 1
                        continue

                    details = get_place_details(place_id)
                    phone = details.get("formatted_phone_number", "")
                    website = details.get("website", "")
                    maps_url = details.get("url", "")
                    has_website = 1 if website else 0

                    if no_website_only and has_website:
                        skipped += 1
                        continue

                    lead_zip = extract_zip(address)

                    conn.execute("""
                        INSERT OR IGNORE INTO leads
                        (place_id, name, address, phone, category, zip_code, rating,
                         review_count, has_website, website, status, found_date, google_maps_url)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'new', ?, ?)
                    """, (
                        place_id, name, address, phone, category, lead_zip,
                        rating, review_count, has_website, website,
                        datetime.now().isoformat(), maps_url,
                    ))
                    found += 1
                    print(f"    + {name} ({phone or 'no phone'}) — {'NO SITE' if not has_website else 'has site'}")

        conn.commit()
        conn.close()

        return jsonify({
            "found": found,
            "skipped": skipped,
            "searches": total_searched,
            "message": f"Found {found} new leads without websites",
        })

    except Exception as e:
        traceback.print_exc()
        return jsonify({"error": str(e)}), 500


@app.route("/api/leads")
def api_leads():
    """Get all leads with optional filters."""
    try:
        status = request.args.get("status", "")
        zip_code = request.args.get("zip_code", "")
        category = request.args.get("category", "")
        search = request.args.get("search", "")

        conn = get_db()
        query = "SELECT * FROM leads WHERE 1=1"
        params = []

        if status:
            query += " AND status = ?"
            params.append(status)
        if zip_code:
            query += " AND zip_code = ?"
            params.append(zip_code)
        if category:
            query += " AND category LIKE ?"
            params.append(f"%{category}%")
        if search:
            query += " AND (name LIKE ? OR address LIKE ? OR phone LIKE ?)"
            params.extend([f"%{search}%"] * 3)

        query += " ORDER BY found_date DESC"
        leads = conn.execute(query, params).fetchall()
        conn.close()

        return jsonify([dict(lead) for lead in leads])
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/leads/<int:lead_id>", methods=["PATCH"])
def api_update_lead(lead_id):
    try:
        data = request.json
        conn = get_db()
        updates = []
        params = []
        for field in ("status", "notes", "contacted_date"):
            if field in data:
                updates.append(f"{field} = ?")
                params.append(data[field])
        if not updates:
            return jsonify({"error": "No fields to update"}), 400
        params.append(lead_id)
        conn.execute(f"UPDATE leads SET {', '.join(updates)} WHERE id = ?", params)
        conn.commit()
        conn.close()
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/leads/<int:lead_id>", methods=["DELETE"])
def api_delete_lead(lead_id):
    try:
        conn = get_db()
        conn.execute("DELETE FROM leads WHERE id = ?", (lead_id,))
        conn.commit()
        conn.close()
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/stats")
def api_stats():
    try:
        conn = get_db()
        stats = {
            "total": conn.execute("SELECT COUNT(*) FROM leads").fetchone()[0],
            "no_website": conn.execute("SELECT COUNT(*) FROM leads WHERE has_website = 0").fetchone()[0],
            "new": conn.execute("SELECT COUNT(*) FROM leads WHERE status = 'new'").fetchone()[0],
            "contacted": conn.execute("SELECT COUNT(*) FROM leads WHERE status = 'contacted'").fetchone()[0],
            "pitched": conn.execute("SELECT COUNT(*) FROM leads WHERE status = 'pitched'").fetchone()[0],
            "sold": conn.execute("SELECT COUNT(*) FROM leads WHERE status = 'sold'").fetchone()[0],
            "not_interested": conn.execute("SELECT COUNT(*) FROM leads WHERE status = 'not_interested'").fetchone()[0],
        }
        conn.close()
        return jsonify(stats)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/export")
def api_export():
    status = request.args.get("status", "")
    conn = get_db()
    query = "SELECT * FROM leads"
    params = []
    if status:
        query += " WHERE status = ?"
        params.append(status)
    leads = conn.execute(query, params).fetchall()
    conn.close()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "Name", "Phone", "Address", "Zip", "Category",
        "Rating", "Reviews", "Has Website", "Status", "Notes",
        "Found Date", "Google Maps"
    ])
    for lead in leads:
        writer.writerow([
            lead["name"], lead["phone"], lead["address"], lead["zip_code"],
            lead["category"], lead["rating"], lead["review_count"],
            "Yes" if lead["has_website"] else "No", lead["status"],
            lead["notes"], lead["found_date"], lead["google_maps_url"],
        ])

    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=leads_export.csv"},
    )


if __name__ == "__main__":
    port = int(os.getenv("PORT", 5000))
    debug = os.getenv("FLASK_ENV", "development") == "development"
    print(f"\n  Lead Scraper running at http://localhost:{port}\n")
    app.run(debug=debug, host="0.0.0.0", port=port)
